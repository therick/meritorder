"""Rules for the output of test runners, compilers and linters (commands.py, decision 117)."""

import json
import random
import re
import time

import pytest
from conftest import auth, last_row

from meritorder.commands import RAW, kind_of, shorten
from meritorder.compression import CompressionConfig, compress_tool_results

CFG = CompressionConfig(enabled=True, commands=True)


@pytest.mark.parametrize("command", [
    "pytest -v", "python3 -m pytest tests/ -q", "uv run pytest -x", "CI=1 FOO=bar npx vitest run", "cd app && npm test", "npm run test:unit",
    "go test ./... 2>&1 | tail -50", "cargo +nightly test", "cargo clippy --all", "timeout 60 yarn lint", "./gradlew test", "make", "make -j8 test",
    "source .venv/bin/activate && ruff check . && mypy src", ".venv/bin/pytest -v", "/repo/node_modules/.bin/tsc --noEmit",
    "npx --yes tsc -p . 2>/dev/null", "pytest -v \\\n  tests/a.py", "tsc | tee out.txt", "pytest; echo done", "cd a\nnpm run build", "rtk bypass pytest -v"])
def test_known_commands(command):
    assert kind_of(command) == "known"


@pytest.mark.parametrize("command", [
    "", "ls", "cat pytest.log", "grep -rn pytest .", "git commit -m 'fix pytest'", "pytest -v | grep PASSED", "pytest && cat notes.txt", "make deploy",
    "npm run start", "timeline x", "envoy pytest", "cargo run", "go run .", "npm install", "mytsc", "tscx", "pytest -k 'a|b'", "cat <<EOF > x\npytest\nEOF", "cd x", "echo pytest",
    "bash -c 'pytest'", "$(pytest)", "rtk pytest -v", "cd x && rtk cargo test", "pytest " + "x" * 5000])
def test_other_commands_are_left_alone(command):
    assert kind_of(command) is None


@pytest.mark.parametrize("command", [f"{RAW} pytest -v", f"cd a && {RAW} npm test", f"{RAW} ls"])
def test_an_agent_can_ask_for_the_output_as_it_is(command):
    assert kind_of(command) == "raw"


RUNNERS = {  # (a line for a passing test, a failure among them)
    "pytest": ("tests/test_a.py::test_{i}[a b] PASSED        [ {i}%]", "tests/test_a.py::test_x FAILED        [ 50%]"),
    "pytest -q": ("tests/test_{i}.py ......s.. [ 10%]", "tests/test_x.py ..F... [ 50%]"),
    "xdist": ("[gw1] [ 10%] PASSED tests/test_a.py::test_{i}", "[gw0] [ 50%] FAILED tests/test_a.py::test_x"),
    "unittest": ("test_{i} (tests.A.test_{i}) ... ok", "test_x (tests.A.test_x) ... FAIL"),
    "cargo": ("test tests::case_{i} ... ok", "test tests::x ... FAILED"),
    "go": ("--- PASS: TestCase{i} (0.00s)", "--- FAIL: TestX (0.00s)"),
    "vitest": ("   \u2713 adds {i} (3 ms)", "   \u2717 adds x (3 ms)"),
    "tap": ("ok {i} - adds", "not ok 50 - adds"),
    "ctest": (" {i}/99 Test  #{i}: case ......   Passed    0.01 sec", " 50/99 Test #50: case ......***Failed    0.01 sec"),
    "dotnet": ("  Passed App.Case{i} [2 ms]", "  Failed App.CaseX [2 ms]"),
}


@pytest.mark.parametrize("name", RUNNERS)
def test_passing_tests_become_a_count_and_failures_stay(name):
    ok, bad = RUNNERS[name]
    passing = [ok.replace("{i}", str(i)) for i in range(10, 50)]
    text = "\n".join(["collected 80 items", *passing, bad, "  assert 41 == 42", *passing, "1 failed, 80 passed"])
    assert shorten(text).split("\n") == [
        "collected 80 items", "[40 lines of passing or skipped tests omitted by Merit Order; MERITORDER_RAW=1 before the command keeps them]", bad,
        "  assert 41 == 42", "[40 lines of passing or skipped tests omitted by Merit Order]", "1 failed, 80 passed"]
    assert shorten("\n".join([*passing[:2], bad])) == "\n".join([*passing[:2], bad])  # two lines aren't worth a note


def test_go_output_keeps_the_name_of_the_test_a_message_is_from():
    text = "\n".join([*(f"=== RUN   TestA{i}\n--- PASS: TestA{i} (0.00s)" for i in range(5)), "=== RUN   TestB", "    b_test.go:5: got 41", "--- FAIL: TestB (0.00s)"])
    assert shorten(text).split("\n")[1:] == ["=== RUN   TestB", "    b_test.go:5: got 41", "--- FAIL: TestB (0.00s)"]


def test_the_same_message_in_many_places_lists_every_place():
    ts = [f"src/{f}.ts({i},5): error TS2304: Cannot find name 'foo'." for f in "ab" for i in range(1, 4)]
    assert shorten("\n".join([*ts, "src/a.ts(9,1): error TS1005: ';' expected.", "", "Found 7 errors."])) == (
        "error TS2304: Cannot find name 'foo'. [6 places: src/a.ts:1:5, 2:5, 3:5; src/b.ts:1:5, 2:5, 3:5]\n"
        "src/a.ts(9,1): error TS1005: ';' expected.\n\nFound 7 errors.")
    eslint = "/app/a.js\n" + "\n".join(f"  {i}:5  error  'x' is not defined  no-undef" for i in range(1, 5))
    assert shorten(eslint) == "/app/a.js\n  error  'x' is not defined  no-undef [4 places: 1:5, 2:5, 3:5, 4:5]"


def test_no_diagnostic_is_ever_lost():
    rand = random.Random(7)
    for _ in range(300):
        want = [(rand.choice(["a.py", "b/c.py"]), rand.randint(1, 99), rand.randint(1, 9), rand.choice(["error: x", "note: y [z]", "E501 long"]))
                for _ in range(rand.randint(3, 40))]
        got = []
        for line in shorten("\n".join(f"{f}:{a}:{b}: {m}" for f, a, b, m in want)).split("\n"):
            if m := re.fullmatch(r"(.*) \[(\d+) places: (.*)\]", line):
                places = [(f, *map(int, at.split(":")), m[1]) for f, ats in (x.split(":", 1) for x in m[3].split("; ")) for at in ats.split(", ")]
                assert len(places) == int(m[2])
                got += places
            else:
                f, a, b, msg = line.split(":", 3)
                got.append((f, int(a), int(b), msg[1:]))
        assert sorted(got) == sorted(want)


@pytest.mark.parametrize("line", ["a::" * 300 + " PASSED", "test " + "... " * 240, "x (a)" + " ..." * 240, "a" * 990 + ":1", " " * 999, "1/1 Test #1: " + "Passed " * 140,
                                  "[INFO] Downloading from " + "a " * 400, "Compiling a v1" + " (" * 400])
def test_hostile_lines_are_fast(line):
    t0 = time.perf_counter()
    shorten("\n".join([line] * 400))
    assert time.perf_counter() - t0 < 0.5


@pytest.mark.parametrize("command", ["cd " + "a " * 1990, "A=1 " * 990, "uv run " * 560, "a && " * 790, "pytest | tail" + " -n" * 1300, "npx " + "--a " * 990])
def test_hostile_commands_are_fast(command):
    t0 = time.perf_counter()
    kind_of(command)
    assert time.perf_counter() - t0 < 0.2


def test_what_rtk_printed_loses_nothing():
    """rtk (docs/guides/connect-your-tools.md) shortened these already; its hooks run `rtk cargo test` for `cargo test`."""
    out = "\n".join(["cargo test: 262 passed, 1 failed (3 suites, 1.2s)", "FAILURES:", "1. tests::case_x", "   src/lib.rs:63:24", "   left: 41",
                     "[+12 hidden: rtk recall a1b2c3]", "[full output: rtk recall a1b2c3]"])
    assert shorten(out) == out
    hidden = [f"src/a{i}.rs (3 errors)" for i in range(3000)]
    hidden.insert(1500, "  [see remaining: tail -n +11 ~/.local/share/rtk/tee/1.log]")
    for call in ("cargo build", "rtk cargo build"):  # a cut keeps the way to the rest
        assert "[see remaining: tail -n +11 ~/.local/share/rtk/tee/1.log]" in sent(conversation("anthropic", "Bash", {"command": call}, "\n".join(hidden)))


OUTPUT = "\n".join([*(f"tests/test_a.py::test_{i} PASSED" for i in range(60)), "tests/test_a.py::test_x FAILED", "1 failed, 60 passed"])


def conversation(fmt: str, tool: str, args, text: str = OUTPUT) -> dict:
    if fmt == "openai":
        return {"messages": [{"role": "user", "content": "run the tests"},
                             {"role": "assistant", "tool_calls": [{"id": "c1", "type": "function", "function": {"name": tool, "arguments": json.dumps(args)}}]},
                             {"role": "tool", "tool_call_id": "c1", "content": text}]}
    return {"messages": [{"role": "user", "content": "run the tests"}, {"role": "assistant", "content": [{"type": "tool_use", "id": "c1", "name": tool, "input": args}]},
                         {"role": "user", "content": [{"type": "tool_result", "tool_use_id": "c1", "content": text}]}]}


def sent(body: dict, cfg: CompressionConfig = CFG) -> str:
    m = compress_tool_results(body, "openai" if body["messages"][2]["role"] == "tool" else "anthropic", cfg)[0]["messages"][2]
    return m["content"] if m["role"] == "tool" else m["content"][0]["content"]


@pytest.mark.parametrize("fmt, tool, args", [
    ("anthropic", "Bash", {"command": "pytest -v", "description": "Run tests"}),  # Claude Code
    ("openai", "shell", {"command": ["bash", "-lc", "pytest -v"]}), ("openai", "exec_command", {"cmd": "pytest -v"}),  # Codex
    ("openai", "shell", {"command": ["pytest", "-v"]}), ("openai", "bash", {"command": "pytest -v"})])  # pi
def test_every_harness(fmt, tool, args):
    body = conversation(fmt, tool, args)
    before = json.dumps(body)
    out = sent(body)
    assert out.startswith("[60 lines of passing") and out.endswith("test_x FAILED\n1 failed, 60 passed")
    assert sent(body) == out and json.dumps(body) == before  # the same every turn, and the client's body isn't changed
    assert sent(body, CompressionConfig(enabled=True)) == OUTPUT == sent(body, CompressionConfig(commands=True))  # opt-in, on top of the rules


@pytest.mark.parametrize("tool, args", [("Bash", {"command": "cat log.txt"}), ("Bash", {"command": f"{RAW} pytest -v"}), ("Bash", {}), ("Bash", {"command": 5}),
                                        ("Bash", None), ("Read", {"command": "pytest -v"})])
def test_other_results_are_left_as_they_were(tool, args):
    assert sent(conversation("anthropic", tool, args)) == OUTPUT


def test_malformed_arguments_are_left_alone():
    body = conversation("openai", "bash", {})
    for bad in ("{not json", "[1]", None, 7):
        body["messages"][1]["tool_calls"][0]["function"]["arguments"] = bad
        assert sent(body) == OUTPUT


def test_raw_skips_every_rule_and_the_same_text_under_two_commands_is_kept_apart():
    long = "\n".join(f"line {i}" for i in range(6000))
    assert sent(conversation("anthropic", "Bash", {"command": f"{RAW} make"}, long)) == long
    assert len(sent(conversation("anthropic", "Bash", {"command": "make"}, long))) < 25000
    a, b = conversation("anthropic", "Bash", {"command": "pytest -v"}), conversation("anthropic", "Bash", {"command": "cat log"})
    b["messages"][1]["content"][0]["id"] = b["messages"][2]["content"][0]["tool_use_id"] = "c2"
    out, _ = compress_tool_results({"messages": a["messages"] + b["messages"][1:]}, "anthropic", CFG)
    assert out["messages"][2]["content"][0]["content"] != OUTPUT == out["messages"][4]["content"][0]["content"]


async def test_the_saving_is_counted(client, gateway):
    gateway.cfg.team("default").compression = CFG
    r = await client.post("/v1/chat/completions", json={"model": "small", **conversation("openai", "bash", {"command": "pytest -v"})}, headers=auth())
    assert r.status_code == 200, r.text
    await gateway.drain()
    row = await last_row(gateway)
    assert row["tags"].get("compression") == "rules" and row["savings_compression"] > 0
