"""The setup command: one PowerShell 5.1 block, strict values, HTTPS report,
marked account only, no downloaded script. Parsed with pwsh when installed;
otherwise only the text is checked (the comment says which)."""
from __future__ import annotations

import base64
import re
import shutil
import subprocess

import asyncssh
import pytest

from app.services import chat_devices

PWSH = shutil.which("pwsh")

KEY = asyncssh.generate_private_key("ssh-ed25519")
PUB = KEY.export_public_key().decode().strip()
WORD = "A" * 43
BASE = "https://mc.example.test"


def test_command_shape_and_values():
    text = chat_devices.setup_command(BASE, WORD, PUB)
    assert text.lstrip().startswith("& {") and text.rstrip().endswith("}")
    assert text.count("& {") == 1  # one block, no loaded script
    assert "argyelan" in text and WORD in text and BASE in text and PUB in text
    assert "C:\\ProgramData\\ssh\\ssh_host_ed25519_key.pub" in text
    assert "[Net.SecurityProtocolType]::Tls12" in text
    assert "-MaximumRedirection 0" in text
    assert "Set-Clipboard" in text
    assert "Argyelan could not be reached" in text and "clipboard" in text
    assert "Add-WindowsCapability" in text and "Start-Service -Name sshd" in text
    assert "Get-LocalUser -Name $name" in text and "-Description $tag" in text
    assert "$u.Description" in text and "-notlike \"*$tag*\"" in text
    assert "S-1-5-32-545" in text and "S-1-5-32-544" in text
    assert "NOT MEASURED" in text  # renewing, reporting, switching server on
    # certificate check stays on; no skip / callback
    assert "SkipCertificateCheck" not in text
    assert "ServerCertificateValidationCallback" not in text
    assert "CertificatePolicy" not in text
    # loads no script afterwards
    for bad in ("Invoke-Expression", "iex ", "DownloadString", "| iex"):
        assert bad not in text


def test_values_are_checked_against_strict_forms():
    for base in ("http://mc.example.test", "https://mc.example.test';calc", "https://mc.example.test/x y",
                 "https://user:pw@mc.example.test", "https://mc.example.test?x=1"):
        assert chat_devices._valid_https_base(base) is None or _raises(lambda: chat_devices.setup_command(base, WORD, PUB))
    assert _raises(lambda: chat_devices.setup_command(BASE, "bad'word", PUB))
    assert _raises(lambda: chat_devices.setup_command(BASE, WORD, PUB + "'"))
    assert _raises(lambda: chat_devices.setup_command(BASE, WORD, "ssh-rsa AAAA"))


def _raises(fn) -> bool:
    try:
        fn()
    except ValueError:
        return True
    return False


def test_http_base_never_builds_a_command():
    assert chat_devices._valid_https_base("http://mc.example.test") is None
    assert _raises(lambda: chat_devices.setup_command("http://mc.example.test", WORD, PUB))


@pytest.mark.skipif(PWSH is None, reason="needs pwsh to parse the PowerShell text")
def test_the_block_parses_in_powershell():
    source = chat_devices.setup_command(BASE, WORD, PUB)
    encoded = base64.b64encode(source.encode("utf-8")).decode()
    out = subprocess.run(
        [PWSH, "-NoProfile", "-NonInteractive", "-Command",
         f"$e=$null;$s=[Text.Encoding]::UTF8.GetString([Convert]::FromBase64String('{encoded}'));"
         "[void][Management.Automation.Language.Parser]::ParseInput($s,[ref]$null,[ref]$e);\"errors: $($e.Count)\""],
        capture_output=True, timeout=60,
    )
    assert out.stdout.decode().strip() == "errors: 0", out.stdout.decode() + out.stderr.decode()
