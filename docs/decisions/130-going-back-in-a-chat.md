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
  instead of an anchor.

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
  native_ref}, leaf_before, leaf_after, at}`. Late lines of the abandoned
  path are written as they are; whoever reads them sorts by `parent`.

### Server

- Table `chat_revisions`: `revision_id` (unique), `chat_id`, `kind`,
  `anchor_key`, `anchor_ref`, `leaf_before`, `new_message_id`, `text`,
  `attachments`, `state` (`open | applied | refused | unclear`), `why`,
  `undone_by`, `created_at`, `applied_at`. Migration `0256_chat_revisions`
  has its way back.
- `chat_events` keeps its columns. Reading `revised` moves the entries from
  the anchor on out of sight with the existing `chat_core.write.set_aside`,
  under the revision; `undo` is `put_back`. A late line whose key lies aside
  is updated there and never becomes visible. The clean-up deadline for
  entries set aside does not apply to revisions: they go only with their
  chat. A revision's set-aside group is a `chat_moves` row with the revision's
  own id and direction `revision`, so the existing foreign key and
  `set_aside`/`put_back` carry it without a second grouping column or table.
- State folding of `revised`: open requests, the todo list and the plan of the
  abandoned path close; `lastStop` is cleared; cost stays.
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
- Migration `0256_chat_revisions`
- Related ADRs: ADR-093, ADR-117 (§5.5, §5.9), ADR-103
- Measurement M0 on omp 18.14.2 (2027-01-02): 230 races, full synchronous
  check 0 wrong moves; without pending deliveries 35; without any check 138;
  check-to-move window 1 to 2 ms
