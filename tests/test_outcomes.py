"""Coding outcomes from the tool results the gateway already sees (decision 59): tests and builds after an edit, fix
loops, turns and tokens, and a correction in the next prompt; in Claude Code's, pi's (Chat Completions) and Codex CLI's
formats; only counts and flags stored; and cheap per request."""

import json
import time

import pytest
from test_learned_router import chat, features_rows, shadow_gw  # noqa: F401 (a fixture)

from meritorder import outcomes as oc
from meritorder.formats.responses import responses_to_chat
from meritorder.learned_jobs import failed, signals

PYTEST_FAIL = "....F\n=================== FAILURES ===================\n_ test_dates _\nE  assert 1 == 2\n========= 1 failed, 4 passed in 0.12s ========="
PYTEST_PASS = ".....\n============ 5 passed in 0.10s ============"


def claude_turn(calls: list[tuple[str, str, dict]], results: list[tuple[str, str, bool]]) -> list[dict]:
    """Claude Code: the answer's tool_use blocks, then a user message of tool_result blocks."""
    return [{"role": "assistant", "content": [{"type": "tool_use", "id": i, "name": n, "input": a} for i, n, a in calls]},
            {"role": "user", "content": [{"type": "tool_result", "tool_use_id": i, "content": [{"type": "text", "text": t}],
                                          "is_error": e} for i, t, e in results]}]


def chat_turn(calls: list[tuple[str, str, dict]], results: list[tuple[str, str]]) -> list[dict]:
    """pi and other Chat Completions agents: tool_calls, then tool messages."""
    return [{"role": "assistant", "content": None,
             "tool_calls": [{"id": i, "type": "function", "function": {"name": n, "arguments": json.dumps(a)}} for i, n, a in calls]},
            *({"role": "tool", "tool_call_id": i, "content": t} for i, t in results)]


def run(turns: list[list[dict]], first=None) -> dict:
    """A task's requests, one per turn, each carrying the history so far."""
    msgs = first or [{"role": "user", "content": "fix the failing date test"}]
    state = None
    for t in turns:
        since = len(msgs)
        msgs = msgs + t
        state, _ = oc.update(state, {"messages": msgs}, since, 1_000)
    return state


def test_claude_code_tests_after_an_edit_and_a_fix_loop():
    edit = ("e1", "Edit", {"file_path": "/repo/app/dates.py", "old_string": "a", "new_string": "b"})
    test = ("t1", "Bash", {"command": "python -m pytest tests/test_dates.py -q"})
    s = run([claude_turn([edit, test], [("e1", "ok", False), ("t1", PYTEST_FAIL, True)])] * 4)
    assert s["edits"] == 4 and s["tests"] == 4 and s["tests_failed"] == 4 and s["last_test"] == "fail"
    assert s["fix_loop"] == 3  # three edits to the same file, each right after a failed run
    assert s["turns"] == 4 and s["tokens"] == 4_000
    done = run([claude_turn([edit, test], [("e1", "ok", False), ("t1", PYTEST_FAIL, True)]),
                claude_turn([edit, test], [("e1", "ok", False), ("t1", PYTEST_PASS, False)])])
    assert done["last_test"] == "pass" and done["tests_failed"] == 1
    summary = oc.summary(s)
    assert "loops" not in summary and "dates" not in json.dumps(summary)  # no paths, hashed or not


def test_an_edit_after_the_last_run_means_nothing_is_known_about_the_code():
    edit = ("e", "Write", {"file_path": "a.py"})
    test = ("t", "Bash", {"command": "pytest"})
    s = run([claude_turn([test], [("t", PYTEST_PASS, False)]), claude_turn([edit], [("e", "ok", False)])])
    assert s["last_test"] is None and s["tests"] == 1


def test_pi_chat_completions_builds_and_exit_codes():
    edit = ("c1", "edit", {"path": "src/main.ts", "oldText": "x", "newText": "y"})
    build = ("c2", "bash", {"command": "npx tsc --noEmit"})
    s = run([chat_turn([edit, build], [("c1", "ok"), ("c2", "src/main.ts(3,7): error TS2322: Type 'string' is not assignable")])])
    assert s["builds"] == 1 and s["last_build"] == "fail"
    s = run([chat_turn([build], [("c2", "Command exited with code 0")])])
    assert s["last_build"] == "pass"
    jest = ("c3", "bash", {"command": "npm test"})
    s = run([chat_turn([jest], [("c3", "Tests:       2 failed, 10 passed, 12 total")])])
    assert s["last_test"] == "fail"


def test_codex_cli_responses_items_go_test_cargo_and_apply_patch():
    patch = "*** Begin Patch\n*** Update File: pkg/dates.go\n@@\n-a\n+b\n*** End Patch"
    items = [{"type": "message", "role": "user", "content": [{"type": "input_text", "text": "make the tests pass"}]},
             {"type": "custom_tool_call", "call_id": "p1", "name": "apply_patch", "input": patch},
             {"type": "custom_tool_call_output", "call_id": "p1", "output": "Success. Updated the following files:\nM pkg/dates.go"},
             {"type": "function_call", "call_id": "s1", "name": "shell", "arguments": json.dumps({"command": ["bash", "-lc", "go test ./..."]})},
             {"type": "function_call_output", "call_id": "s1",
              "output": json.dumps({"output": "--- FAIL: TestParse (0.00s)\nFAIL\tpkg\t0.01s", "metadata": {"exit_code": 1}})}]
    body = responses_to_chat({"model": "auto", "input": items})
    s, changed = oc.update(None, body, 1, 500)
    assert changed and s["edits"] == 1 and s["last_test"] == "fail"
    cargo = [{"type": "function_call", "call_id": "s2", "name": "exec_command", "arguments": json.dumps({"cmd": "cargo test"})},
             {"type": "function_call_output", "call_id": "s2", "output": "test result: ok. 12 passed; 0 failed\nExit code: 0"}]
    s, _ = oc.update(s, responses_to_chat({"model": "auto", "input": items + cargo}), 1 + 4, 500)
    assert s["last_test"] == "pass" and s["tests"] == 2


# rtk (github.com/rtk-ai/rtk) condenses the output of the agent's commands: made-up results in its formats.
RTK = [
    ("npx vitest run", "PASS (12) FAIL (0)\n\nTime: 340ms", "pass"),
    ("npx jest", "PASS (10) FAIL (2)\n\n1. adds up\n   expected 3 to be 4\n\nTime: 340ms\n[full output: rtk recall 3f9a1c]", "fail"),
    ("npx vitest run", "PASS (3) FAIL (0)\n\n1. /repo/tests/a.test.js\n   Cannot find module '../src/b.js'", "fail"),  # a file didn't load
    ("npx vitest run", "PASS (0) FAIL (0)", None),
    ("npx vitest run", "[ok]3 [x]0 [skip]0 (10ms)", "pass"),
    ("npx vitest run", "[ok]3 [x]1 [skip]0 (10ms)", "fail"),
    ("pytest -q", "Pytest: 42 passed in 1.20s", "pass"),
    ("pytest -q", "Pytest: 40 passed, 0 failed, 2 skipped in 1.20s", "pass"),
    ("pytest -q", "Pytest: 40 passed, 2 failed in 1.20s\n\nFailures:\n1. [FAIL] test_total\n     E   assert 41 == 42", "fail"),
    ("go test ./...", "Go test: 9 passed in 3 packages", "pass"),
    ("go test ./...", "Go test: 8 passed, 1 failed in 3 packages\n\ndates [FAIL]", "fail"),
    ("cargo test", "cargo test: 31 passed (2 suites, 0.40s)", "pass"),
    ("cargo test", "FAILURES (1):\n1. ---- dates::leap stdout ----\n\ntest result: FAILED. 4 passed; 1 failed; 0 ignored", "fail"),
    ("cargo nextest run", "cargo nextest: 3 passed, 1 timed out (0.4s)", "fail"),
    ("bundle exec rspec", "\u2713 RSpec: 8 passed (0.31s)", "pass"),
    ("bundle exec rspec", "RSpec: 8 passed, 2 failed (0.31s)", "fail"),
    ("vendor/bin/phpunit", "PHPUnit: ok", "pass"),
    ("vendor/bin/phpunit", "PHPUnit: 5 tests, 9 assertions, 1 failures", "fail"),
    ("ctest", "ctest: 10/10 passed", "pass"),
    ("dotnet test", "ok dotnet test: 5 tests passed, 0 warnings in 1 projects (1.2s)", "pass"),
    ("dotnet test", "fail dotnet test: 4 passed, 1 failed, 0 skipped, 0 warnings in 1 projects (1.2s)", "fail"),
    ("go build ./...", "Go build: Success", "pass"),
    ("go build ./...", "Go build: failed (exit 1)\n1. ld: symbol not found", "fail"),
    ("go vet ./...", "Go vet: 3 issues\n1. a.go:3:4: unreachable code", "fail"),
    ("cargo build", "cargo build (12 crates compiled)\nFinished `dev` profile in 3.1s", "pass"),
    ("cargo build", "cargo build: failed (exit 101)", "fail"),
    ("cargo check", "cargo check: 0 errors, 2 warnings (12 crates)", None),
    ("npx tsc --noEmit", "TypeScript: No errors found", "pass"),
    ("npx tsc --noEmit", "TypeScript: 7 errors in 3 files\nTop codes: TS2304 (5x), TS2345 (2x)", "fail"),
    ("mypy src", "mypy: No issues found", "pass"),
    ("ruff check .", "Ruff: No issues found", "pass"),
    ("ruff check .", "Ruff: 4 issues in 2 files (1 fixable)", "fail"),
    ("npx eslint src", "ESLint: 0 errors, 5 warnings in 2 files", None),
]


@pytest.mark.parametrize("command, output, result", RTK)
def test_rtks_condensed_results_are_read(command, output, result):
    # Claude Code, Codex and pi send the command as the model wrote it, though rtk's hook ran `rtk <command>`.
    kind = "build" if any(w in command for w in ("build", "vet", "check", "tsc", "mypy", "eslint")) else "test"
    s = run([chat_turn([("c", "bash", {"command": command})], [("c", output)])])
    assert s[f"last_{kind}"] == result and s[f"{kind}s"] == (result is not None)


def test_rtks_summary_comes_first_so_a_long_result_is_read_from_both_ends():
    failures = "\n".join(f"{i}. case {i}\n   " + "expected true to be false, " * 40 for i in range(1, 6))
    prefix = "Chunk ID: ab12\nWall time: 2.1 seconds\nOutput:\n"  # as a harness may put before it
    for head, result in (("PASS (10) FAIL (5)", "fail"), ("PASS (3) FAIL (0)", "fail")):
        long = f"{prefix}{head}\n\n{failures}\n[full output: rtk recall 3f9a1c]"
        assert len(long) > oc.TAIL
        s = run([chat_turn([("c", "bash", {"command": "npx vitest run"})], [("c", long)])])
        assert s["last_test"] == result
        blocks = [{"role": "assistant", "content": [{"type": "tool_use", "id": "c", "name": "Bash", "input": {"command": "npx vitest run"}}]},
                  {"role": "user", "content": [{"type": "tool_result", "tool_use_id": "c", "content": [{"type": "text", "text": long}]}]}]
        assert run([blocks])["last_test"] == result
    # Only rtk's summary is read from the start: other output is judged by its end, as before.
    other = "1 failed in the first try\n" + "log line\n" * 1000 + "5 passed"
    assert run([chat_turn([("c", "bash", {"command": "pytest"})], [("c", other)])])["last_test"] == "pass"


def test_an_exit_code_beats_rtks_clean_summary():
    clean = "mypy: No issues found"
    assert oc.verdict(clean, None) is True and oc.verdict(clean, True) is False
    assert oc.verdict(f"Exit code: 1\n{clean}", None) is False


@pytest.mark.parametrize("command, kind", [
    ("rtk pytest -q", "test"), ("rtk cargo test", "test"), ("CI=1 rtk go test ./...", "test"), ("cd app && rtk vitest", "test"),
    ("rtk test ./run.sh", "test"), ("rtk tsc", "build"), ("rtk lint src", "build"), ("rtk cargo clippy", "build"),
    ("rtk recall 3f9a1c", None), ("rtk git status", None), ("rtk gain", None)])
def test_commands_the_model_ran_through_rtk_itself(command, kind):
    s = run([chat_turn([("c", "bash", {"command": command})], [("c", "Exit code: 1")])])
    assert (s["tests"], s["builds"]) == (kind == "test", kind == "build")


def test_other_commands_and_unknown_results_say_nothing():
    grep = ("g", "Bash", {"command": "grep -rn foo src"})
    test = ("t", "Bash", {"command": "pytest"})
    s, changed = oc.update(None, {"messages": [{"role": "user", "content": "x"},
                                               *claude_turn([grep, test], [("g", "", True), ("t", "collected 0 items", False)])]}, 1, 0)
    assert s["tests"] == 1 and s["last_test"] == "pass"  # pytest without a summary: the harness's error flag decides
    s, changed = oc.update(None, {"messages": [{"role": "user", "content": "x"}, *chat_turn([test], [("t", "running...")])]}, 1, 0)
    assert s["tests"] == 0 and not changed  # nothing to go on


@pytest.mark.parametrize(("text", "rule"), [("that's wrong, the date is UTC", "wrong"), ("undo that please", "undo"),
                                            ("revert the last change", "revert"), ("you broke the build", "broke"),
                                            ("it's still failing", "not working"), ("not what I asked for", "not asked"),
                                            ("great, now add time zones", None)])
def test_corrections_in_the_next_prompt_are_kept_as_a_rule_name(text, rule):
    assert oc.correction({"messages": [{"role": "user", "content": [{"type": "text", "text": text}]}]}) == rule


def test_the_signals_and_their_weights():
    base = {"request_id": "r", "status": 200}
    assert failed(signals({**base, "coding": {"correction": "wrong"}}, set())) == pytest.approx(0.7)
    assert failed(signals({**base, "coding": {"last_test": "fail"}}, set())) == pytest.approx(0.5)
    green = {"last_test": "pass", "last_build": "fail", "fix_loop": 4}
    assert failed(signals({**base, "coding": green}, set())) == 0  # passing tests at the end outweigh the way there
    assert failed(signals({**base, "coding": {"last_build": "fail", "fix_loop": 3}}, set())) == pytest.approx(1 - 0.6 * 0.7)


def test_reading_a_long_agent_turn_is_cheap():
    """docs/07's load numbers: a gateway's own work per request is a few milliseconds. This adds tens of microseconds."""
    edit = ("e", "Edit", {"file_path": "a.py", "old_string": "x" * 5_000, "new_string": "y" * 5_000})
    test = ("t", "Bash", {"command": "pytest -q"})
    history = [{"role": "user", "content": "x" * 200_000}] + claude_turn([edit], [("e", "ok", False)]) * 50
    turn = claude_turn([edit, test], [("e", "ok", False), ("t", ("log line\n" * 5_000) + PYTEST_FAIL, True)])
    body = {"messages": history + turn}
    since = len(history)
    n = 2_000
    t0 = time.perf_counter()
    for _ in range(n):
        oc.update(None, body, since, 1)
    per = (time.perf_counter() - t0) / n
    assert per < 0.001  # well under a millisecond (about 20 microseconds on a laptop)


async def test_the_gateway_records_coding_outcomes_on_the_tasks_row(shadow_gw):  # noqa: F811
    gw, client = shadow_gw
    sid = {"x-session-id": "code-1"}
    msgs = [{"role": "user", "content": "fix the failing date test in app.py"}]
    assert (await chat(client, "", sid, messages=msgs)).status_code == 200
    edit = ("c1", "edit", {"path": "app.py"})
    test = ("c2", "bash", {"command": "pytest -q"})
    msgs = msgs + chat_turn([edit, test], [("c1", "ok"), ("c2", PYTEST_FAIL)])
    assert (await chat(client, "", sid, messages=msgs)).status_code == 200
    rows = await features_rows(gw)
    assert len(rows) == 1 and rows[0]["coding"]["last_test"] == "fail" and rows[0]["coding"]["turns"] == 1
    msgs = msgs + [{"role": "assistant", "content": "done"}, {"role": "user", "content": "that's wrong, revert it"}]
    assert (await chat(client, "", sid, messages=msgs)).status_code == 200
    rows = await features_rows(gw)
    assert rows[0]["coding"]["correction"] == "wrong" and rows[0]["coding"]["tokens"] > 0
    assert "pytest" not in json.dumps(rows[0]["coding"]) and "app.py" not in json.dumps(rows[0]["coding"])
    assert "meritorder_outcome_seconds_bucket" in (await client.get("/metrics")).text
