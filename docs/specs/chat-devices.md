# Chat devices — a machine at home that a chat may use

The contract every part of "devices a chat may use" is built against ([ADR-129](../decisions/129-devices-a-chat-may-use.md)).
A chat works on a computer of its own ([ADR-121](../decisions/121-a-place-per-chat.md)) and reaches nothing at home. For
work that needs a machine the operator owns, the chat names the device and hands over a script; MC runs it there and
keeps the key. Access is a **time window** per chat and device, and only a person opens one.

Behind `CHAT_DEVICES` (off by default; needs `PLACES_PER_CHAT` and `CHAT_CORE_MODE=on`). Off: no device is offered,
every window counts as shut, and nothing else changes. Example device below: `windows-pc`, `192.0.2.20`.

## Words

- **Device**: a row of the host registry (`hosts`). **Access**: what MC needs to reach it for chats (address, account,
  key, pinned host key). **Visit**: one ask and the window that came of it. **Run**: one command in a visit.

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
| | `ended` | by a person, a lock, a removal, a changed host key, a deleted chat or a restored backup |
| | `lapsed` | its time was over, or nobody answered the ask for 24 hours |
| Run | `running` · `ok` · `failed` · `stopped` | |
| | `unknown` | nobody saw its end; never repeated |

## Routes of a person

Admin, with a login; an agent token or a place token gets 401 or 403.

| Route | Does |
|---|---|
| `GET /api/v1/devices` | every host with setup, reach, lock, open visits; also devices without access that still have visits (`past: true`). Not those the person took off the list (`hosts.devices_hidden`) |
| `POST /api/v1/devices` | `{name, address}` or `{hostId, address}`: access in state `waiting`, MC makes the key pair |
| `POST /api/v1/devices/{id}/setup` | a new one-time word and the command that carries it. Any earlier word of this device is void. 409 `https_needed` when MC has no HTTPS address |
| `PUT /api/v1/devices/{id}/host-key` | `{line}`: the whole public host key line, pasted by the person; the way out when the device cannot reach MC. Anything else than one such line is `bad_host_key` |
| `POST /api/v1/devices/{id}/check` | connects and says the reach. With `{address}`: the new address is stored only if the pinned host key answers there |
| `PUT /api/v1/devices/{id}/lock` | `{locked}` |
| `GET /api/v1/devices/{id}/visits?before=` | visits with their runs, newest first, 20 a page |
| `DELETE /api/v1/devices/{id}` | takes the access away; `removing` until the device is cleaned up. MC goes on trying by itself. `?forget=true`: does not wait for the device any longer. Once it is cleaned up or forgotten, the device is off this list too; the host stays in the registry of the models. `POST /devices` with its `hostId` brings it back, with its visits |
| `PUT /api/v1/chat-record/chats/{chat}/devices/{id}` | `{span: "hour"\|"today", tz}`: opens or lengthens the window, answers an open ask |
| `DELETE /api/v1/chat-record/chats/{chat}/devices/{id}` | ends the window and a running command |
| `POST /api/v1/chat-record/chats/{chat}/devices/{id}/decline` | "No" to the open ask |

`hour` = 60 minutes from the tap. `today` = until midnight in `tz`, at least 60 minutes. Lengthening never shortens.

While a device has access, its row in the registry (`DELETE /hosts/{id}`) and its key in the vault cannot be deleted:
`device_access_first`. Nobody can forget a key on a device that way.

## The one route without a login

`POST /api/v1/device-setup/report` `{word, hostKey}`. The word is the credential: 32 random bytes, stored as SHA-256
only, bound to one device, 15 minutes, redeemed once in one atomic step. Every "no" is the same 404
`setup_word_invalid`, whatever the reason. `hostKey` must be one `ssh-ed25519` public key line, body at most 4 KB. It
never returns a credential and never takes an address. Afterwards MC connects and demands exactly this key. A changed
key ends every open visit of the device.

## How a host key gets in

Only by the report or by the pasted line. Never learned from a connection, not at the first one either, and never taken
over from `hosts.ssh_host_key`. The command is shown only with an `https://` address of MC, because it runs with
administrator rights: whoever could change it on the way would own the device.

## Routes of a chat's computer

Place token only; the four the place guard will let through. Under `/api/v1/chat-record/agent/me/place`:

| Route | Does |
|---|---|
| `GET /devices` | names, state and end of the window of this chat |
| `POST /devices/run` | `{id, device, why, script}`; `why` and `script` Base64 of UTF-8, at most 200 and 5600 bytes. `id` is a UUID of the caller: one id runs once. Waits up to 5 s, so a short command answers at once |
| `GET /devices/runs/{run_id}` | state, exit code, output |
| `POST /devices/runs/{run_id}/stop` | asks for its end |

**No window:** the server files the ask itself (reason and first command in full) and answers 409 `asked`. The chat then
ends its turn. When the window was there and its time is over, the answer is `window_over`, and the ask is filed the
same way. After "No" the chat cannot ask again before a **person** wrote, and gets `declined`; messages MC sends in the
person's name do not count.

**Other refusals of a run:** the switch is off (`devices_off`), no device has that name (`device_unknown`), its setup is
not `ready` (`not_ready`), it is locked (`locked`), another command holds it (`busy`), MC does not reach it
(`unreachable`), the script carries a mask (`has_redaction`), `why` or `script` is over its limit (`too_long`), or the
request has another form than the one above (`bad_request`). A run that is not this chat's is `run_unknown`.

## Codes

`{"detail": {"reason": "<code>"}}`, as in [chat-commands.md](chat-commands.md). What the table names besides stands
beside `reason`.

| Code | Status | Meaning |
|---|---|---|
| `devices_off` | 409 | the switch is off |
| `device_unknown` | 404 | there is no such device |
| `run_unknown` | 404 | there is no such run, or it is another chat's |
| `asked` | 409 | the person is asked; end the turn |
| `declined` | 409 | the person said no and has not written since |
| `window_over` | 409 | the time was over; asked again, with `asked: true` |
| `locked` | 409 | no chat gets in, and none may ask |
| `busy` | 409 | another command holds the device |
| `not_ready` | 409 | setup is not `ready` |
| `unreachable` | 503 | with `why`: `off`, `closed`, `refused`, `changed` |
| `has_redaction` | 422 | the script carries a mask (`<redacted>`, any case): writing it back would destroy a secret |
| `too_long` | 422 | `why` or `script` is over its limit |
| `bad_request` | 422 | the request has another form than the contract |
| `https_needed` | 409 | MC has no HTTPS address, so there is no setup command |
| `setup_word_invalid` | 404 | the one-time word does not count; never why |
| `bad_host_key` | 422 | not one whole `ssh-ed25519` public key line |
| `device_access_first` | 409 | `DELETE /hosts/{id}` and the key in the vault, while access exists |

## The device's side of a run

Measured on Windows 11, PowerShell 5.1, sshd 9.5. One SSH connection without a terminal per run. MC starts a small
starter and speaks with it in lines; `N` is a random word of this run that the script never learns.

1. MC → `N <limit in seconds>`
2. starter → `N pid <process id> <start time>`. MC stores both, **then** checks window, lock and stop wish once more.
3. MC → the script. Without one within 30 s the starter ends: `N end 75 no_script`.
4. The starter puts a child process into a group of the operating system (Windows: a job object) **before** the child
   gets a byte of the script.
5. Output of the script, UTF-8.
6. The starter ends the whole group when the script is done, on the line `stop`, at the limit (600 s), or when the
   connection is lost. It counts that the group is empty and only then says
   `N end <exit code> <done|stopped|time_limit|not_ended> <processes that were left>`.

Rules that follow:

- **Only the `end` line proves an end.** A lost connection makes the run `unknown` until MC has looked. An
  `end` line with `not_ended` proves the opposite: the group could not be emptied.
- Ending from outside = a second connection that ends the starter, after comparing process id **and** start time.
- Programs started by a script end with it; what shall go on has to be a service or a scheduled task.
- On Windows: read the starter's input asynchronously (the SSH server hands over an overlapped pipe, a plain reader
  hangs at the second line); `taskkill`, `tasklist` and WMI are refused to a standard account.
- One run per device at a time. An `unknown` run keeps the device until its end is proven or its limit plus 60 s is over.

## In the chat's state document

`devices`, next to `place` ([chat-entries.md](chat-entries.md)), only for a chat that has an ask, an open window or an
end that is not confirmed:

```
[{id, name, from, until, ending: null|"running"|"unsure",
  ask: null|{wants: "access"|"more", why, command, at}}]
```

The ask lives here and not in an entry, because it outlives the turn. A chat with an open ask counts as waiting in the
chat list.

## What is kept

Visits and runs 90 days. Of an output the first 4 KB and the last 12 KB, masked on the server before it is cut, stored
or given to the chat.
