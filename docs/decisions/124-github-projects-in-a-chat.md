# ADR-124 — GitHub projects in a chat: a copy per chat, proposals by MC

**Status:** Proposed
**Date:** 2026-12-27
**Scope:** Security · Backend/Services · Backend/DB · Frontend/Chat · builds on ADR-121 (§5 keys, §7 folders), ADR-117 (state document), ADR-050 (repository registry)

> **[O]** operator decision · **[T]** technical choice · **Measured** = by hand, 2026-12-27, throwaway.

## Context

A chat's place starts with an empty folder (ADR-121 §7). The agent has the
internet but no GitHub key unless the operator switches it on, and then it holds
the installation's only key. There is no way to work on a real project and hand
the result back with one tap.

## Decision

1. **[O]** A chat may be started on one connected GitHub repository and one
   branch. The choice is made before the first message; it can be changed only
   while there is no copy yet. Chats without a project stay exactly as they are.
   Folders that exist only on the operator's machine are out of scope; nothing
   is migrated.
2. **[T]** MC keeps a bare base per repository outside every place
   (`project-bases/<repo id>.git`, the newest commit of each branch asked for)
   and copies it once into `work/project` of the chat's place, before its first
   start. The agent never sees the base, and the copy's remote carries no
   credential. The address is built from the repository's name, never from a
   stored address.
3. **[T]** Fetching waits for GitHub and holds no place's lock; copying holds it.
   The copy grows beside the working folder, is moved there whole and only then
   written down (`copied_at`). From then on MC never writes into it. Without a
   copy the place does not start, and the chat's messages wait with MC. If the
   agent removes the whole folder or puts a link or a file in its place, a fresh
   copy is made at the next start; what lay there is set aside, never followed
   and never deleted.
   A chat that takes no project after all stays in that folder, emptied: the
   chat program names its conversation after its working folder and the
   container was made for it, so both would be lost with another one. It is a
   chat without a project everywhere else, and it cannot go back to one.
   Before anything is laid out the project is measured from git's objects and
   refused over fixed limits (`project_base.py`: 1 GiB, 40,000 files and
   folders, 40 deep, paths of 800 bytes, 128 MiB for one file, 1 MiB of
   `.gitattributes`, which git holds in memory at 20 to 30 times their size).
   Every git MC runs on a project has a memory ceiling besides. GitHub's own
   number is the packed size and says little: 88 KB became 1 GB. Files count as
   large as the project's own `.gitattributes` make them (line ends, `$Id$`,
   encodings: up to 47 times measured). Ignoring those attributes instead was
   rejected: git then cannot read a file with an encoding of its own back.
4. **[T]** What the place wrote is hostile (ADR-121 §7). MC never runs git inside
   the copy once the agent has it. It reads the folder with a git directory and
   an index of its own, with no system or user configuration.
5. **[O]** Sending means a proposal: MC commits what it read, checks that commit,
   pushes it to `mc/chat-<id>` of the chat's repository and opens or extends one
   pull request. Merging happens on GitHub only. Nothing is sent without the
   operator's tap.
6. **[O]** The check holds a proposal to a public repository when it finds a
   secret, an e-mail address, a private address or a home path; a secret holds
   everywhere. There is no override. The answer names file and line, never the
   finding.
7. **[O]** The GitHub switch (ADR-121 §5) is not offered in a chat with a
   project, and the server refuses to turn it on there: an agent with the key
   could send past the check. Chats without a project keep it.
8. **[T]** Targets come from the database only: repository from the place's row,
   branch name derived from the chat id, base branch as stored. Every limit is an
   allow-list (entry kinds, sizes, ref pattern).
9. **[O]** "Start over" makes a new chat with the same project and a fresh copy;
   the old chat keeps its changes, and the chat list says how many files are not
   sent.
10. **[T]** The project's state lives on the place's row and reaches the chat as
    `project` in the state document, next to `place`. A chat without a project
    has no such field.

Built in steps: 1–4, 7 and 10 first (choose a project, own copy), then 5, 6 and 8
(send), then the view of the changes, then 9.

**Measured:** with the working directory `/workspace/project` MC finds the
chat's journal, and the session survives a restart of the place.
The copy's owner is the number MC gives a place's folders; the current image's
agent has another one, and git then refuses the repository. So a place with a
project names the folder in `safe.directory` through its environment. The agent's file
tools are kept to the session's working folder: the same environment opens
`/workspace` to them, else nothing could be written to `/workspace/files`.

## Alternatives

- **A git worktree of a shared checkout** — its git directory would be writable
  by the agent.
- **Giving the agent the key and letting it push** — one key for every
  repository, and no check before something is public.
- **Mounting the base read-only with alternates** — the agent reads every branch
  of the base.
- **Copying inside the start of the place** — a start would wait for GitHub, and
  a chat could not say "ready" before its first message goes out.
- **Running the check inside the place** — the checked party would run the check.
- **`chats.project_id` as the link** — those are the task projects of before; a
  chat's project is a repository and a branch.
- **A "send anyway" button** — operator decision against it.

## Changing it later (ADR-093)

The setting `CHAT_PROJECTS` (off by default); connected repositories on the
existing repositories page. Limits are constants, changed by a measured PR.

## Consequences

### Positive

- The original is untouched until a proposal is merged.
- The agent needs no key to work on a project.

### Negative

- A full copy per chat on disk.
- MC parses hostile folders.
- A false alarm of the check can only be cleared by changing the line.
- Private code can still leave through the internet (ADR-121 §4).
- A project over the limits cannot be worked on. The limits hold for what MC
  lays out, not for what an agent writes later.
- The copy has no history: `git log` in it shows one commit.

## References

- `backend/app/services/project_base.py`, `backend/app/services/project_copy.py`,
  `backend/app/routers/chat_projects.py`
- Migration `0251_chat_projects`
