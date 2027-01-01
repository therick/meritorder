"""Line picking (line_picker.py, decision 122): a cheap model chooses which lines of a command's long output to keep."""

import asyncio
import json
from datetime import UTC, datetime, timedelta

import pytest
from conftest import ADMIN_KEY, TEST_KEY, auth, ledger
from pydantic import ValidationError

from meritorder import line_picker
from meritorder.app import build_gateway
from meritorder.backends.mock import MockBackend
from meritorder.compression import ARM_TAG, COMPRESSED, HELD_OUT, CompressionConfig, LinePickingConfig, draw_arm
from meritorder.config import TeamDataPolicy, build_config
from meritorder.line_picker import leave_out, may_cut, parse, valid

LOG = "\n".join(f"12:00:{i % 60:02} INFO request {i} served in {i * 7 % 90} ms" for i in range(1, 201))
LINES = LOG.split("\n")
KEPT = [LINES[0], LINES[1], LINES[99]]


def test_the_reply_is_line_ranges_or_nothing():
    assert parse("1-3, 17, 40-52", 60) == [[4, 16], [18, 39], [53, 60]]
    assert parse("`5`", 5) == [[1, 4]] and parse("all", 9) == [] and parse("All.", 9) == [] and parse("1-9", 9) == []
    assert parse("7-9\n1-2", 10) == [[3, 6], [10, 10]] and parse("1-5, 3-8", 10) == [[9, 10]]
    assert parse("8-99999999999999", 10) == [[1, 7]]  # past the end
    # Reasons first, as Claude Haiku sometimes writes: the ranges at the end are the answer, all lines of them.
    assert parse("Keep the config reload (5) and the first error (7).\n\n1-1, 5, 7-8", 10) == [[2, 4], [6, 6], [9, 10]]
    assert parse("Lines 3-4 look key.\n\n`1-2,`\n\n`9`", 10) == [[3, 8], [10, 10]]
    for bad in ("", "I would keep 1-3", "none", "1-3, and the errors", "99", "-", "3-1", "1;2", "1-3\nThose are the errors.", "So:\nall but 4"):
        assert parse(bad, 10) is None, bad
    assert valid([[1, 2], [4, 4]], 4) and valid([], 4)
    for bad in ([[0, 1]], [[1, 5]], [[2, 1]], [[1, 2], [2, 3]], [[1, True]], "x", [[1]], None):
        assert not valid(bad, 4), bad


def test_whats_left_is_the_original_lines_and_notes():
    out = leave_out(LOG, [[3, 99], [101, 200]]).split("\n")
    assert out[0].startswith("[197 of 200 lines of this output were left out by Merit Order")
    assert out[1:] == [*KEPT[:2], "[lines 3-99 left out as not needed for the task]", KEPT[2], "[lines 101-200 left out as not needed for the task]"]


def test_source_documents_and_diffs_are_left_whole():
    for c in ("pytest -v", "python3 -m unittest -v", "cat logs/app.log", "tail -n 500 /var/log/syslog", "cat logs/*", "head -15 logs/*",
              "npm run build 2>&1", "kubectl logs pod-1", "cd app && cat out.txt | grep ERROR", "grep -rn needle src", "git log --oneline",
              "ls -la . logs; wc -l logs/*; cat logs/a.log.1"):
        assert may_cut(c), c
    for c in ("cat app.py", "sed -n '1,200p' src/a.ts", "cd x && cat README.md", "head -50 a.log b.py", "cat Makefile", "git diff", "git -C x show HEAD",
              "git --no-pager diff --stat", "git log -p", "nl -ba main.go | head -80", "awk 'NR<50' conf.yaml", "MERITORDER_RAW=1 pytest -v", "diff a b",
              "ls && /bin/cat config.json", "sudo cat /etc/hosts"):
        assert not may_cut(c), c


def test_settings_that_cant_work_are_refused(cfg):
    from conftest import TEST_CONFIG

    assert not CompressionConfig().on and CompressionConfig(lines={"enabled": True, "model": "small"}).on
    with pytest.raises(ValidationError, match="compression.lines.model"):
        LinePickingConfig(enabled=True)
    with pytest.raises(ValidationError, match="turn on one of them"):
        CompressionConfig(model={"enabled": True}, lines={"enabled": True, "model": "small"})

    def load(model, **team):
        return build_config({**TEST_CONFIG, "teams": {"default": {"compression": {"lines": {"enabled": True, "model": model}}, **team}}})

    assert load("small").team("default").compression.lines.model == "small"
    for bad in ("nope", "embed-small"):
        with pytest.raises(ValueError, match="isn't a configured chat model"):
            load(bad)
    with pytest.raises(ValueError, match="isn't allowed to use"):
        load("small", allowed_models=["big"])


# ------------------------------------------------------------------ through the gateway


class Picker:
    """Answers the gateway's line-picking requests on the mocks, and keeps what every backend was sent."""

    def __init__(self, gateway, monkeypatch):
        self.reply, self.delay, self.fail = "1-2, 100", 0.0, False
        self.asked: list[str] = []
        self.sent: list[dict] = []
        reply = MockBackend._reply

        def answer(backend, body):
            if line_picker.INSTRUCTIONS[:60] in json.dumps(body):
                return self.reply, None
            return reply(backend, body)

        monkeypatch.setattr(MockBackend, "_reply", answer)
        for b in gateway.backends.values():
            monkeypatch.setattr(b, "send", self.spy(b.send))

    def spy(self, send):
        async def sent(body, *a, **kw):
            if line_picker.INSTRUCTIONS[:60] in json.dumps(body):
                self.asked.append(json.dumps(body))
                await asyncio.sleep(self.delay)
                if self.fail:
                    raise RuntimeError("down")
            else:
                self.sent.append(body)
            return await send(body, *a, **kw)
        return sent


@pytest.fixture
def picker(gateway, monkeypatch):
    gateway.cfg.team("default").compression = CompressionConfig(lines=LinePickingConfig(enabled=True, model="small"))
    return Picker(gateway, monkeypatch)


def ran(*results: tuple[str, str, str]) -> list[dict]:
    """A conversation where the agent ran each (call id, command, output), one a turn."""
    out: list[dict] = [{"role": "user", "content": "why is request 100 slow?"}]
    for tid, command, text in results:
        out += [{"role": "assistant", "content": [{"type": "text", "text": f"Running {tid}."},
                                                  {"type": "tool_use", "id": tid, "name": "Bash", "input": {"command": command}}]},
                {"role": "user", "content": [{"type": "tool_result", "tool_use_id": tid, "content": text}]}]
    return out


async def post(client, messages, session="s1", model="big", **headers):
    r = await client.post("/v1/messages", headers={**auth(TEST_KEY), "x-session-id": session, **headers},
                          json={"model": model, "max_tokens": 50, "messages": messages})
    assert r.status_code == 200, r.text
    return r


def results(body: dict) -> list[str]:
    return [b["content"] if isinstance(b["content"], str) else b["content"][0]["text"]
            for m in body["messages"] if isinstance(m["content"], list) for b in m["content"] if b.get("type") == "tool_result"]


def picks(gateway) -> dict[str, float]:
    return {dict(k)["result"]: v for k, v in gateway.metrics.counters["meritorder_line_picks_total"].items()}


CUT = leave_out(LOG, [[3, 99], [101, 200]])


async def test_picked_once_then_the_same_every_turn_on_every_gateway(gateway, client, picker, cfg):
    first, second = ("t1", "cat app.log", LOG), ("t2", "pytest -v", LOG.replace("INFO", "PASS"))
    await post(client, ran(first))
    picker.reply = "3"  # another answer would now cut other lines
    await post(client, ran(first, second))
    assert results(picker.sent[0]) == [CUT] and results(picker.sent[1])[0] == CUT
    assert results(picker.sent[1])[1].split("\n")[2] == second[2].split("\n")[2] and len(picker.asked) == 2
    asked = picker.asked[0]
    assert "why is request 100 slow?" in asked and "Running t1." in asked and "cat app.log" in asked and "100: 12:00:40 INFO request 100" in asked
    # Another gateway on the same state sends the same bytes without asking.
    other = build_gateway(gateway.cfg, store=gateway.store, state=gateway.state)
    got = await other.line_picker.pick({"messages": ran(first, second)}, "anthropic", other.cfg.team("default"), {}, "s1", 3.0)
    assert got == {("t1", LOG): CUT, ("t2", second[2]): results(picker.sent[1])[1]} and len(picker.asked) == 2
    stored = json.dumps(await gateway.state.get_json(line_picker.key_of("default", "small", "t1", LOG)))
    assert json.loads(stored) == {"d": [[3, 99], [101, 200]]}  # where, never what


async def test_openai_format_and_codex_commands(gateway, client, picker):
    messages = [{"role": "user", "content": "look"},
                {"role": "assistant", "content": None, "tool_calls": [{"id": "c1", "type": "function", "function": {
                    "name": "shell", "arguments": json.dumps({"command": ["bash", "-lc", "cat app.log"]})}}]},
                {"role": "tool", "tool_call_id": "c1", "content": LOG}]
    r = await client.post("/v1/chat/completions", headers={**auth(), "x-session-id": "o"}, json={
        "model": "big", "messages": messages, "tools": [{"type": "function", "function": {"name": "shell", "parameters": {"type": "object"}}}]})
    assert r.status_code == 200, r.text
    assert results(picker.sent[0]) == [CUT]


async def test_what_isnt_sent_to_the_picker(gateway, client, picker):
    short = "\n".join(LINES[:30])
    for messages in (ran(("a", "cat app.py", LOG)), ran(("a", "cat app.log", short)), ran(("a", "cat app.log", "x" * 9000)),
                     ran(("a", "MERITORDER_RAW=1 cat app.log", LOG))):
        await post(client, messages, session=str(len(picker.sent)))
    web = ran(("a", "", LOG))
    web[1]["content"][1].update(name="WebFetch", input={"url": "https://x"})
    await post(client, web, session="web")
    await post(client, [{"role": "user", "content": LOG}], session="typed")
    assert not picker.asked and LOG in results(picker.sent[0])[0]


async def test_a_cheap_model_isnt_worth_it_and_its_history_stays_whole(gateway, client, picker):
    run = ("t1", "cat app.log", LOG)
    await post(client, ran(run), model="small")
    assert not picker.asked and picks(gateway) == {"not_worth_it": 1}
    await post(client, ran(run, ("t2", "ls", "x")))  # now on the dear model: t1 was sent whole, so it stays whole
    assert not picker.asked and results(picker.sent[-1])[0] == LOG and picks(gateway)["old"] == 1


async def test_output_that_comes_back_after_a_cut_is_left_whole(gateway, client, picker):
    await post(client, ran(("t1", "cat app.log", LOG)))
    await post(client, ran(("t1", "cat app.log", LOG), ("t2", "cat app.log", LOG)))
    assert results(picker.sent[-1]) == [CUT, LOG] and len(picker.asked) == 1 and picks(gateway)["came_back"] == 1


@pytest.mark.parametrize("how", ["late", "failed", "unusable", "kept", "small_cut", "capped"])
async def test_without_a_usable_pick_the_output_goes_whole_for_good(gateway, client, picker, how):
    lines = gateway.cfg.team("default").compression.lines
    if how == "late":
        lines.deadline_ms, picker.delay = 20, 0.2
    picker.fail = how == "failed"
    picker.reply = {"unusable": "Keep the errors.", "kept": "all", "small_cut": "1-190"}.get(how, picker.reply)
    if how == "capped":
        lines.max_usd_month = 1e-9
        await post(client, ran(("t0", "cat app.log", LOG)), session="spends")  # the first pick is made: nothing was spent before it
        await gateway.drain()
    run = ("t1", "cat app.log", LOG)
    await post(client, ran(run))
    assert results(picker.sent[-1]) == [LOG]
    await gateway.drain()
    picker.delay, picker.fail, picker.reply, lines.max_usd_month = 0, False, "1-2, 100", None
    gateway.line_picker.retry_at.clear()
    asked = len(picker.asked)
    await post(client, ran(run, ("t2", "ls", "x")))
    assert results(picker.sent[-1])[0] == LOG and len(picker.asked) == asked
    assert picks(gateway)["kept" if how == "small_cut" else how] == 1


async def test_after_a_failure_it_isnt_asked_for_a_while(gateway, client, picker):
    picker.fail = True
    await post(client, ran(("t1", "cat app.log", LOG)))
    asked = len(picker.asked)
    await post(client, ran(("t1", "cat app.log", LOG), ("t2", "cat b.log", LOG + "\nx")))
    assert len(picker.asked) == asked and picks(gateway)["failed"] == 2


async def test_picked_output_skips_the_rules_and_the_rest_gets_them(gateway, client, picker):
    team = gateway.cfg.team("default")
    team.compression = CompressionConfig(enabled=True, lines=team.compression.lines)
    repeated = "\n".join(["waiting for the lock"] * 300)
    await post(client, ran(("t1", "cat app.log", LOG)))
    assert results(picker.sent[-1]) == [CUT]
    picker.reply = "all"
    await post(client, ran(("t9", "make wait", repeated)), session="s2")
    assert results(picker.sent[-1]) == ["waiting for the lock\n[previous line repeated 299 more times]"]


async def test_what_it_cost_comes_off_the_savings_and_counts_in_the_session(gateway, client, picker):
    picker.reply = "1-2, 100"
    await post(client, ran(("t1", "cat app.log", LOG)), session="sess", **{"x-claude-code-agent-id": "sub-1"})
    pick, row = sorted(await ledger(gateway), key=lambda r: r["user_id"] == "alice")
    assert pick["user_id"] == "line-picker:default" and pick["session_id"] == row["session_id"] == "sess"
    assert pick["tags"]["judged_label"] == "line_picking" and "cc_agent" not in pick["tags"] and row["tags"]["cc_agent"] == "sub-1"
    assert pick["actual_cost"] > 0 and pick["savings_compression_model"] == pytest.approx(-pick["actual_cost"]) and pick["baseline_cost"] == 0
    assert row["tags"]["compression"] == "lines" and row["savings_compression_model"] > 0 and row["savings_compression"] == 0
    total = sum(r["baseline_cost"] - r["actual_cost"] for r in (pick, row))
    assert total == pytest.approx(sum(r[k] for r in (pick, row) for k in r if k.startswith("savings_") and k != "savings_total"))


async def test_the_comparison_counts_the_picks_and_leaves_held_out_sessions_alone(gateway, client, picker):
    gateway.cfg.team("default").compression.holdout = 0.5
    arms = {arm: next(s for i in range(99) if draw_arm("default", f"5:alice:{(s := f's{i}')}", 0.5) == arm) for arm in (COMPRESSED, HELD_OUT)}
    for arm, session in arms.items():
        await post(client, ran(("t1", "cat app.log", LOG)), session=session)
        assert results(picker.sent[-1]) == [CUT if arm == COMPRESSED else LOG]
    rows = await ledger(gateway)
    assert ARM_TAG not in next(r for r in rows if r["user_id"].startswith("line-picker"))["tags"]
    now = datetime.now(UTC)
    got = {s["session_id"]: s for s in await gateway.store.trial_sessions(now - timedelta(hours=1), now + timedelta(hours=1))}
    assert set(got) == set(arms.values())
    for session, s in got.items():
        assert s["cost"] == pytest.approx(sum(r["actual_cost"] for r in rows if r["session_id"] == session), abs=2e-6) and s["turns"] == 1
    assert len({r["user_id"] for r in rows if r["session_id"] == arms[COMPRESSED]}) == 2


async def test_hipaa_and_the_callers_data_policy(gateway, client, picker):
    for b in gateway.cfg.backends:
        b.hipaa = True
    gateway.cfg.team("default").data_policy = TeamDataPolicy(hipaa="required")
    await post(client, ran(("t1", "cat app.log", LOG)))
    assert not picker.asked and results(picker.sent[-1]) == [LOG]
    gateway.cfg.team("default").data_policy = TeamDataPolicy()
    gateway.cfg.team("default").allowed_backends = ["mock-anthropic"]  # the picker's backend isn't one the team may use
    await post(client, ran(("t2", "cat app.log", LOG)), session="s2")
    assert not picker.asked and results(picker.sent[-1]) == [LOG] and picks(gateway) == {"failed": 1}


async def test_the_console_says_which_teams_use_it(gateway, client, picker):
    teams = (await client.get("/v1/console/teams", headers=auth(ADMIN_KEY))).json()["teams"]
    assert next(t for t in teams if t["name"] == "default")["compression_lines"] is True
