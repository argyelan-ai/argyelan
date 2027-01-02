"""The PowerShell starters, run by PowerShell 7 on Linux or macOS.

This is NOT Windows PowerShell 5.1 and there is no job object here: the calls of
``kernel32`` are played by a small class. What can be shown is the rule that
matters most: **no way leads to a running script without a job object.** The
real calls are proven on a real Windows, by hand, before anything uses them.
"""
from __future__ import annotations

import base64
import re
import shutil
import subprocess

import pytest

from app.services import device_exec

PWSH = shutil.which("pwsh")
pytestmark = pytest.mark.skipif(PWSH is None, reason="needs pwsh")

N = "00112233445566aa"
STARTERS = device_exec.Path(device_exec.__file__).resolve().parents[1] / "device_starters"

#: A job object that counts: one process from Assign until Terminate.
JOB = {
    "Create": "return (IntPtr)1;",
    "Set": "return true;",
    "Query": "b[40]=(byte)n; return true;",
    "Assign": "n=1; return true;",
    "Terminate": "n=0; return true;",
}


def text(name: str) -> str:
    return (STARTERS / f"windows_{name}.ps1").read_text(encoding="utf-8")


def starter(compiler: str = "", **calls: str) -> str:
    """The real starter; only the pipe of Windows, the program's name and the job are replaced."""
    c = {**JOB, **calls}
    job = (
        "using System; namespace K { public class J { static int n;"
        f" public static IntPtr CreateJobObject(IntPtr a,IntPtr b){{{c['Create']}}}"
        f" public static bool SetInformationJobObject(IntPtr j,int c,byte[] b,int l){{{c['Set']}}}"
        f" public static bool QueryInformationJobObject(IntPtr j,int c,byte[] b,int l,IntPtr r){{{c['Query']}}}"
        f" public static bool AssignProcessToJobObject(IntPtr j,IntPtr p){{{c['Assign']}}}"
        f" public static bool TerminateJobObject(IntPtr j,uint c){{{c['Terminate']}}} }} }}"
    )
    source, pipes = re.subn(r"(?m)^\$h=.*\n\$i=.*$",
                            "$i=New-Object IO.StreamReader([Console]::OpenStandardInput(),$u)", text("start"))
    source, jobs = re.subn(r"(?m)^\$d=.*\nAdd-Type .*$",
                           lambda _: compiler or f"Add-Type -TypeDefinition '{job}'", source)
    full = r"C:\Windows\System32\WindowsPowerShell\v1.0\powershell.exe"
    assert (pipes, jobs, source.count(full)) == (1, 1, 1)
    return source.replace(full, "pwsh")


def pwsh(source: str, lines: str = "") -> str:
    command = base64.b64encode(source.encode("utf-16-le")).decode()
    done = subprocess.run([PWSH, "-NoProfile", "-NonInteractive", "-EncodedCommand", command],
                          input=lines.encode(), capture_output=True, timeout=300)
    return done.stdout.decode()


def run(source: str, script: str = "'the script ran'", worker: str | None = None, more: str = "") -> list[str]:
    """Sends the lines of a run. The end of the input means "stop", so a script has to outrun nothing."""
    code = base64.b64encode(script.encode()).decode()
    work = base64.b64encode((text("work") if worker is None else worker).encode("utf-16-le")).decode()
    return pwsh(source, f"{N} 60\n{line_of(work, code)}\n{more}").splitlines()


def line_of(work: str, code: str) -> str:
    return f"{work} {code} {len(work) + 1 + len(code)}."


#: The input is at its end at once, which means "stop": this starter does not hear it.
def deaf(source: str) -> str:
    heard = "if($e.IsCompleted)"
    assert source.count(heard) == 1
    return source.replace(heard, "if($false)")


@pytest.mark.parametrize("name", ["start", "work", "end"])
def test_the_syntax_is_right(name):
    source = base64.b64encode(text(name).encode()).decode()
    count = pwsh(f"""$e=$null;$s=[Text.Encoding]::UTF8.GetString([Convert]::FromBase64String('{source}'))
[void][Management.Automation.Language.Parser]::ParseInput($s,[ref]$null,[ref]$e);"errors: $($e.Count)" """)
    assert count.strip() == "errors: 0"


def test_with_a_job_the_script_runs():
    """The positive control of all the 'never ran' below."""
    lines = run(deaf(starter()))
    assert lines[0].startswith(f"{N} pid ") and lines[1:] == ["the script ran", "", f"{N} end 0 done 1"]


@pytest.mark.parametrize("broken", [
    {"compiler": "throw 'no compiler'"},
    {"compiler": "Write-Error 'no compiler'"},
    {"compiler": "$null=1"},  # says nothing, and there is no K.J
    {"Create": "throw new Exception();"},
    {"Set": "return false;"},
    {"Set": "throw new Exception();"},
    {"Assign": "return false;"},
    {"Assign": "throw new Exception();"},
    {"Assign": "return true;"},  # says yes, and the job stays empty
    {"Query": "return false;"},
    {"Query": "throw new Exception();"},
], ids=lambda b: " ".join(f"{k}: {v}" for k, v in b.items()))
def test_without_a_job_the_script_never_runs(broken):
    lines = run(deaf(starter(**broken)))
    assert lines[0].startswith(f"{N} pid ")
    assert lines[1:] == [f"{N} end 70 no_job"]


def test_any_error_before_the_script_is_enough():
    """Also one PowerShell would only print and step over, with a job that works."""
    source = starter().replace("Add-Type -TypeDefinition", "Write-Error 'something'\nAdd-Type -TypeDefinition")
    assert run(deaf(source))[1:] == [f"{N} end 70 no_job"]


@pytest.mark.parametrize("broken", [
    {"Terminate": "return false;"},  # the one process stays
    {"Query": "b[40]=(byte)n; return ++asked==1;", "Terminate": "return true;} static int asked; static bool x(){return true;"},
], ids=["it stays", "nobody can tell"])
def test_a_job_that_is_not_proven_empty_is_not_ended(broken):
    assert run(deaf(starter(**broken)))[-1].startswith(f"{N} end 0 not_ended ")


def test_an_error_behind_the_script_says_no_end():
    """No end line = nobody knows: the process is gone, and Windows empties the job with it."""
    lines = run(deaf(starter(Terminate="throw new Exception();")))
    assert lines[1:] == ["the script ran"]


@pytest.mark.parametrize("before, ran", [
    ("", True), ("\ufeff", True), ("\u00b4\u2557\u2510", True),  # a BOM, also read in an old code page
    ("!", True), ("%%%", True), ("A", False), ("AAAA", False),
])
def test_an_unreadable_script_is_an_error_and_never_done_0(before, ran):
    code = base64.b64encode(b"'the script ran'").decode()
    told = pwsh(text("work").replace("[Console]::In.ReadLine()", f"'{before}{code} {len(code)}.'"))
    assert told.strip() == ("the script ran" if ran else "The script did not arrive; nothing ran.")


@pytest.mark.parametrize("line", ["$null", "''", "'A'", "'AAAA*'", "'AAAA* 5.'"])
def test_the_worker_without_a_script_has_an_exit_code(line):
    worker = text("work").replace("[Console]::In.ReadLine()", line)
    lines = run(deaf(starter()), worker=worker)
    assert lines[1:] == ["The script did not arrive; nothing ran.", "", f"{N} end 121 done 1"]


#: A whole command that would do harm when it is cut: nearly every cut is valid Base64 or valid PowerShell.
LONG = "'the script ran';" * 12


@pytest.mark.parametrize("cut", [1, 2, 3, 4, 5, 6, 8, 12, 40, 100, 200, 277])
def test_a_line_that_was_cut_off_runs_nothing(cut):
    """The connection ends in the middle of the line: the starter reads what came, and the end."""
    code = base64.b64encode(LONG.encode()).decode()
    whole = line_of(base64.b64encode(text("work").encode("utf-16-le")).decode(), code)
    lines = pwsh(deaf(starter()), f"{N} 60\n{whole[:-cut]}").splitlines()
    assert lines[1:] == [f"{N} end 75 no_script"]


@pytest.mark.parametrize("change", [
    lambda w, c: f"{w} {c}", lambda w, c: f"{w} {c} {len(w) + len(c)}.", lambda w, c: f"{w} {c[:-4]} {len(w) + 1 + len(c)}.",
    lambda w, c: f"{c} {len(c)}.", lambda w, c: "",
], ids=["no end", "wrong length", "a piece is missing", "one part only", "empty"])
def test_a_line_without_the_right_end_runs_nothing(change):
    work = base64.b64encode(text("work").encode("utf-16-le")).decode()
    lines = pwsh(deaf(starter()), f"{N} 60\n{change(work, base64.b64encode(LONG.encode()).decode())}\n").splitlines()
    assert lines[1:] == [f"{N} end 75 no_script"]


@pytest.mark.parametrize("cut", [1, 2, 4, 5, 8, 40, 200])
def test_the_worker_checks_its_line_as_well(cut):
    """The starter can be killed while it hands the script on."""
    code = base64.b64encode(LONG.encode()).decode()
    line = f"{code} {len(code)}."[:-cut]
    told = pwsh(text("work").replace("[Console]::In.ReadLine()", f"'{line}'"))
    assert told.strip() == "The script did not arrive; nothing ran."


@pytest.mark.parametrize("before, number, started, word", [
    ("", 999999, "1", "gone"),
    ("", "$PID", "1", "other"),
    ("function Get-Process{[CmdletBinding()]param($Id) throw 'denied'}", 12, "1", "unsure"),
    ("function Get-Process{[CmdletBinding()]param($Id) [pscustomobject]@{StartTime=$null}}", 12, "1", "unsure"),
])
def test_looking_for_a_starter(before, number, started, word):
    assert pwsh(f"{before}\n$N={number};$T={started};\n{text('end')}").strip() == word
