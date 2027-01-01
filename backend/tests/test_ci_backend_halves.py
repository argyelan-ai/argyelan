"""The backend suite runs in CI as two halves; "Backend Tests" is their sum.

Three promises: every test runs in exactly one half, the sum is green only when
every job it waits for said "success", and ci.yml is wired that way.
"""
import importlib.util
import re
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[2]
spec = importlib.util.spec_from_file_location("ci_backend_halves", REPO / "scripts" / "ci_backend_halves.py")
halves = importlib.util.module_from_spec(spec)
spec.loader.exec_module(halves)

GREEN = {name: {"result": "success"} for name in halves.NEEDED}


def test_sum_is_green_when_every_needed_job_succeeded():
    assert halves.gate_problems(GREEN) == []


@pytest.mark.parametrize("job", halves.NEEDED)
@pytest.mark.parametrize("result", ["failure", "cancelled", "skipped", ""])
def test_sum_is_red_unless_each_job_says_success(job, result):
    assert halves.gate_problems({**GREEN, job: {"result": result}})


@pytest.mark.parametrize("job", halves.NEEDED)
def test_sum_is_red_when_a_job_is_not_waited_for(job):
    assert halves.gate_problems({k: v for k, v in GREEN.items() if k != job})


def test_split_check_accepts_a_clean_split():
    assert halves.split_problems(["a::1", "b::2"], ["a::1"], ["b::2"]) == []


@pytest.mark.parametrize("first, second", [
    (["a::1"], []),                          # in no half
    (["a::1", "b::2"], ["b::2"]),            # in both
    (["a::1", "b::2", "b::2"], []),          # twice in one
    (["a::1", "b::2"], ["c::3"]),            # not part of the whole suite
    ([], []),
])
def test_split_check_rejects_a_broken_split(first, second):
    assert halves.split_problems(["a::1", "b::2"], first, second)


def test_split_check_rejects_an_empty_suite():
    assert halves.split_problems([], [], [])


def test_every_test_file_has_exactly_one_half_and_new_files_too(tmp_path):
    (tmp_path / "sub").mkdir()
    for name in ["test_a.py", "test_b.py", "sub/test_c.py", "helper.py"]:
        (tmp_path / name).write_text("")
    before = halves.assign(tmp_path)
    assert sorted(p.name for p in before) == ["test_a.py", "test_b.py", "test_c.py"]
    assert set(before.values()) == {1, 2}
    (tmp_path / "sub" / "test_new.py").write_text("")
    assert halves.assign(tmp_path)[(tmp_path / "sub" / "test_new.py").resolve()] in (1, 2)


def test_the_two_halves_of_this_suite_are_equally_many_files():
    got = list(halves.assign(REPO / "backend" / "tests").values())
    assert abs(got.count(1) - got.count(2)) <= 1


def job(name):
    text = (REPO / ".github" / "workflows" / "ci.yml").read_text(encoding="utf-8")
    return re.split(r"(?m)^  (?=[a-z][a-z0-9-]*:\n)", text.split(f"\n  {name}:\n", 1)[1])[0]


def code(name):
    """The job's lines without blanks and comments."""
    return [line for line in job(name).splitlines() if line.strip() and not line.lstrip().startswith("#")]


def test_ci_keeps_the_required_name_on_the_sum_job():
    sum_job = job("backend")
    assert "\n    name: Backend Tests\n" in "\n" + sum_job
    assert "\n    if: always()\n" in sum_job
    needs = re.search(r"(?m)^    needs: \[(.+)\]$", sum_job).group(1)
    assert sorted(n.strip() for n in needs.split(",")) == sorted(halves.NEEDED)


# The last step of each job, to the end of the job: a filter (-k), "|| true", a
# step-level "if:" or "continue-on-error" would leave a job green without its
# tests, and the split check does not see what a half really runs.
@pytest.mark.parametrize("name, last_step", [
    ("backend-half", [
        "      - name: Run tests",
        "        run: pytest -x --tb=short -q -n logical --dist worksteal"
        " --half ${{ matrix.half }} --durations=25",
    ]),
    ("backend-split", [
        "      - name: Every test in exactly one half",
        "        run: python ../scripts/ci_backend_halves.py split",
    ]),
    ("backend", [
        "      - name: Both halves and the split check succeeded",
        "        env:",
        "          NEEDS: ${{ toJSON(needs) }}",
        "        run: python3 scripts/ci_backend_halves.py gate",
    ]),
])
def test_ci_job_runs_exactly_this_and_cannot_shrug_off_a_failure(name, last_step):
    assert code(name)[-len(last_step):] == last_step
    assert "continue-on-error" not in "\n".join(code(name))


def test_ci_runs_both_halves():
    half = job("backend-half")
    assert "half: [1, 2]" in half and "fail-fast: false" in half
    # Options from the environment would filter tests without touching the run line.
    assert "PYTEST_ADDOPTS" not in (REPO / ".github" / "workflows" / "ci.yml").read_text(encoding="utf-8")
