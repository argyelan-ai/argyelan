# ADR-129 — Devices a chat may use

**Status:** Proposed
**Date:** 2027-01-01
**Scope:** Security · Backend/Services · Backend/DB · Frontend/Chat · extends ADR-121 (§4 the way out, §5 tokens) and ADR-048 (host registry); the place guard still dials no home address

> **[O]** operator decision · **[L]** decision of the lead · **[T]** technical choice · **[A]** assumption, proven in the step named

## Context

A chat works on a computer of its own (ADR-121). It reaches the public internet
and nothing at home, and it never holds a key of the operator. Some work needs a
machine the operator owns: reading the log of a service on a desktop PC, changing
a setting, running a script there. Without a way for that, the password of the
machine ends up in a conversation, where it is stored, searched, backed up and
sent to a model.

What exists does not fit. The SSH path of the model hosts
(`runtime_manager._ssh_run`) falls back to a general key when a host has none,
ends after 60 seconds and cannot stop a command. Onboarding writes keys the Unix
way only.

## Decision

1. **[O]** MC runs the command, not the chat, and no chat ever holds the key.
   **[L]** A chat names a device and hands over a script; MC checks, connects with the
   key from the vault, runs it and keeps the record. The key does not enter an answer
   or a log either.
2. **[O]** Access is a **time window**; the person answers with one hour, today or no.
   **[L]** It holds per chat and device, and today is at least one hour. Nothing is open
   by default and nothing is open without an end. Inside the window commands are not
   asked one by one.
3. **[L]** A chat that has no window asks once, with its reason and its first
   command in full, and ends its turn. The ask stays valid for 24 hours. The tap opens the
   window and sends the chat a message in the person's name, so it goes on by
   itself. An open ask never changes, and the tap names the ask it answers; one that is
   over opens nothing. After a "No", and after the person ended the window, the chat
   cannot ask again before the person has written; messages MC sends in the person's
   name do not count. A yes to an ask for more time lengthens the open window; there is
   never a second one.
4. **[L]** When the time is over, a running command finishes (at most ten minutes)
   and the next one is refused. **End**, **Lock out all chats**, **Remove**, **Stop** in
   the chat and deleting the chat also end the running command. A lock holds until it is
   lifted.
5. **[T]** A command starts in two steps. The starter on the device first says its
   process number and waits; MC stores it, checks the window again and only then
   sends the script. The starter holds the time limit itself, so it also holds while
   MC is down. Everything the command starts is held in one group of the operating
   system (on Windows a job object) and ended as a whole: on a stop, at the limit,
   when the connection is closed, and when the script is done. When the network falls
   silent, only the limit is sure. Ending means proving it: the starter counts that the
   group is empty before it says so, or a second connection sees that the starter with
   this process number and start time is gone. An error while looking proves nothing.
   Without proof the view says "stop not confirmed".
   One command runs per device at a time; one whose end is unknown keeps the place
   until its end is proven or its limit is surely over.
6. **[T]** A device is a row of the host registry with a separate access row
   (address, account, key, state). The SSH fields of the registry stay empty for it,
   so no model lifecycle code can reach a person's machine, and a host that is woken
   over the network stays one. A chat names a device by the unique slug of its host. **[L]** One
   machine is one device: address and host key exist once.
7. **[T]** The executor takes the key of the access row only. No key is an error,
   never a fallback. **The device's host key is never learned from a connection, not at
   the first one either.** The setup command, run once as administrator on the device,
   reports the whole key itself: over HTTPS, with a one-time word (32 random bytes,
   stored as a hash, bound to the device, 15 minutes, redeemed once). MC then connects
   and demands exactly that key. The same command, run again, renews the access when
   another machine answers; every window is closed then. The command is shown only with
   an HTTPS address of MC. A device that cannot reach MC: the person pastes the whole
   key line.
8. **[T]** The place guard gets four MC routes and no address. They take a place
   token only. Scripts travel as Base64 within the existing 8 KB limit. Files are
   read and written by the script itself; there is no SFTP.
9. **[T]** The server masks known secret shapes in the reason, the command and the
   output before they reach the record, the person or the chat. A script that carries a mask is refused, so a file that was read
   masked is not written back with its secret destroyed.
10. **[T]** MC's own record per device is the authority (time, chat, command, state,
    shortened output, 90 days). What the chat shows is a view. A command whose end
    nobody saw is `unknown` and never repeated.
11. **[T]** Deleting a chat closes its window; restoring it opens none. After a
    restored backup every window is closed. Removing access deletes the key on the
    device and in the vault; while the device cannot be reached MC goes on trying, and
    the view says so. **[L]** The device is off the list then and its record with it;
    setting it up again brings both back. Deleting a chat for good takes its texts from
    the record at once. `alembic downgrade` is refused while a device has access. The
    app's own way back restores the backup from before the update instead: accesses made
    since are lost, MC's private keys with them. Remove the devices in the settings first.

The first version serves Windows devices, and only chats with a place of their own. The setting is `CHAT_DEVICES`
(off by default).

## What this does not protect against

- **The way round into the home network.** The guard keeps a place out of the home
  network; a device inside that network does not. While a window is open, a chat can
  make the device connect to the router, a NAS or any other machine it reaches, with
  the rights of its account. This ADR therefore opens an indirect path that ADR-121
  §4 closed. The time window, the lock and the record limit it; they do not prevent
  it. The ask says so before the tap.
- **What stays after the window.** Ordinary programs end with their command. A scheduled
  task lives on (an account without administrator rights can make one), and with an
  administrator account so does a service or a new account. They may connect outward. What was read is in the
  conversation; what was copied may be on the internet. A chat that was let in could leave a key of its own in
  `authorized_keys` (and other key files in the account's `.ssh` folder) until the access is removed or the device
  is set up anew; the account belongs to MC alone, so removal deletes the whole `authorized_keys` file and the
  folder's other key files. They stay where they are, in the account's own folder: in a place only administrators
  write, MC could not take its access away by itself.
- **The proof that a command ended is a proof against accidents**, not against a script that changes its own account
  (its environment, modules, what starts by itself): such a script could make the starter say what it likes. Only the
  removal does not hang on it, because there the SSH server says that the key is refused.
- **Setting up again makes a new account** of the same name instead of cleaning the old one, because no list of what a
  script can change there is ever whole. The old folder stays on the device with its files, for an administrator.
  Rights somebody gave the old account on other folders have to be given again.
- **The account decides how much.** With an account without administrator rights the
  system and the person's files stay closed. With an administrator account the window
  and the record are a brake, not a border: over SSH it has full rights without any
  question on the device. Write access to the settings of a service
  that runs commands from them equals administrator rights.
- **A misled chat.** A web page or a file can talk a chat into a command. The person
  allowed the chat, not each command; the command on the ask is the first one named,
  not a promise.
- **Secrets of unknown shape** pass the mask and reach the model, for a cloud model
  outside the house.
- **Any helper in the same place** uses the same window.

## Alternatives

- **The key in the chat's computer, with a door into the home network** — less to
  build, and SSH as usual. The key can be copied, taking it back means a new key, and
  the guard would need private addresses.
- **Leave it as it is** — the password stays in the conversation.
- **Ask for every command** — about three taps per job measured on real use; soon
  tapped blindly.
- **Allow until taken back** — also holds at night and in forgotten chats.
- **The approval registry (ADR-110)** — its requests come from agents and run once
  after the tap. Here a chat without an agent asks, and the result is a window.
- **The existing SSH path of the model hosts** — general key as fallback, no stop, and
  its callers would reach the person's machine.
- **Trust the first host key that answers** — SSH's usual way, open to a machine in
  between at exactly that moment.
- **Compare a fingerprint or six digits by hand** — a shortened fingerprint can be found
  by trying; digits made after pinning the key are sound but need a round, a counter and
  a second command, and after a reinstalled system the setup command is needed anyway.
- **SSH certificates with an end date** — the device would enforce the time itself. It
  needs a signing authority on every device, and the key would still have to be kept
  from the chat. Possible later behind the same executor.

## Changing it later (ADR-093)

Settings › Devices: add a device, see its record, lock it, change its address, remove it.
In a chat: "…" › Computer › Devices. Another operating system is an entry in the
executor's shell registry (start, end, remove key). Limits are constants, changed by a
measured PR.

## Consequences

### Positive

- No password and no key in a conversation.
- Access ends by itself and can be ended from the phone.
- One record the chat does not write.

### Negative

- MC holds keys to personal machines. Who has the database **and** the encryption key
  has those machines, as far as their accounts reach.
- The indirect path into the home network named above.
- Three tables, an executor, four more routes for places and one without a login, which
  takes only the one-time word and a public key.
- A device can be set up only where MC has an HTTPS address.
- Commands are limited to ten minutes and 5600 bytes of script, one at a time per device.
- The guard, the backend and the image of the chats' computers have to be updated
  together; a computer that kept running learns `mc device` at its next start.
- A program that should keep running has to be a service or a scheduled task.
- Measured on a disposable Windows 11, 2027-01-01: start in two steps, stop, limit, lost
  connection, text and exit codes, rights of a standard account. After removal the
  account's empty profile stays until Windows restarts, because the SSH server keeps it
  loaded. Other Windows versions are **[A]**.

## References

- Affected files: `backend/app/services/device_exec.py`, `backend/app/services/chat_devices.py`, `backend/app/routers/chat_devices.py`, `backend/app/models/chat_device.py`, `backend/app/egress_proxy/place_policy.py`, `backend/app/sealed_routes.py`, `scripts/mc-cli/mc_cli/commands.py`
- Migration `0255_chat_devices`
- Related ADRs: ADR-033, ADR-048, ADR-093, ADR-110, ADR-117, ADR-121, ADR-122
- External sources: [OpenSSH key management on Windows](https://learn.microsoft.com/en-us/windows-server/administration/openssh/openssh_keymanagement), [processes survive a lost connection](https://github.com/PowerShell/Win32-OpenSSH/issues/1751)
