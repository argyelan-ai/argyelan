#!/usr/bin/env python3
"""CI runs the backend suite as two halves at once (the merge queue waits 10 min).

* ``assign``  - which half a test file belongs to (``pytest --half N``, conftest).
* ``split``   - collect the whole suite and both halves; every test exactly once.
* ``gate``    - the verdict of the required "Backend Tests" job: reads $NEEDS
  (``toJSON(needs)``) and is green only if every job it waits for succeeded.
"""
import json
import os
import subprocess
import sys
from collections import Counter
from pathlib import Path

BACKEND = Path(__file__).resolve().parents[1] / "backend"
NEEDED = ("backend-half", "backend-split")


def assign(tests_dir):
    """Every ``test_*.py`` below ``tests_dir``, in turns: sorted neighbours
    (often the slow families with a shared prefix) land in different halves."""
    files = sorted(Path(tests_dir).resolve().rglob("test_*.py"))
    return {path: index % 2 + 1 for index, path in enumerate(files)}


def gate_problems(needs):
    results = {name: needs.get(name, {}).get("result") for name in NEEDED}
    return [f"{name}: {result or 'no result'}" for name, result in results.items() if result != "success"]


def split_problems(whole, first, second):
    want, got = Counter(whole), Counter(first) + Counter(second)
    problems = [] if want else ["the whole suite collected no test"]
    problems += [f"in no half: {t}" for t in sorted(want - got)]
    problems += [f"more often than in the whole suite: {t}" for t in sorted(got - want)]
    return problems


def collect(*args):
    run = subprocess.run(
        [sys.executable, "-m", "pytest", "--collect-only", "-q", "-p", "no:cacheprovider", *args],
        cwd=BACKEND, capture_output=True, text=True,
    )
    if run.returncode:
        sys.exit(f"collection {args} failed:\n{run.stdout[-4000:]}{run.stderr[-4000:]}")
    return [line for line in run.stdout.splitlines() if line.startswith("tests/") and "::" in line]


def main(command):
    if command == "gate":
        problems = gate_problems(json.loads(os.environ["NEEDS"]))
    elif command == "split":
        whole, first, second = collect(), collect("--half", "1"), collect("--half", "2")
        print(f"whole suite {len(whole)} = half 1 {len(first)} + half 2 {len(second)}")
        problems = split_problems(whole, first, second)
    else:
        sys.exit("usage: ci_backend_halves.py gate|split")
    for problem in problems[:50]:
        print(problem)
    print("RED" if problems else "green")
    return 1 if problems else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1] if len(sys.argv) > 1 else ""))
