"""A deployment's record outlives Redis (controller.py: save_record, read_record, rebuild_record).

The only record of a running GPU deployment used to be ``deploy:<backend>`` in Redis, which runs without persistence.
After a Redis restart the deployment read as off: the Kubernetes sweep deleted its live InferenceService with no drain,
a SkyPilot one stopped having its lease renewed and its time billed, and a restarted controller tore everything down.
Now the record is kept in Postgres too, and when both are gone the provisioner is asked what runs."""

from __future__ import annotations

import time
from datetime import UTC, datetime

from test_kubernetes import ISVC, KSERVE_URL, FakeCluster, k8s_config, probe, provisioner, serving  # noqa: F401 (probe: a fixture)
from test_skypilot import IDENT, fake_sky, replicas, settle, sky_config  # noqa: F401 (fixtures)

from meritorder import controller
from meritorder.controller import DEPLOY_SETTING, tick
from meritorder.gpu import API_ONLY, WARM, Deployment
from meritorder.kube import KubeError, Sweeper
from meritorder.skypilot import Fleet, SkyPilotProvisioner
from meritorder.state import MemoryState
from meritorder.store import MemoryStore

EPOCH = datetime(2000, 1, 1, tzinfo=UTC)


def warm(now: float, **more) -> dict:
    return {"state": WARM, "replicas": 1, "since": now - 60, "warm_at": now - 60, "started_at": now - 600, "accrued_at": now - 60,
            "endpoint": "http://x/v1", **more}


async def accrued(store) -> float:
    return sum((await store.gpu_spend_since(EPOCH)).values())


async def k8s_running(probe):  # noqa: F811
    cfg, cluster = k8s_config(), FakeCluster()
    prov = provisioner(cfg, cluster)
    prov.install = "ab12"
    await prov.up(1)
    serving(cluster)
    probe.add(KSERVE_URL + "/v1")
    return cfg, cluster, prov, [Deployment(cfg.backends[0], cfg.models[0], prov)]


async def test_kubernetes_a_redis_flush_deletes_nothing_and_billing_goes_on(probe):  # noqa: F811
    cfg, cluster, prov, deps = await k8s_running(probe)
    path, now = prov.path(prov.name), time.time()
    store, state = MemoryStore(), MemoryState()
    cold = {"samples": [300.0], "avg_seconds": 300.0}
    await state.set_json("deploy:gpu", warm(now, cold_start=cold))
    await tick(cfg, store, state, deps, now=now, ksweep=Sweeper("ab12", prov.api))
    assert (await store.get_setting(DEPLOY_SETTING + "gpu"))["state"] == WARM  # kept in Postgres as well
    billed = await accrued(store)

    state = MemoryState()  # Redis restarted empty; the same controller process, its next cycle
    [rec] = await tick(cfg, store, state, deps, now=now + 60, ksweep=Sweeper("ab12", prov.api))
    assert rec["state"] == WARM and path in cluster.objects
    assert not [c for c in cluster.calls if c[0] == "DELETE"]
    assert rec["warm_at"] == now - 60 and rec["cold_start"]["avg_seconds"] == 300.0  # hold_minutes and the average carry on
    assert await accrued(store) > billed  # the minute across the flush is billed
    assert (await state.get_json("deploy:gpu"))["state"] == WARM  # published again for the gateways
    # And the cycles after sweep as usual, and leave it alone.
    await tick(cfg, store, state, deps, now=now + 120, ksweep=Sweeper("ab12", prov.api))
    assert path in cluster.objects and not [c for c in cluster.calls if c[0] == "DELETE"]


async def test_kubernetes_with_no_record_anywhere_what_runs_is_tracked_again(probe):  # noqa: F811
    """Redis flushed and the kept record gone too (a database restored from before it ran, an upgrade from a version that
    kept none): the cluster is asked, and the InferenceService that's there is adopted, not swept."""
    cfg, cluster, prov, deps = await k8s_running(probe)
    path, now = prov.path(prov.name), time.time()
    store, state, sweeper = MemoryStore(), MemoryState(), Sweeper("ab12", prov.api)
    [rec] = await tick(cfg, store, state, deps, now=now, ksweep=sweeper)
    assert rec["state"] == WARM and rec["replicas"] == 1 and path in cluster.objects  # found, ready: warm in the same cycle
    assert rec["warm_at"] == now  # hold_minutes counts from when it was found
    found = [e for e in await store.gpu_events() if e["kind"] == "state" and e["detail"]["from"] == "unknown"]
    assert "with no record" in found[0]["detail"]["reason"]
    [rec] = await tick(cfg, store, state, deps, now=now + 60, ksweep=sweeper)
    assert rec["state"] == WARM and path in cluster.objects and not [c for c in cluster.calls if c[0] == "DELETE"]
    assert await accrued(store) > 0  # and billed from then on


async def test_a_deployment_nobody_can_say_anything_about_is_left_alone(probe, caplog):  # noqa: F811
    """No record, and the cluster can't be asked: that's not 'nothing runs'. Nothing is decided, saved or swept."""
    cfg, cluster, prov, deps = await k8s_running(probe)
    cluster.objects[f"{ISVC}/meritorder-old"] = {"metadata": {"name": "meritorder-old", "labels": prov.labels()}}
    store, state = MemoryStore(), MemoryState()

    async def unreachable():
        raise KubeError("connection refused")

    real, prov.existing = prov.existing, unreachable
    assert await tick(cfg, store, state, deps, ksweep=Sweeper("ab12", prov.api)) == []
    assert "can't say what runs" in caplog.text
    assert await store.get_setting(DEPLOY_SETTING + "gpu") is None and await state.get_json("deploy:gpu") is None
    assert not [c for c in cluster.calls if c[0] == "DELETE"]
    prov.existing = real  # the cluster answers again
    [rec] = await tick(cfg, store, state, deps, ksweep=Sweeper("ab12", prov.api))
    assert rec["state"] == WARM


async def test_an_old_record_in_redis_loses_to_the_kept_one(probe):  # noqa: F811
    """Redis restored from a snapshot taken before the deployment started: its record says off. The kept one is newer."""
    cfg, cluster, prov, deps = await k8s_running(probe)
    now = time.time()
    store, state = MemoryStore(), MemoryState()
    await store.set_setting(DEPLOY_SETTING + "gpu", warm(now))
    await state.set_json("deploy:gpu", {"state": API_ONLY, "since": now - 7200, "accrued_at": now - 3600})
    rec, published = await controller.read_record(store, state, "gpu")
    assert rec["state"] == WARM and not published
    [rec] = await tick(cfg, store, state, deps, now=now, ksweep=Sweeper("ab12", prov.api))
    assert rec["state"] == WARM and prov.path(prov.name) in cluster.objects
    # A current published record is the one used (the gateways' copy and the kept one are written together).
    await state.set_json("deploy:gpu", {**rec, "note": "published"})
    assert (await controller.read_record(store, state, "gpu")) == ({**rec, "note": "published"}, True)


async def test_a_cooldown_and_a_pending_stop_survive_a_flush(probe):  # noqa: F811
    cfg, cluster = k8s_config(), FakeCluster()
    prov = provisioner(cfg, cluster)
    deps = [Deployment(cfg.backends[0], cfg.models[0], prov)]
    now = time.time()
    store, state = MemoryStore(), MemoryState()
    await controller.save_record(store, state, "gpu", {"state": API_ONLY, "since": now - 60, "accrued_at": now - 60,
                                                       "cooldown_until": now + 1700, "reason": "provisioning failed; cooling down 30 min"})
    state = MemoryState()
    [rec] = await tick(cfg, store, state, deps, now=now)
    assert rec["cooldown_until"] == now + 1700 and rec["state"] == API_ONLY


async def test_skypilot_a_redis_flush_keeps_the_lease_renewed_and_the_time_billed(fake_sky, replicas):  # noqa: F811
    cfg = sky_config()
    fake_sky.add("mo-ab12-gpu-1", head_ip="10.0.0.1")
    fleet = Fleet(IDENT)
    prov = SkyPilotProvisioner(cfg.backends[0], cfg, fleet)
    deps = [Deployment(cfg.backends[0], cfg.models[0], prov)]
    now = time.time()
    state, store = MemoryState(), MemoryStore()
    await state.set_json("deploy:gpu", warm(now, endpoint="http://10.0.0.1:8000/v1"))
    await tick(cfg, store, state, deps, now=now, fleet=fleet)
    billed, renewals = await accrued(store), len([s for s in replicas.seen if s[1].endswith("/lease")])
    assert renewals >= 1

    state = MemoryState()  # Redis restarted empty; the same controller process
    for i in (1, 2, 3):
        fleet.forget()
        [rec] = await tick(cfg, store, state, deps, now=now + 60 * i, fleet=fleet)
    await settle(prov)
    assert rec["state"] == WARM and rec["endpoint"]
    assert len([s for s in replicas.seen if s[1].endswith("/lease")]) >= renewals + 3  # renewed every cycle
    assert await accrued(store) > billed  # three more minutes of GPU time in spend
    assert fake_sky.names() == {"mo-ab12-gpu-1"} and not fake_sky.calls("down")


async def test_skypilot_a_restarted_controller_after_a_flush_wants_what_ran(fake_sky, replicas):  # noqa: F811
    """A new controller process knows nothing (want is None) and used to read the missing record as 'want 0': the next
    cycle's status tore every cluster down."""
    cfg = sky_config()
    fake_sky.add("mo-ab12-gpu-1", head_ip="10.0.0.1")
    fake_sky.add("mo-ab12-gpu-2", head_ip="10.0.0.2")
    now = time.time()
    store = MemoryStore()
    await store.set_setting(DEPLOY_SETTING + "gpu", warm(now, replicas=2, endpoint="http://10.0.0.1:8000/v1"))
    await store.set_setting("gpu_controls", {"deployments": {"gpu": {"mode": "on", "replicas": 2, "by": "root"}}})
    fleet = Fleet(IDENT)
    prov = SkyPilotProvisioner(cfg.backends[0], cfg, fleet)
    [rec] = await tick(cfg, store, MemoryState(), [Deployment(cfg.backends[0], cfg.models[0], prov)], now=now, fleet=fleet)
    await settle(prov)
    assert prov.want == 2 and rec["state"] == WARM and rec["replicas"] == 2
    assert fake_sky.names() == {"mo-ab12-gpu-1", "mo-ab12-gpu-2"} and not fake_sky.calls("down")


async def test_skypilot_with_no_record_anywhere_the_clusters_that_exist_are_tracked_again(fake_sky, replicas):  # noqa: F811
    cfg = sky_config()
    fake_sky.add("mo-ab12-gpu-1", head_ip="10.0.0.1")
    fake_sky.add("mo-ab12-gpu-2", head_ip="10.0.0.2")
    fake_sky.add("mo-ab12-old-name-1")  # a backend since renamed: the sweep's, on a later cycle
    fleet = Fleet(IDENT)
    prov = SkyPilotProvisioner(cfg.backends[0], cfg, fleet)
    assert await prov.existing() == 2
    deps = [Deployment(cfg.backends[0], cfg.models[0], prov)]
    now = time.time()
    store, state = MemoryStore(), MemoryState()
    [rec] = await tick(cfg, store, state, deps, now=now, fleet=fleet)
    await settle(prov)
    assert rec["state"] == WARM and rec["replicas"] == 2 and prov.want == 2
    assert not fake_sky.calls("down")  # nothing swept on the cycle that had no record
    assert [s for s in replicas.seen if s[1].endswith("/lease")]  # leases renewed
    fleet.forget()
    await tick(cfg, store, state, deps, now=now + 60, fleet=fleet)
    await settle(prov)
    assert {"mo-ab12-gpu-1", "mo-ab12-gpu-2"} <= fake_sky.names() and "mo-ab12-old-name-1" not in fake_sky.names()
    assert await accrued(store) > 0


async def test_renewing_first_reads_the_kept_record_when_redis_cant_say(fake_sky, replicas):  # noqa: F811
    cfg = sky_config()
    fake_sky.add("mo-ab12-gpu-1", head_ip="10.0.0.1")
    prov = SkyPilotProvisioner(cfg.backends[0], cfg, Fleet(IDENT))
    deps = [Deployment(cfg.backends[0], cfg.models[0], prov)]
    store = MemoryStore()
    await store.set_setting(DEPLOY_SETTING + "gpu", warm(time.time()))

    class Down(MemoryState):
        async def get_json(self, key):
            raise ConnectionError("redis is down")

    for state in (MemoryState(), Down()):  # Redis empty, then Redis unreachable: Postgres says what runs
        prov.want = None
        out = await controller.renew_first(state, deps, store)
        assert out["gpu"].ready and prov.want == 1

    class NoPostgres(MemoryStore):
        async def get_setting(self, key):
            raise ConnectionError("postgres is down")

    prov.want = None  # neither can say, and this process hasn't asked for anything: nothing is renewed, nothing stopped
    assert await controller.renew_first(Down(), deps, NoPostgres()) == {}
    assert not fake_sky.calls("down")
