# Chat devices — a machine at home that a chat may use

The contract every part of "devices a chat may use" is built against ([ADR-129](../decisions/129-devices-a-chat-may-use.md)).
A chat works on a computer of its own ([ADR-121](../decisions/121-a-place-per-chat.md)) and reaches nothing at home. For
work that needs a machine the operator owns, the chat names the device and hands over a script; MC runs it there and
keeps the key. Access is a **time window** per chat and device, and only a person opens one.

Behind `CHAT_DEVICES` (off by default; needs `PLACES_PER_CHAT` and `CHAT_CORE_MODE=on`). Off: no device is offered,
every window counts as shut, and nothing else changes. Example device below: `windows-pc`, `192.0.2.20`.

## Words

- **Device**: a row of the host registry (`hosts`). **Access**: what MC needs to reach it for chats (address, account,
  key, pinned host key). **Visit**: one ask and the window that came of it; its id is the id of the ask. **Run**: one
  command in a visit.

| What | Word | Meaning |
|---|---|---|
| Setup of a device | `none` | in the registry, no access |
| | `waiting` | the setup command has not run on it yet |
| | `ready` | chats can be let in |
| | `removing` | access taken away, the device not cleaned up yet |
| Reach | `ok` | reached with the key of the access, and the pinned host key answered |
| | `off` | no answer |
| | `closed` | answers, no SSH |
| | `refused` | key not accepted |
| | `changed` | another host key than the pinned one |
| Visit | `asked` | the person has not answered yet |
| | `open` | the window is open |
| | `declined` | the person said no |
| | `ended` | by a person, a lock, a removal, a changed host key, a deleted chat, a restored backup or the switch going off; an ask for more time also by the yes that lengthened the window |
| | `lapsed` | its time was over, or nobody answered the ask for 24 hours |
| Run | `running` · `ok` · `failed` · `stopped` | |
| | `unknown` | nobody saw how it ended; never repeated |

## Routes of a person

Admin, with a login; an agent token or a place token gets 401 or 403.

| Route | Does |
|---|---|
| `GET /api/v1/devices` | every host with setup, reach, lock, open visits. Not those the person took off the list (`hosts.devices_hidden`). `openVisits` also holds visits whose run still holds the device; each visit carries `ending`: `null` for an open window, `"running"` or `"unsure"` while a run still holds it (the rule of the chat state document). A host without access (`setup: "none"`) gives the address of the registry as `address` when it has one |
| `POST /api/v1/devices` | `{name, address}` or `{hostId, address}`: access in state `waiting`, MC makes the key pair. The name of a device that was taken off the list brings that one back, with its visits; the name of any other host is `name_taken`. A `hostId` that has access already, also one in `removing`, is `device_known`: nothing is made or changed |
| `POST /api/v1/devices/{id}/setup` | a new one-time word and the command that carries it. Any earlier word of this device is void. 409 `https_needed` when MC has no HTTPS address. Is MC's own key missing or unreadable (`no_key`), it makes a new pair first, and the device goes back to `waiting` |
| `PUT /api/v1/devices/{id}/host-key` | `{line}`: the whole public host key line, pasted by the person; the way out when the device cannot reach MC. Anything else than one such line is `bad_host_key`. A device in `removing` takes none: `not_ready`. Voids the one-time word |
| `POST /api/v1/devices/{id}/check` | connects and says the reach. With `{address}`: the new address is stored only if the pinned host key answers there; when nobody answers there the answer is 200 with the OLD address kept; the address of another device is `device_known` |
| `PUT /api/v1/devices/{id}/lock` | `{locked}`. Locking ends every open window, every open ask and the running command; unlocking opens none |
| `POST /api/v1/devices/{id}/settle` | the person says that the device was restarted: an `unknown` run lets the device go, its word stays. 409 `busy` while a run is `running` |
| `GET /api/v1/devices/{id}/visits?before=` | visits with their runs, newest first, 20 a page; each run in the person's history carries its masked `command` and `startedAt`. 404 `device_unknown` for one that was taken off the list |
| `DELETE /api/v1/devices/{id}` | takes the access away at once: ends windows, asks and the running command, voids the one-time word; `removing` until MC's key is off the device. MC goes on trying by itself. That the device refuses the key counts as done. `?forget=true`: does not wait for the device any longer. Then the access is deleted with its key, and the device is off this list, its visits with it; the host stays in the registry of the models. `POST /devices` brings it back, with the visits that are not too old yet |
| `PUT /api/v1/chat-record/chats/{chat}/devices/{id}` | `{visit, span: "hour"\|"today", tz}`: opens or lengthens a window, see *What the person says yes to*. `not_ready` (409) when the setup is not `ready`, `locked` (409) when the device is locked |
| `DELETE /api/v1/chat-record/chats/{chat}/devices/{id}` | ends the window and the running command |
| `POST /api/v1/chat-record/chats/{chat}/devices/{id}/decline` | `{visit}`: "No" to this ask |

In these routes `{id}` is the id of the host. A chat names a device by the **slug** of its host, which the database holds
unique; `display_name` is for the person only. A device a new `POST /devices` creates gets a slug of
`[a-z0-9_-]{1,64}`: accented letters become plain ASCII (`büro-pc` → `buero-pc`, `é` → `e`), anything else a dash, <!-- lang-de-ok -->
never empty, and a taken slug gets a number (`-2`, `-3`, …); `display_name` stays as the person wrote it. An existing
host keeps its slug: when its slug does not match the door's `[A-Za-z0-9_-]{1,64}`, setting it up (`POST /devices` with
`hostId` or `POST /devices/{id}/setup`) is refused with 409 `bad_slug`; it is never renamed silently. Two devices can have neither the same address nor the same host key
(`device_known`): one machine is one device, or its lock and its one command at a time would mean nothing. Only an address
is free again while its device is in `removing`, because another machine may have got it.

### What the person says yes to

- An open ask **never changes**. A chat that calls again while it is open gets `asked` again, whatever it calls with.
- `visit` names what the person saw. The id of the open ask: this ask becomes the window, or lengthens
  the one that is open (next point). The id of the open window: it is
  lengthened. An id MC does not know yet, made by the client: a new window without an ask; an open ask of this chat and
  device ends with it (`ended`, by the `person`). Everything else is 409 `visit_over`, and nothing opens or gets longer: an ask or a window that is
  over, a visit of another chat or device, a new id while a window is open. So neither an old card nor a request sent twice
  opens a window again.
- **Yes to an ask for more time** (`wants: "more"`), in one transaction: while the window is open, **it** is lengthened
  (its `until`, never to an earlier time), and the ask is `ended` because it `lengthened`. Is the time of that window over
  by then, it is `lapsed` and the ask becomes an ordinary window. There are never two open windows of one chat on one
  device.

`hour` = 60 minutes from the tap. `today` = until midnight in `tz`, at least 60 minutes. Lengthening never shortens.

While a device has access, its row in the registry (`DELETE /hosts/{id}`) and its key in the vault cannot be deleted:
`device_access_first`. Nobody can forget a key on a device that way.

## What ends a running command

| What happens | Window | Running command |
|---|---|---|
| its time is over | `lapsed` | **runs to its end**, at most its limit; the next one is refused |
| the person ends the window | `ended` | ended |
| the device is locked | every window and ask `ended` | ended |
| the access is taken away | every window and ask `ended` | ended |
| another host key comes in | every window and ask `ended` | ended |
| the chat is deleted | its windows and asks `ended`; restoring the chat opens none | ended |
| **Stop** in the chat | stays | every running command of this chat is ended, also when the chat itself does nothing |
| a backup is restored | every window and ask `ended` | `unknown` |

The window is shut first, in one step with its cause; then the command is ended and its end is proven (*The device's side
of a run*). When that fails, the window stays shut all the same and the person reads that the end is not confirmed.

## The one route without a login

`POST /api/v1/device-setup/report` `{word, hostKey}`. The word is the credential: 32 random bytes, stored as SHA-256
only, bound to one device, 15 minutes, redeemed once in one atomic step. Every "no" is the same 404
`setup_word_invalid`, whatever the reason; only who holds a word that counts hears more (`bad_host_key`,
`device_known`), and has used it up. `hostKey` must be one `ssh-ed25519` public key line, body at most 4 KB. It never
returns a credential and never takes an address. It answers only `{"ok": true, "setup": …, "reach": …}`, no
address, name or visits. A device in `removing` has no word and takes none.

**From the key to `ready`**, the same for the report and for the pasted line: MC stores never the line it was given, but the key read from it
(`parse_key`) and written out anew without its comment: type and key, one blank between them. Is it
another one than before, the device goes back to `waiting`, and every open window and ask ends. Then MC connects and
demands exactly this key. `ready` is a device only after that worked with MC's own key; else it stays `waiting`, and the
reach says why. The same key again changes nothing but the time it was seen.

## How a host key gets in

Only by the report or by the pasted line. Never learned from a connection, not at the first one either, and never taken
over from `hosts.ssh_host_key`. The command is shown only with an `https://` address of MC, because it runs with
administrator rights: whoever could change it on the way would own the device.

## Routes of a chat's computer

Place token only; the four the place guard will let through. Under `/api/v1/chat-record/agent/me/place`:

| Route | Does |
|---|---|
| `GET /devices` | only devices whose setup is `ready`: names as slugs, state and end (`until`) of the window of this chat |
| `POST /devices/run` | `{id, device, why, script}`; `why` and `script` Base64 of UTF-8, at most 200 and 5600 bytes. `id` is a UUID of the caller: one id runs once (compared is the masked script: two that differ only in a masked place count as the same run, and nothing starts twice). Waits up to 5 s, so a short command answers at once |
| `GET /devices/runs/{run_id}` | state, exit code, output |
| `POST /devices/runs/{run_id}/stop` | asks for its end; answers the run as it is then after at most 5 s (202 while `running`, else 200) |

A body over the door's 8 KB limit or outside the body rule (including a decoded `why` over 200 bytes or `script` over 5600 bytes) is refused at the door with `egress_body_too_large` / `egress_body_invalid`, so `mc device` checks the length itself before it sends. MC itself refuses a body over 16 KB on `POST /devices/run` with 422 `bad_request` before it is parsed.

**No window:** the server files the ask itself (reason and first command in full, both masked) and answers 409 `asked`. The chat then
ends its turn. When the window was there and its time is over, the answer is `window_over`, and the ask is filed the
same way. After "No", and after the person ended the window, the chat cannot ask again before a **person** wrote, and
gets `declined`; messages MC sends in the person's name do not count. A window the person opens lifts the "No" as well.

**The answer of a run** is the run, from `POST` and `GET` alike: `{id, device, state, reason, exitCode, seconds, output,
cut, masked}`. 202 while it is `running` (`output` and `exitCode` are null), 200 once it is not. From the moment a run
exists, whatever becomes of it is told this way and never as a refusal.

**The same `id` again:** the run as it is now; nothing starts. With another device or script, or from another chat:
`id_conflict`. A refused request made no run, so its `id` can be used again.

**Other refusals of a run:** the switch is off (`devices_off`), no device has that name (`device_unknown`), its setup is
not `ready` (`not_ready`), MC's key for it is missing or unreadable (`no_key`), it is locked (`locked`), another command holds it (`busy`), MC does not reach it
(`unreachable`), the script carries a mask (`has_redaction`), `why` or `script` is over its limit (`too_long`), or the
request has another form than the one above (`bad_request`). A run that is not this chat's is `run_unknown`.

**When several hold, the first of these is told:** `bad_request`, `too_long`, `devices_off`, `device_unknown`,
`id_conflict`, `not_ready`, `no_key`, `locked`, `has_redaction`, `declined`, `asked` or `window_over`, `busy`, `unreachable`. So a
chat can ask for a device that is busy, and never with a script that could not run.

**The switch goes off** with a restart of MC. Commands that ran end on the device with their connection and are
`unknown`; every open window and ask is ended, and turning the switch on again opens none.

## Codes

`{"detail": {"reason": "<code>"}}`, as in [chat-commands.md](chat-commands.md). What the table names besides stands
beside `reason`.

| Code | Status | Meaning |
|---|---|---|
| `devices_off` | 409 | the switch is off |
| `device_unknown` | 404 | there is no such device |
| `run_unknown` | 404 | there is no such run, or it is another chat's |
| `id_conflict` | 409 | this `id` is another run's |
| `visit_over` | 409 | the ask or window the person saw is not open any more |
| `name_taken` | 409 | another host has this name |
| `device_known` | 409 | another device has this address or this host key, or this host has access already |
| `asked` | 409 | the person is asked; end the turn |
| `declined` | 409 | the person said no, or ended the window, and has not written since |
| `window_over` | 409 | the time was over; asked again, with `asked: true` |
| `locked` | 409 | no chat gets in, and none may ask |
| `busy` | 409 | another command holds the device |
| `not_ready` | 409 | setup is not `ready` |
| `no_key` | 409 | MC's own key for the device is missing in the vault or cannot be read; the person sets the device up again |
| `unreachable` | 503 | with `why`: `off`, `closed`, `refused`, `changed` |
| `has_redaction` | 422 | the script carries a mask (`<redacted>`, any case): writing it back would destroy a secret |
| `too_long` | 422 | `why` or `script` is over its limit |
| `bad_request` | 422 | the request has another form than the contract |
| `bad_slug` | 409 | an existing host's slug does not match `[A-Za-z0-9_-]{1,64}` (the door's pattern); it is refused at setup |
| `https_needed` | 409 | MC has no HTTPS address, so there is no setup command |
| `setup_word_invalid` | 404 | the one-time word does not count; never why |
| `bad_host_key` | 422 | not one whole `ssh-ed25519` public key line |
| `device_access_first` | 409 | `DELETE /hosts/{id}` and the key in the vault, while access exists |

## The device's side of a run

Measured on Windows 11, PowerShell 5.1, sshd 9.5, unless a sentence says otherwise. One SSH connection without a terminal per run. MC starts a small
starter and speaks with it in lines; `N` is a random word of this run that the script never learns.

1. MC → `N <limit in seconds>`
2. starter → `N pid <process id> <start time>`. MC stores both, **then** checks window, lock and stop wish once more. When
   one of them says no, MC sends nothing and closes the connection.
3. MC → **one line**: `<worker> <script> <length>.`, the first two Base64, the worker (the part that runs the script) as
   UTF-16LE, the script as UTF-8; the length counts the characters before the last space. When the full stop is missing or
   the length is wrong, nothing runs: a script that was cut on the way could do something else than the whole one. Never
   the script in clear. Without this line within 30 s, or when the connection closes, the starter ends: `N end 75 no_script`.
4. The starter puts a child process into a group of the operating system (Windows: a job object) **before** the child
   gets a byte of the script. When there can be no group, nothing runs: `N end 70 no_job`.
5. Output of the script, UTF-8.
6. The starter ends the whole group when the script is done, on the line `stop`, at the limit (600 s), or when the
   connection is lost. It counts that the group is empty and only then says
   `N end <exit code> <done|stopped|time_limit|not_ended> <processes that were left>`, always on a line of its own: a line
   break goes before it, which is not part of the output.

What the run is then:

| What MC saw | State | `reason` |
|---|---|---|
| `done`, exit code 0 | `ok` | |
| `done`, another exit code | `failed` | |
| `stopped` | `stopped` | `stopped` |
| `time_limit` | `stopped` | `time_limit` |
| `not_ended` | `unknown` | `not_ended` |
| `no_job`: the script never ran | `failed` | `no_job` |
| nothing was sent: no process number came, `no_script`, or the line could not be written | `failed` | `not_sent` |
| nothing was sent, because the check after `pid` or a stop before it said no | `stopped` | `window_over`, `locked` or `stopped` |
| the script was sent, no `end` line | `unknown` | `connection_lost` or `restarted` |
| the script was sent, no `end` line, then MC ended the starter itself and saw it gone | `stopped` | `stopped` |

Only `done` has an exit code. When the script never ran, the device is free at once. `unknown` is only for a script that
was sent and whose end is not proven; a script MC began to send, or of which it does not know (after a restart), counts as
sent.

Rules that follow:

- **Two things prove that nothing runs any more:** an `end` line, except `not_ended`; or a second connection that sees
  that the starter with this process id **and** this start time is gone. An error while looking, and a connection that only
  came about, prove nothing.
- **Only the `end` line says how a script that was sent ended.** Without it the run is `unknown`, and MC looks once by itself. Is the
  starter gone by then, the device is free and the word stays `unknown`, because nobody knows how far the script came.
- **`stop` is a line only after the script was sent.** Before that the starter would take it for the script: MC closes the
  connection instead.
- **Lost connection:** measured is one that was closed. When the network falls silent, the SSH server on the device may
  not notice for a long time (not measured); sure is only the limit, which the starter holds by itself. MC gives up a
  silent connection after 45 s, calls the run `unknown` and looks.
- Ending from outside = a second connection that ends the starter, after comparing process id **and** start time
  (comparing the start time is not measured yet).
- Programs started by a script end with it; what shall go on has to be a service or a scheduled task.
- On Windows: read the starter's input asynchronously (the SSH server hands over an overlapped pipe, a plain reader
  hangs at the second line); `taskkill`, `tasklist` and WMI are refused to a standard account.
- One run per device at a time. An `unknown` run keeps the device until it is proven that nothing runs any more, or its
  limit plus 60 s is over. Then only the device is free; the run stays `unknown`.

## In the chat's state document

`devices`, next to `place` ([chat-entries.md](chat-entries.md)), only for a chat that has an ask, an open window or an
end that is not confirmed:

```
[{id, name, visit, from, until, ending: null|"running"|"unsure",
  ask: null|{visit, wants: "access"|"more", why, command, at}}]
```

`ending` is `null` while the window is open: a command that runs there, or one whose connection broke, takes no access
away. Once the access is over it says whether a command still holds the device: `running`, or `unsure` when nobody saw it
end. When the device is free again, it is `null`, although the run stays `unknown`.

The ask lives here and not in an entry, because it outlives the turn. A chat with an open ask counts as waiting in the
chat list.

## What is kept

Visits and runs 90 days. **`why`, the command of an ask, the command of a run and the output are masked on the server
before they are stored, shown or given to the chat**; only the device gets the script as it came. Of an output the first
4 KB and the last 12 KB are kept. The chat gets the same 16 KB.

When a chat is deleted for good, `why`, commands, outputs and its title go at once from its visits and runs, before the
chat itself. What stays until the 90 days are over: device, times and how it ended.

**Going back to a version without devices.** `alembic downgrade` refuses while a device has access, because MC would
forget where its keys are. The way back of the app does not ask: it restores the backup from before the update, and every
access made since is lost without a word. MC's private keys go with it, so the key line left on a device opens nothing for
MC any more; a later backup that somebody kept still holds the key, encrypted. The account and the line stay on the device
until somebody removes them there. So remove the devices in the settings first.
