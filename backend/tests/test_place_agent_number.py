"""The omp image fixes the agent user to PLACE_UID, which places.py chowns to."""
from __future__ import annotations

import re
from pathlib import Path

import pytest

from app.services.places import PLACE_UID

REPO_ROOT = Path(__file__).resolve().parents[2]
DOCKERFILE = REPO_ROOT / "docker/omp-bridge/Dockerfile"


def check_agent_user(text: str, uid: int = PLACE_UID) -> list[str]:
    lines = text.splitlines()
    # Only the useradd command itself, and only where the line runs (no comment):
    # the groupadd beside it carries a -g and the name as well.
    commands = [(i, line.split("useradd", 1)[1].split("&&")[0]) for i, line in enumerate(lines)
                if "useradd" in line and not line.lstrip().startswith("#")]
    agents = [(i, cmd.split()) for i, cmd in commands if cmd.split()[-1:] == ["agent"]]
    if len(agents) != 1:
        return [f"expected exactly one useradd for agent, found {len(agents)}"]
    index, words = agents[0]
    problems = [f"useradd for agent must carry {flag} {uid}" for flag in ("-u", "-g")
                if (flag, str(uid)) not in zip(words, words[1:])]
    if not re.search(rf"\bgroupadd\b[^&]*\s-g\s+{uid}\s+agent\b", lines[index]):
        problems.append(f"groupadd for agent must carry -g {uid}")
    install = next((i for i, l in enumerate(lines) if "apt-get install" in l), None)
    if install is None or index >= install:
        problems.append("agent useradd must stand before the first apt-get install")
    return problems


def test_omp_dockerfile_fixes_agent_user_to_place_uid():
    assert check_agent_user(DOCKERFILE.read_text(encoding="utf-8")) == []


def _only_agent_line(text: str, change) -> str:
    return "\n".join(change(l) if "useradd" in l and "agent" in l else l
                     for l in text.splitlines())


def test_check_agent_user_fails_on_a_changed_number():
    text = DOCKERFILE.read_text(encoding="utf-8")
    assert check_agent_user(_only_agent_line(text, lambda l: re.sub(r"(-u\s+)\d+", r"\g<1>998", l)))
    assert check_agent_user(_only_agent_line(text, lambda l: re.sub(r"(-g\s+)\d+", r"\g<1>998", l)))


@pytest.mark.parametrize("old, new", [
    ("useradd -r -u 999 -g 999", "useradd -r -u 999 -g 998"),
    ("useradd -r -u 999 -g 999", "useradd -r -u 999"),
    ("groupadd -r -g 999", "groupadd -r"),
    ("-m agent", "-m other"),
    ("RUN groupadd", "# RUN groupadd"),
])
def test_check_agent_user_looks_at_each_command_alone(old, new):
    text = DOCKERFILE.read_text(encoding="utf-8")
    assert old in text
    assert check_agent_user(text.replace(old, new, 1))


def test_check_agent_user_fails_without_u():
    text = DOCKERFILE.read_text(encoding="utf-8")
    assert check_agent_user(_only_agent_line(text, lambda l: re.sub(r"\s+-u\s+\d+", "", l)))


def test_check_agent_user_fails_when_moved_after_apt_get():
    lines = DOCKERFILE.read_text(encoding="utf-8").splitlines()
    line = next(l for l in lines if "useradd" in l and "agent" in l)
    rest = [l for l in lines if l is not line]
    at = next(i for i, l in enumerate(rest) if "apt-get install" in l)
    rest.insert(at + 1, line)
    assert check_agent_user("\n".join(rest))
