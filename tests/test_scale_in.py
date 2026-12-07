"""Fewer replicas while warm (gpu.decide, skypilot.SkyPilotProvisioner.scale): the lower count must hold before a
replica is given up, and on SkyPilot the replica drains (gateways stop choosing it, its requests finish) before its
machine is torn down. It used to be torn down the cycle demand dipped, under whatever it was serving."""

from __future__ import annotations

import time

import httpx
from test_skypilot import IDENT, REAL_ASYNC_CLIENT, fake_sky, replicas, settle, sky_config  # noqa: F401 (fixtures)

from meritorder import controller, skypilot
from meritorder.affinity import replicas_of
from meritorder.config import Safeguards, ServeConfig
from meritorder.gpu import WARM, Status, decide, plan_fleet
from meritorder.skypilot import Fleet, SkyPilotProvisioner
from meritorder.state import MemoryState
from meritorder.store import MemoryStore

SERVE = ServeConfig(model="ow", scale_up_after_minutes=10, hold_minutes=30, drain_minutes=15, max_replicas=4)
READY = Status(ready=True, endpoint="http://gpu/v1", replicas=3)


def warm3(now: float, warm_for: float = 3600) -> dict:
    return {"state": WARM, "replicas": 3, "since": now - warm_for, "warm_at": now - warm_for, "endpoint": "http://gpu/v1"}


def test_a_lower_count_must_hold_before_a_warm_deployment_gives_up_a_replica():
    now = 1_000_000.0
    rec, act = decide(warm3(now), SERVE, 2, READY, now)
    assert act is None and rec["replicas"] == 3 and rec["scale_in_since"] == now  # a dip: noted, nothing given up
    rec, act = decide(rec, SERVE, 2, READY, now + 300)
    assert act is None and rec["replicas"] == 3
    rec, act = decide(rec, SERVE, 3, READY, now + 360)  # demand is back: the wait starts over
    assert act is None and rec["scale_in_since"] is None
    rec, act = decide(rec, SERVE, 2, READY, now + 420)
    rec, act = decide(rec, SERVE, 2, READY, now + 420 + 599)
    assert act is None
    rec, act = decide(rec, SERVE, 1, READY, now + 420 + 600)  # lower for scale_up_after_minutes: now
    assert act.kind == "scale" and act.replicas == 1 and rec["replicas"] == 1 and rec["scale_in_since"] is None


def test_no_scale_in_within_hold_minutes_of_going_warm():
    now = 1_000_000.0
    rec = warm3(now, warm_for=600)  # warm for 10 of its 30 minutes
    rec, act = decide(rec, SERVE, 2, READY, now)
    rec, act = decide(rec, SERVE, 2, READY, now + 900)  # lower for 15 minutes, warm for 25
    assert act is None and rec["replicas"] == 3
    rec, act = decide(rec, SERVE, 2, READY, now + 1200)
    assert act.kind == "scale" and act.replicas == 2


def test_more_replicas_a_pin_and_a_fleet_limit_dont_wait():
    now = 1_000_000.0
    rec, act = decide(warm3(now), SERVE, 4, READY, now)
    assert act.kind == "scale" and act.replicas == 4
    rec, act = decide(warm3(now), SERVE, 2, READY, now, force="on")  # pinned to 2 by an admin
    assert act.kind == "scale" and act.replicas == 2
    plans = plan_fleet([{"name": "gpu", "desired": 3, "price": 2.0, "max_replicas": 4, "value": 50.0}], {}, Safeguards(max_gpu_replicas=2), 0.0, now)
    assert plans["gpu"].desired == 2 and plans["gpu"].urgent
    rec, act = decide(warm3(now), SERVE, plans["gpu"].desired, READY, now, urgent=plans["gpu"].urgent)
    assert act.kind == "scale" and act.replicas == 2


async def two_serving(fake_sky, replicas, **serve):  # noqa: F811
    cfg = sky_config(**serve)
    fake_sky.add("mo-ab12-gpu-1", head_ip="10.0.0.1")
    fake_sky.add("mo-ab12-gpu-2", head_ip="10.0.0.2")
    prov = SkyPilotProvisioner(cfg.backends[0], cfg, Fleet(IDENT))
    prov.restore({"state": WARM, "replicas": 2})
    st = await prov.status()
    assert st.replicas == 2
    return cfg, prov


async def test_a_skypilot_replica_scaled_in_drains_before_it_is_torn_down(fake_sky, replicas, monkeypatch):  # noqa: F811
    cfg, prov = await two_serving(fake_sky, replicas)
    running = {"n": 2}  # requests on replica 2

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/metrics" and request.url.host == "10.0.0.2":
            return httpx.Response(200, text=f"vllm:num_requests_running {running['n']}\nvllm:num_requests_waiting 0\n")
        return replicas.handler(request)

    monkeypatch.setattr(httpx, "AsyncClient", lambda **kw: REAL_ASYNC_CLIENT(transport=httpx.MockTransport(handler), **kw))
    began = time.time()
    await prov.scale(1)
    await settle(prov)
    assert not fake_sky.calls("down") and prov.wanted() == {"mo-ab12-gpu-1", "mo-ab12-gpu-2"}  # the sweep leaves it alone too

    st = await prov.status()
    two = st.replicas_info[1]
    assert two["status"] == "DRAINING" and two["running"] == 2 and "draining" in two["message"] and two["lease_expires_in"] == 900
    assert st.ready and st.replicas == 1 and st.endpoint == "http://10.0.0.1:8000/v1"  # the endpoint is a replica that stays
    assert st.usd_per_hour == 2.58  # and it's billed while it drains
    # Gateways stop choosing it: only replica 1 is ready for sessions.
    assert [(r.id, r.ready) for r in replicas_of({"replicas_info": [{**r, "url": r["endpoint"]} for r in st.replicas_info]})] == [("1", True), ("2", False)]

    # Idle, but only just marked: a request a gateway sent before it knew may still be on its way.
    running["n"] = 0
    await prov.status()
    await settle(prov)
    assert "mo-ab12-gpu-2" in fake_sky.names()
    # Busy again past the settle time: it keeps draining.
    running["n"] = 1
    prov._draining["mo-ab12-gpu-2"] = began - 120
    assert (await prov.status()).replicas_info[1]["status"] == "DRAINING"
    await settle(prov)
    assert "mo-ab12-gpu-2" in fake_sky.names()
    # Its last request ends: torn down, and said so in the GPU activity log.
    running["n"] = 0
    st = await prov.status()
    await settle(prov)
    assert fake_sky.names() == {"mo-ab12-gpu-1"} and prov.wanted() == {"mo-ab12-gpu-1"}
    assert [d["message"] for k, d in prov.drain_events() if k == "status" and "drained" in d["message"]]


async def test_a_draining_replica_is_torn_down_after_drain_minutes_whatever_runs(fake_sky, replicas, monkeypatch):  # noqa: F811
    cfg, prov = await two_serving(fake_sky, replicas, drain_minutes=15)

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/metrics":
            return httpx.Response(200, text="vllm:num_requests_running 3\nvllm:num_requests_waiting 0\n")
        return replicas.handler(request)

    monkeypatch.setattr(httpx, "AsyncClient", lambda **kw: REAL_ASYNC_CLIENT(transport=httpx.MockTransport(handler), **kw))
    await prov.scale(1)
    prov._draining["mo-ab12-gpu-2"] = time.time() - 14 * 60
    await prov.status()
    await settle(prov)
    assert "mo-ab12-gpu-2" in fake_sky.names()
    prov._draining["mo-ab12-gpu-2"] = time.time() - 15 * 60 - 1
    await prov.status()
    await settle(prov)
    assert fake_sky.names() == {"mo-ab12-gpu-1"}


async def test_a_draining_replica_wanted_again_serves_again_and_one_not_serving_goes_at_once(fake_sky, replicas):  # noqa: F811
    cfg, prov = await two_serving(fake_sky, replicas)
    await prov.scale(1)
    assert (await prov.status()).replicas_info[1]["status"] == "DRAINING"
    await prov.scale(2)  # demand is back before it was torn down: no new launch, no cold start
    st = await prov.status()
    await settle(prov)
    assert st.replicas == 2 and [r["status"] for r in st.replicas_info] == ["READY", "READY"]
    assert not fake_sky.calls("launch") and not fake_sky.calls("down")
    # A third that's still launching when the count drops has nothing to drain.
    await prov.scale(3)
    await prov.scale(2)
    await settle(prov)
    await prov.status()
    await settle(prov)
    assert fake_sky.names() == {"mo-ab12-gpu-1", "mo-ab12-gpu-2"}


async def test_draining_survives_a_controller_restart(fake_sky, replicas):  # noqa: F811
    """A new controller process learns what drains from the record, instead of tearing down what's above the count."""
    cfg, prov = await two_serving(fake_sky, replicas)
    await prov.scale(1)
    st = await prov.status()
    rec = {"state": WARM, "replicas": 1, "replicas_info": st.replicas_info}
    fresh = SkyPilotProvisioner(cfg.backends[0], cfg, Fleet(IDENT))
    fresh.restore(rec)
    assert fresh.want == 1 and fresh.wanted() == {"mo-ab12-gpu-1", "mo-ab12-gpu-2"}
    st = await fresh.status()
    await settle(fresh)
    assert st.replicas_info[1]["status"] == "DRAINING" and not fake_sky.calls("down")


async def test_the_controller_scales_a_warm_skypilot_deployment_in_through_a_drain(fake_sky, replicas):  # noqa: F811
    """End to end through controller.tick: pinned to 2, then to 1. The second replica is published as DRAINING, stays
    billed, isn't swept, and goes once it has been idle past the settle time."""
    cfg = sky_config()
    fleet = Fleet(IDENT)
    deps = controller.deployments(cfg, fleet)
    prov = deps[0].provisioner
    store, state = MemoryStore(), MemoryState()
    now = time.time()
    await store.set_setting("gpu_controls", {"deployments": {"gpu": {"mode": "on", "replicas": 2, "by": "root"}}})
    await controller.tick(cfg, store, state, deps, now=now, fleet=fleet)
    await settle(prov)
    [rec] = await controller.tick(cfg, store, state, deps, now=now + 60, fleet=fleet)
    assert rec["state"] == WARM and [r["status"] for r in rec["replicas_info"]] == ["READY", "READY"]

    await store.set_setting("gpu_controls", {"deployments": {"gpu": {"mode": "on", "replicas": 1, "by": "root"}}})
    [rec] = await controller.tick(cfg, store, state, deps, now=now + 120, fleet=fleet)  # the scale is asked for
    await settle(prov)
    [rec] = await controller.tick(cfg, store, state, deps, now=now + 180, fleet=fleet)
    await settle(prov)
    assert rec["replicas"] == 1 and [r["status"] for r in rec["replicas_info"]] == ["READY", "DRAINING"]
    assert rec["burn_usd_per_hour"] == 2.58 and fake_sky.names() == {"mo-ab12-gpu-1", "mo-ab12-gpu-2"}
    assert not [e for e in await store.gpu_events() if e["kind"] == "sweep"]

    prov._draining["mo-ab12-gpu-2"] -= skypilot.DRAIN_SETTLE_SECONDS
    await controller.tick(cfg, store, state, deps, now=now + 240, fleet=fleet)
    await settle(prov)
    [rec] = await controller.tick(cfg, store, state, deps, now=now + 300, fleet=fleet)
    assert fake_sky.names() == {"mo-ab12-gpu-1"} and [r["status"] for r in rec["replicas_info"]] == ["READY"]
    assert rec["burn_usd_per_hour"] == 1.29
    assert any("drained" in (e["detail"].get("message") or "") for e in await store.gpu_events() if e["kind"] == "status")
