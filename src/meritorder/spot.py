"""Whether a spot replica is worth starting, honestly (docs/05-gpu-autoscaling.md#spot-math).

A replica is worth starting when what it's expected to save over its expected life is more than its start costs:

    cost           = price × (1 + margin)                        an hour, as the controller's break-even counts it
    savings_rate   = api_usd_per_hour − cost
                     api_usd_per_hour: what the traffic it would take costs at API prices, capped by what one replica
                     can carry (its capacity at target_utilization)
    expected_life  = e^(−λc) × (1 − e^(−λH)) / λ                (H when λ = 0: on-demand)
                     T: time to preemption, exponential with hazard λ per hour; c: the cold start, in hours; H: how
                     long the demand is expected to last (the schedule window still to run, else hold_minutes, the
                     least a start is kept for). e^(−λc): the chance it gets through its start; then E[min(T, H)].
    start_cost     = cost × (1 − e^(−λc)) / λ                    (c × cost when λ = 0: paid while it starts, serving
                                                                  nothing, until it's ready or preempted)
    expected_gain  = savings_rate × expected_life − start_cost   start when > 0
    breakeven      = start_cost / savings_rate                   hours of life it needs to pay for its start

E[min(T, H)] is the honest form of min(H, 1/λ): a replica preempted early serves less, and one that outlives the
demand is stopped. With λ = 0 and H = hold_minutes this is exactly the controller's break-even test for a start
(gpu.start_factor), so spot and on-demand are judged by one rule.

The hazard λ: ``serve.spot_interruption_per_hour`` when set, else a per-cloud default from what each cloud publishes
(SPOT_DEFAULTS), updated by the preemptions this install has seen: a Gamma-Poisson posterior mean,

    λ = (λ₀ × PRIOR_HOURS + preemptions) / (PRIOR_HOURS + spot_hours)

with both counts decayed by half every DECAY_HALF_LIFE_DAYS, so a quiet month brings it back toward the published rate.
"""

from __future__ import annotations

import math
import time

# Spot interruptions per hour, per cloud, before this install has seen any. Each is what the cloud publishes, turned
# into an hourly hazard; set serve.spot_interruption_per_hour to use your own.
#
# - aws: the Spot Instance Advisor's "frequency of interruption", the share of capacity Spot reclaimed over the trailing
#   month, in bands <5%, 5-10%, 10-15%, 15-20%, >20% (https://aws.amazon.com/ec2/spot/instance-advisor/; its data,
#   https://spot-bid-advisor.s3.amazonaws.com/spot-advisor-data.json). On 12 December 2026 the GPU types this is for
#   were mostly in the top band: g6.xlarge and g6.4xlarge in us-east-1 and us-west-2, g6.2xlarge in us-west-2, g5.xlarge
#   in all three US regions checked. The top band has no upper edge; it's taken as 50% a month:
#   λ = −ln(1 − 0.5) / 730 h ≈ 0.00095 per hour.
# - azure: the eviction rate Azure shows for each size and region is the chance of an eviction in the next hour, from the
#   last 7 days, in bands 0-5% … 20+% (https://learn.microsoft.com/azure/virtual-machines/spot-vms). Taken as the top
#   of the lowest band: 0.05 per hour.
# - gcp: Google publishes no rate. Its capacity history (`gcloud beta compute advice capacity-history`) gives a daily
#   preemption rate per zone and machine type, which isn't a hazard either (preempted VMs over VMs that stopped that
#   day). Assumed: one preemption a day, 1/24 per hour, until this install has seen its own.
# - others (Kubernetes spot node pools, RunPod's interruptible pods, ...): nothing published; 0.05 per hour.
SPOT_DEFAULTS = {"aws": -math.log(0.5) / 730, "azure": 0.05, "gcp": 1 / 24}
OTHER_DEFAULT = 0.05
PRIOR_HOURS = 48.0  # the published rate counts as this many spot hours of evidence; this install's own soon outweighs it
DECAY_HALF_LIFE_DAYS = 14.0
AVOID_MINUTES = 60  # after a preemption, the (cloud, region) it happened in isn't launched in again for this long


def prior(cloud: str | None, configured: float | None) -> tuple[float, str]:
    """The hazard before this install's own preemptions count, and where it comes from."""
    if configured is not None:
        return float(configured), "configured"
    c = (cloud or "").lower()
    if c in SPOT_DEFAULTS:
        return SPOT_DEFAULTS[c], f"{c} published"
    return OTHER_DEFAULT, "assumed"


def decay(exposure: dict, now: float) -> dict:
    """Spot hours and preemptions per cloud, decayed to ``now``."""
    out = {}
    for cloud, e in (exposure or {}).items():
        dt = max(now - float(e.get("at") or now), 0.0)
        k = 0.5 ** (dt / (DECAY_HALF_LIFE_DAYS * 86400))
        out[cloud] = {"hours": float(e.get("hours") or 0) * k, "preemptions": float(e.get("preemptions") or 0) * k, "at": now}
    return out


def add_hours(exposure: dict, cloud: str, hours: float, now: float) -> dict:
    e = decay(exposure, now)
    c = e.setdefault((cloud or "unknown").lower(), {"hours": 0.0, "preemptions": 0.0, "at": now})
    c["hours"] += hours
    return e


def add_preemption(exposure: dict, cloud: str, now: float) -> dict:
    e = decay(exposure, now)
    c = e.setdefault((cloud or "unknown").lower(), {"hours": 0.0, "preemptions": 0.0, "at": now})
    c["preemptions"] += 1
    return e


def hazard(cloud: str | None, configured: float | None, exposure: dict | None, now: float | None = None) -> dict:
    """Preemptions per hour for a spot replica on ``cloud``: the published (or configured) rate, updated by this install's
    own spot hours and preemptions there. With no cloud named (SkyPilot picks), the highest of the allowed clouds' is
    the caller's to pass."""
    lam0, source = prior(cloud, configured)
    e = decay(exposure or {}, now or time.time()).get((cloud or "unknown").lower(), {})
    hours, seen = e.get("hours", 0.0), e.get("preemptions", 0.0)
    lam = (lam0 * PRIOR_HOURS + seen) / (PRIOR_HOURS + hours)
    return {"per_hour": lam, "prior_per_hour": lam0, "source": source, "observed_hours": round(hours, 1),
            "observed_preemptions": round(seen, 2)}


def expected_life(lam: float, horizon_hours: float) -> float:
    """E[min(T, H)] for T exponential with rate ``lam`` per hour: hours a replica is expected to serve."""
    if horizon_hours <= 0:
        return 0.0
    if lam <= 0:
        return horizon_hours
    return (1 - math.exp(-lam * horizon_hours)) / lam


def evaluate(price: float, api_usd_per_hour: float, lam: float, horizon_hours: float, cold_start_minutes: float,
             margin: float) -> dict:
    """The math for one replica at ``price`` an hour (see the module's docstring). ``pays``: expected_gain > 0.

    A preemption can come during the start as well: the start is paid until it's ready or preempted, whichever is
    first (E[min(T, cold)]), and the replica serves only if it gets through its start (probability e^(−λ·cold))."""
    cost = price * (1 + margin)
    rate = api_usd_per_hour - cost
    cold = max(cold_start_minutes, 0.0) / 60
    life = math.exp(-lam * cold) * expected_life(lam, horizon_hours)
    start = expected_life(lam, cold) * cost
    gain = rate * life - start
    return {"usd_per_hour": round(price, 4), "savings_usd_per_hour": round(rate, 4), "expected_life_hours": round(life, 3),
            "mean_hours_to_preemption": round(1 / lam, 1) if lam > 0 else None, "hazard_per_hour": round(lam, 5),
            "start_cost_usd": round(start, 4), "expected_savings_usd": round(gain, 4),
            "breakeven_minutes": round(start / rate * 60, 1) if rate > 0 else None, "pays": gain > 0}


def choose(spot: dict | None, on_demand: dict | None, required: bool) -> str:
    """spot, on_demand or api, from the two evaluations (either may be missing: no offer). The one expected to save more
    when either pays. When neither pays but the replica is required (a schedule or min_replicas keeps it), the one with
    the lower expected cost an hour of service: a spot replica's price plus its restarts (each preemption pays a cold
    start again) against on-demand's price."""
    paying = [(o["expected_savings_usd"], name) for name, o in (("spot", spot), ("on_demand", on_demand)) if o and o["pays"]]
    if paying:
        return max(paying)[1]
    if not required:
        return "api"
    costs = [(service_cost(o), name) for name, o in (("spot", spot), ("on_demand", on_demand)) if o]
    return min(costs)[1] if costs else "api"


def service_cost(e: dict) -> float:
    """What an hour of service costs on one option: its price, plus for spot the starts paid again after preemptions
    (λ × the start cost)."""
    return e["usd_per_hour"] + e["hazard_per_hour"] * e["start_cost_usd"]


def reason(mode: str, spot: dict | None, on_demand: dict | None, horizon_hours: float, api_usd_per_hour: float) -> str:
    """One line with the math behind the choice, for the deployment's reason and the console."""
    def one(name: str, o: dict | None) -> str:
        if not o:
            return f"{name}: no offer"
        life = f"{o['expected_life_hours'] * 60:.0f} min expected life"
        if o.get("mean_hours_to_preemption"):
            life += f" (preempted every {o['mean_hours_to_preemption']:.0f} h on average)"
        be = f", breaks even after {o['breakeven_minutes']:.0f} min" if o["breakeven_minutes"] is not None else ", never breaks even"
        return f"{name} ${o['usd_per_hour']:.2f}/h: saves ${o['savings_usd_per_hour']:.2f}/h × {life} − ${o['start_cost_usd']:.2f} start = " \
               f"${o['expected_savings_usd']:.2f}{be}"
    head = {"spot": "spot", "on_demand": "on-demand", "api": "API only"}[mode]
    return (f"{head}: traffic worth ${api_usd_per_hour:.2f}/h for {horizon_hours * 60:.0f} min; "
            + "; ".join(one(n, o) for n, o in (("spot", spot), ("on-demand", on_demand)) if o is not None or n == "spot"))
