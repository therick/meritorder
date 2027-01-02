"""The chart's path groups (charts/meritorder/files/paths.yaml, used by ingress.serve and httpRoute.serve) against the paths
the gateway really serves: a new endpoint must be put in a group, and the admin API must not slip into another one."""

from __future__ import annotations

import re
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / "src" / "meritorder"
GROUPS = yaml.safe_load((ROOT / "charts/meritorder/files/paths.yaml").read_text())
NOT_THE_GATEWAY = {"compressor_service.py", "embedder_service.py"}


def served() -> set[str]:
    """Every path in the gateway's route decorators."""
    out = set()
    for f in SRC.rglob("*.py"):
        if f.name in NOT_THE_GATEWAY:
            continue
        text = f.read_text()
        prefix = re.search(r'APIRouter\(prefix="([^"]*)"', text)
        for owner, path in re.findall(r'@(router|app)\.(?:get|post|put|patch|delete|websocket|api_route)\(\s*"([^"]+)"', text):
            out.add((prefix.group(1) if prefix and owner == "router" else "") + path)
    return out


def lets(group: str, path: str) -> bool:
    """As an Ingress matches: a prefix by whole path elements, an exact path alone."""
    g = GROUPS[group]
    return path in g.get("exact", []) or any(path == p or path.startswith(p + "/") for p in g.get("prefix", []))


def test_every_path_is_in_a_group():
    paths = served()
    assert {"/v1/messages", "/v1/admin/keys", "/scim/v2/Users", "/metrics", "/oauth/token"} <= paths  # the scan works
    missing = {p for p in paths if not any(lets(g, p) for g in GROUPS)}
    assert not missing, f"in no group of charts/meritorder/files/paths.yaml: {sorted(missing)}"


def test_the_admin_api_scim_and_metrics_are_each_in_one_group():
    for p in served():
        groups = {g for g in GROUPS if lets(g, p)}
        for start, only in (("/v1/admin", "console"), ("/v1/console", "console"), ("/scim", "scim"), ("/metrics", "metrics")):
            if p.startswith(start):
                assert groups == {only}, p
    assert not lets("api", "/ui") and not lets("api", "/auth/login") and not lets("api", "/v1/reports/people")


def test_the_console_group_has_what_the_console_calls():
    text = "".join(f.read_text() for f in (ROOT / "ui/src").rglob("*.ts*")
                   if "demo" not in f.parts and f.name != "media.ts")  # media.ts: endpoint names shown to people, not calls
    calls = {m.rstrip("/") for m in re.findall(r'["`](/(?:v1|auth|oauth)/[A-Za-z0-9/_-]+)', text)}
    assert len(calls) > 30
    assert not {c for c in calls if not lets("console", c)}


def test_the_chart_names_the_same_groups():
    helpers = (ROOT / "charts/meritorder/templates/_helpers.tpl").read_text()
    assert f"all, {', '.join(GROUPS)}" in helpers
