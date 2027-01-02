# Devices a chat may use

> **Switched off by default.** `CHAT_DEVICES` is off by default and needs
> `PLACES_PER_CHAT=true` and `CHAT_CORE_MODE=on`. Set a PC up in
> Settings › Devices; a chat's computer shows its devices under Devices. The
> first version serves Windows devices and chats with a computer of their own.
> Running a command was measured on Windows 11 (PowerShell 5.1, sshd 9.5).
> Installing OpenSSH, reporting the host key and setting a PC up again were not
> measured yet. The contract is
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

## How to set a PC up

Argyelan needs an HTTPS address for this. Without one the setup page says
"Argyelan needs a secure address first" and offers "Open the guide". If the
page itself was opened over HTTP it says "This connection isn't secure" and
offers "Open the secure address". The command is shown only over HTTPS,
because it runs with administrator rights.

1. In Settings › Devices choose "Add a PC". Enter "Name" and "Address on your
   home network" (for example `windows-pc` and `192.0.2.20`) and press
   "Continue". The PC's page then says "One step left on the PC"; press
   "Continue" there to open the setup page.
2. On the PC, open Argyelan in the browser and go to Settings › Devices. Pick
   the PC waiting there ("“windows-pc” is already waiting there") and press
   "Continue". On a device without Windows the page says "Continue on your PC"
   and shows the address to open; on Windows it shows the steps. **Do this on
   the PC you mean:** another Windows PC shows the same steps, and the command
   sets up the PC it is pasted into.
3. Press "Copy command" (the step list says "Copy the command"). If copying
   does not work, press "Show command" and select the whole command.
4. Right-click the Start button, choose "Terminal (Admin)", paste the command
   and press Enter. In a terminal that is not administrator the command stops
   and asks for one.
5. Back in Argyelan press "Connect". When "Connected" appears, chats can ask
   you for access.

The command does the following on the PC, and stops on the first failure. An
`argyelan` account that Argyelan did not make is never touched: the command
stops.

- checks that Windows is installed in `C:\Windows` and that the terminal is
  administrator;
- if an `argyelan` account managed by Argyelan already exists, locks it and
  ends its processes;
- if the `sshd` service is missing, installs OpenSSH Server, adds the firewall
  rule `OpenSSH-Server-In-TCP` for Private and Domain on TCP 22 when missing,
  and fails if the service is still missing; sets `sshd` to Automatic and
  starts it, and warns when the current network is Public. A PC that has the
  service already gets no rule: open port 22 for your home network yourself if
  Argyelan does not reach it;
- waits for the `ssh-ed25519` host key at
  `C:\ProgramData\ssh\ssh_host_ed25519_key.pub`, generating it when missing;
- removes that old account with the scheduled tasks it can (one that cannot be
  removed is printed), then creates a new `argyelan` local account with a
  random password, membership only in Users (no administrator rights), and its
  profile;
- writes `.ssh\authorized_keys` for that account with
  `restrict <Argyelan's public key>`, restricts the file to that
  account, SYSTEM and Administrators, and makes the account the owner of file
  and folder;
- enables the account and posts the one-time word and the host key to
  `https://<Argyelan>/api/v1/device-setup/report` over TLS 1.2.

The command carries a one-time word that is valid for 15 minutes and can be
used once. A new command voids the earlier word. When a command is too old,
the PC prints "This setup command is too old; create a new one in Argyelan and
run it." On a PC that was set up before, the page says "That command has
expired. Copy it again."; press "Copy again" and run the new one. On a first
setup the page asks for the PC's answer instead, which does not exist: press
"Start over" and copy the new command.

If the PC cannot reach Argyelan, the command puts the host key line on the
PC's clipboard (or prints it). The setup page then shows "Paste the PC's
answer"; paste the whole `ssh-ed25519` line there and press "Connect". On
failure the page says "That didn't work. Paste the whole answer, or start
over." and offers "Start over". The line must be one whole `ssh-ed25519`
public key line; its comment is dropped.

If another host key answers at the address, the page says "Is this still your
PC?" (or "Locked until you confirm the PC" when it is locked) and offers
"Keep it locked" (when not locked) and "Yes, this is my PC". "Yes, this is my
PC" leads to setup again.

### Setting it up again after removal

Setting a device up again creates a new `argyelan` account of the same name on
the PC instead of cleaning the old one. The old folder stays on the PC with its
files. Rights you gave the old account on other folders have to be given again
to the new account. Windows may create a second folder for the same account
name; two folders of one name are not a fault. If Windows gives the new
account the old folder itself, the command stops and asks you to rename the
old folder and run it again.

## What the chat does

A chat's computer has three commands:

- `mc device list` lists every ready device by slug, with the state and
  the end of this chat's window when one is open.
- `mc device run <device> --why "<reason>" -- '<script>'` runs one script on
  the device. Without an open window the person is asked first and the chat
  ends its turn. The script is one argument behind `--`, or comes from stdin.
- `mc device stop <run-id>` asks for a running command to end.

One example:

```bash
mc device list
mc device run windows-pc --why "read the last log lines" -- 'Get-Content C:\Logs\app.log -Tail 20'
mc device stop <run-id>
```

The reason is at most 200 bytes of UTF-8 and the script at most 5600 bytes.
One command runs at a time per device, each for at most 10 minutes (600
seconds). Of an output the first 4 KB and the last 12 KB are kept, and a note
says when output was cut; the same masked output goes to the chat. The reason,
the command and the output are masked on the server before they are stored,
shown or given to the chat; only the device gets the script as it came. A
script that carries the word `<redacted>` (any case) is refused.

If the script finished, `mc device run` exits with the script's own exit code
(0 to 255; a code outside that range becomes 1). Otherwise it exits 1, except
75 for "not now": the person has not answered yet, said no, the window is
over, the device is locked, busy, not set up, its key is missing, or the
device is unreachable. (A script can end with 75 itself; then its output stands
above.) A command line that cannot be parsed exits 2. An
interrupted run asks for the stop of this run and exits 130 on Ctrl-C or 143 on
SIGTERM.

Stop in the chat ends every running command of that chat on the PC, too; the
window stays open. Closing the chat's computer does not end a command on the
PC.

## What it never can

- **No password, no key.** The chat never gets the device's password and
  never holds MC's private key. The key does not enter an answer or a log.
- **No administrator rights of its own.** A command has exactly the rights of
  the `argyelan` account. The setup command creates that account in Users
  only, without administrator rights. If you give it more rights later, a
  command has them too.
- **No access without a person.** Only a person opens a window. A chat with no
  window asks once and ends its turn. After "No" or after you ended the
  window, the chat cannot ask again before you have written; messages MC sends
  in your name do not count.
- **No second command at a time, and no command past its limit.** One command
  at a time holds the device; it is ended at most ten minutes after it started.
  If the PC does not confirm the end, see
  [below](#when-the-end-is-not-confirmed).
- **No connection without the pinned host key.** The device's host key is
  never learned from a connection; it comes in only through the setup report
  or a line you paste.

## What stays a limit

- **In an open window a misled chat can do all that the account can.** A web
  page or a file can talk a chat into a command; you allowed the chat, not
  each command, and the command on the ask is only the first one named. With
  the `argyelan` account the chat can also reach other machines on your home
  network through the PC, with that account's rights. What is copied into the
  conversation is in the conversation; what was copied elsewhere may be on
  the internet.
- **A scheduled task or service a command made outlives the window.** Ordinary
  programs end with their command; a scheduled task (an account without
  administrator rights can make one) or a service (with an administrator
  account) keeps running after the window closes and may connect outward.
- **Masking knows the usual forms of a secret, not every one.** A password that
  stands alone in a file, without a word that names it, can be stored and reach
  the chat.
- **A masked line can still be written back wrongly.** Refused is only the word
  `<redacted>` itself. That catches the common accident, not a line written back
  empty or with another value.

## How you let a chat in

The chat asks once. The ask names the device, the reason and the first command
in full, both masked, and the chat ends its turn. The ask stays valid for 24
hours.

You answer an open ask with one of three choices:

- **Yes, 1 hour** — 60 minutes from the tap.
- **Yes, until 24:00** — until midnight in your time zone, at least 60 minutes; after 23:00 the button names the
  later time.
- **No** — the ask is declined.

In the chat's computer under Devices, "Allow" offers the same choices as
"1 hour", "Until 24:00" and "No". The answer is what opens the window. An open ask
never changes, and answering an old card or sending the same request twice
opens nothing. Saying yes sends the chat a message in your name, so it goes on
by itself. Inside the window the chat runs commands without further taps.

When the time is over and the chat still needs the PC, its next command is
refused and it asks again ("Time's up. Keep using …?"). Your yes opens a new
window. There are never two open windows of one chat on one device.

After "No", and after you ended a window, the chat cannot ask again before a
person wrote. A window you open lifts the "No" as well.

## How you end it

- **End access** — ends the window and the running command. In the chat's
  computer the button is "End". The chat cannot ask again before you write.
- Switch **Chats can ask for access** off — locks the device: ends every open
  window, every open ask and the running command. The state reads "All chats
  locked out" or "Locked for chats". Switching it on opens none.
- **Stop in the chat** — ends every running command of that chat; the window
  stays open. It ends the command on the PC too.
- **Remove PC** — in Settings › Devices; confirm with "Remove". It ends its
  windows, asks and running command.
- **Delete the chat** — ends its windows and asks and its running command;
  restoring the chat opens none.
- **Change the host key** — when another host key comes in or you set the PC up
  again, ends every open window and ask and the running command. The page says
  "Is this still your PC?" or "Locked until you confirm the PC"; "Yes, this is
  my PC" sets the PC up again.
- **Switch `CHAT_DEVICES` off** with a restart of MC — ends every open window
  and ask; running commands become `unknown`. Turning it on again opens none.
- **Restore a backup** — ends every open window and ask with `restored`; a
  running command becomes `unknown` with `restarted`, as
  [Backup & restore](../operations/backup-restore.md#devices-a-chat-may-use) says.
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
the run stays `unknown`. The page says "Something may still be running".

What to do:

- **Wait.** The device is free again at the latest after the command's limit
  plus 60 seconds.
- **If the PC is off, "Check connection" comes first.** Once it answers, MC can
  look.
- **Press "Stop it again".** If the PC still does not confirm, the page says
  "The PC didn't confirm the second time either. Restart it to make sure the
  command is no longer running." Then press "I restarted the PC" ("settle"):
  the device is free again at once, and the run stays `unknown` in the history.
  This is refused while a run is `running`.
- **Do not repeat the command.** A run whose end nobody saw is never repeated
  by MC. Check the device yourself if you need to know what happened.

## How to take a device away

In Settings › Devices, "Remove PC" opens "Remove this PC?" ("Chats can no
longer reach “windows-pc”. Argyelan deletes its key there as soon as the PC is
on."). Confirm with "Remove". It takes the access away at once:

- it ends its open windows, its asks and the running command;
- it voids the one-time setup word and puts the access in `removing`;
- MC goes on trying by itself to take its key off the device, and a device
  that refuses the key counts as done.

Removing takes MC's key off the PC, nothing else. The `argyelan` account and
its folder, the OpenSSH server (it starts with Windows), the firewall rule for
port 22 and every scheduled task or service a command made stay until you
remove them yourself.

While it is `removing`, the page says "Removing" and offers "Remove from the
list now". That opens "Remove it from the list?" ("Argyelan will stop trying.
A key that no longer opens anything stays on “windows-pc”.") with "Remove from
the list". It stops waiting for the device: the access is deleted with its
key, the device leaves the list and its visits go with it. The host stays in
the registry of the models. Adding it again brings back the visits that are
not too old yet.

Setting the device up again after removal makes a new account on the PC, as
[Setting it up again after removal](#setting-it-up-again-after-removal) says.

While a device has access, its host row and its key in the vault cannot be
deleted: remove the device first. Before going back to a version without
devices, remove the devices first as well:
[Backup & restore](../operations/backup-restore.md#devices-a-chat-may-use).

## Related

- [ADR-129 — Devices a chat may use](../../decisions/129-devices-a-chat-may-use.md)
- [The contract: chat devices](../../specs/chat-devices.md)
- [Scopes and security](scopes-and-security.md)
- [Backup & restore](../operations/backup-restore.md#devices-a-chat-may-use)
