"""A gateway told to stop (SIGTERM) with a stream open: after --shutdown-seconds the stream is cut, and its ledger row
is still written (status 499, what it used so far). A real `meritorder serve` process, a real signal.

Before, uvicorn waited for the stream with no limit, and whatever stopped the process (Kubernetes after 30 s, Docker
after 10) killed it: the row was never written."""

from __future__ import annotations

import asyncio
import json
import os
import signal
import socket
import subprocess
import sys
import textwrap
import time

import httpx
import pytest
import yaml
from conftest import TEST_CONFIG, TEST_KEY, auth

from meritorder import cli

# `meritorder serve` itself, with two things a test needs: a model that answers slowly, a word every 50 ms for minutes,
# and a ledger this test can read after the process has gone (the in-memory store's rows, copied to a file as written).
SERVER = textwrap.dedent("""
    import asyncio, json, sys

    from meritorder import cli
    from meritorder.backends import mock
    from meritorder.store import MemoryStore

    rows, real_record = sys.argv[1], MemoryStore.record

    async def record(self, row):
        await real_record(self, row)
        with open(rows, "a") as f:
            f.write(json.dumps({"status": row["status"], "error": row["error"], "output_tokens": row["output_tokens"],
                                "actual_cost": row["actual_cost"], "stream": row["stream"]}) + "\\n")

    MemoryStore.record = record
    real_sleep = asyncio.sleep

    async def slow(seconds, *a, **kw):
        await real_sleep(0.05 if seconds == 0 else seconds, *a, **kw)

    mock.asyncio.sleep = slow  # the mock backend yields between words: now it waits
    cli.main(["serve", "--port", sys.argv[2]])
""")


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


@pytest.mark.skipif(sys.platform == "win32", reason="SIGTERM")
async def test_sigterm_mid_stream_cuts_the_stream_and_writes_its_row(tmp_path):
    config = tmp_path / "meritorder.yaml"
    config.write_text(yaml.safe_dump(TEST_CONFIG))
    rows, port = tmp_path / "rows.jsonl", free_port()
    env = {k: v for k, v in os.environ.items() if not k.startswith("MERITORDER_")}
    env.update(MERITORDER_CONFIG=str(config), MERITORDER_SHUTDOWN_SECONDS="1")
    proc = subprocess.Popen([sys.executable, "-c", SERVER, str(rows), str(port)], env=env, cwd=tmp_path,
                            stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
    try:
        base = f"http://127.0.0.1:{port}"
        async with httpx.AsyncClient(base_url=base, timeout=20) as client:
            for _ in range(200):
                try:
                    if (await client.get("/healthz")).status_code == 200:
                        break
                except httpx.TransportError:
                    pass
                assert proc.poll() is None, proc.stdout.read().decode()
                await asyncio.sleep(0.1)
            else:
                raise AssertionError("the gateway didn't start")
            body = {"model": "small", "stream": True, "messages": [{"role": "user", "content": "word " * 3000}]}
            got, sent_at, ended = 0, None, "open"
            try:
                async with client.stream("POST", "/v1/chat/completions", json=body, headers=auth(TEST_KEY)) as r:
                    assert r.status_code == 200
                    async for _ in r.aiter_lines():
                        got += 1
                        if got == 10:  # mid-stream: the process is told to stop
                            proc.send_signal(signal.SIGTERM)
                            sent_at = time.monotonic()
                    ended = "closed"
            except httpx.TransportError:
                ended = "cut"
        assert sent_at is not None
        # uvicorn shuts down, then hands the signal back to the default handler: the process ends "killed by SIGTERM".
        assert proc.wait(timeout=15) in (0, -signal.SIGTERM)
        took = time.monotonic() - sent_at
        out = proc.stdout.read().decode()
        assert 0.8 <= took < 10, out  # it waited its second for the stream, then stopped by itself
        assert ended in ("cut", "closed") and got < 3000
        assert rows.exists(), out
        written = [json.loads(line) for line in rows.read_text().splitlines()]
        assert len(written) == 1, out
        assert written[0]["status"] == 499 and written[0]["stream"] is True
        assert written[0]["output_tokens"] > 0 and written[0]["actual_cost"] > 0  # what it used before it was cut
    finally:
        if proc.poll() is None:
            proc.kill()
        proc.wait()


def test_shutdown_seconds_from_the_flag_the_environment_or_the_default(monkeypatch):
    class Args:
        shutdown_seconds = None

    monkeypatch.delenv("MERITORDER_SHUTDOWN_SECONDS", raising=False)
    assert cli.shutdown_seconds(Args()) == cli.SHUTDOWN_SECONDS == 570
    monkeypatch.setenv("MERITORDER_SHUTDOWN_SECONDS", "45")
    assert cli.shutdown_seconds(Args()) == 45
    Args.shutdown_seconds = 20
    assert cli.shutdown_seconds(Args()) == 20
    monkeypatch.setenv("MERITORDER_SHUTDOWN_SECONDS", "soon")
    Args.shutdown_seconds = None
    with pytest.raises(SystemExit, match="whole number"):
        cli.shutdown_seconds(Args())


def test_the_chart_and_compose_give_a_gateway_time_to_stop():
    """The grace period before the kill is longer than the gateway's own shutdown time, in the chart and in Compose, and
    the chart waits (preStop) for the Service to stop sending the pod requests. (CI renders the chart with helm.)"""
    from pathlib import Path

    root = Path(__file__).resolve().parents[1]
    values = yaml.safe_load((root / "charts/meritorder/values.yaml").read_text())["gateway"]
    grace, pre = values["terminationGracePeriodSeconds"], values["preStopSeconds"]
    assert grace == 600 and pre == 5 and values["shutdownSeconds"] is None
    assert grace - pre - 25 == cli.SHUTDOWN_SECONDS  # the chart's default for MERITORDER_SHUTDOWN_SECONDS is the CLI's
    template = (root / "charts/meritorder/templates/gateway.yaml").read_text()
    for needed in ("terminationGracePeriodSeconds: {{ $grace }}", "preStop:", '"MERITORDER_SHUTDOWN_SECONDS" $shutdown',
                   "(sub (sub $grace $preStop) 25)"):
        assert needed in template
    compose = yaml.safe_load((root / "compose.yaml").read_text())
    assert compose["services"]["gateway"]["stop_grace_period"] == "${MERITORDER_STOP_GRACE_PERIOD:-10m}"
    assert 10 * 60 > cli.SHUTDOWN_SECONDS
