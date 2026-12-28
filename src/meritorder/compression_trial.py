"""Does compression help? Sessions sent compressed against sessions held out at random (decision 116,
docs/guides/caching-and-sessions.md#does-it-help).

The ledger's compression savings say what the removed tokens would have cost. They can't say whether the agent then ran the
command again, took more turns or got the work wrong. So ``compression.holdout`` sends a share of a team's sessions
uncompressed, and this report compares whole sessions: what each cost in all, and how its tasks went.

What keeps the comparison fair:

* The arm is drawn by session, before anything is known about it, and every request of the session has it as a tag. All of
  an arm's sessions count, also those with nothing to compress.
* Sessions are picked by when they started, never by how they went: those begun in the period, at least ``SETTLED`` ago.
  One whose arm changed on the way (someone changed the setting) is left out, and counted in ``left_out``.
* Each session counts by the inverse of its arm's chance, so teams and weeks with different shares pool without bias.
* Tasks of one session aren't independent, so success is worked out with the session as the unit.
* Intervals are 99%, not 95%, because people look at a report more than once; and no verdict before ``MIN_SESSIONS`` in each arm.
* A few huge sessions can decide an average, so costs, turns and tokens are compared with each session's capped at the
  99th percentile (one cap for both arms). A cost verdict also needs the plain averages to point the same way.
"""

from __future__ import annotations

import math
from collections import defaultdict
from datetime import datetime, timedelta
from typing import Any

from .compression import COMPRESSED, HELD_OUT
from .learned_jobs import SIGNALS, failed, signals

ARMS = (COMPRESSED, HELD_OUT)
Z99 = 2.576
MIN_SESSIONS = 100  # in each arm, before any verdict; for success, sessions with a recorded task
MARGIN = 0.02  # success at most this much lower counts as "as often"
CAP = 0.99
SETTLED = timedelta(hours=6)  # a session's routing state lives this long after its last turn (sessions.SESSION_TTL)
MEASURES = ("cost", "turns", "prompt_tokens", "output_tokens")


def ratio(rows: list[tuple[float, float, float]]) -> tuple[float, float] | None:
    """Σwy / Σwx over sessions (weight, y, x), and its standard error with the session as the unit. With x = 1 it's a
    weighted mean; with y a session's successes and x its tasks, a success rate."""
    total = sum(w * x for w, _, x in rows)
    if total <= 0:
        return None
    r = sum(w * y for w, y, _ in rows) / total
    return r, math.sqrt(sum((w * (y - r * x)) ** 2 for w, y, x in rows)) / total


def _relative(a: tuple[float, float], b: tuple[float, float]) -> dict | None:
    """How far ``a`` is from ``b``, as a share of ``b``, with its 99% interval, worked out on the ratio's logarithm: costs are
    skewed, and an interval on the plain ratio finds savings that aren't there more often."""
    if a[0] <= 0 or b[0] <= 0:
        return None
    r, half = a[0] / b[0], Z99 * math.hypot(a[1] / a[0], b[1] / b[0])
    return {"change": round(r - 1, 4), "low": round(r * math.exp(-half) - 1, 4), "high": round(r * math.exp(min(half, 50.0)) - 1, 4)}


def _cap(values: list[float]) -> float:
    return sorted(values)[max(math.ceil(CAP * len(values)) - 1, 0)] if values else 0.0


def _arm(rows: list[dict], caps: dict[str, float]) -> tuple[dict, dict]:
    """One arm's numbers for the report, and the estimates (capped) that are compared."""
    out: dict[str, Any] = {"sessions": len(rows)}
    est: dict[str, tuple[float, float] | None] = {}
    for m in MEASURES:
        est[m] = ratio([(s["w"], min(s[m], caps[m]), 1.0) for s in rows])
        plain = ratio([(s["w"], s[m], 1.0) for s in rows])
        out[m] = round(plain[0], 6) if plain else None
    out["over_cap"] = sum(1 for s in rows if s["cost"] > caps["cost"])
    done = [s for s in rows if s["tasks"]]
    out["tasks"], out["task_sessions"] = sum(s["tasks"] for s in done), len(done)
    good = ratio([(s["w"], s["success"], s["tasks"]) for s in done])
    if good:
        # A handful of failures, or none, would make the error look like nothing: at least that of one more success and
        # one more failure among as many sessions.
        n = len(done)
        p = ((1 - good[0]) * n + 1) / (n + 2)
        good = good[0], max(good[1], math.sqrt(p * (1 - p) / (n + 2)))
    est["success"] = good
    out["success"] = round(good[0], 4) if good else None
    out["signals"] = {k: round(r[0], 4) if (r := ratio([(s["w"], s["signals"].get(k, 0), s["tasks"]) for s in done])) else None for k in SIGNALS if k != "abandoned"}  # that one needs the words, which this report leaves out
    return out, est


def _pct(x: float) -> str:
    return f"{abs(x):.0%}" if abs(x) >= 0.0995 else f"{abs(x):.1%}"


def _verdict(arms: dict[str, dict], change: dict[str, Any], recording: bool) -> dict:
    """What the evidence says, in a word for each question and a sentence for people."""
    n = min(arms[a]["sessions"] for a in ARMS)
    if n < MIN_SESSIONS:
        fewer = min(ARMS, key=lambda a: arms[a]["sessions"])
        return {"code": "not_enough", "cost": "not_enough", "success": "not_enough",
                "text": f"Not enough data yet: {n} {'held-out' if fewer == HELD_OUT else 'compressed'} "
                        f"session{'' if n == 1 else 's'}, and a verdict needs at least {MIN_SESSIONS} in each arm."}
    c, plain = change["cost"], (arms[COMPRESSED]["cost"] or 0) - (arms[HELD_OUT]["cost"] or 0)
    cost = "unclear" if c is None else "less" if c["high"] < 0 and plain < 0 else "more" if c["low"] > 0 and plain > 0 else "unclear"
    s = change["success"]
    if not recording and s is None:
        success = "not_recorded"
    elif s is None or min(arms[a]["task_sessions"] for a in ARMS) < MIN_SESSIONS:
        success = "not_enough"
    else:
        success = "worse" if s["high"] < 0 else "as_often" if s["low"] > -MARGIN else "unclear"
    costs = {"less": f"Compressed sessions cost {_pct(c['change'])} less" if c else "",
             "more": f"Compressed sessions cost {_pct(c['change'])} more" if c else "",
             "unclear": "No clear difference in cost yet"}[cost]
    tasks = {"worse": f"their tasks succeed less often ({abs(s['change']) * 100:.1f} points)" if s else "",
             "as_often": "their tasks succeed as often", "unclear": "it isn't clear yet whether tasks succeed as often",
             "not_enough": "there are too few recorded tasks to say whether they succeed as often",
             "not_recorded": "whether tasks succeed as often isn't recorded (it needs the learned router recording)"}[success]
    code = ("hurts" if success == "worse" or cost == "more" else "helps" if cost == "less" and success == "as_often"
            else "cheaper" if cost == "less" else "unclear")
    link = ", but " if (cost == "less") != (success == "as_often") else ", and "
    return {"code": code, "cost": cost, "success": success, "text": costs + link + tasks + "."}


def _compare(rows: list[dict], recording: bool) -> dict:
    caps = {m: _cap([s[m] for s in rows]) for m in MEASURES}
    got = {a: _arm([s for s in rows if s["arm"] == a], caps) for a in ARMS}
    arms, est = {a: got[a][0] for a in ARMS}, {a: got[a][1] for a in ARMS}
    change: dict[str, Any] = {m: _relative(est[COMPRESSED][m], est[HELD_OUT][m]) if est[COMPRESSED][m] and est[HELD_OUT][m] else None
                              for m in MEASURES}
    a, b = est[COMPRESSED]["success"], est[HELD_OUT]["success"]
    if a and b:  # in points, not as a share: success rates are high
        d, half = a[0] - b[0], Z99 * math.hypot(a[1], b[1])
        change["success"] = {"change": round(d, 4), "low": round(d - half, 4), "high": round(d + half, 4)}
    else:
        change["success"] = None
    return {"arms": arms, "change": change, "cost_cap": round(caps["cost"], 6), "verdict": _verdict(arms, change, recording)}


def report(sessions: list[dict], tasks: list[dict], since: datetime, now: datetime, recording: bool, pooled: bool = True) -> dict:
    """The comparison from the ledger's sessions (store.trial_sessions) and the learned router's rows (store.route_features,
    without their words: "asked again elsewhere" isn't seen here). ``pooled``: all teams together too, not only each."""
    left = {"running": 0, "earlier": 0, "changed": 0}
    by_key: dict[tuple, dict] = {}
    for s in sessions:
        try:
            share = float(s["share"] or 0)
        except ValueError:
            share = 0.0
        if s["start"] < since:
            left["earlier"] += 1
        elif s["start"] > now - SETTLED:
            left["running"] += 1
        elif len(s["arms"]) != 1 or s["arms"][0] not in ARMS or not 0 < share < 1:
            left["changed"] += 1
        else:
            arm = s["arms"][0]
            by_key[(s["team"], s["user_id"], s["session_id"])] = {
                "team": s["team"], "arm": arm, "w": 1 / share if arm == HELD_OUT else 1 / (1 - share), "cost": s["cost"], "turns": s["turns"],
                "prompt_tokens": s["input_tokens"] + s["cache_read_tokens"] + s["cache_write_tokens"], "output_tokens": s["output_tokens"],
                "tasks": 0, "success": 0.0, "signals": defaultdict(int)}
    for t in tasks:
        s = by_key.get((t["team"], t["user_id"], t["session_id"]))
        if s is None or ((t.get("status") or 0) >= 400 and t.get("status") != 499):
            continue
        seen = signals(t, set())
        s["tasks"] += 1
        s["success"] += 1.0 - failed(seen)
        for k, on in seen.items():
            s["signals"][k] += on
    rows = list(by_key.values())
    teams: dict[str, list[dict]] = defaultdict(list)
    for s in rows:
        teams[s["team"]].append(s)
    return {"min_sessions": MIN_SESSIONS, "margin": MARGIN, "recording": recording, "left_out": left,
            "all": _compare(rows, recording) if pooled else None,
            "teams": [{"team": t, **_compare(teams[t], recording)} for t in sorted(teams)]}
