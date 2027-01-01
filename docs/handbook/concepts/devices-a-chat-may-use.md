# Devices a chat may use

> **Still being built and switched off.** This page describes a part of
> Argyelan that does not work yet. `CHAT_DEVICES` is off by default and needs
> `PLACES_PER_CHAT=true` and `CHAT_CORE_MODE=on`; there is no settings page and
> no chat control for it yet. Nothing here can be used today. The contract is
> [chat-devices.md](../../specs/chat-devices.md) and
> [ADR-129](../../decisions/129-devices-a-chat-may-use.md).

## What it is for

A chat works on a computer of its own and reaches nothing on your home
network. Some work needs a machine you own: reading a log, changing a setting,
running a script there. For that, a chat can name a **device** and hand over a
script. Argyelan (MC) connects with its own key, runs the script and keeps the
record. The chat never holds the key or a password.

A device is a machine in the host registry. Access is a **time window** for
one chat on one device, and only a person opens a window. The first version
serves Windows devices and only chats that have a computer of their own.

## What a chat can do on a device

Inside an open window, the chat runs commands on the device without asking
you for each one. It hands over a script; MC checks it, connects with the key
from the vault and runs it. One command runs at a time per device, each for at
most ten minutes. A script can carry at most 5600 bytes; its reason at most
200 bytes.

MC writes a record of what ran. The reason, the command and the output are
masked on the server before they are stored, shown to you or given to the
chat; the device gets the script as it came. Of an output, the first 4 KB and
the last 12 KB are kept. Visits and runs are kept 90 days.

While the window is open, a chat can also use the device to reach other
machines that device reaches. What is copied into the conversation is in the
conversation; what was copied elsewhere may be on the internet.

## What it never can

- **No password, no key.** The chat never gets the device's password and
  never holds MC's private key. The key does not enter an answer or a log.
- **No administrator rights of its own.** A command has exactly the rights of
  the account set up for the device. With a standard account, the system and
  your personal files stay closed. With an administrator account, the command
  has full rights over SSH without a question on the device; the window and
  the record are then a brake, not a border.
- **No access without a person.** Only a person opens a window. A chat with no
  window asks once and ends its turn. After "No" or after you ended the
  window, the chat cannot ask again before you have written; messages MC sends
  in your name do not count.
- **No second command at a time, and no command past its limit.** One command
  at a time holds the device; it ends at most ten minutes after it started.
- **No mask written back.** A script that carries a mask is refused, so a file
  read masked is not written back with its secret destroyed.
- **No connection without the pinned host key.** The device's host key is
  never learned from a connection; it comes in only through the setup report
  or a line you paste.
- A command cannot keep running on the device after the window closes unless
  it was started as a service or a scheduled task; ordinary programs end with
  their command.

## How you let a chat in

The chat asks once. The ask names the device, the reason and the first command
in full, both masked, and the chat ends its turn. The ask stays valid for 24
hours.

You answer an open ask with one of three choices:

- **Hour** — 60 minutes from the tap.
- **Today** — until midnight in your time zone, at least 60 minutes.
- **No** — the ask is declined.

The answer is what opens the window. An open ask never changes, and answering
an old card or sending the same request twice opens nothing. Saying yes sends
the chat a message in your name, so it goes on by itself. Inside the window
the chat runs commands without further taps.

If a window is open, the chat can ask for more time. Saying yes lengthens
that window to the later time and never shortens it; there are never two open
windows of one chat on one device. If the window's time was already over, it
is `lapsed` and the ask opens an ordinary window.

After "No", and after you ended a window, the chat cannot ask again before a
person wrote. A window you open lifts the "No" as well.

## How you end it

- **End the window** — ends the window and the running command. The chat
  cannot ask again before you write.
- **Lock out all chats** on the device — ends every open window, every open
  ask and the running command. Unlocking opens none.
- **Stop in the chat** — ends every running command of that chat; the window
  stays open.
- **Take the device away** — ends its windows, asks and running command.
- **Delete the chat** — ends its windows and asks and its running command;
  restoring the chat opens none.
- **Change the host key** — ends every open window and ask and the running
  command.
- **Switch `CHAT_DEVICES` off** with a restart of MC — ends every open window
  and ask; running commands become `unknown`. Turning it on again opens none.
- **Restore a backup** — ends every open window and ask; a running command
  becomes `unknown`, as [Backup & restore](../operations/backup-restore.md#devices-a-chat-may-use) says.
- **Time is over** — the window is `lapsed`. A running command runs to its
  end, at most its ten minutes, and the next one is refused.

The window is shut first, in one step with its cause. Then the command is
ended and its end is proven; when that fails, the window stays shut all the
same and the end is not confirmed.

## When the end is not confirmed

MC only proves that nothing runs any more in two ways: the starter on the
device says its process group is empty, or a second connection sees that the
starter with this process id and start time is gone. An error while looking,
or a connection that only came about, proves nothing.

If neither proof arrives, the run stays `unknown`: nobody saw how it ended,
and it is never repeated. The window is shut, but the device stays held by
that command until its end is proven or its limit plus 60 seconds is over.
Then only the device is free; the run stays `unknown`.

A chat's state document shows `ending: "unsure"` while the command may still
hold the device, and `ending: null` once the device is free again, although
the run stays `unknown`.

What to do:

- **Wait.** The device is free again at the latest after the command's limit
  plus 60 seconds.
- **If the device was restarted**, tell MC that it was restarted ("settle"):
  the `unknown` run lets the device go, its one-time word stays. This is
  refused while a run is `running`.
- **Do not repeat the command.** A run whose end nobody saw is never repeated
  by MC. Check the device yourself if you need to know what happened.

## How to take a device away

In the devices list (the settings page is not built yet), removing a device
takes the access away at once:

- it ends its open windows, its asks and the running command;
- it voids the one-time setup word and puts the access in `removing`;
- MC goes on trying by itself to take its key off the device, and a device
  that refuses the key counts as done.

"Remove and do not wait" (`?forget=true`) stops waiting for the device: the
access is deleted with its key, the device leaves the list and its visits go
with it. The host stays in the registry of the models. Adding it again brings
back the visits that are not too old yet.

While a device has access, its host row and its key in the vault cannot be
deleted: remove the device first. Before going back to a version without
devices, remove the devices first as well:
[Backup & restore](../operations/backup-restore.md#devices-a-chat-may-use).

## Related

- [ADR-129 — Devices a chat may use](../../decisions/129-devices-a-chat-may-use.md)
- [The contract: chat devices](../../specs/chat-devices.md)
- [Scopes and security](scopes-and-security.md)
- [Backup & restore](../operations/backup-restore.md#devices-a-chat-may-use)
