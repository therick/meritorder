"""Where a request's data goes, and a caller's policy about it (decision 72, docs/06-auth-and-spend.md#data-policy).

Each backend has a provider (who receives what's sent: anthropic, bedrock, azure_openai, vertex...) and two facts the
operator states from their agreement with it: whether it keeps no prompts or outputs (zero retention) and whether it may
train on them. Unknown stays unknown: the gateway never guesses a retention term.

A caller (Blackstart's facade, or anyone) can say, per request, which providers may receive it and whether zero
retention is required:

    X-MeritOrder-Allowed-Providers: anthropic, bedrock
    X-MeritOrder-Zero-Retention: required

Routes to other providers, or (when required) to providers not stated as zero-retention, are left out, as a team's
allowed_backends would be. If every route was refused by the policy, the request is refused with 403 ``data_policy``,
naming the rule. If a route the policy allows is only down or busy, that's an outage: auto re-routes a session to another
model the policy allows, and otherwise the answer is a 503 (with Retry-After) that names the routes the policy left out.
GET /v1/routes lists each named route's candidates with these facts, so a caller can check its policy before sending.

HIPAA (docs/06-auth-and-spend.md#hipaa): a backend is HIPAA-eligible only when the operator says so (``hipaa: true``:
covered by a BAA they signed, for a service the provider lists as HIPAA-eligible); never from its provider's name, and a
self-hosted one no more than any other, since the infrastructure under it may not be covered. ``X-MeritOrder-HIPAA:
required``, or a team's ``data_policy.hipaa: required``, keeps the request to such backends, and the gateway keeps no
copy of its content (response cache, stored responses, background mode, judged labels) and sends it nowhere else.

A team's ``data_policy`` applies to every request of the team, whatever its headers say; a header can only tighten it.
The API other modules use:

    policy = policy_for(team, headers)   # the policy a request is under (team's and caller's), or None
    allows(backend_cfg, policy)          # may this backend receive it (True when policy is None)
    policy.refuses(backend_cfg)          # or why not, in words for a 403 (refusal(policy, why))
    no_content_kept(policy)              # HIPAA: the gateway must keep none of its content
    effective_headers(team, headers)     # the headers with the policy written in, for everything after the entry point
    carried(headers)                     # the policy headers to put on the gateway's own calls about the request
"""

from __future__ import annotations

from dataclasses import dataclass
from urllib.parse import urlsplit

PROVIDERS_HEADER = "x-meritorder-allowed-providers"
ZERO_RETENTION_HEADER = "x-meritorder-zero-retention"
HIPAA_HEADER = "x-meritorder-hipaa"
# Set only by the gateway (effective_headers): the team whose data_policy a request is under, for the refusal's wording.
# A client's value is dropped.
TEAM_HEADER = "x-meritorder-data-policy-team"
HEADERS = (PROVIDERS_HEADER, ZERO_RETENTION_HEADER, HIPAA_HEADER, TEAM_HEADER)
_YES = ("required", "true", "1", "yes")

# The provider behind a backend, from its address, when the config doesn't name one.
_HOSTS = [
    ("api.anthropic.com", "anthropic"), ("bedrock", "bedrock"), (".openai.azure.com", "azure_openai"),
    (".services.ai.azure.com", "foundry"), ("aiplatform.googleapis.com", "vertex"), ("generativelanguage.googleapis.com", "gemini"),
    ("api.openai.com", "openai"), ("openrouter.ai", "openrouter"), ("api.mistral.ai", "mistral"), ("api.deepseek.com", "deepseek"),
    ("api.x.ai", "xai"), ("api.moonshot", "moonshot"), ("api.z.ai", "zai"), ("api.minimax", "minimax"),
]


def provider_of(cfg) -> str:
    """Who receives what's sent to this backend: the config's ``provider``, else known from its address; your own GPUs
    are ``self_hosted``; anything else is named after the backend."""
    if getattr(cfg, "provider", None):
        return str(cfg.provider).lower()
    if cfg.kind == "self_hosted":
        return "self_hosted"
    if cfg.kind == "mock":
        return "mock"
    if getattr(cfg, "flavor", "standard") == "vertex" or getattr(cfg, "api", None) == "gemini" and cfg.project:
        return "vertex"
    host = (urlsplit(cfg.base_url or "").hostname or "").lower()
    return next((name for part, name in _HOSTS if part in host), cfg.name)


def facts(cfg) -> dict:
    """The data facts for a backend, as GET /v1/routes shows them: provider, zero retention and training (None when
    unknown), and where they come from."""
    # HIPAA eligibility is the operator's word only, self-hosted included: the machines under it may not be covered.
    hipaa = getattr(cfg, "hipaa", None)
    if cfg.kind in ("self_hosted", "mock"):
        return {"provider": provider_of(cfg), "zero_retention": True, "trains_on_data": False, "hipaa": hipaa, "source": "self_hosted"}
    stated = cfg.zero_retention is not None or cfg.trains_on_data is not None or hipaa is not None
    return {"provider": provider_of(cfg), "zero_retention": cfg.zero_retention, "trains_on_data": cfg.trains_on_data,
            "hipaa": hipaa, "source": "config" if stated else "unknown"}


@dataclass(frozen=True)
class Policy:
    providers: frozenset[str] | None  # None: any provider
    zero_retention: bool
    hipaa: bool = False
    team: str | None = None  # the team whose data_policy is part of this one, for the wording

    def _by(self, header: str) -> str:
        return header if self.team is None else f"team '{self.team}' data_policy or {header}"

    def refuses(self, cfg, batch: bool = False) -> str | None:
        """Why this backend can't take the request under the policy, or None. ``batch``: through its batch API, which a
        BAA covers only where the operator says so too (``batch.hipaa``; Anthropic's BAA leaves its Batch API out)."""
        f = facts(cfg)
        if self.providers is not None and f["provider"] not in self.providers:
            return f"provider {f['provider']} isn't in {self._by(PROVIDERS_HEADER)}"
        if self.zero_retention and f["zero_retention"] is not True:
            known = "keeps data" if f["zero_retention"] is False else "isn't stated as zero-retention"
            return f"provider {f['provider']} {known} and {self._by(ZERO_RETENTION_HEADER)} is required"
        if self.hipaa and f["hipaa"] is not True:
            known = "is stated as not HIPAA-eligible" if f["hipaa"] is False else "isn't stated as HIPAA-eligible (hipaa: true)"
            return f"backend {cfg.name} ({f['provider']}) {known} and {self._by(HIPAA_HEADER)} is required"
        if self.hipaa and batch and cfg.kind == "api" and getattr(getattr(cfg, "batch", None), "hipaa", None) is not True:
            return (f"backend {cfg.name}'s batch API isn't stated as covered by your BAA (batch.hipaa: true) and "
                    f"{self._by(HIPAA_HEADER)} is required")
        return None

    def tighter(self, other: "Policy | None") -> "Policy":
        """Both policies at once: the providers both allow, and every requirement either sets. Never looser than either."""
        if other is None:
            return self
        if self.providers is None or other.providers is None:
            providers = self.providers if other.providers is None else other.providers
        else:
            providers = self.providers & other.providers
        return Policy(providers=providers, zero_retention=self.zero_retention or other.zero_retention,
                      hipaa=self.hipaa or other.hipaa, team=self.team or other.team)


def from_headers(headers: dict) -> Policy | None:
    """A policy from a request's headers alone: the caller's, or (after effective_headers) the one it's under."""
    raw = headers.get(PROVIDERS_HEADER)
    providers = frozenset(p.strip().lower() for p in raw.split(",") if p.strip()) if raw is not None else None
    zero = (headers.get(ZERO_RETENTION_HEADER) or "").strip().lower() in _YES
    hipaa = (headers.get(HIPAA_HEADER) or "").strip().lower() in _YES
    if providers is None and not zero and not hipaa:
        return None
    return Policy(providers=providers, zero_retention=zero, hipaa=hipaa, team=headers.get(TEAM_HEADER) or None)


def of_team(team) -> Policy | None:
    """A team's own data policy (``teams.<name>.data_policy``), applied to all its requests; None when it sets nothing."""
    dp = getattr(team, "data_policy", None)
    if dp is None:
        return None
    providers = frozenset(p.strip().lower() for p in dp.allowed_providers) if dp.allowed_providers is not None else None
    zero, hipaa = dp.zero_retention == "required", dp.hipaa == "required"
    if providers is None and not zero and not hipaa:
        return None
    return Policy(providers=providers, zero_retention=zero, hipaa=hipaa, team=team.name)


def policy_for(team, headers: dict | None) -> Policy | None:
    """The policy a request is under: its team's ``data_policy`` and its caller's headers together. A header can add a
    rule or narrow the providers, never remove one of the team's. None: no policy (any backend the team allows)."""
    caller = from_headers(headers or {})
    own = of_team(team) if team is not None else None
    if own is None:
        return caller
    return own.tighter(caller)


def allows(cfg, policy: Policy | None) -> bool:
    """Whether this backend may receive a request under the policy (any backend may, with none)."""
    return policy is None or policy.refuses(cfg) is None


def no_content_kept(policy: Policy | None) -> bool:
    """HIPAA: the gateway keeps no copy of the request's content (response cache, stored response, background result,
    judged sample) and sends it to no backend the policy doesn't allow."""
    return policy is not None and policy.hipaa


def effective_headers(team, headers: dict) -> dict:
    """The request's headers with the policy it's under (team's and caller's) written in place of the caller's, so every
    step after the entry point, and every call the gateway makes about the request, sees the same policy. A copy."""
    policy = policy_for(team, headers)
    out = {k: v for k, v in headers.items() if k not in HEADERS}
    if policy is None:
        return out
    if policy.providers is not None:
        out[PROVIDERS_HEADER] = ", ".join(sorted(policy.providers))
    if policy.zero_retention:
        out[ZERO_RETENTION_HEADER] = "required"
    if policy.hipaa:
        out[HIPAA_HEADER] = "required"
    if policy.team:
        out[TEAM_HEADER] = policy.team
    return out


def carried(headers: dict) -> dict:
    """A request's policy headers, to put on the gateway's own calls about it (moderation, classifier, judge, audit)."""
    return {k: headers[k] for k in HEADERS if k in headers}


def _whose(policy: Policy) -> str:
    return "the caller's" if policy.team is None else f"team '{policy.team}' (with the caller's)"


def refusal(policy: Policy, why: dict[str, str]) -> str:
    """The 403's message: the rule, and what each route was refused for."""
    detail = "; ".join(f"{b}: {w}" for b, w in list(why.items())[:8])
    return f"data_policy: no route for this request meets {_whose(policy)} data policy ({detail})"


def left_out(why: dict[str, str]) -> str:
    """For a 503: the routes the policy refused, when the ones it allows can't take the request right now."""
    detail = "; ".join(f"{b}: {w}" for b, w in list(why.items())[:8])
    return f"The data policy leaves out the other routes ({detail})."


WITHHELD = "(the provider's message is withheld: HIPAA)"


def keepable(text: str | None, hipaa: bool, cfg=None) -> str | None:
    """A provider's error message as the gateway may keep it (ledger, logs, alerts, the outage another caller is told
    of): withheld for a HIPAA request or from a HIPAA-eligible backend, since a provider's error can quote the request."""
    if text and (hipaa or getattr(cfg, "hipaa", None) is True):
        return WITHHELD
    return text
