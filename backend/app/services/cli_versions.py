"""
CLI tool version management.

Tracks the pinned CLI versions baked into agent Docker images
(docker/cli-versions.json, see ADR for CLI-Tool-Updates) and compares them
against the installed images (via `mc.cli.version` Docker labels) and the
latest upstream releases (npm registry / GitHub releases).

Five tools today:
- openclaude: mc-agent-base image, published on npm
- claude: mc-claude-agent image, published on npm (@anthropic-ai/claude-code)
- omp: mc-omp-agent image, published as GitHub releases (can1357/oh-my-pi)
- kimi: mc-kimi-agent image, published as pinned binaries on code.kimi.com
  (latest = plain-text version endpoint, sha256 from the release manifest)
- grok: HOST tool ("host": True) — no Docker image. Installed via Homebrew
  cask `grok-build` on the Mac; version is read over the host cli-bridge
  (`grok --version`), latest from the Homebrew cask API, update = `brew
  upgrade` via the bridge. Host tools skip the image/recreate machinery.
"""

import json
import os
import re
import subprocess
from pathlib import Path

import httpx

from app.config import settings

TOOLS: dict[str, dict] = {
    "openclaude": {"image": "mc-agent-base:latest", "npm": "@gitlawb/openclaude"},
    "claude": {"image": "mc-claude-agent:latest", "npm": "@anthropic-ai/claude-code"},
    "omp": {"image": "mc-omp-agent:latest", "github_repo": "can1357/oh-my-pi"},
    "kimi": {"image": "mc-kimi-agent:latest", "kimi_dist": "https://code.kimi.com/kimi-code"},
    "grok": {"host": True, "binary": "grok", "brew_cask": "grok-build"},
}

_HTTP_TIMEOUT = 15.0
_OMP_ASSET_NAME = "omp-linux-arm64"
_OMP_ASSET_NAME_AMD64 = "omp-linux-x64"
_KIMI_ASSET_PLATFORM = "linux-arm64"
_DOCKER_TIMEOUT = 10
_SHA256_DIGEST = re.compile(r"sha256:([0-9a-f]{64})")


class GitHubAnswerError(ValueError):
    """GitHub answered, but the answer cannot be used. The message is a safe
    short description for logs and progress records — never the raw body."""


def _github_rate_limit(resp: httpx.Response, body: str = "") -> bool:
    return (
        resp.headers.get("x-ratelimit-remaining") == "0"
        or resp.headers.get("retry-after") is not None
        or "rate limit" in body.lower()
    )


def _manifest_path() -> Path:
    return Path(settings.mc_repo_path) / "docker" / "cli-versions.json"


def _write_manifest(manifest: dict) -> None:
    """Atomic write: tmp file + os.replace so a crash mid-write never
    leaves cli-versions.json truncated or half-written."""
    path = _manifest_path()
    tmp_path = path.with_suffix(path.suffix + ".tmp")
    with open(tmp_path, "w", encoding="utf-8") as f:
        json.dump(manifest, f, indent=2)
        f.write("\n")
    os.replace(tmp_path, path)


def read_manifest() -> dict:
    with open(_manifest_path(), encoding="utf-8") as f:
        return json.load(f)


def bump_manifest(
    tool: str,
    version: str,
    sha256: str | None = None,
    sha256_amd64: str | None = None,
) -> dict:
    """Sets tool's version (+ optional checksums) in the manifest. Returns the
    OLD entry (or {} if the tool was not present) so a caller can roll back
    via restore_manifest_entry() if the follow-up image build fails.

    omp carries one checksum per architecture; both are required so a version
    can never be written half-pinned."""
    manifest = read_manifest()
    old_entry = manifest.get(tool, {})

    new_entry: dict = {"version": version}
    if tool == "omp":
        if not sha256 or not sha256_amd64:
            raise ValueError(
                "omp manifest entry requires both sha256 (arm64) and sha256_amd64"
            )
        new_entry["sha256"] = sha256
        new_entry["sha256_amd64"] = sha256_amd64
    else:
        if sha256 is not None:
            new_entry["sha256"] = sha256
        if sha256_amd64 is not None:
            new_entry["sha256_amd64"] = sha256_amd64
    manifest[tool] = new_entry

    _write_manifest(manifest)
    return old_entry


def restore_manifest_entry(tool: str, entry: dict) -> None:
    """Rolls a tool's manifest entry back to a previously captured value.
    An empty entry ({}) means the tool did not exist before and is removed."""
    manifest = read_manifest()
    if entry:
        manifest[tool] = entry
    else:
        manifest.pop(tool, None)
    _write_manifest(manifest)


def installed_version(tool: str) -> str | None:
    """Reads the `mc.cli.version` Docker label off the locally built image.
    Returns None if the tool is unknown, the image doesn't exist locally,
    docker isn't available, or the label is empty. Host tools have no image —
    their installed version comes from ``installed_version_host``."""
    config = TOOLS.get(tool)
    if config is None or config.get("host"):
        return None

    cmd = [
        "docker", "image", "inspect",
        "--format", '{{index .Config.Labels "mc.cli.version"}}',
        config["image"],
    ]
    try:
        proc = subprocess.run(
            cmd, capture_output=True, text=True, timeout=_DOCKER_TIMEOUT
        )
    except (subprocess.TimeoutExpired, FileNotFoundError):
        return None

    if proc.returncode != 0:
        return None

    value = proc.stdout.strip()
    return value or None


async def installed_version_host(tool: str) -> str | None:
    """Installed version of a HOST tool ("host": True), read over the host
    cli-bridge (`GET /host-cli/{binary}/version` → runs `<binary> --version`
    on the Mac). Returns None on unknown tool, non-host tool, or any
    bridge/network failure — the update check treats None as "unknown",
    never as an error."""
    config = TOOLS.get(tool)
    if config is None or not config.get("host"):
        return None
    binary = config.get("binary", tool)
    try:
        from app.services.cli_bridge_auth import bridge_headers

        async with httpx.AsyncClient(
            base_url=settings.free_code_bridge_url, timeout=_HTTP_TIMEOUT,
            headers=bridge_headers(),
        ) as client:
            resp = await client.get(f"/host-cli/{binary}/version")
            if resp.status_code != 200:
                return None
            return resp.json().get("version") or None
    except httpx.HTTPError:
        return None


async def fetch_latest(tool: str) -> dict:
    """Queries the upstream source of truth for a tool's latest release.
    Returns {"version": str, "sha256": str | None}."""
    config = TOOLS.get(tool)
    if config is None:
        raise ValueError(f"unknown cli tool: {tool}")

    async with httpx.AsyncClient(timeout=_HTTP_TIMEOUT) as client:
        if "npm" in config:
            resp = await client.get(
                f"https://registry.npmjs.org/{config['npm']}/latest"
            )
            resp.raise_for_status()
            return {"version": resp.json()["version"], "sha256": None}

        if "kimi_dist" in config:
            # code.kimi.com/kimi-code/latest → plain-text version ("0.29.1",
            # via 302 to the CDN); the release manifest carries per-platform
            # sha256 checksums — official pins, no TOFU download needed.
            base = config["kimi_dist"]
            resp = await client.get(f"{base}/latest", follow_redirects=True)
            resp.raise_for_status()
            version = resp.text.strip()
            sha256 = None
            m_resp = await client.get(
                f"{base}/binaries/{version}/manifest.json", follow_redirects=True
            )
            if m_resp.status_code == 200:
                platform = m_resp.json().get("platforms", {}).get(_KIMI_ASSET_PLATFORM, {})
                sha256 = platform.get("checksum")
            return {"version": version, "sha256": sha256}

        if config.get("host") and "brew_cask" in config:
            resp = await client.get(
                f"https://formulae.brew.sh/api/cask/{config['brew_cask']}.json"
            )
            resp.raise_for_status()
            return {"version": str(resp.json()["version"]), "sha256": None}

        resp = await client.get(
            f"https://api.github.com/repos/{config['github_repo']}/releases/latest"
        )
        status = resp.status_code
        if status in (403, 429):
            body = resp.text
            if _github_rate_limit(resp, body):
                raise GitHubAnswerError(f"GitHub rate limit page (HTTP {status})")
            raise GitHubAnswerError(f"GitHub answered HTTP {status}")
        resp.raise_for_status()

        try:
            data = resp.json()
        except ValueError as exc:
            body = resp.text
            if _github_rate_limit(resp, body):
                raise GitHubAnswerError(
                    f"GitHub rate limit page (HTTP {status})"
                ) from exc
            raise GitHubAnswerError("GitHub answer was not JSON") from exc

        if isinstance(data, list):
            if not data:
                raise GitHubAnswerError("GitHub answer was an empty list")
            raise GitHubAnswerError("GitHub answer had an unexpected shape")
        if not isinstance(data, dict):
            raise GitHubAnswerError("GitHub answer had an unexpected shape")

        message = data.get("message")
        if isinstance(message, str) and "rate limit" in message.lower():
            raise GitHubAnswerError(f"GitHub rate limit page (HTTP {status})")
        tag_name = data.get("tag_name")
        if not isinstance(tag_name, str) or not tag_name.strip():
            raise GitHubAnswerError(
                "GitHub answer had an unexpected shape (missing release tag)"
            )
        version = tag_name.lstrip("v")
        if not version.strip():
            raise GitHubAnswerError(
                "GitHub answer had an unexpected shape (empty release tag)"
            )
        raw_assets = data.get("assets", [])
        if not isinstance(raw_assets, list):
            raise GitHubAnswerError(
                "GitHub answer had an unexpected shape (assets)"
            )

        sha256 = None
        sha256_amd64 = None
        for asset in raw_assets:
            if not isinstance(asset, dict):
                raise GitHubAnswerError(
                    "GitHub answer had an unexpected shape (asset entry)"
                )
            name = asset.get("name")
            digest = asset.get("digest")
            if digest is not None and not isinstance(digest, str):
                raise GitHubAnswerError(
                    "GitHub answer had an unexpected shape (asset digest)"
                )
            # Anything but a whole SHA-256 counts as missing: the build checks
            # only the sum of its own platform, a wrong one for the other
            # platform would stay in the manifest unseen.
            found = _SHA256_DIGEST.fullmatch(digest or "")
            value = found.group(1) if found else None
            if name == _OMP_ASSET_NAME:
                sha256 = value
            elif name == _OMP_ASSET_NAME_AMD64:
                sha256_amd64 = value

        return {
            "version": version,
            "sha256": sha256,
            "sha256_amd64": sha256_amd64,
        }
