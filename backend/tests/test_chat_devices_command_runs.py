"""The two scripts for Windows, RUN in a real PowerShell with stand-ins for
what only Windows has. Reading the text did not see that ``$profile`` is never
empty in PowerShell, nor that the account was still disabled while MC signed
in. What only a real Windows can prove (rights, sshd, profiles) is not here."""
from __future__ import annotations

import json
import shutil
import subprocess
from pathlib import Path

import asyncssh
import pytest

from app.services import chat_devices

PWSH = shutil.which("pwsh")
pytestmark = pytest.mark.skipif(PWSH is None, reason="needs pwsh")

PUB = " ".join(asyncssh.generate_private_key("ssh-ed25519").export_public_key().decode().split()[:2])
HOST_KEY = "ssh-ed25519 AAAAhostkey root@pc"
TAG = "Argyelan MC device access"
SID = "S-1-5-21-1-2-3-1001"

# Functions go before cmdlets of the same name.
STAND_INS = r"""
$global:log = New-Object Collections.ArrayList
function say($t) { [void]$global:log.Add($t) }
$global:user = $null; $global:folder_known = $null
if ($env:T_USER) { $global:user = [pscustomobject]@{ SID = [pscustomobject]@{ Value = 'S-1-5-21-1-2-3-1000' }; Description = $env:T_USER; Enabled = $true }; $global:folder_known = $env:T_OLD }
function Get-LocalUser { [CmdletBinding()]param($Name) $global:user }
function New-LocalUser { [CmdletBinding()]param($Name, $Password, $Description, [switch]$Disabled, [switch]$UserMayNotChangePassword, [switch]$PasswordNeverExpires)
  if ($global:user) { throw 'UserExists' }
  say 'new'; $global:user = [pscustomobject]@{ SID = [pscustomobject]@{ Value = $env:T_SID }; Description = $Description; Enabled = -not $Disabled }; $global:user }
function Remove-LocalUser { [CmdletBinding()]param($Name) say 'remove'; if ($env:T_STAYS) { throw 'in use' }; $global:user = $null }
function Disable-LocalUser { [CmdletBinding()]param($Name) say 'disable'; $global:user.Enabled = $false }
function Enable-LocalUser { [CmdletBinding()]param($Name) say 'enable'; $global:user.Enabled = $true }
$global:members = @()
function Add-LocalGroupMember { [CmdletBinding()]param($SID, $Member)
  if ($env:T_MEMBER) { Write-Error -Message 'already' -ErrorId 'MemberExists' -ErrorAction Stop }; $global:members += $SID }
function Get-CimInstance { [CmdletBinding()]param($ClassName) if (-not $global:killed) { [pscustomobject]@{ ProcessId = 4242 } } }
function Invoke-CimMethod { [CmdletBinding()]param($InputObject, $MethodName) [pscustomobject]@{ Sid = $global:user.SID.Value } }
function Stop-Process { [CmdletBinding()]param($Id, [switch]$Force) say "kill $Id"; $global:killed = -not $env:T_RUNS_ON }
function Start-Sleep { [CmdletBinding()]param($Milliseconds) }
function Get-Service { [CmdletBinding()]param($Name) [pscustomobject]@{ Status = 'Running' } }
function Set-Service { [CmdletBinding()]param($Name, $StartupType) }
function Get-ItemProperty { [CmdletBinding()]param($Path) [pscustomobject]@{ ProfileImagePath = $global:folder_known } }
function icacls.exe { say "icacls $args"; $global:LASTEXITCODE = 0 }
Microsoft.PowerShell.Utility\Add-Type -TypeDefinition 'namespace A { public static class Profil { public static int CreateProfile(string sid, string user, System.Text.StringBuilder path, uint size) { path.Append(System.Environment.GetEnvironmentVariable("T_HOME")); return 0; } } }'
function Add-Type { }
function Set-Clipboard { [CmdletBinding()]param($Value) say "clipboard $Value" }
function Invoke-WebRequest { [CmdletBinding()]param($Uri, $Method, $ContentType, $Body, $MaximumRedirection, [switch]$UseBasicParsing)
  say "report enabled=$($global:user.Enabled) $Body"
  if ($env:T_OFFLINE) { throw 'no way' }
  if ($env:T_STATUS) {
    $ex = New-Object System.Exception("HTTP $($env:T_STATUS)")
    $ex | Add-Member -NotePropertyName Response -NotePropertyValue ([pscustomobject]@{ StatusCode = [int]$env:T_STATUS })
    throw $ex
  }
  [pscustomobject]@{ StatusCode = 200 } }
function Get-NetConnectionProfile { [CmdletBinding()]param()
  if ($env:T_PUBLIC) { [pscustomobject]@{ NetworkCategory = 'Public' } } else { [pscustomobject]@{ NetworkCategory = 'Private' } } }
function Get-ScheduledTask { [CmdletBinding()]param()
  if ($env:T_TASK -eq 'broken') { throw 'no tasks here' }
  if ($env:T_TASK) { foreach ($t in 'stuck', 'planted') { [pscustomobject]@{ TaskName = $t; TaskPath = '\\'; Principal = [pscustomobject]@{ UserId = 'argyelan' } } } } }
function Unregister-ScheduledTask { [CmdletBinding()]param($TaskName, $TaskPath, [switch]$Confirm) if ($TaskName -eq 'stuck') { throw 'denied' }; say "untask $TaskName" }
"""
TELL = r"""
@{ log = @($global:log); enabled = [bool]$global:user.Enabled; members = $global:members; failed = "$failed" } | ConvertTo-Json -Compress -Depth 4 | Set-Content -LiteralPath $env:T_OUT
"""


def _run(tmp_path: Path, script: str, **env: str) -> dict:
    out = tmp_path / "out.json"
    file = tmp_path / "t.ps1"
    file.write_text(STAND_INS + "$failed = $null\ntry {\n" + script + "\n} catch { $failed = $_ }\n" + TELL)
    home = tmp_path / "home"
    home.mkdir(exist_ok=True)
    old = tmp_path / "old"
    (old / ".ssh").mkdir(parents=True, exist_ok=True)
    (old / ".ssh/authorized_keys").write_text("ssh-ed25519 PLANTED\n")
    ran = subprocess.run([PWSH, "-NoProfile", "-NonInteractive", "-File", str(file)], capture_output=True, text=True,
                         timeout=90, env={"PATH": "/usr/bin:/bin", "HOME": str(tmp_path), "T_SID": SID,
                                          "T_HOME": str(home), "T_OLD": str(old), "T_OUT": str(out),
                                          "USERPROFILE": str(home),
                                          "SystemRoot": "C:\\Windows", "ProgramFiles": "/none", **env})
    assert out.exists(), ran.stdout + ran.stderr
    told = json.loads(out.read_text())
    told["stdout"] = ran.stdout
    told["stderr"] = ran.stderr
    return told


def _setup(tmp_path: Path, **env: str) -> dict:
    """The command itself; only the two things that are fixed to Windows are replaced."""
    key_file = tmp_path / "host.pub"
    key_file.write_text(HOST_KEY + "\r\n")
    text = chat_devices.setup_command("https://mc.example.test", "A" * 43, PUB)
    admin = next(line for line in text.splitlines() if "IsInRole" in line)
    path = "C:\\ProgramData\\ssh\\ssh_host_ed25519_key.pub"
    assert text.count(path) == 1
    return _run(tmp_path, text.replace(admin, "").replace(path, str(key_file)), **env)


def _report(told: dict) -> str:
    (line,) = [x for x in told["log"] if x.startswith("report ")]
    return line


def test_a_new_account_gets_the_key_in_its_own_folder(tmp_path):
    told = _setup(tmp_path)
    assert told["failed"] == "", told
    assert (tmp_path / "home/.ssh/authorized_keys").read_text() == f"restrict {PUB}\n"
    assert told["members"] == ["S-1-5-32-545"]
    line = _report(told)
    assert line.startswith("report enabled=True ")
    assert json.loads(line.split(" ", 2)[2]) == {"word": "A" * 43, "hostKey": HOST_KEY}


def test_a_renewal_gets_a_new_account_and_leaves_the_old_folder_alone(tmp_path):
    told = _setup(tmp_path, T_USER=TAG, T_TASK="1")
    assert told["failed"] == "", told
    order = [x for x in told["log"] if x.split()[0] in ("disable", "kill", "untask", "remove", "new", "enable", "report")]
    assert [x.split()[0] for x in order] == ["disable", "kill", "untask", "remove", "new", "enable", "report"]
    assert (tmp_path / "home/.ssh/authorized_keys").read_text() == f"restrict {PUB}\n"
    assert (tmp_path / "old/.ssh/authorized_keys").read_text() == "ssh-ed25519 PLANTED\n"
    assert "stays: stuck" in told["stdout"]
    assert _report(told).startswith("report enabled=True ") and told["members"] == ["S-1-5-32-545"]
    assert not [x for x in told["log"] if x.startswith("icacls") and ("/T" in x or "/L" not in x or "old" in x)]


def test_a_renewal_works_where_tasks_cannot_be_read_or_the_group_has_it(tmp_path):
    told = _setup(tmp_path, T_USER=TAG, T_TASK="broken", T_MEMBER="1")
    assert told["failed"] == "" and told["enabled"] is True, told


def test_the_old_folder_was_renamed_as_the_sentence_says(tmp_path):
    folder = str(tmp_path / "fresh")
    told = _setup(tmp_path, T_USER=TAG, T_OLD=folder, T_HOME=folder)
    assert told["failed"] == "" and told["enabled"] is True, told


@pytest.mark.parametrize("env, says", [({"T_STAYS": "1"}, "in use"), ({"T_RUNS_ON": "1"}, "could not be ended"),
                                       ({"T_HOME": "old"}, "the old folder")])
def test_a_renewal_that_fails_lets_nobody_in(tmp_path, env, says):
    if "T_HOME" in env:
        env = {"T_HOME": str(tmp_path / "old")}
    told = _setup(tmp_path, T_USER=TAG, **env)
    assert says in told["failed"] and "no chat gets in" in told["failed"] and told["enabled"] is False, told
    assert (tmp_path / "old/.ssh/authorized_keys").read_text() == "ssh-ed25519 PLANTED\n"
    assert not [x for x in told["log"] if x.startswith("report ")]


@pytest.mark.parametrize("what", ["folder", "file", "dangling"])
def test_a_planted_link_stops_it_and_nothing_is_written_there(tmp_path, what):
    target = tmp_path / "system"
    target.mkdir()
    (target / "authorized_keys").write_text("before")
    ssh = tmp_path / "home/.ssh"
    ssh.parent.mkdir()
    if what == "folder":
        ssh.symlink_to(target)
    else:
        ssh.mkdir()
        (ssh / "authorized_keys").symlink_to(target / ("authorized_keys" if what == "file" else "nothing"))
    told = _setup(tmp_path, T_USER=TAG)
    assert "reparse point" in told["failed"] and told["enabled"] is False
    assert (target / "authorized_keys").read_text() == "before"
    assert sorted(p.name for p in target.iterdir()) == ["authorized_keys"]
    assert not [x for x in told["log"] if x.startswith(("icacls", "report"))]


def test_an_account_of_somebody_else_is_left_alone(tmp_path):
    told = _setup(tmp_path, T_USER="my own account")
    assert "does not manage" in told["failed"]
    assert told["log"] == [] and told["enabled"] is True


def test_without_a_way_to_argyelan_the_line_is_on_the_clipboard(tmp_path):
    told = _setup(tmp_path, T_OFFLINE="1")
    assert told["failed"] == "" and told["enabled"] is True
    assert f"clipboard {HOST_KEY}" in told["log"]


def _run_script(tmp_path: Path, script: str, **env: str) -> subprocess.CompletedProcess:
    home = tmp_path / "home"
    home.mkdir(exist_ok=True)
    file = tmp_path / "r.ps1"
    file.write_text(STAND_INS + script)
    return subprocess.run([PWSH, "-NoProfile", "-NonInteractive", "-File", str(file)], capture_output=True, text=True,
                          timeout=90, env={"PATH": "/usr/bin:/bin", "HOME": str(tmp_path),
                                           "USERPROFILE": str(home), "T_SID": SID,
                                           "SystemRoot": "C:\\Windows", "ProgramFiles": "/none", **env})


def test_the_removal_takes_out_the_whole_key_folder(tmp_path):
    keys = tmp_path / "home/.ssh/authorized_keys"
    keys.parent.mkdir(parents=True)
    keys.write_text(f"restrict {PUB}\nssh-ed25519 AAAAother me@home\n")
    other = tmp_path / "home/.ssh/id_ed25519"
    other.write_text("a foreign key of the chat")
    script = chat_devices._remove_command("argyelan")
    assert "Get-LocalUser" not in script and "ProfileList" not in script
    assert "$env:USERPROFILE" in script
    done = _run_script(tmp_path, script, T_USER=TAG)
    assert done.returncode == 0, done.stdout + done.stderr
    assert not keys.exists() and not other.exists()
    assert keys.parent.is_dir()
    assert _run_script(tmp_path, script, T_USER=TAG).returncode == 0
    bad = _run_script(tmp_path, script, USERPROFILE="", T_USER=TAG)
    assert bad.returncode == 20


def test_setup_refuses_wrong_system_root(tmp_path):
    told = _setup(tmp_path, SystemRoot="/somewhere")
    assert "C:\\Windows" in told["failed"] and told["log"] == []


def test_report_4xx_says_command_is_too_old(tmp_path):
    told = _setup(tmp_path, T_STATUS="404")
    assert told["failed"] == "" and told["enabled"] is True
    assert "too old" in told["stdout"] and "new one" in told["stdout"], told


def test_public_network_is_said_and_rule_is_private_domain(tmp_path):
    told = _setup(tmp_path, T_PUBLIC="1")
    assert told["failed"] == ""
    assert "Public" in told["stdout"] and "Private" in told["stdout"], told
    script = chat_devices.setup_command("https://mc.example.test", "A" * 43, PUB)
    assert "-Profile Private,Domain" in script
