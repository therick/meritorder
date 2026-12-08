"""The replica gate under a flood of idle connections, KV events through the gate's keyed port, KV notes that survive a
Redis failure, placements of a GPU server the controller doesn't run, a Kubernetes resource of another install, the
scale-in wait across runs, and the sweep while one provisioner can't answer."""

from __future__ import annotations

import asyncio
import hashlib
import os
import shutil
import tempfile
import time

import pytest
from conftest import auth
from test_affinity import PRICE, stored
from test_kubernetes import ISVC, KSERVE_URL, FakeCluster, k8s_config, probe, provisioner, serving  # noqa: F401

from meritorder import controller, kube, kv_events, replica_gate
from meritorder.backends.mock import MockBackend
from meritorder.config import BackendConfig, KubernetesServe, ModelConfig, Route, ServeConfig
from meritorder.controller import tick
from meritorder.gpu import API_ONLY, DRAINING, WARM, Deployment, Status, decide
from meritorder.kube import INSTALL, KubeError, Sweeper
from meritorder.kv_events import DeploymentEvents, GateStream, Subscriber
from meritorder.replica_gate import MAX_UNVERIFIED, Gate
from meritorder.state import MemoryState
from meritorder.store import MemoryStore

KEY = "deployment-key"
KEY_SHA = hashlib.sha256(KEY.encode()).hexdigest()


def gate(**kw) -> Gate:
    return Gate(["true"], KEY_SHA, lease_seconds=900, port=0, upstream_port=1, gpu=lambda: {}, preflight=lambda: [], times=lambda: {}, **kw)


async def serve(g: Gate):
    server = await asyncio.start_server(g.handle, "127.0.0.1", 0, limit=replica_gate.MAX_HEAD)
    return server, server.sockets[0].getsockname()[1]


async def ask(port: int, path: str, key: str | None = KEY, method: str = "GET", wait: float = 3) -> bytes:
    r, w = await asyncio.open_connection("127.0.0.1", port)
    head = f"{method} {path} HTTP/1.1\r\nhost: x\r\n" + (f"authorization: Bearer {key}\r\n" if key else "") + "content-length: 0\r\n\r\n"
    w.write(head.encode())
    await w.drain()
    try:
        data = await asyncio.wait_for(r.read(), wait)
    except ConnectionResetError:
        data = b""
    w.close()
    return data


# ------------------------------------------------------------------ the gate: idle connections


async def test_idle_connections_without_the_key_cant_keep_the_lease_renewal_out():
    """As many idle connections as the gate holds unverified: the next one, the controller's keyed renewal, still gets in,
    and the connection that waited longest is the one closed."""
    g = gate()
    server, port = await serve(g)
    try:
        assert b"200 OK" in await ask(port, replica_gate.LEASE_PATH, method="POST") and g.renewed == 1
        idle = [await asyncio.open_connection("127.0.0.1", port) for _ in range(MAX_UNVERIFIED)]  # no key, no bytes
        await asyncio.sleep(0.2)
        assert len(g.unverified) == MAX_UNVERIFIED
        assert b"200 OK" in await ask(port, replica_gate.LEASE_PATH, method="POST") and g.renewed == 2
        assert len(g.unverified) <= MAX_UNVERIFIED
        first_reader, _ = idle[0]
        assert await asyncio.wait_for(first_reader.read(), 2) == b""  # the oldest idle one was closed for it
        for _ in range(20):  # and again, and again: a renewal never waits on the idle ones
            assert b"200 OK" in await ask(port, replica_gate.LEASE_PATH, method="POST")
        assert g.renewed == 22
        for _, w in idle:
            w.close()
        await asyncio.sleep(0.1)
        assert not g.unverified  # nothing is left counted once they're gone
    finally:
        server.close()


# ------------------------------------------------------------------ KV events through the gate


@pytest.fixture
def sock_path():
    d = tempfile.mkdtemp(prefix="mo", dir="/tmp")  # a Unix socket's path is short
    yield os.path.join(d, "kv.sock")
    shutil.rmtree(d, ignore_errors=True)


async def test_kv_events_reach_the_controller_only_through_the_gates_keyed_port(sock_path):
    """vLLM's side is a real ZeroMQ PUB socket bound to a Unix socket, as `--kv-events-config` with an ipc:// endpoint
    binds it. The gate reads it without pyzmq and relays it to a caller with the key; nobody else gets a byte of it."""
    import msgpack
    import zmq
    import zmq.asyncio

    pub = zmq.asyncio.Context.instance().socket(zmq.PUB)
    pub.bind(f"ipc://{sock_path}")
    g = gate(kv_events=sock_path)
    server, port = await serve(g)
    state = MemoryState()
    sub = Subscriber(state)
    kv_events.FLUSH_SECONDS, flush = 0.05, kv_events.FLUSH_SECONDS
    try:
        url = kv_events.gate_endpoint(f"http://127.0.0.1:{port}/v1")
        assert url == f"http://127.0.0.1:{port}/meritorder/kv-events"
        # Without the key, or with a wrong one: 401 and no events.
        assert b"401 Unauthorized" in await ask(port, replica_gate.KV_EVENTS_PATH, key=None)
        assert b"401 Unauthorized" in await ask(port, replica_gate.KV_EVENTS_PATH, key="nope")
        sub.sync("gpu", {"1": url}, {"authorization": f"Bearer {KEY}"})
        assert sub.following("gpu") == {"1"}
        token_ids = list(range(1000, 1032))
        payload = msgpack.packb([time.time(), [stored([b"\x01" * 32, b"\x02" * 32], session="kv-sess", token_ids=token_ids)]],
                                use_bin_type=True)
        for seq in range(300):  # a SUB socket misses what's sent before it has connected
            await pub.send_multipart([b"", seq.to_bytes(8, "big"), payload])
            await asyncio.sleep(0.02)
            if await state.get_json("kv:kv-sess"):
                break
        note = (await state.get_json("kv:kv-sess"))["gpu"]
        assert note["replica"] == "1" and note["held"] == note["tokens"] == 32
        # A big batch (a long frame) and an idle stretch (an empty record) both pass.
        big = msgpack.packb([time.time(), [stored([bytes([i]) * 32 for i in range(3, 40)], parent=b"\x02" * 32, session="kv-sess",
                                                  token_ids=list(range(16 * 37)))]], use_bin_type=True)
        assert len(big) > 255
        seq += 1
        await pub.send_multipart([b"", seq.to_bytes(8, "big"), big])
        for _ in range(100):
            await asyncio.sleep(0.02)
            if (await state.get_json("kv:kv-sess"))["gpu"]["tokens"] == 16 * 39:
                break
        assert (await state.get_json("kv:kv-sess"))["gpu"]["held"] == 16 * 39
        sub.sync("gpu", {}, None)
        await asyncio.sleep(0.05)
        assert sub.following("gpu") == set()
    finally:
        kv_events.FLUSH_SECONDS = flush
        await sub.close()
        server.close()
        pub.close(linger=0)


async def test_the_gate_sends_an_empty_record_while_nothing_happens_and_the_reader_skips_it(sock_path, monkeypatch):
    import zmq
    import zmq.asyncio

    monkeypatch.setattr(replica_gate, "KV_KEEPALIVE", 0.05)
    pub = zmq.asyncio.Context.instance().socket(zmq.PUB)
    pub.bind(f"ipc://{sock_path}")
    server, port = await serve(gate(kv_events=sock_path))
    stream = GateStream(f"http://127.0.0.1:{port}{replica_gate.KV_EVENTS_PATH}", {"x-api-key": KEY})
    try:
        reading = asyncio.ensure_future(stream.recv_multipart())
        await asyncio.sleep(0.3)  # several empty records by now: none is handed on
        assert not reading.done()
        for seq in range(100):
            await pub.send_multipart([b"topic", seq.to_bytes(8, "big"), b"payload"])
            await asyncio.sleep(0.02)
            if reading.done():
                break
        topic, seq_bytes, payload = reading.result()
        assert payload == b"payload" and len(seq_bytes) == 8
    finally:
        await stream.close()
        server.close()
        pub.close(linger=0)


async def test_a_gate_without_kv_events_or_before_vllm_publishes_says_so(sock_path):
    off, port = await serve(gate())
    early, early_port = await serve(gate(kv_events=sock_path))  # vLLM hasn't made its socket yet
    try:
        assert b"404 Not Found" in await ask(port, replica_gate.KV_EVENTS_PATH)
        assert b"503 Service Unavailable" in await ask(early_port, replica_gate.KV_EVENTS_PATH)
        stream = GateStream(f"http://127.0.0.1:{early_port}{replica_gate.KV_EVENTS_PATH}", {"authorization": f"Bearer {KEY}"})
        with pytest.raises(ConnectionError, match="503"):
            await stream.recv_multipart()
        await stream.close()
    finally:
        off.close()
        early.close()


def test_kubernetes_kv_events_need_the_port_declared_private():
    """A pod has no gate: vLLM's events port is open to whatever reaches the pod. Refused until the config says the
    port is limited to the controller; the default (off) and SkyPilot (no port at all) load as before."""
    k = KubernetesServe(cpu="4", memory="16Gi")
    with pytest.raises(ValueError, match="without authentication.*NetworkPolicy.*kv_events_private_network"):
        ServeConfig(model="ow", provisioner="kubernetes", kubernetes=k, kv_events=True)
    assert ServeConfig(model="ow", provisioner="kubernetes", kubernetes=k).kv_events is False
    assert ServeConfig(model="ow", provisioner="kubernetes", kubernetes=k, kv_events=True, kv_events_private_network=True).kv_events
    sky = ServeConfig(model="ow", provisioner="skypilot", kv_events=True)
    assert sky.kv_events and not sky.kv_events_private_network


# ------------------------------------------------------------------ KV notes when Redis fails


class FlakyState(MemoryState):
    fail = False

    async def set_json(self, key, value, ttl=None):
        if self.fail and key.startswith("kv:"):
            raise ConnectionError("redis is down")
        return await super().set_json(key, value, ttl)


async def test_a_failed_flush_keeps_the_sessions_marked_and_the_next_one_publishes_them():
    state = FlakyState()
    dep = DeploymentEvents("gpu", state)
    dep.receive("1", 0, [1.0, [stored([1, 2], session="a"), stored([3, 4], session="b")]])
    state.fail = True
    with pytest.raises(ConnectionError):
        await dep.flush()
    assert dep.dirty == {"a", "b"}  # nothing was written, nothing is forgotten
    state.fail = False
    assert await dep.flush() == 2 and not dep.dirty
    assert (await state.get_json("kv:a"))["gpu"]["held"] == 32 and (await state.get_json("kv:b"))["gpu"]["held"] == 32


async def test_an_eviction_seen_during_a_redis_failure_still_reaches_the_note():
    state = FlakyState()
    dep = DeploymentEvents("gpu", state)
    dep.receive("1", 0, [1.0, [stored([1, 2], session="a")]])
    await dep.flush()
    assert (await state.get_json("kv:a"))["gpu"]["held"] == 32  # warm
    dep.receive("1", 1, [2.0, [{"type": "AllBlocksCleared"}]])
    state.fail = True
    with pytest.raises(ConnectionError):
        await dep.flush()
    state.fail = False
    await dep.flush()
    assert (await state.get_json("kv:a"))["gpu"]["held"] == 0  # not left saying warm


async def test_a_change_that_arrives_while_a_note_is_written_is_published_by_the_next_flush():
    class Slow(MemoryState):
        async def set_json(self, key, value, ttl=None):
            if key == "kv:a" and not dep.last_seq.get("1"):
                dep.receive("1", 1, [2.0, [{"type": "AllBlocksCleared"}]])  # arrives mid-write
            return await super().set_json(key, value, ttl)

    state = Slow()
    dep = DeploymentEvents("gpu", state)
    dep.receive("1", 0, [1.0, [stored([1, 2], session="a")]])
    await dep.flush()
    assert dep.dirty == {"a"}
    await dep.flush()
    assert (await state.get_json("kv:a"))["gpu"]["held"] == 0


# ------------------------------------------------------------------ placements of a GPU server without `serve`


async def test_a_gpu_server_without_a_serve_section_has_its_placements_pruned_by_the_gateway(gateway, client):
    cfg = BackendConfig(name="own-gpu", kind="self_hosted", format="openai", mock_latency_ms=0, base_url="http://gpu.internal:8000/v1")
    assert cfg.serve is None and controller.deployments(gateway.cfg) == controller.deployments(gateway.cfg.model_copy(update={"backends": [cfg]}))
    gateway.backends["own-gpu"] = MockBackend(cfg)
    gateway.cfg.backends.append(cfg)
    gateway.cfg.models.append(ModelConfig(name="own-model", quality={"coding": 5, "general": 5},
                                          routes=[Route(backend="own-gpu", model="m", price=PRICE)]))
    now = time.time()
    await gateway.state.hset_json("placements:own-gpu", "expired", {"replica": None, "at": now - 7 * 3600})
    await gateway.state.hset_json("placements:own-gpu", "recent", {"replica": None, "at": now - 60})
    body = {"model": "own-model", "messages": [{"role": "user", "content": "hello"}]}
    r = await client.post("/v1/chat/completions", json=body, headers={**auth(), "x-session-id": "sess-own"})
    assert r.status_code == 200
    await gateway.drain()
    placed = await gateway.state.hgetall_json("placements:own-gpu")
    assert "expired" not in placed and "recent" in placed and len(placed) == 2  # the old one gone; this turn's and the recent one kept
    # Not on every turn: once per PLACEMENT_PRUNE_SECONDS for each such server.
    await gateway.state.hset_json("placements:own-gpu", "expired", {"replica": None, "at": now - 7 * 3600})
    await client.post("/v1/chat/completions", json=body, headers={**auth(), "x-session-id": "sess-own"})
    await gateway.drain()
    assert "expired" in await gateway.state.hgetall_json("placements:own-gpu")


# ------------------------------------------------------------------ Kubernetes: another install's resource


async def someone_elses(probe, api: str = "kserve"):  # noqa: F811
    cfg, cluster = k8s_config(), FakeCluster()
    theirs = provisioner(cfg, cluster)
    theirs.install = "zz99"
    await theirs.up(1)
    serving(cluster)
    probe.add(KSERVE_URL + "/v1")
    mine = provisioner(cfg, cluster)
    mine.install = "ab12"
    assert cluster.objects[mine.path(mine.name)]["metadata"]["labels"][INSTALL] == "zz99"
    return cfg, cluster, mine


async def test_no_record_and_someone_elses_resource_under_this_name_is_not_adopted(probe, caplog):  # noqa: F811
    cfg, cluster, mine = await someone_elses(probe)
    assert await mine.existing() == 0 and "belongs to another Merit Order install (zz99)" in caplog.text
    store, state = MemoryStore(), MemoryState()
    deps = [Deployment(cfg.backends[0], cfg.models[0], mine)]
    [rec] = await tick(cfg, store, state, deps, now=time.time(), ksweep=Sweeper("ab12", mine.api))
    assert rec.get("state", API_ONLY) == API_ONLY and not rec.get("burn_usd_per_hour")
    # This install's own, and one from before the install label existed, are still found.
    obj = cluster.objects[mine.path(mine.name)]
    obj["metadata"]["labels"][INSTALL] = "ab12"
    assert await mine.existing() == 1
    del obj["metadata"]["labels"][INSTALL]
    assert await mine.existing() == 1
    obj["metadata"]["labels"][INSTALL] = "zz99"
    obj["metadata"]["deletionTimestamp"] = "2026-12-07T00:00:00Z"
    assert await mine.existing() == 0


async def test_someone_elses_resource_is_never_deleted_by_a_stop(probe, caplog):  # noqa: F811
    cfg, cluster, mine = await someone_elses(probe)
    path = mine.path(mine.name)
    store, state = MemoryStore(), MemoryState()
    deps = [Deployment(cfg.backends[0], cfg.models[0], mine)]
    now = time.time()
    await tick(cfg, store, state, deps, now=now, ksweep=Sweeper("ab12", mine.api))
    await store.set_setting("gpu_controls", {"deployments": {"gpu": {"mode": "off", "drain": False, "at": now}}})
    await tick(cfg, store, state, deps, now=now + 60, ksweep=Sweeper("ab12", mine.api))
    assert path in cluster.objects
    await mine.down()  # asked outright (a record from before this fix says it runs): refused, and it returns at once
    assert path in cluster.objects and not [c for c in cluster.calls if c[0] == "DELETE"]
    assert "not deleting it" in caplog.text
    cluster.objects[path]["metadata"]["labels"][INSTALL] = "ab12"  # this install's own is deleted as before
    cluster.pods = []
    await mine.down()
    assert path not in cluster.objects


async def test_llmd_deployment_of_another_install_is_not_adopted_or_deleted(probe):  # noqa: F811
    cfg, cluster = k8s_config(api="llm-d", inference_pool="pool", endpoint="http://gateway.test/v1"), FakeCluster()
    mine = provisioner(cfg, cluster)
    mine.install = "ab12"
    path = mine.path(mine.name)
    cluster.objects[path] = {"metadata": {"name": mine.name, "labels": {INSTALL: "zz99"}, "resourceVersion": "1"}, "spec": {"replicas": 3}}
    assert await mine.existing() == 0
    await mine.down()
    assert path in cluster.objects
    cluster.objects[path]["metadata"]["labels"][INSTALL] = "ab12"
    assert await mine.existing() == 3


# ------------------------------------------------------------------ the scale-in wait


SERVE = ServeConfig(model="ow", scale_up_after_minutes=10, hold_minutes=30, drain_minutes=15, max_replicas=4)
READY = Status(ready=True, endpoint="http://gpu/v1", replicas=2)


def test_a_scale_in_wait_from_the_last_run_is_not_carried_into_the_next():
    t = 1_000_000.0
    rec = {"state": WARM, "replicas": 2, "since": t - 7200, "warm_at": t - 7200, "started_at": t - 8000, "endpoint": "http://gpu/v1"}
    rec, action = decide(rec, SERVE, 1, READY, t)  # the dip begins
    assert action is None and rec["scale_in_since"] == t
    rec, _ = decide(rec, SERVE, 0, READY, t + 60)  # demand gone: the stop's wait takes over
    assert rec["scale_in_since"] is None
    rec, _ = decide(rec, SERVE, 0, READY, t + 60 + 600)
    assert rec["state"] == DRAINING
    rec, action = decide(rec, SERVE, 0, READY, t + 60 + 600 + 900)
    assert rec["state"] == API_ONLY and action.kind == "down"
    t2 = t + 5 * 3600  # five hours later demand is back for 2 replicas
    rec, _ = decide(rec, SERVE, 2, Status(), t2)
    rec, action = decide(rec, SERVE, 2, Status(), t2 + 600)
    assert action is not None and action.kind == "up" and rec["replicas"] == 2
    rec, _ = decide(rec, SERVE, 2, READY, t2 + 900)
    assert rec["state"] == WARM
    t3 = t2 + 900 + 31 * 60  # warm past hold_minutes
    rec, action = decide(rec, SERVE, 1, READY, t3)  # one cycle's dip
    assert action is None and rec["scale_in_since"] == t3 and rec["replicas"] == 2
    rec, action = decide(rec, SERVE, 1, READY, t3 + 600)  # still lower after scale_up_after_minutes: now it goes
    assert action.kind == "scale" and rec["replicas"] == 1


def test_a_scale_in_wait_doesnt_survive_a_drain_that_demand_cut_short():
    t = 1_000_000.0
    rec = {"state": WARM, "replicas": 2, "since": t - 7200, "warm_at": t - 7200, "started_at": t - 8000, "endpoint": "http://gpu/v1",
           "scale_in_since": t - 3600}
    rec, _ = decide(rec, SERVE, 0, READY, t, force="off")
    assert rec["state"] == DRAINING and rec["scale_in_since"] is None
    rec, _ = decide(rec, SERVE, 2, READY, t + 60)
    assert rec["state"] == WARM
    rec, action = decide(rec, SERVE, 1, READY, t + 120)
    assert action is None and rec["scale_in_since"] == t + 120


# ------------------------------------------------------------------ the sweep while a provisioner can't answer


async def test_a_kubernetes_deployment_that_cant_answer_doesnt_stop_the_skypilot_sweep(probe, monkeypatch, caplog):  # noqa: F811
    """No record of the Kubernetes deployment and its cluster can't be asked, cycle after cycle. Its own sweep waits;
    SkyPilot's clusters are still swept."""
    cfg, cluster = k8s_config(), FakeCluster()
    prov = provisioner(cfg, cluster)
    prov.install = "ab12"
    cluster.objects[f"{ISVC}/meritorder-old"] = {"metadata": {"name": "meritorder-old", "labels": prov.labels()}}
    deps = [Deployment(cfg.backends[0], cfg.models[0], prov)]
    store, state = MemoryStore(), MemoryState()

    async def unreachable():
        raise KubeError("connection refused")

    prov.existing = unreachable
    swept = []

    async def sky_sweep(cfg_, store_, deps_, fleet):
        swept.append([d.backend.name for d in deps_])
        return []

    monkeypatch.setattr(controller, "sweep", sky_sweep)
    for i in range(3):
        assert await tick(cfg, store, state, deps, now=time.time() + i * 60, ksweep=Sweeper("ab12", prov.api)) == []
    assert swept == [[], [], []]  # every cycle, without the deployment nobody can say anything about
    assert not [c for c in cluster.calls if c[0] == "DELETE"]  # the Kubernetes sweep waited: nothing of that cluster is deleted
    assert "can't say what runs" in caplog.text


async def test_a_skypilot_deployment_that_cant_answer_doesnt_stop_the_kubernetes_sweep(probe, monkeypatch):  # noqa: F811
    from test_skypilot import IDENT, sky_config

    from meritorder.skypilot import Fleet, SkyPilotProvisioner

    kcfg, cluster = k8s_config(), FakeCluster()
    kprov = provisioner(kcfg, cluster)
    kprov.install = "ab12"
    old = f"{ISVC}/meritorder-old"
    cluster.objects[old] = {"metadata": {"name": "meritorder-old", "labels": {**kprov.labels(), kube.MANAGED: "meritorder-old"}}}
    scfg = sky_config()
    sky_backend = scfg.backends[0].model_copy(update={"name": "sky"})
    sprov = SkyPilotProvisioner(sky_backend, scfg, Fleet(IDENT))

    async def unreachable():
        raise RuntimeError("the SkyPilot API server isn't answering")

    sprov.existing = unreachable
    cfg = kcfg.model_copy(update={"backends": [*kcfg.backends, sky_backend]})
    deps = [Deployment(kcfg.backends[0], kcfg.models[0], kprov), Deployment(sky_backend, kcfg.models[0], sprov)]
    swept = []

    async def sky_sweep(*a):
        swept.append(1)
        return []

    monkeypatch.setattr(controller, "sweep", sky_sweep)
    store, state = MemoryStore(), MemoryState()
    now = time.time()
    await tick(cfg, store, state, deps, now=now, ksweep=Sweeper("ab12", kprov.api))  # the Kubernetes record is made: no sweep yet
    assert old in cluster.objects
    await tick(cfg, store, state, deps, now=now + 60, ksweep=Sweeper("ab12", kprov.api))
    assert old not in cluster.objects  # Kubernetes' leftovers go, though SkyPilot still can't answer
    assert swept == []  # and SkyPilot's clusters are left alone meanwhile
