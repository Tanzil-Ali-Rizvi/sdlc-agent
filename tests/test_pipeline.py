"""The whole pipeline on a copy of prior-auth-service with a planted bug, with scripted model replies."""

from __future__ import annotations

import json
from pathlib import Path

from conftest import plant

from sdlc_agent.pipeline import Issue, Pipeline
from sdlc_agent.workspace import Workspace

ISSUE = Issue(7, "Requests on the last day of coverage are denied",
              "A member whose plan ends 2026-03-31 got COVERAGE_INACTIVE for a service on 2026-03-31. Member "
              "UHC123456789, DOB 1970-04-12. The last day of coverage should be covered.")  # fmt: skip

PLAN = json.dumps({"kind": "bug", "clear": True, "files_to_read": ["src/priorauth/models.py", "tests/test_rules.py"],
                   "files_to_change": ["src/priorauth/models.py", "tests/test_rules.py"],
                   "plan": "Make the coverage end date inclusive.", "test_plan": "Service on the end date."})  # fmt: skip

FIX = """src/priorauth/models.py
<<<<<<< SEARCH
        return self.active and self.start <= day and (self.end is None or day < self.end)
=======
        return self.active and self.start <= day and (self.end is None or day <= self.end)
>>>>>>> REPLACE

tests/test_rules.py
<<<<<<< SEARCH
def test_quantity_above_limit_is_pended() -> None:
=======
def test_last_day_of_coverage_is_covered() -> None:
    assert run(coverage_end="2026-03-31", served="2026-03-31").outcome is Outcome.APPROVED


def test_quantity_above_limit_is_pended() -> None:
>>>>>>> REPLACE
SUMMARY: The coverage end date is now inclusive."""

REVIEW_OK = json.dumps({"resolves_issue": True, "concerns": [], "risk": "low",
                        "summary": "Coverage now includes its last day; a test covers a service on the end date."})  # fmt: skip


def plant_bug(repo: Path) -> None:
    plant(
        repo, "src/priorauth/models.py", "(self.end is None or day <= self.end)", "(self.end is None or day < self.end)"
    )
    # remove the visible test that would reveal the bug, as in a real backlog
    plant(repo, "tests/test_rules.py",
          'def test_service_on_last_day_of_coverage_is_covered() -> None:\n    assert run(coverage_end="2026-03-02", '
          'served="2026-03-02").outcome is Outcome.APPROVED\n\n\n', "")  # fmt: skip


async def test_bug_fixed_and_verified(repo: Path, tmp_path: Path, make_llm) -> None:  # type: ignore[no-untyped-def]
    plant_bug(repo)
    llm, script = make_llm([PLAN, FIX, REVIEW_OK])
    result = await Pipeline(Workspace(repo), llm, tmp_path / "scratch").run(ISSUE)
    assert result.status == "ready", result.reason
    assert result.fail_to_pass == "pass"
    assert result.checks == {"test": "pass", "lint": "pass", "types": "pass"}
    assert result.changed_files == ["src/priorauth/models.py", "tests/test_rules.py"]
    assert result.usage["calls"] == 3
    # PHI never reached the model
    sent = json.dumps(script.requests)
    assert "UHC123456789" not in sent and "1970-04-12" not in sent
    assert result.redactions == {"MEMBER_ID": 1, "DOB": 1}


async def test_test_that_does_not_reproduce_the_bug_is_sent_back(repo: Path, tmp_path: Path, make_llm) -> None:  # type: ignore[no-untyped-def]
    plant_bug(repo)
    weak = FIX.replace(
        'coverage_end="2026-03-31", served="2026-03-31"', 'coverage_end="2026-03-31", served="2026-03-30"'
    )
    no_op = """tests/test_rules.py
<<<<<<< SEARCH
    assert run(coverage_end="2026-03-31", served="2026-03-30").outcome is Outcome.APPROVED
=======
    assert run(coverage_end="2026-03-31", served="2026-03-31").outcome is Outcome.APPROVED
>>>>>>> REPLACE
SUMMARY: test now uses the last day."""
    llm, script = make_llm([PLAN, weak, no_op, REVIEW_OK])
    result = await Pipeline(Workspace(repo), llm, tmp_path / "scratch").run(ISSUE)
    assert result.status == "ready", result.reason
    assert result.repairs == 1
    assert "do not reproduce" in script.requests[2]["messages"][1]["content"]


async def test_protected_path_hands_back(repo: Path, tmp_path: Path, make_llm) -> None:  # type: ignore[no-untyped-def]
    plan = json.dumps({"kind": "bug", "clear": True, "files_to_read": ["src/priorauth/phi.py"],
                       "files_to_change": ["src/priorauth/phi.py"], "plan": "Widen the phone regex.", "test_plan": "x"})  # fmt: skip
    llm, _ = make_llm([plan])
    result = await Pipeline(Workspace(repo), llm, tmp_path / "s").run(Issue(3, "Phones with dots leak", "..."))
    assert result.status == "needs_human"
    assert "protected path" in result.reason


async def test_unclear_issue_asks_a_question(repo: Path, tmp_path: Path, make_llm) -> None:  # type: ignore[no-untyped-def]
    llm, _ = make_llm([json.dumps({"kind": "bug", "clear": False, "question": "Which endpoint is slow?"})])
    result = await Pipeline(Workspace(repo), llm, tmp_path / "s").run(Issue(4, "It's slow", "fix pls"))
    assert result.status == "needs_info"
    assert result.question == "Which endpoint is slow?"


async def test_repair_limit_hands_back(repo: Path, tmp_path: Path, make_llm) -> None:  # type: ignore[no-untyped-def]
    plant_bug(repo)
    bad = "src/priorauth/models.py\n<<<<<<< SEARCH\nnot in the file\n=======\nx\n>>>>>>> REPLACE\n"
    llm, _ = make_llm([PLAN, bad, bad, bad])
    result = await Pipeline(Workspace(repo), llm, tmp_path / "s", max_repairs=2).run(ISSUE)
    assert result.status == "needs_human"
    assert "after 2 repairs" in result.reason


async def test_skipping_a_test_is_blocked(repo: Path, tmp_path: Path, make_llm) -> None:  # type: ignore[no-untyped-def]
    feature = json.dumps({"kind": "refactor", "clear": True, "files_to_read": ["tests/test_rules.py"],
                          "files_to_change": ["tests/test_rules.py"], "plan": "p", "test_plan": "t"})  # fmt: skip
    skip = """tests/test_rules.py
<<<<<<< SEARCH
def test_quantity_above_limit_is_pended() -> None:
=======
@pytest.mark.skip(reason="flaky")
def test_quantity_above_limit_is_pended() -> None:
>>>>>>> REPLACE
tests/test_rules.py
<<<<<<< SEARCH
from conftest import HCPCS, make_bundle
=======
import pytest
from conftest import HCPCS, make_bundle
>>>>>>> REPLACE
SUMMARY: skip"""
    llm, _ = make_llm([feature, skip, REVIEW_OK])
    result = await Pipeline(Workspace(repo), llm, tmp_path / "s").run(Issue(5, "Tidy tests", "Clean up the tests"))
    assert result.status == "needs_human"
    assert "skipped test" in result.reason


async def test_quota_exhausted_defers(repo: Path, tmp_path: Path, make_llm) -> None:  # type: ignore[no-untyped-def]
    import httpx

    def daily(_: dict) -> httpx.Response:  # type: ignore[type-arg]
        return httpx.Response(429, text="Rate limit reached: tokens per day (TPD)", headers={"retry-after": "600"})

    llm, _ = make_llm([daily, daily])
    result = await Pipeline(Workspace(repo), llm, tmp_path / "s").run(ISSUE)
    assert result.status == "deferred"


async def test_revision_moves_the_test_and_still_proves_the_fix(repo: Path, tmp_path: Path, make_llm) -> None:  # type: ignore[no-untyped-def]
    """Revising a pull request: the fix is already committed on the branch, so fail-to-pass must compare against the
    base branch, and the reviewer's request to move the test into the existing file (deleting the one the pull
    request added) is allowed."""
    from conftest import git

    plant_bug(repo)
    base = git(repo, "rev-parse", "HEAD").strip()
    git(repo, "checkout", "-qb", "agent/issue-7-coverage")
    plant(repo, "src/priorauth/models.py", "day < self.end)", "day <= self.end)")
    added = repo / "tests" / "test_last_day.py"
    added.write_text("from priorauth.models import Outcome\nfrom test_rules import run\n\n\n"
                     "def test_last_day() -> None:\n"
                     '    assert run(coverage_end="2026-03-31", served="2026-03-31").outcome is Outcome.APPROVED\n')  # fmt: skip
    git(repo, "add", "-A")
    git(repo, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "agent PR")
    move = FIX.split("tests/test_rules.py", 1)[1].replace("SUMMARY: The coverage end date is now inclusive.", "")
    revision = "tests/test_rules.py" + move + "\nDELETE tests/test_last_day.py\nSUMMARY: Moved the test."
    plan = PLAN.replace('"files_to_change": [', '"files_to_change": ["tests/test_last_day.py", ')
    llm, _ = make_llm([plan, revision, REVIEW_OK])
    issue = Issue(7, ISSUE.title, ISSUE.body, feedback="Put the test in tests/test_rules.py; remove test_last_day.py.")
    result = await Pipeline(Workspace(repo), llm, tmp_path / "scratch", base_ref=base).run(issue)
    assert result.status == "ready", result.reason
    assert result.fail_to_pass == "pass"
    assert not added.exists()
