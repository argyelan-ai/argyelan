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
SID = "S-1-5-21-1-2-3-1001"

# Functions go before cmdlets of the same name.
STAND_INS = r"""
$global:log = New-Object Collections.ArrayList
function say($t) { [void]$global:log.Add($t) }
$global:user = $null; $global:folder_known = $null
if ($env:T_USER) { $global:user = [pscustomobject]@{ SID = [pscustomobject]@{ Value = $env:T_SID }; Description = $env:T_USER; Enabled = $true }; $global:folder_known = $env:T_HOME }
function Get-LocalUser { [CmdletBinding()]param($Name) $global:user }
function New-LocalUser { [CmdletBinding()]param($Name, $Password, $Description, [switch]$UserMayNotChangePassword, [switch]$PasswordNeverExpires)
  say 'new'; $global:user = [pscustomobject]@{ SID = [pscustomobject]@{ Value = $env:T_SID }; Description = $Description; Enabled = $true }; $global:user }
function Set-LocalUser { [CmdletBinding()]param($Name, $Password, $Description, [bool]$PasswordNeverExpires, [bool]$UserMayChangePassword) say 'set' }
function Disable-LocalUser { [CmdletBinding()]param($Name) say 'disable'; $global:user.Enabled = $false }
function Enable-LocalUser { [CmdletBinding()]param($Name) say 'enable'; $global:user.Enabled = $true }
function Get-LocalGroup { foreach ($s in 'S-1-5-32-544', 'S-1-5-32-545', 'S-1-5-32-555') { [pscustomobject]@{ SID = [pscustomobject]@{ Value = $s } } } }
$global:members = @{ 'S-1-5-32-544' = [bool]$env:T_ADMIN; 'S-1-5-32-545' = $false; 'S-1-5-32-555' = [bool]$env:T_ADMIN }
function sidtext($s) { if ($s.Value) { $s.Value } else { [string]$s } }
function Get-LocalGroupMember { [CmdletBinding()]param($SID)
  if ($env:T_ORPHAN -and (sidtext $SID) -ne 'S-1-5-32-545') { throw 'orphaned entries' }
  if ($global:members[(sidtext $SID)]) { [pscustomobject]@{ SID = [pscustomobject]@{ Value = $env:T_SID } } } }
function Remove-LocalGroupMember { [CmdletBinding()]param($SID, $Member) $global:members[(sidtext $SID)] = $false }
function Add-LocalGroupMember { [CmdletBinding()]param($SID, $Member) $global:members[(sidtext $SID)] = $true }
function Get-CimInstance { [CmdletBinding()]param($ClassName) [pscustomobject]@{ ProcessId = 4242 } }
function Invoke-CimMethod { [CmdletBinding()]param($InputObject, $MethodName) [pscustomobject]@{ Sid = $env:T_SID } }
function Stop-Process { [CmdletBinding()]param($Id, [switch]$Force) say "kill $Id" }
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
function reg.exe { say "reg $args"; $global:LASTEXITCODE = [int]("$args" -like "$env:T_REG_FAILS *") }
function cmd.exe { say "cmd $args"; $global:LASTEXITCODE = [int](-not ($env:T_AUTO_STAYS -and "$args" -like '*reg.exe query*')) }
function Get-ScheduledTask { [CmdletBinding()]param()
  if ($env:T_TASK) { [pscustomobject]@{ TaskName = 'planted'; TaskPath = '\\'; Principal = [pscustomobject]@{ UserId = 'argyelan' } } } }
function Unregister-ScheduledTask { [CmdletBinding()]param($TaskName, $TaskPath, [switch]$Confirm) say "untask $TaskName" }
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
    (home / "NTUSER.DAT").write_text("hive", encoding="utf-8")
    ran = subprocess.run([PWSH, "-NoProfile", "-NonInteractive", "-File", str(file)], capture_output=True, text=True,
                         timeout=90, env={"PATH": "/usr/bin:/bin", "HOME": str(tmp_path), "T_SID": SID,
                                          "T_HOME": str(home), "T_OUT": str(out),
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
    assert told["members"] == {"S-1-5-32-544": False, "S-1-5-32-545": True, "S-1-5-32-555": False}
    line = _report(told)
    assert line.startswith("report enabled=True ")
    assert json.loads(line.split(" ", 2)[2]) == {"word": "A" * 43, "hostKey": HOST_KEY}


def test_a_second_setup_replaces_the_key_and_is_open_when_it_reports(tmp_path):
    keys = tmp_path / "home/.ssh/authorized_keys"
    keys.parent.mkdir(parents=True)
    keys.write_text("ssh-ed25519 OLD\nssh-ed25519 PLANTED\n")
    told = _setup(tmp_path, T_USER="Argyelan MC device access", T_ADMIN="1")
    assert told["failed"] == "", told
    assert keys.read_text() == f"restrict {PUB}\n"
    assert told["log"].index("disable") < told["log"].index("kill 4242") < told["log"].index("enable")
    assert _report(told).startswith("report enabled=True ") and told["enabled"] is True
    assert told["members"] == {"S-1-5-32-544": False, "S-1-5-32-545": True, "S-1-5-32-555": False}
    assert not [x for x in told["log"] if x.startswith("icacls") and ("/T" in x or "/L" not in x)]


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
    told = _setup(tmp_path, T_USER="Argyelan MC device access")
    assert "reparse point" in told["failed"] and told["enabled"] is False
    assert (target / "authorized_keys").read_text() == "before"
    assert sorted(p.name for p in target.iterdir()) == ["authorized_keys"]
    assert not [x for x in told["log"] if x.startswith(("icacls", "report", "set"))]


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
    done = _run_script(tmp_path, script, T_USER="Argyelan MC device access")
    assert done.returncode == 0, done.stdout + done.stderr
    assert not keys.exists() and not other.exists()
    assert keys.parent.is_dir()
    assert _run_script(tmp_path, script, T_USER="Argyelan MC device access").returncode == 0
    bad = _run_script(tmp_path, script, USERPROFILE="", T_USER="Argyelan MC device access")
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


def test_renewal_cleans_tasks_and_hive(tmp_path):
    told = _setup(tmp_path, T_USER="Argyelan MC device access", T_TASK="1")
    assert told["failed"] == "", told
    steps = [x for x in told["log"] if x.startswith(("reg ", "cmd "))]
    key = f'"HKU\\ArgRenew-{SID}\\Software\\Microsoft\\Command Processor"'
    assert [x.split()[:3][-1] if x.startswith("cmd") else x.split()[1] for x in steps] == [
        "load", "C:\\Windows\\System32\\reg.exe", "C:\\Windows\\System32\\reg.exe", "unload"], steps
    assert f"delete {key} /f" in steps[1] and f"query {key}" in steps[2]
    assert "untask planted" in told["log"]


@pytest.mark.parametrize("env, says", [
    ({"T_REG_FAILS": "load"}, "could not be loaded"),
    ({"T_REG_FAILS": "unload"}, "restart this PC"),
    ({"T_AUTO_STAYS": "1"}, "could not be removed"),
])
def test_a_renewal_that_could_not_clean_up_leaves_the_account_disabled(tmp_path, env, says):
    told = _setup(tmp_path, T_USER="Argyelan MC device access", **env)
    assert says in told["failed"] and told["enabled"] is False, told
    assert not [x for x in told["log"] if x.startswith("report ")]
    if "T_AUTO_STAYS" in env:
        assert any(x.startswith("reg unload") for x in told["log"])


def test_orphaned_group_entries_are_caught_per_group(tmp_path):
    told = _setup(tmp_path, T_USER="Argyelan MC device access", T_ADMIN="1", T_ORPHAN="1")
    assert told["failed"] == "", told
    assert told["enabled"] is True
    assert told["members"]["S-1-5-32-545"] is True
