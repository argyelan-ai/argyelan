# Security Policy

## Reporting a vulnerability

Please **do not open a public issue** for security vulnerabilities. Use
GitHub's private vulnerability reporting ("Report a vulnerability" under the
Security tab) so the maintainers can triage and fix before disclosure.

## Scope & threat model

Argyelan is designed to run **on hardware you own, on a network you
trust** (localhost or a private VPN such as Tailscale). It is not hardened
for direct internet exposure. In particular:

- The backend never talks to `/var/run/docker.sock` directly. It goes
  through a filtering proxy (`docker-socket-proxy`, on a network of its own
  that only the backend and its worker share; agent containers cannot reach it) that whitelists the API paths the runtime-switch
  feature needs (container lifecycle, exec, images/networks/volumes) and
  blocks the rest (build, swarm, system). A compromised backend can manage
  MC's containers but cannot use the Docker API to take over the host —
  note that container lifecycle control is still a powerful capability.
- The search database (`qdrant`) asks for a key (`QDRANT_API_KEY`, made by
  `setup.sh`) and stands on a network of its own that only the backend and its
  worker share, with no published port. Agent containers can neither open a
  connection nor read, change or delete the knowledge index
  (`docs/setup/qdrant-key.md`).
- Agents execute code and shell commands by design. Their capabilities are
  limited by scopes and per-agent tokens, but an agent with `deploy:execute`
  or a broad workspace mount can affect the host.
- Devices a chat may use (`CHAT_DEVICES`, off by default;
  [ADR-129](docs/decisions/129-devices-a-chat-may-use.md)): MC keeps one SSH
  key per device in the credentials vault and runs a chat's script while a
  person-opened time window is open. The script runs as the device's `argyelan`
  account, which the setup command creates without administrator rights; the
  person can give it more rights. Limits that stay: in an open window a misled
  chat can do all that the account can and reach the home network through the
  PC; a scheduled task or service a command made outlives the window. Removing
  a device takes only MC's key off it: the account, such tasks and the OpenSSH
  server, which listens on port 22, stay until the person removes them.
- All published service ports except the Caddy proxy bind to `127.0.0.1`.

## Hardening checklist for operators

- Keep the stack behind a VPN; never port-forward it to the internet.
- Use the JWT user login (register flow) instead of `LOCAL_AUTH_TOKEN`.
- Give agents only the scopes they need; rotate agent tokens via
  `POST /api/v1/agents/{id}/reset-token`.
- Store provider keys in the encrypted secrets store (Settings → API Keys),
  not in task briefs.
- Run `./backup.sh` regularly and keep backups off-host.
