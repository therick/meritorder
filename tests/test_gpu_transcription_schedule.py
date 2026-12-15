"""Speech to text on self-hosted GPUs, kept warm by a schedule, on spot when the math says so (docs/guides/gpus.md,
"Schedules", "Spot math"; docs/guides/speech-and-hipaa.md). SkyPilot, vLLM and every provider are stand-ins: nothing
is launched and no API is called."""

from __future__ import annotations

import json
import math
from datetime import UTC, date, datetime, timedelta

import pytest
from conftest import ADMIN_KEY, auth
from test_skypilot import IDENT, fake_sky, replicas, settle  # noqa: F401

from meritorder import controller, gpu, schedule, skypilot, spot
from meritorder.config import BackendConfig, Config, ModelConfig, Price, Route, ServeConfig
from meritorder.controller import measure_demand, replica_value, tick
from meritorder.gpu import API_ONLY, DRAINING, PROVISIONING, WARM, Demand, Deployment, Status, desired_replicas, load_in_replicas
from meritorder.skypilot import Fleet, SkyPilotProvisioner
from meritorder.state import MemoryState
from meritorder.store import MemoryStore

ET = "America/New_York"
BUSINESS = {"tz": ET, "weekdays": "mon-fri", "hours": "07:00-19:00", "min_replicas": 1}


def ts(iso: str) -> float:
    return datetime.fromisoformat(iso).timestamp()


def serve(**kw) -> ServeConfig:
    return ServeConfig(model="stt", **kw)


# ------------------------------------------------------------------ schedules


def test_days_and_hours_parse_and_bad_ones_are_refused():
    assert schedule.parse_days("mon-fri") == frozenset(range(5))
    assert schedule.parse_days("fri-mon") == frozenset({4, 5, 6, 0})
    assert schedule.parse_days(["sat", "Sunday"]) == frozenset({5, 6})
    assert schedule.parse_days("daily") == frozenset(range(7))
    assert schedule.parse_hours("07:00-19:00") == (420, 1140)
    assert schedule.parse_hours("22:00-06:00") == (1320, 360)
    assert schedule.parse_hours("00:00-24:00") == (0, 1440)
    for bad in ("7-7", "25:00-26:00", "09:00", "nope"):
        with pytest.raises(ValueError):
            schedule.parse_hours(bad)
    with pytest.raises(ValueError):
        schedule.parse_days("funday")
    with pytest.raises(ValueError, match="unknown timezone"):
        serve(schedule={"tz": "Mars/Olympus", "hours": "07:00-19:00"})
    with pytest.raises(ValueError, match="more than max_replicas"):
        serve(schedule={**BUSINESS, "min_replicas": 9}, max_replicas=2)
    with pytest.raises(ValueError, match="schedule_outside is off"):
        serve(schedule=BUSINESS, schedule_outside="off", min_replicas=1)
    s = serve(schedule=BUSINESS)  # one window, or a list
    assert len(s.schedule) == 1 and s.schedule[0].min_replicas == 1


def test_business_hours_in_new_york_across_both_daylight_saving_changes():
    s = serve(schedule=BUSINESS)
    # Monday 9 March 2026, the day after clocks went forward (EDT, UTC-4): opens 11:00 UTC.
    assert schedule.floor_at(s, ts("2026-03-09T10:59:00+00:00"))[0] == 0
    assert schedule.floor_at(s, ts("2026-03-09T11:00:00+00:00"))[0] == 1
    assert schedule.floor_at(s, ts("2026-03-09T22:59:00+00:00"))[0] == 1
    assert schedule.floor_at(s, ts("2026-03-09T23:00:00+00:00"))[0] == 0
    # Friday 6 March, the week before (EST, UTC-5): opens 12:00 UTC.
    assert schedule.floor_at(s, ts("2026-03-06T11:30:00+00:00"))[0] == 0
    assert schedule.floor_at(s, ts("2026-03-06T12:00:00+00:00"))[0] == 1
    # Monday 2 November, after clocks went back (EST): 12:00 UTC again.
    assert schedule.floor_at(s, ts("2026-11-02T11:59:00+00:00"))[0] == 0
    assert schedule.floor_at(s, ts("2026-11-02T12:00:00+00:00"))[0] == 1
    # The weekend: nothing.
    assert schedule.floor_at(s, ts("2026-03-07T15:00:00+00:00"))[0] == 0
    # Next change from Friday evening: Monday's opening, at the wall clock's 07:00 across the change on Sunday 8 March.
    d = schedule.describe(s, ts("2026-03-07T00:30:00+00:00"))  # Friday 19:30 EST
    assert d["min_replicas"] == 0 and not d["in_window"] and d["next_change"]["at"] == ts("2026-03-09T11:00:00+00:00")
    assert d["next_change"]["iso"] == "2026-03-09T07:00-04:00" and d["next_change"]["min_replicas"] == 1


def test_warm_up_starts_the_cold_start_before_the_window_and_the_next_change_says_when():
    s = serve(schedule=BUSINESS)
    at = ts("2026-12-14T06:50:00-05:00")  # Monday, 10 min before opening
    assert schedule.floor_at(s, at, warmup_minutes=12)[0] == 1
    assert schedule.floor_at(s, at, warmup_minutes=5)[0] == 0
    d = schedule.describe(s, at, warmup_minutes=12)
    assert d["warming"] and not d["in_window"] and d["next_change"]["at"] == ts("2026-12-14T19:00:00-05:00")
    early = schedule.describe(s, ts("2026-12-14T06:00:00-05:00"), warmup_minutes=12)
    assert early["next_change"]["at"] == ts("2026-12-14T06:48:00-05:00")  # when the warm-up begins
    inside = schedule.describe(s, ts("2026-12-14T18:00:00-05:00"), warmup_minutes=12)
    assert inside["in_window"] and inside["remaining_seconds"] == 3600
    assert schedule.remaining_seconds(s, ts("2026-12-14T18:00:00-05:00")) == 3600
    assert schedule.remaining_seconds(s, ts("2026-12-14T20:00:00-05:00")) == 0
    assert schedule.describe(serve(), 0) is None


def test_holidays_overnight_windows_and_several_windows():
    s = serve(schedule=[BUSINESS, {"tz": "Europe/London", "weekdays": "sat", "hours": "22:00-06:00", "min_replicas": 2}],
              holidays=[date(2026, 12, 25)])
    assert schedule.floor_at(s, ts("2026-12-25T10:00:00-05:00"))[0] == 0  # Christmas, a Friday
    assert schedule.floor_at(s, ts("2026-12-24T10:00:00-05:00"))[0] == 1
    assert schedule.floor_at(s, ts("2026-12-26T23:00:00+00:00"))[0] == 2  # Saturday night in London
    assert schedule.floor_at(s, ts("2026-12-27T05:59:00+00:00"))[0] == 2  # into Sunday morning
    assert schedule.floor_at(s, ts("2026-12-27T06:00:00+00:00"))[0] == 0
    d = schedule.describe(s, ts("2026-12-24T20:00:00-05:00"))
    assert d["next_change"]["at"] == ts("2026-12-26T22:00:00+00:00")  # Christmas skipped: the London window is next


# ------------------------------------------------------------------ transcription demand and capacity


def stt_config(hipaa_api: bool = False, **serve_kw) -> Config:
    model = ModelConfig(name="stt", kind="transcription", hf_id="openai/whisper-large-v3-turbo", routes=[
        Route(backend="gpu-stt", model="whisper"),
        Route(backend="api-cheap", model="whisper-1", price=Price(per_second=0.0001)),
        Route(backend="api-baa", model="gpt-4o-transcribe", price=Price(per_second=0.0001)),
    ])
    api = [BackendConfig(name="api-cheap", format="openai", base_url="https://cheap.test/v1"),
           BackendConfig(name="api-baa", format="openai", base_url="https://baa.test/v1")]
    gpu_b = BackendConfig(name="gpu-stt", kind="self_hosted", format="openai", gpu_cost_per_hour=0.8, capacity_audio_seconds_per_second=50,
                          capacity_streams=20, serve=ServeConfig(model="stt", provisioner="static", static_url="http://gpu.test/v1", **serve_kw))
    cfg = Config(backends=[gpu_b, *api], models=[model])
    cfg.models[0].routes[1].price = Price(per_second=0.00005)  # the cheap API, not under a BAA
    cfg.models[0].routes[2].price = Price(per_second=0.0001)  # the HIPAA-eligible one
    object.__setattr__(cfg.backends[2], "hipaa", True)  # the data policy's flag (another change adds the field)
    return cfg


def audio_row(seconds: float, stream: bool = False) -> dict:
    return {"ts": datetime.now(UTC) - timedelta(minutes=30), "served_model": "stt", "requested_model": "stt", "floor": None, "served_api_cost": seconds * 0.0001,
            "status": 200, "upgraded": False, "units": seconds, "stream": stream}


async def test_transcription_demand_is_audio_seconds_valued_at_the_overflow_price():
    cfg = stt_config()
    store = MemoryStore()
    for _ in range(36):
        await store.record(audio_row(1000))  # 36,000 s of files in the last hour: 10 audio seconds a second
    await store.record(audio_row(7200, stream=True))  # two hours of live audio: 2 streams on average
    rows = await store.demand_rows(datetime.fromtimestamp(0, UTC))
    [r] = rows
    assert r["units"] == 43200 and r["stream_units"] == 7200
    dep = Deployment(backend=cfg.backends[0], model=cfg.models[0], provisioner=None)
    d, how = measure_demand(dep, cfg, rows, [])
    assert d.kind == "transcription" and d.audio_seconds_per_second == 10 and d.streams == 2
    assert d.usd_per_hour == pytest.approx(12 * 3600 * 0.00005) and how["overflow_backend"] == "api-cheap"  # $2.16/h
    object.__setattr__(cfg.backends[0], "hipaa", True)
    d, how = measure_demand(dep, cfg, rows, [])
    assert how["overflow_backend"] == "api-baa" and d.usd_per_hour == pytest.approx(12 * 3600 * 0.0001) and how["hipaa"]
    # Capacity in the same units: 10/50 of a replica's file capacity, plus 2/20 of its streams.
    assert load_in_replicas(d, cfg.backends[0]) == pytest.approx(0.3)
    s = cfg.backends[0].serve
    assert desired_replicas(s, 0.8, 0, d, load=0.3) == 1
    big = Demand(usd_per_hour=100, audio_seconds_per_second=80, streams=0, kind="transcription")
    assert desired_replicas(s, 0.8, 0, big, load=load_in_replicas(big, cfg.backends[0])) == 3  # 1.6 / 0.7 target
    # A chat model's demand is unchanged: tokens over capacity_tokens_per_second.
    chat = Demand(usd_per_hour=10, tokens_per_second=1400)
    assert load_in_replicas(chat, BackendConfig(name="x", format="openai", capacity_tokens_per_second=1000)) == 1.4


async def test_transcription_without_a_per_second_api_price_uses_what_requests_cost():
    cfg = stt_config()
    for r in cfg.models[0].routes[1:]:
        r.price = Price(input=2.5, output=10)
    store = MemoryStore()
    await store.record(audio_row(3600))
    dep = Deployment(backend=cfg.backends[0], model=cfg.models[0], provisioner=None)
    d, how = measure_demand(dep, cfg, await store.demand_rows(datetime.fromtimestamp(0, UTC)), [])
    assert d.usd_per_hour == pytest.approx(0.36) and how["usd_per_audio_second"] is None and "no API route" in how["basis"]


def test_vllm_serves_speech_models_without_chat_only_flags():
    cfg = stt_config()
    args = gpu.vllm_command(cfg.backends[0], cfg)
    assert args[:3] == ["vllm", "serve", "openai/whisper-large-v3-turbo"]
    assert "--enable-prefix-caching" not in args and "--scheduling-policy" not in args and "--tokenizer-mode" not in args
    cfg.models[0].hf_id = "mistralai/Voxtral-Mini-3B-2507"
    args = gpu.vllm_command(cfg.backends[0], cfg)
    assert args[-6:] == ["--tokenizer-mode", "mistral", "--config-format", "mistral", "--load-format", "mistral"]
    cfg.models[0].hf_id = "mistralai/Voxtral-Mini-4B-Realtime-2602"
    assert gpu.vllm_command(cfg.backends[0], cfg)[-2:] == ["--tokenizer-mode", "mistral"]
    cfg.backends[0].serve.vllm_args = "--tokenizer_mode mistral"
    assert "--tokenizer-mode" not in gpu.vllm_command(cfg.backends[0], cfg)  # set in vllm_args: left to it


def test_a_speech_deployment_gets_an_image_that_decodes_audio():
    from meritorder.config import SPEECH_IMAGE

    cfg, _ = sky_stt()
    cfg = Config.model_validate({**cfg.model_dump(), "backends": [{**cfg.backends[0].model_dump(exclude={"serve"}),
                                 "serve": cfg.backends[0].serve.model_dump(exclude={"image"})}, *[x.model_dump() for x in cfg.backends[1:]]]})
    assert SPEECH_IMAGE == "vllm/vllm-openai:v0.32.0" and cfg.backends[0].serve.image == SPEECH_IMAGE  # not the CUDA 12.9 build
    assert ServeConfig(model="chat").image == "vllm/vllm-openai:v0.32.0-cu129"  # chat models keep theirs
    raw = cfg.model_dump()
    raw["backends"][0]["serve"]["image"] = "registry.example/whisper:1"
    assert Config.model_validate(raw).backends[0].serve.image == "registry.example/whisper:1"  # an image of your own stays
    # Voxtral needs mistral_common[audio], which vLLM's images don't have: an image of your own, or refused.
    raw = cfg.model_dump()
    raw["models"][0]["hf_id"] = "mistralai/Voxtral-Mini-3B-2507"
    del raw["backends"][0]["serve"]["image"]
    with pytest.raises(ValueError, match=r"mistral_common\[audio\]"):
        Config.model_validate(raw)
    raw["backends"][0]["serve"]["image"] = "registry.example/voxtral:1"
    Config.model_validate(raw)


# ------------------------------------------------------------------ the spot math


def test_expected_life_and_the_launch_rule():
    assert spot.expected_life(0, 2) == 2
    assert spot.expected_life(0.5, 2) == pytest.approx((1 - math.exp(-1)) / 0.5)
    assert spot.expected_life(1, 0) == 0
    # $3/h of traffic, $0.40 spot, 12 min cold start, 20% margin, 10 h of window left, one preemption every 10 h.
    e = spot.evaluate(0.40, 3.0, 0.1, 10, 12, 0.2)
    life = math.exp(-0.1 * 0.2) * (1 - math.exp(-1)) / 0.1  # gets through its start, then E[min(T, H)]
    start = 0.48 * (1 - math.exp(-0.1 * 0.2)) / 0.1  # $0.48/h with the margin, paid until ready or preempted
    assert e["expected_life_hours"] == pytest.approx(life, abs=1e-3) and e["savings_usd_per_hour"] == pytest.approx(2.52)
    assert e["start_cost_usd"] == pytest.approx(start, abs=1e-4) and e["pays"]
    assert e["expected_savings_usd"] == pytest.approx(2.52 * life - start, abs=1e-3)
    assert e["breakeven_minutes"] == pytest.approx(start / 2.52 * 60, abs=0.1)
    od = spot.evaluate(1.0, 2.0, 0, 0.5, 12, 0.2)
    assert od["start_cost_usd"] == pytest.approx(0.24) and od["expected_life_hours"] == 0.5
    # Traffic barely above the price: the start doesn't pay back before it's preempted.
    poor = spot.evaluate(0.40, 0.50, 4.0, 10, 12, 0.2)
    assert not poor["pays"] and poor["breakeven_minutes"] > poor["expected_life_hours"] * 60
    assert spot.evaluate(1.0, 0.5, 0, 1, 12, 0.2)["breakeven_minutes"] is None
    # On-demand with λ = 0 over hold_minutes is the controller's own start test (price × margin × start_factor).
    s = ServeConfig(model="m", hold_minutes=30, margin=0.2)
    need = 1.0 * 1.2 * gpu.start_factor(s, 12)
    assert not spot.evaluate(1.0, need - 0.01, 0, 0.5, 12, 0.2)["pays"] and spot.evaluate(1.0, need + 0.01, 0, 0.5, 12, 0.2)["pays"]


def test_choose_spot_on_demand_or_api():
    good_spot = spot.evaluate(0.4, 3, 0.05, 8, 12, 0.2)
    od = spot.evaluate(0.8, 3, 0, 8, 12, 0.2)
    assert spot.choose(good_spot, od, required=False) == "spot"
    churny = spot.evaluate(0.4, 0.9, 12.0, 8, 12, 0.2)  # preempted every 5 minutes: seldom gets through a 12-minute start
    assert not churny["pays"] and spot.choose(churny, od, required=False) == "on_demand"
    neither = spot.evaluate(0.8, 0.5, 0, 8, 12, 0.2)
    assert spot.choose(churny, neither, required=False) == "api"
    # Required by the schedule though nothing pays: the cheaper per hour of service, spot's restarts counted.
    restarts = churny["usd_per_hour"] + churny["hazard_per_hour"] * churny["start_cost_usd"]
    assert restarts == pytest.approx(0.4 + 0.48 * (1 - math.exp(-2.4)), abs=1e-3) and restarts > 0.8
    assert spot.choose(churny, neither, required=True) == "on_demand"
    calmer = spot.evaluate(0.4, 0.5, 2.0, 8, 12, 0.2)  # 0.4 + 0.48 × (1 − e^-0.4) = $0.56 an hour of service
    assert not calmer["pays"] and spot.choose(calmer, neither, required=True) == "spot"
    assert "spot: no offer" in spot.reason("on_demand", None, od, 8, 3)
    assert spot.choose(None, None, required=True) == "api"
    line = spot.reason("spot", good_spot, od, 8, 3)
    assert line.startswith("spot: traffic worth $3.00/h for 480 min") and "breaks even after" in line and "on-demand $0.80/h" in line


def test_hazard_starts_from_the_published_rate_and_learns_from_this_install():
    h = spot.hazard("aws", None, {}, now=1000)
    assert h["per_hour"] == pytest.approx(-math.log(0.5) / 730) and h["source"] == "aws published"
    assert spot.hazard("azure", None, {})["per_hour"] == pytest.approx(0.05) and spot.hazard("gcp", None, {})["per_hour"] == pytest.approx(1 / 24)
    assert spot.hazard("runpod", None, {})["source"] == "assumed" and spot.hazard("aws", 0.2, {})["prior_per_hour"] == 0.2
    e = spot.add_hours({}, "aws", 10, 1000)
    e = spot.add_preemption(e, "aws", 1000)
    e = spot.add_preemption(e, "aws", 1000)
    h = spot.hazard("aws", None, e, now=1000)
    assert h["per_hour"] == pytest.approx((h["prior_per_hour"] * spot.PRIOR_HOURS + 2) / (spot.PRIOR_HOURS + 10))
    assert h["observed_preemptions"] == 2 and h["observed_hours"] == 10
    later = spot.hazard("aws", None, e, now=1000 + spot.DECAY_HALF_LIFE_DAYS * 86400)
    assert later["observed_preemptions"] == 1 and later["per_hour"] < h["per_hour"]  # a quiet fortnight halves the evidence


def test_a_replicas_value_is_its_share_capped_by_its_capacity():
    d = Demand(usd_per_hour=10, audio_seconds_per_second=100, kind="transcription")
    # load 2.0 replicas at full capacity; 2.857 at 70%: the first two take a full share each, the third the rest.
    assert replica_value(d, 2.0, 0.7, 1) == pytest.approx(10 / 2.857, rel=1e-3)
    assert replica_value(d, 2.0, 0.7, 3) == pytest.approx(10 * 0.857 / 2.857, rel=1e-3)
    assert replica_value(d, 2.0, 0.7, 4) == 0
    assert replica_value(d, 0.2, 0.7, 1) == 10 and replica_value(d, 0.2, 0.7, 2) == 0


# ------------------------------------------------------------------ the controller


class Prov:
    """A provisioner stand-in with spot offers, like SkyPilot's."""

    def __init__(self, spot_price=0.35, od_price=0.80, cloud="aws"):
        self.calls, self.ready, self.spot = [], False, None
        self.preempted, self._held = [], set()
        self.prices = {"spot": {"usd_per_hour": spot_price, "cloud": cloud, "region": "us-east-1", "instance_type": "g6.xlarge"} if spot_price else None,
                       "on_demand": {"usd_per_hour": od_price, "cloud": cloud, "region": "us-east-1", "instance_type": "g6.xlarge"} if od_price else None}

    async def status(self):
        return Status(ready=self.ready, endpoint="http://gpu.test/v1" if self.ready else None, replicas=1 if self.ready else 0)

    async def offers(self):
        return {**self.prices, "avoided": []}

    @property
    def use_spot(self):
        return bool(self.spot)

    async def expected_price(self):
        return self.prices["spot"] if self.spot is not False and self.prices["spot"] else self.prices["on_demand"]

    async def up(self, n):
        self.calls.append(("up", n))

    async def scale(self, n):
        self._held.clear()
        self.calls.append(("scale", n))

    async def down(self):
        self.calls.append(("down",))


def sky_stt(**serve_kw) -> tuple[Config, BackendConfig]:
    cfg = stt_config()
    b = cfg.backends[0]
    b.serve = ServeConfig(model="stt", provisioner="skypilot", accelerators="L4:1", clouds=["aws"], use_spot=True, scale_up_after_minutes=0,
                          **serve_kw)
    return cfg, b


async def test_a_schedule_starts_replicas_before_the_window_with_no_demand_and_stops_them_after(monkeypatch):
    cfg, b = sky_stt(schedule=BUSINESS, schedule_outside="off", cold_start_minutes=10)
    store, state, prov = MemoryStore(), MemoryState(), Prov()
    deps = [Deployment(backend=b, model=cfg.models[0], provisioner=prov)]
    [rec] = await tick(cfg, store, state, deps, now=ts("2026-12-14T06:00:00-05:00"))
    assert rec["state"] == API_ONLY and prov.calls == [] and rec["note"].startswith("outside the schedule (next window from 2026-12-14T06:50")
    assert rec["schedule"]["next_change"]["at"] == ts("2026-12-14T06:50:00-05:00")
    [rec] = await tick(cfg, store, state, deps, now=ts("2026-12-14T06:51:00-05:00"))
    assert rec["state"] == PROVISIONING and prov.calls == [("up", 1)] and rec["schedule"]["warming"]
    # Nothing pays (no traffic) but the window requires it: spot, cheaper per hour of service at this hazard.
    assert rec["spot"]["mode"] == "spot" and rec["spot"]["required"] and prov.spot is True
    assert "spot $0.35/h" in rec["reason"] and "never breaks even" in rec["reason"]
    prov.ready = True
    [rec] = await tick(cfg, store, state, deps, now=ts("2026-12-14T07:01:00-05:00"))
    assert rec["state"] == WARM and rec["schedule"]["in_window"] and rec["spot"]["horizon_hours"] == pytest.approx(11.983, abs=0.01)
    [rec] = await tick(cfg, store, state, deps, now=ts("2026-12-14T19:01:00-05:00"))
    assert rec["state"] == DRAINING and "outside the schedule" in rec["reason"]


async def test_outside_the_window_demand_decides_and_inside_the_floor_holds():
    cfg, b = sky_stt(schedule=BUSINESS, cold_start_minutes=10)
    store, state, prov = MemoryStore(), MemoryState(), Prov()
    deps = [Deployment(backend=b, model=cfg.models[0], provisioner=prov)]
    [rec] = await tick(cfg, store, state, deps, now=ts("2026-12-13T12:00:00-05:00"))  # Sunday, no traffic
    assert rec["state"] == API_ONLY and rec["note"] is None and rec["desired"] == 0
    for _ in range(36):
        await store.record(audio_row(1000))  # 10 audio s/s: $1.80/h at the cheap API's $0.003/min
    [rec] = await tick(cfg, store, state, deps, now=datetime.now(UTC).timestamp())
    assert rec["demand"]["kind"] == "transcription" and rec["demand_audio_seconds_per_second"] == 10
    assert rec["demand_usd_per_hour"] == pytest.approx(1.8)


async def test_spot_launch_when_it_pays_on_demand_when_spot_doesnt_and_api_when_neither():
    cfg, b = sky_stt(cold_start_minutes=12)
    store, state = MemoryStore(), MemoryState()
    for _ in range(36):
        await store.record(audio_row(1000))  # $1.80/h of traffic, 10 audio s/s: a fifth of a replica
    now = datetime.now(UTC).timestamp()
    prov = Prov(spot_price=0.35, od_price=0.80)
    deps = [Deployment(backend=b, model=cfg.models[0], provisioner=prov)]
    [rec] = await tick(cfg, store, state, deps, now=now)
    assert rec["spot"]["mode"] == "spot" and prov.calls == [("up", 1)] and rec["spot"]["spot"]["pays"]
    assert rec["spot"]["horizon_hours"] == 0.5 and "expected life" in rec["reason"]

    # A cloud that preempts every 5 minutes: spot never pays back its start; on-demand does.
    b.serve.spot_interruption_per_hour = 12.0
    store2, prov2 = MemoryStore(), Prov(spot_price=0.35, od_price=0.80)
    for _ in range(36):
        await store2.record(audio_row(1000))
    [rec] = await tick(cfg, store2, MemoryState(), [Deployment(backend=b, model=cfg.models[0], provisioner=prov2)], now=now)
    assert rec["spot"]["mode"] == "on_demand" and not rec["spot"]["spot"]["pays"] and prov2.spot is False
    assert prov2.calls == [("up", 1)] and rec["gpu_usd_per_hour"] == 0.80

    # On-demand too dear as well: the APIs keep it.
    store3, prov3 = MemoryStore(), Prov(spot_price=0.35, od_price=5.0)
    for _ in range(36):
        await store3.record(audio_row(1000))
    [rec] = await tick(cfg, store3, MemoryState(), [Deployment(backend=b, model=cfg.models[0], provisioner=prov3)], now=now)
    assert rec["spot"]["mode"] == "api" and prov3.calls == [] and rec["state"] == API_ONLY and rec["desired"] == 0
    assert "API only" in rec["spot"]["reason"] and "never breaks even" in rec["spot"]["reason"]


async def test_after_a_preemption_the_math_runs_again_at_once(monkeypatch):
    cfg, b = sky_stt(cold_start_minutes=12)
    store, state = MemoryStore(), MemoryState()
    for _ in range(36):
        await store.record(audio_row(1000))
    prov = Prov(spot_price=0.35, od_price=0.80)
    deps = [Deployment(backend=b, model=cfg.models[0], provisioner=prov)]
    now = datetime.now(UTC).timestamp()
    await tick(cfg, store, state, deps, now=now)
    prov.ready = True
    [rec] = await tick(cfg, store, state, deps, now=now + 60)
    assert rec["state"] == WARM
    # Preempted: the provisioner holds it and says so; the controller counts it, re-does the math, and launches again.
    prov.ready = False
    prov._held.add("c-1")
    prov.preempted.append({"at": now + 120, "cluster": "c-1", "cloud": "aws", "region": "us-east-1", "instance_type": "g6.xlarge"})
    [rec] = await tick(cfg, store, state, deps, now=now + 120)
    assert rec["spot_exposure"]["aws"]["preemptions"] == 1 and rec["preemptions"][-1]["region"] == "us-east-1"
    assert rec["spot"]["hazard"]["observed_preemptions"] == 1 and rec["spot"]["mode"] == "spot"
    assert prov.calls[-1] == ("scale", 1) and rec["reason"].startswith("preempted; launching again on spot")
    assert prov.preempted == [] and not prov._held
    # Preempted over and over (600 times in an hour of spot here): spot stops paying; on-demand doesn't either at $5. Every
    # replica was lost, so the deployment stops and the APIs take the traffic.
    prov.prices["on_demand"]["usd_per_hour"] = 5.0
    rec["spot_exposure"] = {"aws": {"hours": 1.0, "preemptions": 600.0, "at": now + 130}}
    await controller.save_record(store, state, b.name, rec)
    prov._held.add("c-1")
    prov.preempted.append({"at": now + 180, "cluster": "c-1", "cloud": "aws", "region": "us-east-1"})
    [rec] = await tick(cfg, store, state, deps, now=now + 180)
    assert rec["spot"]["mode"] == "api" and rec["state"] == API_ONLY and prov.calls[-1] == ("down",)
    assert "preempted; not started again" in rec["reason"]


async def test_skypilot_notices_a_preemption_sets_the_region_aside_and_launches_elsewhere(fake_sky, replicas, monkeypatch):  # noqa: F811
    monkeypatch.setenv("FAKE_SKY_ANY_OF", "1")
    offers = [{"usd_per_hour": 0.35, "cloud": "AWS", "region": "us-east-1", "instance_type": "g6.xlarge"},
              {"usd_per_hour": 0.41, "cloud": "AWS", "region": "us-east-2", "instance_type": "g6.xlarge"}]
    od = [{"usd_per_hour": 0.80, "cloud": "AWS", "region": "us-east-1", "instance_type": "g6.xlarge"}]

    def placements(acc, clouds, regions, use_spot):
        found = offers if use_spot else od
        return {"best": min(found, key=lambda o: o["usd_per_hour"]), "pairs": sorted([["aws", o["region"]] for o in found]), "offers": found}

    monkeypatch.setattr(gpu, "catalog_placements", placements)
    cfg, b = sky_stt(cold_start_minutes=12)
    b.serve = b.serve.model_copy(update={"clouds": ["aws"]})
    prov = SkyPilotProvisioner(b, cfg, Fleet(IDENT))
    assert (await prov.offers())["spot"]["region"] == "us-east-1" and (await prov.offers())["on_demand"]["usd_per_hour"] == 0.80
    await prov.up(1)
    await settle(prov)
    first = fake_sky.state()["clusters"][prov.cluster(1)]
    assert first["spot"] is True and fake_sky.calls("launch")[0][6]["resources"]["any_of"] == [{"infra": "aws", "ports": [8000]}]
    st = await prov.status()
    assert st.ready
    # The cloud takes the machine back (AWS deletes it).
    state_ = fake_sky.state()
    state_["clusters"].clear()
    fake_sky.path.write_text(json.dumps(state_))
    prov.fleet.forget()
    st = await prov.status()
    assert not st.ready and [r["status"] for r in st.replicas_info] == ["PREEMPTED"] and st.usd_per_hour == 0
    assert len(fake_sky.calls("launch")) == 1  # held for the controller's decision
    [p] = prov.preempted
    assert (p["cloud"], p["region"]) == ("aws", "us-east-1") and ("preempted", {k: p[k] for k in p if k != "at"}) in prov.drain_events()
    assert (await prov.offers())["spot"]["region"] == "us-east-2"  # us-east-1 set aside
    prov.spot = True
    await prov.scale(1)
    await settle(prov)
    launch = fake_sky.calls("launch")[-1][6]["resources"]
    assert launch["any_of"] == [{"infra": "aws/us-east-2", "ports": [8000]}] and launch["use_spot"] is True
    assert fake_sky.state()["clusters"][prov.cluster(1)]["region"] == "us-east-2"
    # On-demand after the math says so: the next launch asks for it.
    prov.spot = False
    assert prov.task_config("x")["resources"]["use_spot"] is False
    # Set-asides end.
    prov._avoid = {k: 0 for k in prov._avoid}
    assert prov.avoided() == set() and await prov._pairs() is None
    b.serve.on_demand_fallback = False
    assert (await prov.offers())["on_demand"] is None


async def test_a_spot_replica_stopped_by_the_cloud_counts_as_preempted(fake_sky, replicas):  # noqa: F811
    cfg, b = sky_stt()
    prov = SkyPilotProvisioner(b, cfg, Fleet(IDENT))
    await prov.up(1)
    await settle(prov)
    assert (await prov.status()).ready
    st = fake_sky.state()
    st["clusters"][prov.cluster(1)]["status"] = "STOPPED"  # Azure's eviction policy: deallocated, disk billing
    fake_sky.path.write_text(json.dumps(st))
    prov.fleet.forget()
    await prov.status()
    assert prov.preempted and prov.preempted[0]["status"] == "STOPPED"
    # An on-demand replica that goes away is a crash, not a preemption: launched again the usual way.
    prov2 = SkyPilotProvisioner(b, cfg, Fleet(IDENT))
    prov2.spot = False
    prov2.want = 0
    assert prov2.use_spot is False


# ------------------------------------------------------------------ routing, HIPAA, the console


def gpu_and_api_gateway(monkeypatch, seen: list, max_concurrency: int | None = None):
    """A transcription model with a self-hosted route and an API route, both answering through stand-ins."""
    import copy

    import httpx
    from conftest import TEST_CONFIG, MemoryState, MemoryStore, build_gateway

    from meritorder.config import build_config

    monkeypatch.setenv("MO_TEST_KEY", "k")
    raw = copy.deepcopy(TEST_CONFIG)
    raw["backends"] = {
        "api": {"kind": "api", "format": "openai", "base_url": "https://api.example/v1", "auth": {"type": "api_key", "value_env": "MO_TEST_KEY"}},
        "gpu-stt": {"kind": "self_hosted", "format": "openai", "base_url": "http://gpu.test/v1", "gpu_cost_per_hour": 0.8,
                    "max_concurrency": max_concurrency,
                    "serve": {"model": "stt", "provisioner": "static", "static_url": "http://gpu.test/v1"}}}
    raw["models"] = {"stt": {"kind": "transcription", "hf_id": "openai/whisper-large-v3-turbo",
                             "routes": [{"backend": "api", "model": "whisper-1", "price": {"per_second": 0.0001}},
                                        {"backend": "gpu-stt", "model": "whisper"}]},
                     "chat": {"quality": {"coding": 3, "general": 3}, "routes": [{"backend": "api", "model": "c", "price": {"input": 1, "output": 1}}]}}
    raw["baseline_model"] = "chat"
    gw = build_gateway(build_config(raw, quiet=True), store=MemoryStore(), state=MemoryState())

    def answer(request: httpx.Request) -> httpx.Response:
        seen.append(request.url.host)
        return httpx.Response(200, json={"text": "hi", "usage": {"type": "duration", "seconds": 3}})

    for b in gw.backends.values():
        b.client = httpx.AsyncClient(transport=httpx.MockTransport(answer))
    return gw


async def test_a_warm_gpu_takes_transcriptions_first_and_the_api_the_overflow(monkeypatch):
    import wave
    from io import BytesIO

    import httpx
    from conftest import TEST_KEY

    from meritorder.app import create_app

    buf = BytesIO()
    with wave.open(buf, "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(8000)
        w.writeframes(b"\0\0" * 8000 * 3)
    files = {"file": ("talk.wav", buf.getvalue(), "audio/wav")}
    seen: list = []
    gw = gpu_and_api_gateway(monkeypatch, seen, max_concurrency=1)
    app = create_app(gateway=gw)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        async def send():
            r = await client.post("/v1/audio/transcriptions", headers={"authorization": f"Bearer {TEST_KEY}"}, files=files, data={"model": "stt"})
            assert r.status_code == 200, r.text
            return r.headers["x-meritorder-backend"]

        assert await send() == "api"  # the GPU isn't running: the API serves
        await gw.state.set_json("deploy:gpu-stt", {"state": "warm", "endpoint": "http://gpu.test/v1", "replicas": 1})
        await gw.refresh_deployments()
        assert await send() == "gpu-stt"  # warm: it goes first, though its route has no price
        release = gw.inflight.acquire("gpu-stt", 60)  # full (max_concurrency 1): the next one overflows to the API
        assert await send() == "api"
        release()
        assert await send() == "gpu-stt" and gw.inflight.count("gpu-stt") == 0  # each request let go of its slot
    assert seen == ["api.example", "gpu.test", "api.example", "gpu.test"]


class HipaaBackend(BackendConfig):
    """BackendConfig with the data policy's `hipaa` field, as #79 adds it: set from the configuration like any field."""

    hipaa: bool = False


def hipaa_config(**serve_kw) -> Config:
    cfg = stt_config()
    raw = cfg.backends[0].model_dump(exclude={"serve"})
    serve_ = {"model": "stt", "provisioner": "skypilot", "accelerators": "L4:1", "clouds": ["aws"], **serve_kw}
    b = HipaaBackend.model_validate({**raw, "hipaa": True, "serve": serve_})
    return Config(backends=[b, *cfg.backends[1:]], models=cfg.models)


def test_hipaa_gpus_run_on_aws_only_over_a_private_or_encrypted_path():
    assert hipaa_config(ssh_tunnel="always").backends[0].hipaa is True
    hipaa_config(private_network=True)  # SkyPilot's aws.use_internal_ips, checked before each launch
    with pytest.raises(ValueError, match="plain HTTP on public IPs"):
        hipaa_config()  # ssh_tunnel auto: the gate's port, over the internet
    with pytest.raises(ValueError, match="must run on AWS only"):
        hipaa_config(ssh_tunnel="always", clouds=["aws", "lambda"])
    # Kubernetes: only with the gateways in the cluster.
    with pytest.raises(ValueError, match="run the gateways in the cluster"):
        hipaa_config(provisioner="kubernetes", clouds=[], kubernetes={"cpu": "8", "memory": "32Gi"})
    hipaa_config(provisioner="kubernetes", clouds=[], private_network=True, kubernetes={"cpu": "8", "memory": "32Gi"})
    # A server you run: https, or a network of your own.
    with pytest.raises(ValueError, match=r"plain HTTP \(http://gpu.test/v1\)"):
        hipaa_config(provisioner="static", clouds=[], static_url="http://gpu.test/v1")
    hipaa_config(provisioner="static", clouds=[], static_url="https://gpu.example/v1")
    hipaa_config(provisioner="static", clouds=[], static_url="http://10.0.0.5:8000/v1", private_network=True)
    # Not hipaa: no such rules.
    cfg, _ = sky_stt()
    assert cfg.backends[0].serve.ssh_tunnel == "auto"
    # The flag read the way it is until #79's field lands (an attribute on the backend).
    cfg, b = sky_stt()
    object.__setattr__(b, "hipaa", True)
    with pytest.raises(ValueError, match="plain HTTP"):
        Config.model_validate(cfg.model_dump() | {"backends": [b, *cfg.backends[1:]]})


async def test_a_hipaa_launch_needs_skypilots_encrypted_disks_and_private_ips(fake_sky, replicas, monkeypatch):  # noqa: F811
    cfg = hipaa_config(private_network=True, regions=["us-east-1"], use_spot=True)
    monkeypatch.setattr(gpu, "catalog_placements", lambda *a: {"best": {"usd_per_hour": 0.35, "cloud": "AWS", "region": "us-east-1"},
                                                               "pairs": [["aws", "us-east-1"]], "offers": []})
    seen: dict = {"us-east-1": {"disk_encrypted": False, "use_internal_ips": True}}

    async def fake_call(req, timeout=None):
        if req["op"] == "aws_config":
            assert req["regions"] == ["us-east-1"]
            return seen
        return await real_call(req, timeout=timeout or skypilot.SKY_TIMEOUT)

    real_call = skypilot.sky_call
    monkeypatch.setattr(skypilot, "sky_call", fake_call)
    prov = SkyPilotProvisioner(cfg.backends[0], cfg, Fleet(IDENT))
    await prov.up(1)
    await settle(prov)
    assert fake_sky.calls("launch") == [] and "disk_encrypted" in prov._failed[prov.cluster(1)][1]
    seen["us-east-1"] = {"disk_encrypted": True, "use_internal_ips": False}
    with pytest.raises(skypilot.SkyError, match="use_internal_ips"):
        await prov.hipaa_check()
    seen["us-east-1"] = {"disk_encrypted": True, "use_internal_ips": True}
    await prov.hipaa_check()
    # Through the SSH tunnel, private IPs aren't needed; encrypted disks still are.
    tunneled = hipaa_config(ssh_tunnel="always", regions=["us-east-1"])
    seen["us-east-1"] = {"disk_encrypted": True, "use_internal_ips": False}
    await SkyPilotProvisioner(tunneled.backends[0], tunneled, Fleet(IDENT)).hipaa_check()
    # Not hipaa: SkyPilot isn't asked.
    plain, _ = sky_stt()
    seen.clear()
    await SkyPilotProvisioner(plain.backends[0], plain, Fleet(IDENT)).hipaa_check()


def test_skypilots_aws_settings_are_read_as_a_launch_reads_them(monkeypatch):
    """The `aws_config` operation, run against a stand-in for SkyPilot's config module."""
    import sys
    import types

    calls = []
    mod = types.ModuleType("sky.skypilot_config")
    mod.get_effective_region_config = lambda cloud, region, keys, default_value: calls.append((cloud, region, keys)) or region == "us-east-1"
    pkg = types.ModuleType("sky")
    pkg.skypilot_config = mod
    monkeypatch.setitem(sys.modules, "sky", pkg)
    monkeypatch.setitem(sys.modules, "sky.skypilot_config", mod)
    ns: dict = {"__name__": "x"}
    exec(skypilot._SKY_SCRIPT, ns)
    out = ns["OPS"]["aws_config"]({"regions": ["us-east-1", "us-west-2"]})
    assert out == {"us-east-1": {"disk_encrypted": True, "use_internal_ips": True}, "us-west-2": {"disk_encrypted": False, "use_internal_ips": False}}
    assert ("aws", "us-east-1", ("disk_encrypted",)) in calls
    assert ns["OPS"]["aws_config"]({}) == {"": {"disk_encrypted": False, "use_internal_ips": False}}


async def test_the_gpus_page_gets_the_schedule_the_spot_math_and_the_units(client, gateway):
    b = BackendConfig(name="gpu-stt", kind="self_hosted", format="openai", gpu_cost_per_hour=0.8,
                      serve=ServeConfig(model="small", provisioner="static", static_url="http://gpu.test/v1", schedule=[BUSINESS],
                                        holidays=[date(2026, 12, 25)], spot_interruption_per_hour=0.02))
    gateway.cfg.backends.append(b)
    rec = {"state": "warm", "replicas": 1, "schedule": {"min_replicas": 1, "in_window": True, "next_change": {"at": 1, "min_replicas": 0}},
           "spot": {"mode": "spot", "reason": "spot: ..."}, "demand": {"kind": "transcription", "unit": "audio seconds"},
           "demand_audio_seconds_per_second": 10.0, "demand_streams": 2.0}
    await gateway.state.set_json("deploy:gpu-stt", rec)
    r = (await client.get("/v1/reports/gpu", headers=auth(ADMIN_KEY))).json()
    [d] = [x for x in r["deployments"] if x["backend"] == "gpu-stt"]
    assert d["spec"]["schedule"] == [{**BUSINESS}] and d["spec"]["holidays"] == ["2026-12-25"] and d["spec"]["schedule_outside"] == "demand"
    assert d["spec"]["spot_interruption_per_hour"] == 0.02 and d["spec"]["capacity_streams"] == 32 and d["spec"]["hipaa"] is False
    assert d["schedule"]["next_change"]["min_replicas"] == 0 and d["spot"]["mode"] == "spot" and d["demand_streams"] == 2.0


def test_the_docs_example_loads_and_means_what_it_says(monkeypatch):
    """The speech guide's Whisper-on-AWS-spot example, as written there."""
    from pathlib import Path

    import yaml

    from meritorder.config import build_config

    doc = (Path(__file__).parent.parent / "docs" / "guides" / "speech-and-hipaa.md").read_text()
    start = doc.index("```yaml\n", doc.index("Example: Whisper on an AWS L4")) + 8
    raw = yaml.safe_load(doc[start: doc.index("```\n", start)])
    monkeypatch.setenv("AZURE_OPENAI_ENDPOINT", "https://example.openai.azure.com")
    monkeypatch.setenv("AZURE_OPENAI_API_KEY", "k")
    raw["models"]["chat"] = {"quality": {"general": 3}, "routes": [{"backend": "azure-openai-baa", "model": "c", "price": {"input": 1, "output": 1}}]}
    raw["baseline_model"] = "chat"
    cfg = build_config(raw, quiet=True)
    b = cfg.backend("gpu-whisper")
    s = b.serve
    assert s.schedule_outside == "off" and s.schedule[0].tz == ET and s.holidays == [date(2026, 12, 25), date(2027, 1, 1)]
    assert s.use_spot and s.clouds == ["aws"] and s.ssh_tunnel == "always" and b.capacity_audio_seconds_per_second == 60
    assert schedule.floor_at(s, ts("2026-12-14T06:55:00-05:00"), warmup_minutes=s.cold_start_minutes)[0] == 1
    assert schedule.floor_at(s, ts("2026-12-25T10:00:00-05:00"))[0] == 0
    assert gpu.overflow_price(cfg.model("whisper-turbo"), cfg) == (0.0001, "azure-openai-baa")
    assert s.choices == ["L4:1", "A10G:1", "L40S:1"] and s.capacity_factor("L40S:1") == 2.0 and s.image == "vllm/vllm-openai:v0.32.0"


# ------------------------------------------------------------------ several GPU types


def test_accelerators_as_a_list_or_a_string():
    s = ServeConfig(model="m", accelerators=["L4:1", "A10G:1"], capacity_factors={"A10G": 0.8})
    assert s.accelerators == "L4:1" and s.choices == ["L4:1", "A10G:1"] and s.capacity_factor("A10G:1") == 0.8
    assert s.capacity_factor("L4:1") == 1.0 and s.capacity_factor(None) == 1.0
    assert ServeConfig.model_validate(s.model_dump()).choices == ["L4:1", "A10G:1"]  # what the console saves comes back the same
    one = ServeConfig(model="m", accelerators="H100:8")
    assert one.choices == ["H100:8"] and gpu.gpu_count(one.accelerators) == 8
    with pytest.raises(ValueError, match="same GPU count"):
        ServeConfig(model="m", accelerators=["L4:1", "L4:2"])
    with pytest.raises(ValueError, match="SkyPilot only"):
        ServeConfig(model="m", provisioner="static", accelerators=["L4:1", "A10G:1"])
    with pytest.raises(ValueError, match="empty"):
        ServeConfig(model="m", accelerators=[])


class MultiProv(Prov):
    def __init__(self, prices: dict):
        super().__init__()
        self.by = prices
        self.accelerator = self.ranking = None

    async def offers(self):
        first = next(iter(self.by.values()))
        return {"by_accelerator": self.by, **first, "avoided": []}


def gpu_offer(usd, region="us-east-1"):
    return {"usd_per_hour": usd, "cloud": "aws", "region": region, "instance_type": "x"}


async def test_the_spot_math_picks_the_gpu_type_that_saves_the_most():
    cfg, b = sky_stt(cold_start_minutes=12)
    b.serve = b.serve.model_copy(update={"accelerator_choices": ["L4:1", "A10G:1", "L40S:1"], "capacity_factors": {"A10G": 0.8, "L40S": 2.0}})
    store, state = MemoryStore(), MemoryState()
    for _ in range(36 * 8):
        await store.record(audio_row(1000))  # 80 audio s/s, $14.40/h: more than one L4 carries
    prov = MultiProv({"L4:1": {"spot": gpu_offer(0.35), "on_demand": gpu_offer(0.80)},
                      "A10G:1": {"spot": gpu_offer(0.45), "on_demand": gpu_offer(1.01)},
                      "L40S:1": {"spot": gpu_offer(0.90), "on_demand": gpu_offer(1.86)}})
    deps = [Deployment(backend=b, model=cfg.models[0], provisioner=prov)]
    [rec] = await tick(cfg, store, state, deps, now=datetime.now(UTC).timestamp())
    sd = rec["spot"]
    # One L4 carries 50 audio s/s here; the L40S twice that. The load is 1.6 L4s, 0.8 L40S: at 70%, 2.3 and 1.1 replicas.
    assert sd["accelerator"] == "L40S:1" and sd["mode"] == "spot" and prov.accelerator == "L40S:1"
    assert sd["ranking"][0] == "L40S:1" and set(sd["ranking"]) == {"L4:1", "A10G:1", "L40S:1"}
    gains = {o["accelerator"]: o["expected_savings_usd"] for o in sd["options"]}
    assert gains["L40S:1"] > gains["L4:1"] > gains["A10G:1"] and sd["reason"].startswith("L40S:1: spot:")
    assert rec["desired"] == 2 and prov.calls == [("up", 2)] and rec["gpu_usd_per_hour"] == 0.90  # sized in L40S
    # Only the L4 has an offer now: it's chosen, and sized in L4s.
    prov2 = MultiProv({"L4:1": {"spot": gpu_offer(0.35), "on_demand": gpu_offer(0.80)}, "A10G:1": {"spot": None, "on_demand": None}})
    [rec] = await tick(cfg, store, MemoryState(), [Deployment(backend=b, model=cfg.models[0], provisioner=prov2)],
                       now=datetime.now(UTC).timestamp())
    assert rec["spot"]["accelerator"] == "L4:1" and rec["desired"] == 3  # 80 / (50 × 0.7) = 2.3


async def test_after_a_preemption_skypilot_tries_the_other_gpu_types_in_order(fake_sky, replicas, monkeypatch):  # noqa: F811
    prices = {"L4:1": [("us-east-1", 0.35), ("us-east-2", 0.41)], "A10G:1": [("us-east-1", 0.45)], "L40S:1": [("us-east-2", 0.90)]}

    def placements(acc, clouds, regions, use_spot):
        found = [{"usd_per_hour": p if use_spot else p * 2.3, "cloud": "AWS", "region": r, "instance_type": acc} for r, p in prices[acc]]
        return {"best": min(found, key=lambda o: o["usd_per_hour"]), "pairs": sorted([["aws", o["region"]] for o in found]), "offers": found}

    monkeypatch.setattr(gpu, "catalog_placements", placements)
    cfg, b = sky_stt()
    b.serve = b.serve.model_copy(update={"accelerators": "L4:1", "accelerator_choices": ["L4:1", "A10G:1", "L40S:1"]})
    prov = SkyPilotProvisioner(b, cfg, Fleet(IDENT))
    offers = await prov.offers()
    assert set(offers["by_accelerator"]) == {"L4:1", "A10G:1", "L40S:1"} and offers["spot"]["usd_per_hour"] == 0.35
    # Before any preemption: every type, each anywhere in the allowed clouds, in serve.accelerators' order.
    ordered = await prov._ordered()
    assert ordered == [{"accelerators": a, "infra": "aws", "ports": [8000]} for a in ("L4:1", "A10G:1", "L40S:1")]
    # After one in us-east-1, with the math's ranking: each type's other places, cheapest first.
    prov._avoid[("aws", "us-east-1")] = 1e12
    prov.ranking, prov.accelerator = ["A10G:1", "L4:1"], "A10G:1"
    ordered = await prov._ordered()
    assert [(e["accelerators"], e.get("infra")) for e in ordered] == [("A10G:1", "aws/us-east-1"), ("L4:1", "aws/us-east-2")]
    await prov.up(1)
    await settle(prov)
    res = fake_sky.calls("launch")[-1][6]["resources"]
    assert res["accelerators"] == "A10G:1" and "any_of" not in res and res["ordered"][1] == {"accelerators": "L4:1", "infra": "aws/us-east-2", "ports": [8000]}
    # A10G only offered in us-east-1, set aside: it keeps its one place rather than none. A single type: any_of, as before.
    single, b1 = sky_stt()
    assert await SkyPilotProvisioner(b1, single, Fleet(IDENT))._ordered() is None
