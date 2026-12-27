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
- So the agent has a way to the browser that the keeper can **cut and refuse**, and no other way to *this* browser: it runs as another user, and the pipe is its only door. The agent can still download and run a browser of its own. That one is not on the screen (the display is `screen`'s alone), has none of the sessions the person signed in, and the person never types into it.
- **What passes is an allow-list, not a block-list** (`docker/omp-bridge/place-screen-allowed-methods.txt`, in the image at `/usr/local/share/place-screen/allowed-methods.txt`). Only methods that omp's browser tool really uses pass, method by method where a domain holds something dangerous. The list was found twice: from omp's own browser code and from a recording of real jobs (open, read, fill, click, type, scroll, screenshot, upload, download, tabs, dialogs, scripts in a page). Every other method gets an error that names it, and each refused name is logged once, without its parameters. Without its list the keeper lets nothing through. A block-list was beaten twice by a reader: `Target.exposeDevToolsProtocol` gave a script in a page the whole browser, also after a cut, and `Target.sendMessageToTarget` carried messages the keeper never saw.
- **Parameters count too.** `attachToTarget` and `setAutoAttach` only with `flatten: true`, so every message of every session goes past the keeper. A `sessionId` must be one of the connection's own; a `targetId` must be a tab or one of the connection's own targets (the browser's own target only for `attachToTarget` and `getTargetInfo`, which puppeteer needs). `Page.navigate`, `Target.createTarget` and `Fetch.continueRequest` go only to http, https, `about:blank`, `data:` and `blob:`. No second debugger, no browser-wide permissions, no frozen pages, no fake offline state.
- **Only known parameters, where one more would let a method do more.** For targets, the browser, the network, interception, emulation, screenshots, screencasts, PDFs, scripts and keys the list names the parameters that pass; the others are dropped and each dropped name is logged once. So a new tab takes only `url`, `newWindow`, `background` and a checked `browserContextId`: `hidden: true` made pages outside the tab strip and outside the tab count, kept alive by the keeper's own session, so they outlived the cut. Also dropped: `includeCommandLineAPI` (its `copy()` writes the clipboard), the `urls` of `Network.getCookies` and the `commands` of a key event (copy, cut and paste through the browser; plain Ctrl+C and Ctrl+V still work as keys). A method that only reaches the page of its own session (the document, objects of its scripts, input) passes its parameters as they are. The list says why, line by line.
- Chromium's own pages (the address bar popup) are not shown to the agent: its puppeteer took one for a tab and waited for minutes.
- The keeper starts the browser again when it ends, and never lets the last tab close it.
- The agent's tool must never fall back to an invisible browser. If the screen cannot start, the tool says so.
- **The browser obeys the agent and runs as `screen`**, so nothing `screen` can read or write may become the agent's way back in while a person has control:
  - The X display's socket folder belongs to `screen` alone (0700) and the socket is 0600; the cookie is only the second lock. Another user cannot connect even with the right cookie.
  - The keeper and the helper start with `python3 -I`: nothing a download could put where Python looks (`usercustomize.py`, `PYTHONPATH`) runs as `screen`. This also closes a way without any browser: `docker exec -u screen` keeps the image's `HOME`, which is the agent's, so a plain `python3` as `screen` would run the agent's `~/.local` (measured). Both programs set `screen`'s own home for themselves and for what they start.
  - Every download goes to `/downloads` (`screen`'s, group `agent`, 2750): the agent reads it there and cannot write it. The keeper rewrites the path of `Browser.setDownloadBehavior` and `Page.setDownloadBehavior`; a policy of root (`/etc/chromium/policies/managed/`) holds the same folder in the browser's own UI and closes what its menus offer (§5, "The browser's own bars").
  - A file the agent gives a page (`DOM.setFileInputFiles`, `Input.dispatchDragEvent`) goes as a copy, checked on the open file: a file of `screen` passes only from `/downloads`. `Network.loadNetworkResource` takes only http and https. `Extensions.*`, `PWA.*` and `Page.handleFileChooser` are refused.
- **The door stays bound.** A cut takes every agent connection off the browser; the port is never let go, so the agent cannot listen there itself, and it answers 503 `person_has_control` until the person gives back. Opening it again cannot fail.

### 3. The sandbox stays on [T]

Chromium runs with its sandbox. The place gets a seccomp profile: Docker's default plus the four calls above, kept in the repository and checked like every other limit of a place. Price: programs in the place may create user namespaces, which is more kernel surface. Without the sandbox a hostile page would run as the browser's user, next to the person's signed-in sessions; that is worse and far more likely.

The profile makes that surface smaller where it costs nothing. `socket` is allowed for the families below netlink that Docker's default allows (unix, IPv4, IPv6 and the few others it lists), and for netlink only with protocol 0, `NETLINK_ROUTE` (programs read addresses and routes with it). Every family above netlink is refused, and so is `socketcall`, which hides its arguments from seccomp. So root in a user namespace of its own cannot reach netfilter (`NETLINK_NETFILTER`, protocol 12) or other netlink protocols, and raw packet sockets are gone. Every other netlink protocol answers `EAFNOSUPPORT`, as a kernel without it would; a plain refusal (`EPERM`) made `useradd` stop at the audit socket ("Cannot open audit interface - aborting"), so `mc install` failed for every package that makes a system user. Measured: Chromium's sandbox (renderers in their own user namespace), omp's jobs, git, npm, pip, the proxy and apt through `mc install` still work, also `redis-server` and `dbus`, which make users; netlink 12, 15 and 16 say `EAFNOSUPPORT`, `AF_PACKET`, `AF_VSOCK` and `AF_ALG` are refused, also inside `unshare -Urn`.

### 4. Watching [T]

One long-lived `docker exec -i -u screen <place> place-screen` per watched place; it asks the keeper for pictures and prints frames. No port, no network. It ends when its input closes. Everything it says is hostile input to MC. Watching starts no computer and sends nothing into the place.

### 5. Taking over [T]

One control per place, held by one person: whoever may write in the chat (an admin who sees it; a viewer is refused with `not_allowed`). The messages are interface A's (`docs/specs/chat-commands.md`, "Taking over").

- **Only MC's side has a way in.** The person's input goes from the screen socket to MC, from MC to the helper's stdin (`docker exec -u screen`), from the helper to the keeper's control socket, and from the keeper to the display. The control socket belongs to user `screen` alone; the agent has no way to it. Only input lines pass the helper's stdin; `take` and `done` are single questions (`place-screen --op take|done|hold`) that MC asks.
- **Take.** MC writes the fact in Redis first (one record per place, set only if there is none: of two people one gets it). The keeper starts the browser if none runs (the person sees `starting`), cuts the door and waits for the cut to be confirmed (below). Only then does it hold "a person has control", and only then does MC say `control: "you"` to that person (`other` to everybody else). A take that fails says its reason (`cut_unconfirmed`, `door_taken`, `no_browser`, `failed`), the keeper opens its door again, and the person gets nothing.
- **Input** passes only while the keeper holds a person's control **and** its door is cut and the cut confirmed; the keeper checks this itself at each event, whatever MC believes. Events go in their order, one after the other. **What is seen can be clicked:** the picture is the whole display (tabs, address bar, back, Chromium's own dialogs, select boxes, menus), so input goes to the display itself, as X's test input (XTEST), and a share of the picture is a display pixel. A select box's list and a menu are windows of their own; a page's dialog is drawn in the browser's window; both take clicks and keys like on a desktop (measured).
  - **The X input runs in a child of the keeper** (`place-screen-keeper --xinput`, the same file, user `screen`), which calls libX11 and libXtst with ctypes. Both libraries come with Chromium; no new package and no program the agent could run. A child, because Xlib ends the process whose display goes away, and the keeper must outlive the display; the next act starts a new child on the display that runs then. The agent cannot use it: the display's socket folder and cookie are `screen`'s alone (§2).
  - **Text goes the way the keys go**, as X key events where the person sees the focus. A character the keyboard has goes in with its own key; the others (umlauts, emoji, any script) get free key codes mapped to them, a batch at a time, with a wait of 50 ms before and after (without it Chromium read the next character's mapping). Text into the page over CDP while the page has the focus was tried and dropped: `document.hasFocus()` said true while the address bar had the focus (after the agent's own focus calls), and an address went into the page's field (measured). Text goes in pieces of 64 characters, so a give-back stops the rest.
  - Keys come from one table of keys with their modifiers, the same in MC (which drops the rest) and in the keeper (which refuses it): the named keys (Enter, Tab, Backspace, Delete, Escape, arrows, Home, End, Page up/down) alone; ctrl with a, c, v, x, z; ctrl+shift+z; shift with Tab, Enter, arrows, Home, End, Page up/down; ctrl with arrows, Home, End, Backspace, Delete, Enter, Tab; ctrl+shift with arrows, Home, End, Tab. A test compares the two tables. A fixed list of keys with any modifiers was not enough: ctrl+shift+c opened the inspector, shift+Escape the task manager, ctrl+shift+Delete the dialog to clear data. MC limits length (4,000 characters a text) and rate (60 events a second, 4,000 characters a second: `too_fast`).
  - A dialog the agent left open is answered by the person on the display (its buttons, Enter, Escape). The keeper still holds a session of its own with Page enabled on every tab from the start, so it knows when a dialog is open (Chromium gives a dialog only to the sessions that had Page enabled when it opened).
- **Each input line carries the number of its take.** The keeper counts takes and says the number in its answer to `take`; MC keeps it in the record and sends it with each line; the helper passes only lines with a number, and the keeper refuses a line of another take. So what one person typed, still on its way after their done and the next person's take, never types into the next control. A keeper that says no number (an older image) gets `done` at once, and the take fails.
- **Nothing stays pressed.** Every key and button the X child pressed is let go when control starts, when the person's line drops (control stays theirs), on done, on any give-back and when the keeper ends; on a give-back open menus and popups are closed with Escape (at most three), unless a page's dialog is open, which Escape would answer.
- **The browser's own bars** are reachable now. Root's policy closes what they offer, each with a test: `file://`, `chrome://` (but the new tab page), `chrome-extension://`, `chrome-search://`, `devtools://` and `view-source:` addresses; downloads elsewhere than `/downloads` (no "save as" dialog); the file chooser; installing extensions; sign-in to the browser and sync; saving passwords, addresses and cards; printing (and so printing to a file); "open with" another program; guest and incognito windows and new profiles; ending the browser's processes. Measured: the menu greys out incognito, print, "save as" and "inspect". `DeveloperToolsAvailability: 2` is not used: it also refused the keeper's own CDP on the pages. `screen` may not run `xdg-open` (root:agent 0750): a `mailto:` link opened a second browser window through it.
  - **What is not closed:** the menu still shows Exit and "Close this profile"; both close the window, the browser stays (the keeper holds it), and the keeper opens a new window, so the state stays honest (`live`, `about:blank`). Settings, History, Downloads, Extensions and "Manage profiles" stay in the menu: their pages are blocked by the policy and the keeper closes them at once (the profile manager comes in a window of its own with nothing to close it). Such a new window is not maximized, so the picture shows it smaller. A bookmark set with the star stays in `screen`'s profile.
  - **Tabs a person opens or closes** count like the agent's; at the limit the keeper closes the next one again. When the person closes the agent's tab, or the last one, the keeper opens a blank one; after done the agent finds the tabs that are left, one of them in front.
- **Done.** MC marks the record "returning" and fixes the id of the message it will send, in one write: from there no input passes. Then the keeper lets go and opens the door, the state says `agent`, and the person's message goes into the chat through the path every message takes, in their UI language ("I'm done in the browser." in English). A running turn gets it, else one begins, so the agent goes on by itself. Each step may run again after a fault; the message goes once, by its id, also when `done` comes twice or the line drops in the middle.
- **The agent meanwhile.** Its connections stay open after the cut, but off the browser: every call on them is answered with the error `person_has_control`, also one that waited at the cut (else omp heard only "Session closed"), and they are closed when the door opens or after 30 s. The door answers 503 `person_has_control` to every new one. Measured: the agent made one call into the cut, heard the reason and ended its turn (before: four calls that heard "Session closed"). Its prompt (`place-prompt.md`) says: stop, say one sentence, end the turn, start no other browser; after the message close its dead tab handles and open one without an address, which adopts the page as the person left it (opening the address again would throw their work away: measured).
- **Where the fact lives.** In Redis (`mc:place:control:<place>`), not in a table: it outlives a backend restart, and the keeper holds its own half. While it is there the place is kept awake. MC renews the keeper's half every half minute; the keeper lets go by itself after 15 minutes without it, so a door never stays cut because MC, Redis or the backend are gone.

How each case ends (`services/place_control.py`; a loop of the API process looks every 30 s):

| What happens | How it ends |
|---|---|
| The person's line drops | The agent stays out; the same person gets control back when they return. After 5 minutes without a line: given back as with `done`, with the message "The person left the browser." |
| The backend restarts | The record stays; the loop goes on from it, the holder who comes back has control again. |
| The keeper restarts | It starts with the door open and nobody in control; the loop finds that and gives back with the "left" message. |
| The place sleeps, is turned off or removed | There is no keeper and no door; the record goes, no message (it would wake the place). A held place is not put to sleep, so this is only an end on purpose. |
| The chat is archived | The door opens, no message (no agent runs an archived chat). |
| The person loses access | Given back with the "left" message. |
| A take that never finished (backend ended in it) | After 2 minutes given back with the "left" message. |
| Docker does not answer while giving back | The record stays "returning"; the next round finishes it with the same message id. |

Nothing a person types is written to a log, an error, the record, the history or the database (a test types a marker word and searches all of them); only "taken" and "given back" are logged, with the place.

The cut ends the agent's connections, and **waits** until every one of their sessions is detached before the person's input goes in (at most 5 s each). If the browser does not confirm it in that time, the cut has failed (`cut_unconfirmed`): the door stays closed, nobody is let in, the state says door `cut_failed` until a cut works or the door opens, and a second cut asks again. The cut also closes every page that is no tab in the strip (a page with a tab target that has no place in the strip, or of type `other`), all at once, and asks the browser again: if one is still there after a second, the cut has failed the same way. A browser that marks no tab in the strip at all closes nothing and fails the cut: without the strip every page would look like a stray. Chromium's own popup stays. A call that was accepted before the cut, but waited for the screen or for a file copy, checks the door again right before it acts, and does nothing after a cut; so does a message already read from a socket.

What ends with the session, measured through the real cut: scripts for new documents, request interception, extra request headers, user agent, time zone, locale, media and touch emulation, scripts turned off, CSP bypass, screencast, drag and file chooser interception. Two things stay until the page loads again: a binding is a dead function, and a changed window size stays. What the agent must not leave is not allowed at all: frozen pages, a fake offline state, ignored input, browser-wide permissions, a second debugger.

What the cut does **not** protect: what the agent left inside a page before it. Tabs stay open, cookies and storage it set stay (it can set and delete a cookie of any site, and read the cookies of a page it has open: this is decided again before people sign in), the clipboard keeps what a page or a key copied, and a confirm dialog it left open blocks its tab until the person answers it (Enter or Escape). A script it put into a page (an event listener, a changed form, a service worker of a site it controls) keeps running while the person types, and can read what is typed and send it to that site. Until the sign-in form of the chat exists (its own decision), **nobody should type a password or a secret while in control**; the screen is for looking, clicking and plain text.

### 6. Limits [T]

1.5 GiB memory, the same amount as memory plus swap (no hidden second gigabyte), 2,048 processes. At most 12 tabs; the keeper refuses the next one with a reason.

- **The agent's connections cannot grow the keeper.** Answers waiting for one connection are limited to 32 MiB, for all agent connections together to 64 MiB, and there are at most 16 of them; a connection that does not read is closed (when all together are too much, the one that holds the most, not the one that happens to receive), and after a short grace for its close frame its socket is aborted, so nothing of it stays queued. Calls the browser has not answered are limited to 512 per connection; at the limit the keeper reads no more from it until answers come, so a flood waits in the agent's own socket. Measured: 150,000 calls without reading, the keeper stays at about 69 MB and closes the connection; without the call limit the browser queued 1.3 million calls and the memory killer took it.
- **The keeper is the last thing the memory killer takes.** The browser and the display start with a score of 500 (Chromium gives its renderers 300); the keeper stays at 0. Both end with the keeper (parent death signal).
- **If the keeper dies**, the browser and the display end with it and port 9222 is free until MC's minute loop starts it again. The agent may take the port in that time. The new keeper then says `failed` with `door_taken` and door `taken`; it refuses `start` and the door (`door_taken`), because there is nothing of the agent it could cut, and it tries the port again every 2 s. Measured: the agent held the port, the person saw `door_taken`, and when the agent let go the screen came back to `off`. The agent's own listener there reaches no browser of the screen.
- **The display number moves.** Xvfb's lock is fixed in `/tmp` (only root may turn it off), and the agent can write `/tmp`. A lock or socket that is not the keeper's moves the display to the next number (32 tries); if all are taken the screen says `failed` with `display_taken`, never `starting` for ever. The keeper tells the helper the number. Xvfb opens its socket folder to all on every start; the keeper, its owner, closes it again right away, so the display also comes back after Xvfb died.

## Alternatives

- **omp starts a visible browser itself.** Rejected: the sandbox is switched off in omp's code, the browser dies with omp, and nothing stands between agent and browser when a person takes over.
- **The shared browser of ADR-088.** Rejected for places: all agents share it, and a place has no network to it.
- **VNC.** Rejected: a second protocol and a server, for what one picture stream and X's test input do.
- **Input over CDP into the page.** Built first and dropped: a click on the browser's bars, a tab or Chromium's own dialog did nothing, though the person saw them in the picture.
- **`--no-sandbox` with a user of its own.** Rejected, see §3.

## Consequences

- The image grows by about 190 MB packed.
- Existing computers get the screen when they are renewed: their files stay, installed programs are installed again.
- A page that is signed in stays signed in while the container lives, and is gone after a renewal.
- A program installed as root in the place (ADR-121 §8) can reach the browser's user. The separation protects against the agent and against pages, not against a hostile package.

## Open

- A full Linux desktop on the same screen, on demand.
- The sign-in form, the short-lived sign-in browser and saved logins.
