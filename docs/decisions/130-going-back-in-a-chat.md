# ADR-130 — Going back in a chat

**Status:** Proposed
**Date:** 2027-01-02
**Scope:** Architecture/Direction · Backend/DB · Backend/Services · Backend/API · Harness bridges · Frontend/Chat · Docs · amends ADR-117 §5.5 and §5.9

> **[O]** operator decision · **[L]** decision of the lead · **[T]** technical choice · **[A]** assumption, proven in the step named

## Context

A person changes their mind about what they just said. They want to edit the
last own message, send it again, remove it, or undo that move, with the same
result everywhere: the browser, a second device and the harness's own
conversation. Today the chat core can hide entries for a rewind (§5.5), but
nothing carries the movement into the harness, and nothing records that a
person went back before the next message is sent.

The harness is omp 18.14.2 over ACP. Its tree can navigate to an earlier leaf
and its extension can see an idle session and its pending deliveries. A check
outside the harness rushes: between the last look and `navigateTree` a turn
or a queued message can arrive, and a movement then lands on the wrong place
or cuts off work that already began. Measured in 230 races on that version:

| Check around `navigateTree` | Wrong moves |
|---|---:|
| Full check (`isIdle`, no pending messages, no delivery, no running task, anchor on active branch, no newer user entry) | 0 of 230 |
| Without the look at pending deliveries | 35 of 230 |
| Without any check | 138 of 230 |

The window between the check and the move is 1 to 2 ms on that harness.

## Decision

One movement carries four actions of a person on their **last** own message:
`edit`, `again`, `remove`, `undo`. "Stand at this place from now on", then
maybe one new message. Only when the agent's turn is over. Later steps (any
earlier message, paging "2 of 2", a new chat from here) build on the same
movement.

### Words

- `revision_id`: a UUID chosen by the client. The same id always gives the
  same result.
- `anchor`: `{source_key: "msg:<message id>", native_ref: <omp entry id>}`.
  Never a row number. After a broken-off first attempt and a second try it is
  the **first** omp entry of that message. The last own message typed into a
  running turn (steering) is refused `steered` in this step.
- `leaf_before`, `leaf_after`: omp entry ids. `undo` gives `target_leaf`
  instead of an anchor and the journal line carries `undo_of`: the revision
  it undoes. `undo_of` is required for `undo`; nothing is guessed from a leaf
  or an anchor.

### Extension command `mc-revise <json>` in `docker/omp-bridge/mc-chat-ext.mjs`

Input `{revision_id, kind, anchor_ref, expect_last_ref}`; `undo` gives
`{target_leaf}` instead of `anchor_ref`.

1. Drain the extension's own report queue first.
2. If a mark with this `revision_id` is already on the active branch, move
   nothing and report the stored result.
3. Call `ctx.navigateTree(target, {summarize: false})`. The decisive check is
   a **synchronous** `session_before_tree` handler armed for this command
   only. It returns `{cancel: true}` unless: `isIdle()`, not
   `hasPendingMessages()`, `getAsyncJobSnapshot().delivery` is empty (queued,
   delivering, pendingJobIds), no running job of type `task`, the anchor lies
   on the active branch, and no newer user entry exists than
   `expect_last_ref`. A running background **command** (type `bash`, for
   example a web server) does not refuse.
4. Directly after it, with no await in between:
   `api.appendEntry("mc-revision", {revision_id, kind, anchor_ref, leaf_before, at})`.
   Without the mark a killed process loads the old place.
5. Check idle once more. A turn has begun by itself: go back to `leaf_before`,
   mark it, report `refused: busy`.
6. For `kind` `edit` or `again`, if the abandoned path used tools or has
   running commands: one hidden entry for the model, in English: files may
   have changed since, and which background commands still run. That is why
   a later "job finished" does not surprise it.
7. Report `{type: "revised", revision_id, kind, anchor_ref, leaf_before,
   leaf_after, jobs, context}` or `{type: "revise_refused", revision_id, why}`.
   `why`: `busy | pending | helper | delivery | not_here | moved_on | steered`.

A second command `mc-revise-status` reports the leaf and all `mc-revision`
marks of the session file. The command list offers `mc-revise`, as
`_offers_notes` does today.

### Bridge operation `revise` in `docker/omp-bridge/acp_chat.py`

- Claimed like a turn (`_claim_locked`, `_busy`) and run on the worker thread.
  `_lock` is never held across the call to omp.
- Order: refuse if busy or if something is queued; settle the open stop note
  of the abandoned turn (it must **not** reach the new path; `undo` restores
  it); `mc-revise`; journal line `revised`; for `edit`/`again` the new message
  as the same job, through the existing delivery ledger with its own new
  message id.
- The same `revision_id` again returns the stored answer: no second move, no
  second message.
- No answer from omp (timeout, child died): the revision is `unclear`; the
  queue is held; before anything else is given to omp, and at every start,
  `mc-revise-status` decides which it was and the missing journal line is
  written. If the place moved but the new message was not handed over, the
  message is `lost`; the person sends it again, never by itself later.
- Journal line `revised`: `{type, revision_id, kind, anchor: {message,
  native_ref}, leaf_before, leaf_after, at}`, plus `undo_of` for `undo`. The
  line stands **before** `turn_started` and the entry of the new message. Late
  lines of the abandoned path are written as they are; whoever reads them
  sorts by `parent`. The bridge writes `turn_started` before the message
  entry (as the recorded `stop` fixture shows), so the server takes every
  turn row whose `payload.message` is the anchor, and new rows whose
  `turn_id` belongs to an abandoned turn go aside under the same revision.

### Server

- Table `chat_revisions`: `revision_id` (unique), `chat_id`, `kind`,
  `anchor_key`, `anchor_ref`, `leaf_before`, `new_message_id`, `text`,
  `attachments`, `state` (`open | applied | refused | unclear`), `why`,
  `undone_by`, `created_at`, `applied_at`. Migration `0256_chat_revisions`
  has its way back.
- `chat_events` keeps its columns. Reading `revised` moves the entries from
  the anchor on out of sight with the existing `chat_core.write.set_aside`,
  under the revision, together with every turn row whose `payload.message` is
  the anchor (also at an undo's cut); `undo` is `put_back`. A late line whose
  key lies aside is updated there and never becomes visible; a new entry whose
  `turn_id` belongs to a set-aside turn goes aside under the same revision.
  The clean-up deadline for entries set aside does not apply to revisions:
  they go only with their chat. A clear deletes what was set aside before the
  clear point after the same time, including the text and attachments of
  revisions created up to then. A revision's set-aside group is a
  `chat_moves` row with the revision's own id and direction `revision`; the
  group is recognised by that direction, not by a `chat_revisions` row, so
  it survives a lost revision row and an old code path cannot clean it as a
  move. A line of another chat never touches a revision. A missing anchor or
  undo target moves nothing and is recorded `unclear` with a reason; the
  session is marked incomplete. A revision row is never guessed by leaf or
  anchor: `undo_of` names its target, and a revision already undone is not
  undone twice.
- State folding of `revised`: requests opened before the move close, a Stop
  from before it leaves the new path, an undo restores the Stop of its named
  revision, and cost stays. The plan of the abandoned path goes aside as an
  entry; there are no todo/plan fields in the state facts. A duplicate line
  does not close what the new path opened meanwhile.
- `alembic downgrade` from `0256` refuses only while entries really lie aside
  under a revision (`chat_set_aside` rows of a group with
  `chat_moves.direction = 'revision'`); revision rows or empty groups alone do
  not stop it. With `alembic -x drop_revisions=yes downgrade ...` it goes
  anyway and says how many entries are lost from sight; that drops those
  set-aside entries, their revision groups and `chat_revisions` deliberately.
  The message names the real ways back: that switch or restoring the backup
  from before the update (undoing a revision does not remove its row, and a
  deleted chat only goes after its 30-day purge).
- `POST /api/v1/chat-record/chats/{id}/revisions`
  `{id, kind, anchor, rev, message? {id, text, attachments}}`. Refused
  `moved_on` if an entry with a higher `rev` than the sender's exists. The
  open row is written before the bridge is asked. An `undo` before the bridge
  was asked cancels both.
- State field `revise` = `{can, why, anchor, undo}`: the one place that
  decides what the page offers.
- Setting `CHAT_REVISE`, default off.
- Anchors are `source_key` + `native_ref`, never row ids (amends ADR-117 §5.9
  as well as §5.5): the old sink still exists.

## Alternatives

- **Columns for branches on `chat_events`** — every reader would have to
  learn a branch column and every branch copy would change the entry table.
  Set aside already keeps rows as they were, can show them again with fresh
  numbers, and is grouped by a move id; a revision reuses it.
- **Checking idleness only in the server** — between the server's answer and
  the harness's navigation a message or a turn can arrive; measured wrong
  moves rise from 0 to 35 when the pending-delivery look is missing and to
  138 with no check. The check has to be synchronous inside the harness, at
  the moment of the tree move.
- **Holding the bridge lock** — holding `_lock` across the call to omp would
  block every turn and stream for a movement and couple the bridge to a slow
  or dead harness call. The operation claims the chat like a turn and works on
  the worker thread; the queue is held by its own rule.
- **Rewinding files** — restoring the workspace cannot be proven across
  harnesses and commands can leave background work running. This step moves
  the conversation only; a hidden note tells the model that files may have
  changed and which commands still run. File rewind stays behind ADR-117
  §5.7's capability gate.

## Changing it later (ADR-093)

Settings › Chat: the `CHAT_REVISE` switch, off by default. The contract text
here and the state field `revise` keep the decision in one place; a later
action on an earlier message (fork from here, page "2 of 2") builds on the
same revision id and anchor rather than adding a second path.

## Consequences

### Positive

- Going back gives the same result on every device and in the harness.
- No entry row is deleted; what was abandoned stays in the record and can be
  put back.
- Idle and queue races do not cut off work that already began.

### Negative

- Four new commands and states in the bridge and one more table.
- A movement is refused while anything runs, queues or waits; the surface
  must say why.
- A harness that dies during a movement leaves an `unclear` revision until
  `mc-revise-status` settles it; a message that was not handed over is lost
  and has to be sent again.
- Files are not rewound; background commands keep running and the model is
  only told about them.
- Revisions stay in the record until their chat goes; the 30-day set-aside
  clean-up does not apply to them.

## References

- Affected files: `docker/omp-bridge/mc-chat-ext.mjs`, `docker/omp-bridge/acp_chat.py`, `backend/app/services/chat_core/revisions.py`, `backend/app/services/chat_core/ingest.py`, `backend/app/services/chat_core/state.py`, `backend/app/services/chat_record.py`, `backend/app/models/chat_record.py`, `backend/app/routers/chat_record.py`
- Migrations `0256_chat_revisions`, `0257_chat_revision_session`
- Related ADRs: ADR-093, ADR-117 (§5.5, §5.9), ADR-103
- Measurement M0 on omp 18.14.2 (2027-01-02): 230 races, full synchronous
  check 0 wrong moves; without pending deliveries 35; without any check 138;
  check-to-move window 1 to 2 ms


## Amendment 2027-01-02 (after the first review)

The first review measured a journal in the bridge's real order and found the
turn row left behind after an edit, late rows of an abandoned turn becoming
visible, clear never removing revision set-aside rows, and a downgrade that
lost the old path. The contract is amended as follows:

- The `revised` line stands before `turn_started` and the entry of the new
  message; `undo` carries `undo_of` (required; never guessed).
- Every turn row whose `payload.message` is the anchor goes aside too, also
  at an undo's cut; new rows whose `turn_id` belongs to an abandoned turn go
  aside under the same revision.
- A clear deletes what was set aside before the clear point after the same
  time, and empties `text` and `attachments` of revisions created up to then.
  Only the 30-day deadline (`forget_set_aside`) leaves revisions alone.
- A revision group is recognised by `chat_moves.direction = 'revision'`, not
  by `chat_revisions`, in the ingester, the clean-up and handover; keys under
  a revision are left out in a move.
- `undo_of` names the target. An anchor or target not found moves nothing and
  is recorded `unclear` with a reason; the session is marked incomplete. A
  line of another chat never touches a revision.
- A duplicate line is idempotent in the state fold and does not close a new
  path's open question; undo restores `lastStop`; a moving session carries its
  revision aside; the comparison counts revision aside as present.
- Migration `0256` downgrade refuses with a clear message while revisions or
  revision groups exist, rather than letting the old code clean their
  set-aside entries; see the migration text.


## Amendment 2027-01-02 (after the second review)

The second review closed the earlier findings and added these small changes:

- The downgrade refuses only while entries really lie aside under a revision;
  revision rows and empty groups alone do not stop it. `-x drop_revisions=yes`
  drops the set-aside entries, their groups and `chat_revisions`, and reports
  how many entries are lost from sight. The migration text, this ADR and the
  operator's updating/going-back page say so.
- A revision belongs to its session (`chat_revisions.session_id`, migration
  `0257_chat_revision_session`). When a session moves to another chat, only
  that session's set-aside rows travel; a mixed group is split, the other
  session's rows staying in the old chat under a new revision move id. A
  revision with nothing aside still travels by its session binding.
- An undo whose anchor position is gone (`cut is None`) moves nothing and is
  recorded `unclear` with `why = anchor_gone`; nothing is put back.
- A session with an unclear revision gets its own `last_error` mark
  `revision_unclear`, which clears once no revision of that session is unclear.
- A repeated `revised` line of an already undone revision does not clear a
  restored `lastStop`; `lastStops` keeps only the newest 20 a later undo can
  need.
- Writing a new row into `chat_set_aside` belongs to `chat_core/write.py`, so
  the chat-event writer guard stays true.
- Real recorded sessions (11 fixtures with a revision and undo) now test the
  contract in the suite; the helper's order check alone is replaced by them.
