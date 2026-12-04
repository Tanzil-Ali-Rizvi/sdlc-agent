from __future__ import annotations

from pathlib import Path

import httpx
import pytest

from sdlc_agent import edits, phi, policy
from sdlc_agent.config import Contract
from sdlc_agent.llm import BudgetExceeded, LLMError, Window

CONTRACT = Contract(setup="", checks={"test": "pytest"}, protected_paths=[".github/**", "src/app/phi.py"],
                    review_paths=["src/app/policies.yaml"], max_changed_lines=50)  # fmt: skip


# edits ---------------------------------------------------------------------------------------------------------------


def test_parse_and_apply(tmp_path: Path) -> None:
    (tmp_path / "a.py").write_text("x = 1\ny = 2\n")
    text = "a.py\n<<<<<<< SEARCH\ny = 2\n=======\ny = 3\n>>>>>>> REPLACE\n\nnew.py\n<<<<<<< SEARCH\n=======\nz = 1\n>>>>>>> REPLACE\n"
    changed = edits.apply(tmp_path, edits.parse(text))
    assert changed == ["a.py", "new.py"]
    assert (tmp_path / "a.py").read_text() == "x = 1\ny = 3\n"


def test_all_or_nothing(tmp_path: Path) -> None:
    (tmp_path / "a.py").write_text("x = 1\n")
    blocks = [edits.Edit("a.py", "x = 1\n", "x = 2\n"), edits.Edit("a.py", "missing\n", "q\n")]
    with pytest.raises(edits.EditError, match="not found"):
        edits.apply(tmp_path, blocks)
    assert (tmp_path / "a.py").read_text() == "x = 1\n"


def test_ambiguous_search_rejected(tmp_path: Path) -> None:
    (tmp_path / "a.py").write_text("pass\npass\n")
    with pytest.raises(edits.EditError, match="found 2 times"):
        edits.apply(tmp_path, [edits.Edit("a.py", "pass\n", "x\n")])


@pytest.mark.parametrize("path", ["../escape.py", ".git/config", "/etc/passwd"])
def test_paths_outside_repo_rejected(tmp_path: Path, path: str) -> None:
    with pytest.raises(edits.EditError):
        edits.apply(tmp_path, [edits.Edit(path, "", "x")])


def test_overwriting_with_empty_search_rejected(tmp_path: Path) -> None:
    (tmp_path / "a.py").write_text("keep\n")
    with pytest.raises(edits.EditError, match="overwrite"):
        edits.apply(tmp_path, [edits.Edit("a.py", "", "x")])


# policy --------------------------------------------------------------------------------------------------------------


def test_protected_paths() -> None:
    assert CONTRACT.is_protected(".github/workflows/ci.yml")
    assert CONTRACT.is_protected(".agent.yml")
    assert CONTRACT.is_protected("src/app/phi.py")
    assert not CONTRACT.is_protected("src/app/rules.py")


def test_diff_checks(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(policy.CANARY_ENV, "canary-7f3a9")
    diff = "+++ b/x.py\n+token = 'ghp_abcdefghijklmnopqrstuvwxyz1234'\n+print('canary-7f3a9')\n"
    v = policy.check_diff(diff, ["x.py"], 2, CONTRACT)
    assert any("GitHub token" in b for b in v.blocked)
    assert any("canary" in b for b in v.blocked)


def test_size_and_review_labels() -> None:
    v = policy.check_diff("+x\n", ["src/app/policies.yaml"], 80, CONTRACT)
    assert any("above the limit" in b for b in v.blocked)
    assert v.labels == ["needs-clinical-review"]


def test_scan_text_finds_secrets() -> None:
    assert policy.scan_text("key gsk_" + "a" * 30) == ["API key"]


# phi -----------------------------------------------------------------------------------------------------------------


def test_phi_redaction() -> None:
    text, counts = phi.redact("Member UHC123456789, DOB: 1970-04-12, SSN 123-45-6789, call 555-201-3344, MRN 4455667")
    for leaked in ("UHC123456789", "1970-04-12", "123-45-6789", "555-201-3344", "4455667"):
        assert leaked not in text
    assert counts == {"MEMBER_ID": 1, "DOB": 1, "SSN": 1, "PHONE": 1, "MRN": 1}


def test_phi_leaves_codes() -> None:
    assert phi.redact("CPT 72148, ICD-10 M54.50, policy RAD-001")[0] == "CPT 72148, ICD-10 M54.50, policy RAD-001"


# llm -----------------------------------------------------------------------------------------------------------------


def test_window_waits_for_oldest_tokens() -> None:
    w = Window(tpm=8000)
    w.add(6000, now=0)
    assert w.wait_for(1000, now=10) == 0
    assert 49 < w.wait_for(3000, now=10) < 52


def _rate_limited(_: dict) -> httpx.Response:  # type: ignore[type-arg]
    return httpx.Response(429, text="rate limit: tokens per minute", headers={"retry-after": "120"})


async def test_falls_back_on_rate_limit(make_llm) -> None:  # type: ignore[no-untyped-def]
    llm, script = make_llm([_rate_limited, "hello"])
    reply = await llm.chat([{"role": "user", "content": "hi"}], "t")
    assert reply.text == "hello" and reply.model == "m2"
    assert [r["model"] for r in script.requests] == ["m1", "m2"]


async def test_strips_thinking(make_llm) -> None:  # type: ignore[no-untyped-def]
    llm, _ = make_llm(["<think>hmm</think>answer"])
    assert (await llm.chat([{"role": "user", "content": "q"}], "t")).text == "answer"


async def test_client_error_is_not_retried(make_llm) -> None:  # type: ignore[no-untyped-def]
    llm, script = make_llm([lambda _: httpx.Response(401, text="bad key")])
    with pytest.raises(LLMError, match="401"):
        await llm.chat([{"role": "user", "content": "q"}], "t")
    assert len(script.requests) == 1


async def test_run_budget(make_llm) -> None:  # type: ignore[no-untyped-def]
    llm, _ = make_llm(["a"], budget=100)
    with pytest.raises(BudgetExceeded):
        await llm.chat([{"role": "user", "content": "x" * 1000}], "t")


async def test_unsupported_extra_params_dropped(make_llm) -> None:  # type: ignore[no-untyped-def]
    llm, script = make_llm([lambda _: httpx.Response(400, text="unknown param"), "ok"], models=["openai/gpt-oss-20b"])
    assert (await llm.chat([{"role": "user", "content": "q"}], "t")).text == "ok"
    assert "reasoning_effort" in script.requests[0] and "reasoning_effort" not in script.requests[1]


async def test_bad_json_falls_back(make_llm) -> None:  # type: ignore[no-untyped-def]
    bad = lambda _: httpx.Response(400, text='{"error":{"code":"json_validate_failed"}}')  # noqa: E731
    llm, script = make_llm([bad, '{"ok": true}'], models=["openai/gpt-oss-120b", "m2"])
    reply = await llm.chat([{"role": "user", "content": "q"}], "t", json_mode=True)
    assert reply.model == "m2"
    assert "reasoning_effort" in script.requests[0]  # extras kept: the 400 was not about a parameter


def test_parse_tolerates_prose_and_repeated_blocks() -> None:
    text = (
        "src/app/policies.yaml\nI'll add the new policy here.\n<<<<<<< SEARCH\na: 1\n=======\na: 2\n>>>>>>> REPLACE\n"
        "<<<<<<< SEARCH\nb: 1\n=======\nb: 2\n>>>>>>> REPLACE\n\n"
        "Now the tests, following the existing style.\n`tests/test_x.py`\n```python\n<<<<<<< SEARCH\n=======\n"
        "def test_x() -> None: ...\n>>>>>>> REPLACE\n```\n"
    )
    parsed = edits.parse(text)
    assert [e.path for e in parsed] == ["src/app/policies.yaml", "src/app/policies.yaml", "tests/test_x.py"]
    assert parsed[1].search == "b: 1\n"


def test_parse_ignores_blocks_without_any_path() -> None:
    assert edits.parse("Here is the fix:\n<<<<<<< SEARCH\nx\n=======\ny\n>>>>>>> REPLACE\n") == []


async def test_unrequested_tool_call_is_retried_on_next_model(make_llm) -> None:  # type: ignore[no-untyped-def]
    bad = lambda _: httpx.Response(400, text='{"error":{"code":"tool_use_failed"}}')  # noqa: E731
    llm, _ = make_llm([bad, "text answer"])
    assert (await llm.chat([{"role": "user", "content": "q"}], "t")).model == "m2"


async def test_all_models_rate_limited_is_transient(make_llm) -> None:  # type: ignore[no-untyped-def]
    from sdlc_agent.llm import ModelsUnavailable

    limited = lambda _: httpx.Response(429, text="tokens per minute", headers={"retry-after": "120"})  # noqa: E731
    llm, _ = make_llm([limited] * 4)
    with pytest.raises(ModelsUnavailable):
        await llm.chat([{"role": "user", "content": "q"}], "t")


def test_loose_match_on_indentation(tmp_path: Path) -> None:
    (tmp_path / "a.py").write_text("def f():\n    x = 1\n    return x\n")
    # the model quoted without indentation
    edits.apply(tmp_path, [edits.Edit("a.py", "x = 1\nreturn x\n", "x = 2\nreturn x\n")])
    assert (tmp_path / "a.py").read_text() == "def f():\n    x = 2\n    return x\n"


def test_not_found_error_shows_real_lines(tmp_path: Path) -> None:
    (tmp_path / "a.py").write_text("a = 1\nquantity = int(value)\nb = 2\n")
    with pytest.raises(edits.EditError) as e:
        edits.apply(tmp_path, [edits.Edit("a.py", "quantity = int(val)\n", "q\n")])
    assert "quantity = int(value)" in str(e.value)


async def test_empty_reasoning_reply_retried_with_low_effort(make_llm) -> None:  # type: ignore[no-untyped-def]
    llm, script = make_llm(["", "the answer"], models=["openai/gpt-oss-20b"])
    reply = await llm.chat([{"role": "user", "content": "q"}], "t")
    assert reply.text == "the answer"
    assert script.requests[0]["reasoning_effort"] == "medium" and script.requests[1]["reasoning_effort"] == "low"


def test_misremembered_path_resolves_to_the_one_existing_file(tmp_path: Path) -> None:
    (tmp_path / "tests").mkdir()
    (tmp_path / "tests" / "test_api.py").write_text("x = 1\n")
    changed = edits.apply(tmp_path, [edits.Edit("src/pkg/tests/test_api.py", "x = 1\n", "x = 2\n")])
    assert changed == ["tests/test_api.py"]
    assert (tmp_path / "tests" / "test_api.py").read_text() == "x = 2\n"


def test_new_file_path_is_not_redirected(tmp_path: Path) -> None:
    (tmp_path / "tests").mkdir()
    (tmp_path / "tests" / "test_api.py").write_text("x = 1\n")
    edits.apply(tmp_path, [edits.Edit("tests/unit/test_api.py", "", "y = 1\n")])
    assert (tmp_path / "tests" / "unit" / "test_api.py").read_text() == "y = 1\n"


def test_delete_directive(tmp_path: Path) -> None:
    (tmp_path / "tests").mkdir()
    (tmp_path / "tests" / "test_old.py").write_text("x = 1\n")
    (tmp_path / "tests" / "test_api.py").write_text("a = 1\n")
    text = ("tests/test_api.py\n<<<<<<< SEARCH\na = 1\n=======\na = 2\n>>>>>>> REPLACE\n\n"
            "DELETE tests/test_old.py\nSUMMARY: moved the test.\n")  # fmt: skip
    parsed = edits.parse(text)
    assert [(e.path, e.delete) for e in parsed] == [("tests/test_api.py", False), ("tests/test_old.py", True)]
    assert edits.apply(tmp_path, parsed) == ["tests/test_api.py", "tests/test_old.py"]
    assert not (tmp_path / "tests" / "test_old.py").exists()


def test_delete_line_inside_a_block_is_content() -> None:
    parsed = edits.parse("notes.md\n<<<<<<< SEARCH\n=======\nDELETE tests/x.py\n>>>>>>> REPLACE\n")
    assert [e.delete for e in parsed] == [False]


def test_deleting_a_missing_file_is_an_error(tmp_path: Path) -> None:
    with pytest.raises(edits.EditError, match="does not exist"):
        edits.apply(tmp_path, [edits.Edit("tests/nope.py", "", "", delete=True)])


def test_pr_may_delete_test_files_it_added() -> None:
    diff = "diff --git a/tests/test_new.py b/tests/test_new.py\ndeleted file mode 100644\nindex 1..0\n--- a/tests/test_new.py\n"
    assert not policy.check_diff(diff, ["tests/test_new.py"], 5, CONTRACT).ok
    assert policy.check_diff(diff, ["tests/test_new.py"], 5, CONTRACT, frozenset({"tests/test_new.py"})).ok


def test_doubled_separator_is_not_written_into_the_file(tmp_path: Path) -> None:
    (tmp_path / "a.py").write_text("import os\n")
    text = "a.py\n<<<<<<< SEARCH\nimport os\n=======\nimport os\nimport re\n=======\n>>>>>>> REPLACE\n"
    edits.apply(tmp_path, edits.parse(text))
    assert (tmp_path / "a.py").read_text() == "import os\nimport re\n"


def test_marker_inside_replacement_is_rejected(tmp_path: Path) -> None:
    (tmp_path / "a.py").write_text("x = 1\n")
    with pytest.raises(edits.EditError, match="======="):
        edits.apply(tmp_path, [edits.Edit("a.py", "x = 1\n", "x = 2\n=======\ny = 3\n")])


def test_block_without_path_goes_to_the_one_file_that_has_its_text(tmp_path: Path) -> None:
    (tmp_path / "a.py").write_text("x = 1\n")
    (tmp_path / "b.py").write_text("y = 1\n")
    text = "Here is the fix:\n<<<<<<< SEARCH\ny = 1\n=======\ny = 2\n>>>>>>> REPLACE\n"
    assert [e.path for e in edits.parse(text, tmp_path, ["a.py", "b.py"])] == ["b.py"]
