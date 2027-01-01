"""A Linux device that speaks the lines of services/device_exec.py. For tests only."""
import shlex
from pathlib import Path

from app.services.device_exec import Shell

HERE = Path(__file__).parent


def shell() -> Shell:
    start, work, end = ((HERE / f"{name}.py").read_text(encoding="utf-8") for name in ("start", "work", "end"))

    def python(text: str) -> str:
        return f"python3 -c {shlex.quote(text)}"

    return Shell(python(start), work, lambda pid, started: python(f"N={pid:d};T={started:d}\n{end}"))
