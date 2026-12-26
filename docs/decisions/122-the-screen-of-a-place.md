# ADR-122 — The screen of a place: one visible browser, watched and taken over

**Status:** Accepted (2026-12-26). What the operator sees is an operator decision; how it is built is the development lead's choice. · Builds on ADR-121 (§4: into a place only `docker exec`) · For chats with a computer of their own it replaces the shared browser of ADR-088; ADR-088 stays for everything else
**Date:** 2026-12-26
**Scope:** Architecture/Direction · Security · Infra/Runtime · Docker · Backend/Services · Frontend/Chat

> **[O]** operator decision · **[T]** technical choice · **[A]** assumption, proven in the step named · **Measured** = by hand, 2026-12-26, in a throwaway container with a place's limits, but on a test network instead of `network none`.

## Context

A chat's agent works in its own computer (ADR-121), but nobody can see it work, and it has no browser window. The operator wants what they know from other agent products **[O]**: the live picture in the conversation, a tap makes it large, and a person can take over at any time and give back.

Measured:

| Question | Result |
|---|---|
| Can omp drive a browser the place started? | yes, through `browser.cdpUrl`; three of three small jobs right, 8 to 15 s |
| Can omp attach over a pipe? | no, it needs an address |
| Can a web page use the debugging port? | no: CORS and Chromium's origin check refuse it; a page can only learn that the port exists |
| The last tab closes | Chromium ends, and omp starts invisible browsers of its own: 68 to 230 s for a small job |
| Memory with one page | 607 MiB, while omp works at most 828 MiB |
| What breaks first at the limits | the process limit (512) at about 22 tabs, and omp crashes with it |
| Chromium's sandbox under a place's limits | refused by Docker's default seccomp profile; works with a profile that also allows `unshare`, `clone`, `setns` and `chroot` |
| Typing capital umlauts | right over CDP, wrong over X with the default layout |

## Decision

### 1. What the operator sees [O]

The picture stands in the conversation while the agent uses the screen. A tap opens it large with the tabs Screen, Files and Console. "Take over" works at any time; "I'm done" gives back and the agent goes on by itself. Signing in goes through a form in the chat (its own decision, later).

### 2. One screen, one browser, one owner of it [T]

A small program in the image, the **screen keeper**, owns the X display and Chromium. It runs as a user of its own, `screen`, never as `agent`. MC starts it with `docker exec -d -u screen` when the place starts; idle it is one small process. Display and browser start only when the agent's browser tool asks (later also when a person takes over). Watching starts nothing: the chat keeps a small live picture open while the agent works, and a browser for every watched chat would run for nothing. While no browser runs, a watcher sees `off` with `no_page`; the screen turns `starting` and `live` by itself when the agent opens a page, and `off` again when the browser was ended on purpose.

- Chromium speaks to the keeper over a **pipe**, not a port **[A, proven in the first step]**. The keeper gives omp an address on `127.0.0.1`.
- So the agent has a way to the browser that the keeper can **cut and refuse**, and it cannot get around it: it is another user, and there is no other door.
- The keeper starts the browser again when it ends, and never lets the last tab close it.
- The agent's tool must never fall back to an invisible browser. If the screen cannot start, the tool says so.
- **The browser obeys the agent and runs as `screen`**, so nothing `screen` can read or write may become the agent's way back in while a person has control:
  - The X display's socket folder belongs to `screen` alone (0700) and the socket is 0600; the cookie is only the second lock. Another user cannot connect even with the right cookie.
  - The keeper and the helper start with `python3 -I`: nothing a download could put where Python looks (`usercustomize.py`, `PYTHONPATH`) runs as `screen`. This also closes a way without any browser: `docker exec -u screen` keeps the image's `HOME`, which is the agent's, so a plain `python3` as `screen` would run the agent's `~/.local` (measured). Both programs set `screen`'s own home for themselves and for what they start.
  - Every download goes to `/downloads` (`screen`'s, group `agent`, 2750): the agent reads it there and cannot write it. The keeper rewrites the path of `Browser.setDownloadBehavior` and `Page.setDownloadBehavior`; a policy of root (`/etc/chromium/policies/managed/`) holds the same folder in the browser's own UI, blocks `file://`, `chrome://` and DevTools, and turns off the file dialog.
  - A file the agent gives a page (`DOM.setFileInputFiles`, `Input.dispatchDragEvent`) goes as a copy, checked on the open file: a file of `screen` passes only from `/downloads`. `Network.loadNetworkResource` takes only http and https. `Extensions.*`, `PWA.*` and `Page.handleFileChooser` are refused.
- **The door stays bound.** A cut closes every agent connection; the port is never let go, so the agent cannot listen there itself, and it answers 503 `person_has_control` until the person gives back. Opening it again cannot fail.

### 3. The sandbox stays on [T]

Chromium runs with its sandbox. The place gets a seccomp profile: Docker's default plus the four calls above, kept in the repository and checked like every other limit of a place. Price: programs in the place may create user namespaces, which is more kernel surface. Without the sandbox a hostile page would run as the browser's user, next to the person's signed-in sessions; that is worse and far more likely.

### 4. Watching [T]

One long-lived `docker exec -i -u screen <place> place-screen` per watched place; it asks the keeper for pictures and prints frames. No port, no network. It ends when its input closes. Everything it says is hostile input to MC. Watching starts no computer and sends nothing into the place.

### 5. Taking over [T]

MC asks the keeper to hand over. The keeper cuts the agent's connection, refuses new ones, and only then lets the person's input in. Text goes in over CDP as whole text, not key by key. "I'm done" reverses the order. Both changes are told to the agent. No input is logged or stored.

What the cut does **not** protect: what the agent left inside a page before it. A script it put into a page (an event listener, a changed form, a service worker of a site it controls) keeps running while the person types, and can read what is typed and send it to that site. Until the sign-in form of the chat exists (its own decision), **nobody should type a password or a secret while in control**; the screen is for looking, clicking and plain text.

### 6. Limits [T]

1.5 GiB memory, the same amount as memory plus swap (no hidden second gigabyte), 2,048 processes. At most 12 tabs; the keeper refuses the next one with a reason.

## Alternatives

- **omp starts a visible browser itself.** Rejected: the sandbox is switched off in omp's code, the browser dies with omp, and nothing stands between agent and browser when a person takes over.
- **The shared browser of ADR-088.** Rejected for places: all agents share it, and a place has no network to it.
- **VNC.** Rejected: a second protocol and a server, for what one picture stream and CDP input do.
- **`--no-sandbox` with a user of its own.** Rejected, see §3.

## Consequences

- The image grows by about 190 MB packed.
- Existing computers get the screen when they are renewed: their files stay, installed programs are installed again.
- A page that is signed in stays signed in while the container lives, and is gone after a renewal.
- A program installed as root in the place (ADR-121 §8) can reach the browser's user. The separation protects against the agent and against pages, not against a hostile package.

## Open

- A full Linux desktop on the same screen, on demand.
- The sign-in form, the short-lived sign-in browser and saved logins.
