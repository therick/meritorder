"""Where batches live: four tables of metadata and one of encrypted uploads, as mixins of the two stores (store.py).

* ``batches``: one row per client batch: who, which API, its state, request counts, the estimated cost reserved against
  budgets, and what its results cost and saved once settled.
* ``batch_jobs``: one row per provider job a batch was split into: the provider's own ids, its state, when to ask again,
  and a lease, so several workers (and restarts) share the polling without doing a job twice.
* ``batch_lines``: one row per request: the client's ``custom_id``, where it was routed and why, its estimated cost and
  how it ended. Never its content. Results are read from the providers when the client asks for them.
* ``batch_files``, ``batch_file_chunks``: OpenAI-style uploads. The content (AES-GCM, see content.Keyring) is held only until
  its batch is handed to the providers, or ``batches.retention_days`` if no batch uses it; output and error files are
  rows without content, joined from the providers' results on demand. With ``batches.storage.bucket`` the content is in
  the operator's bucket instead, and the row says where (``storage``) and which key sealed it (``sealed_with``).
* ``batch_blobs``: batch work for self-hosted GPUs (gpu.py), sealed: each request until it runs or is handed to a
  provider, each result until the retention period ends. Not used with a storage bucket, which holds them instead.
"""

from __future__ import annotations

import copy
from datetime import UTC, datetime, timedelta
from typing import Any

BATCH_SCHEMA = """
CREATE TABLE IF NOT EXISTS batches (
    id text PRIMARY KEY,
    created_at timestamptz NOT NULL DEFAULT now(),
    user_id text NOT NULL,
    team text NOT NULL,
    key_id text,
    tags jsonb NOT NULL DEFAULT '{}',
    client_format text NOT NULL,
    endpoint text,
    status text NOT NULL,
    outcome text,
    expires_at timestamptz,
    cancel_requested_at timestamptz,
    cancelled_by text,
    finalizing_at timestamptz,
    ended_at timestamptz,
    purged_at timestamptz,
    input_file_id text,
    output_file_id text,
    error_file_id text,
    metadata jsonb NOT NULL DEFAULT '{}',
    request_count int NOT NULL DEFAULT 0,
    counts jsonb NOT NULL DEFAULT '{}',
    providers jsonb NOT NULL DEFAULT '{}',
    estimated_cost double precision NOT NULL DEFAULT 0,
    reserved_cost double precision NOT NULL DEFAULT 0,
    reserve_month text,
    actual_cost double precision NOT NULL DEFAULT 0,
    baseline_cost double precision NOT NULL DEFAULT 0,
    savings_batch double precision NOT NULL DEFAULT 0,
    savings_total double precision NOT NULL DEFAULT 0,
    errors jsonb
);
CREATE INDEX IF NOT EXISTS batches_created ON batches (created_at DESC);
CREATE INDEX IF NOT EXISTS batches_user ON batches (user_id, created_at DESC);
CREATE TABLE IF NOT EXISTS batch_jobs (
    id text PRIMARY KEY,
    batch_id text NOT NULL REFERENCES batches (id) ON DELETE CASCADE,
    backend text NOT NULL,
    api text NOT NULL,
    model text,
    endpoint text,
    provider_id text,
    provider jsonb NOT NULL DEFAULT '{}',
    prices jsonb NOT NULL DEFAULT '{}',
    status text NOT NULL,
    provider_status text,
    counts jsonb NOT NULL DEFAULT '{}',
    request_count int NOT NULL DEFAULT 0,
    estimated_cost double precision NOT NULL DEFAULT 0,
    created_at timestamptz NOT NULL DEFAULT now(),
    ended_at timestamptz,
    next_poll_at timestamptz NOT NULL DEFAULT now(),
    polls int NOT NULL DEFAULT 0,
    unchanged int NOT NULL DEFAULT 0,
    failures int NOT NULL DEFAULT 0,
    cancel_sent boolean NOT NULL DEFAULT false,
    lease_owner text,
    lease_until timestamptz,
    error text,
    purged_at timestamptz
);
CREATE INDEX IF NOT EXISTS batch_jobs_batch ON batch_jobs (batch_id);
CREATE INDEX IF NOT EXISTS batch_jobs_due ON batch_jobs (next_poll_at) WHERE status IN ('submitting', 'running', 'ended');
CREATE TABLE IF NOT EXISTS batch_lines (
    batch_id text NOT NULL REFERENCES batches (id) ON DELETE CASCADE,
    idx int NOT NULL,
    custom_id text NOT NULL,
    job_id text,
    kind text NOT NULL,
    requested_model text,
    model text,
    upstream_model text,
    backend text,
    floor text,
    route_reason text,
    upgraded boolean NOT NULL DEFAULT false,
    estimated_cost double precision NOT NULL DEFAULT 0,
    status text NOT NULL,
    error text,
    error_code int,
    settled boolean NOT NULL DEFAULT false,
    PRIMARY KEY (batch_id, idx)
);
CREATE INDEX IF NOT EXISTS batch_lines_job ON batch_lines (job_id);
CREATE TABLE IF NOT EXISTS batch_files (
    id text PRIMARY KEY,
    created_at timestamptz NOT NULL DEFAULT now(),
    user_id text NOT NULL,
    team text NOT NULL,
    purpose text NOT NULL,
    filename text,
    bytes bigint NOT NULL DEFAULT 0,
    kind text NOT NULL,
    batch_id text,
    expires_at timestamptz,
    deleted_at timestamptz
);
CREATE INDEX IF NOT EXISTS batch_files_user ON batch_files (user_id, created_at DESC);
CREATE TABLE IF NOT EXISTS batch_file_chunks (
    file_id text NOT NULL REFERENCES batch_files (id) ON DELETE CASCADE,
    seq int NOT NULL,
    data bytea NOT NULL,
    PRIMARY KEY (file_id, seq)
);
"""
# Schema migration 13 (decision 49): uploads in the operator's bucket and the key that sealed them; batch work on GPUs
# (held sealed in batch_blobs; each line's tries there).
BATCH_SCHEMA_13 = """
ALTER TABLE batches ADD COLUMN IF NOT EXISTS savings_self_hosting double precision NOT NULL DEFAULT 0;
ALTER TABLE batch_files ADD COLUMN IF NOT EXISTS storage text;
ALTER TABLE batch_files ADD COLUMN IF NOT EXISTS sealed_with text;
ALTER TABLE batch_lines ADD COLUMN IF NOT EXISTS tries int NOT NULL DEFAULT 0;
CREATE TABLE IF NOT EXISTS batch_blobs (
    name text NOT NULL,
    seq int NOT NULL,
    data bytea NOT NULL,
    PRIMARY KEY (name, seq)
);
"""
# Schema migration 31 (decision 108): one job per provider job. A lookup that adopts a provider job claims its id, and the
# unique index makes that claim atomic: of two jobs that both take a provider job for theirs, one stores its id and the
# other is told it's taken (ProviderIdTaken). Also the scan a lookup without a tag makes for the jobs that could own a
# provider job (submitting, no provider id yet). A database that already has two jobs following one provider job (the
# race this closes) stops at this migration with Postgres' "could not create unique index", naming the pair: see
# docs/reference/request-flow.md#batches-work-that-can-wait for how to settle it.
BATCH_SCHEMA_31 = """
CREATE UNIQUE INDEX IF NOT EXISTS batch_jobs_provider ON batch_jobs (backend, provider_id) WHERE provider_id IS NOT NULL;
CREATE INDEX IF NOT EXISTS batch_jobs_intents ON batch_jobs (backend, created_at) WHERE status = 'submitting' AND provider_id IS NULL;
"""


class ProviderIdTaken(Exception):
    """Another job already follows this provider job: the job that tried to store its id doesn't own it."""


BATCH_FIELDS = ["id", "created_at", "user_id", "team", "key_id", "tags", "client_format", "endpoint", "status", "outcome", "expires_at",
                "cancel_requested_at", "cancelled_by", "finalizing_at", "ended_at", "purged_at", "input_file_id", "output_file_id",
                "error_file_id", "metadata", "request_count", "counts", "providers", "estimated_cost", "reserved_cost", "reserve_month",
                "actual_cost", "baseline_cost", "savings_batch", "savings_total", "errors", "savings_self_hosting"]
JOB_FIELDS = ["id", "batch_id", "backend", "api", "model", "endpoint", "provider_id", "provider", "prices", "status", "provider_status", "counts",
              "request_count", "estimated_cost", "created_at", "ended_at", "next_poll_at", "polls", "unchanged", "failures", "cancel_sent",
              "lease_owner", "lease_until", "error", "purged_at"]
LINE_FIELDS = ["batch_id", "idx", "custom_id", "job_id", "kind", "requested_model", "model", "upstream_model", "backend", "floor",
               "route_reason", "upgraded", "estimated_cost", "status", "error", "error_code", "settled", "tries"]
FILE_FIELDS = ["id", "created_at", "user_id", "team", "purpose", "filename", "bytes", "kind", "batch_id", "expires_at", "deleted_at",
               "storage", "sealed_with"]
OPEN_JOBS = ("submitting", "running", "ended")  # a worker still has something to do for these
_DEFAULTS = {"tags": {}, "metadata": {}, "counts": {}, "providers": {}, "provider": {}, "prices": {}, "polls": 0, "unchanged": 0,
             "failures": 0, "cancel_sent": False, "upgraded": False, "settled": False, "request_count": 0, "bytes": 0, "tries": 0,
             **dict.fromkeys(("estimated_cost", "reserved_cost", "actual_cost", "baseline_cost", "savings_batch", "savings_total",
                              "savings_self_hosting"), 0.0)}


def _complete(row: dict, fields: list[str]) -> dict:
    now = datetime.now(UTC)
    out = {f: row.get(f, copy.deepcopy(_DEFAULTS.get(f))) for f in fields}
    for f in ("created_at", "next_poll_at"):
        if f in out and out[f] is None:
            out[f] = now
    return out


def _totals(rows: list[dict]) -> dict[str, float]:
    """What settled ledger rows add to their batch's totals."""
    return {"actual_cost": sum(r.get("actual_cost") or 0 for r in rows), "baseline_cost": sum(r.get("baseline_cost") or 0 for r in rows),
            "savings_batch": sum(r.get("savings_batch") or 0 for r in rows),
            "savings_self_hosting": sum(r.get("savings_self_hosting") or 0 for r in rows),
            "savings_total": sum(sum(r.get(k) or 0 for k in r if k.startswith("savings_")) for r in rows)}


class MemoryBatches:
    """The in-memory store's batches (development and tests)."""

    def __init__(self) -> None:
        self._batches: dict[str, dict] = {}
        self._jobs: dict[str, dict] = {}
        self._lines: dict[str, dict[int, dict]] = {}
        self._files: dict[str, dict] = {}
        self._chunks: dict[str, list[bytes]] = {}
        self._blobs: dict[str, list[bytes]] = {}

    async def create_batch(self, batch: dict, lines: list[dict], jobs: list[dict]) -> dict:
        b = _complete(batch, BATCH_FIELDS)
        self._batches[b["id"]] = b
        self._lines[b["id"]] = {ln["idx"]: _complete({**ln, "batch_id": b["id"]}, LINE_FIELDS) for ln in lines}
        await self.add_batch_jobs(jobs)
        return copy.deepcopy(b)

    async def get_batch(self, batch_id: str) -> dict | None:
        b = self._batches.get(batch_id)
        return copy.deepcopy(b) if b else None

    async def list_batches(self, user_id: str | None = None, team: str | None = None, limit: int | None = 50, after: str | None = None,
                           start: datetime | None = None, end: datetime | None = None, client_format: str | None = None) -> list[dict]:
        """Newest first. ``after``: the id of the last batch of the previous page (it and everything newer are left out). A
        cursor that names no batch (deleted since) gives an empty page, as in Postgres, not the first page again."""
        rows = sorted(self._batches.values(), key=lambda b: (b["created_at"], b["id"]), reverse=True)
        if after:
            cursor = self._batches.get(after)
            if cursor is None:
                return []
            rows = [b for b in rows if (b["created_at"], b["id"]) < (cursor["created_at"], cursor["id"])]
        rows = [b for b in rows if (user_id is None or b["user_id"] == user_id) and (team is None or b["team"] == team)
                and (start is None or b["created_at"] >= start) and (end is None or b["created_at"] < end)
                and (client_format is None or b["client_format"] == client_format)]
        return copy.deepcopy(rows[:limit] if limit else rows)

    async def update_batch(self, batch_id: str, **fields) -> dict | None:
        b = self._batches.get(batch_id)
        if b is None:
            return None
        b.update({k: v for k, v in fields.items() if k in BATCH_FIELDS})
        return copy.deepcopy(b)

    async def add_batch_jobs(self, jobs: list[dict]) -> None:
        for j in jobs:
            self._jobs[j["id"]] = _complete(j, JOB_FIELDS)

    async def batch_jobs(self, batch_id: str) -> list[dict]:
        return copy.deepcopy(sorted((j for j in self._jobs.values() if j["batch_id"] == batch_id), key=lambda j: (j["created_at"], j["id"])))

    async def get_batch_job(self, job_id: str) -> dict | None:
        j = self._jobs.get(job_id)
        return copy.deepcopy(j) if j else None

    async def batch_job_for_provider(self, backend: str, provider_id: str) -> dict | None:
        """The job that follows this provider job, if any (a lookup that matches without a tag must not take it)."""
        j = next((j for j in self._jobs.values() if j["backend"] == backend and j.get("provider_id") == provider_id), None)
        return copy.deepcopy(j) if j else None

    async def open_batch_intents(self, backends: list[str], start: datetime, end: datetime) -> list[dict]:
        """Jobs that could still own a provider job made without a tag to find it by: "submitting" with no provider id,
        on one of ``backends`` (one provider account), their submission started between ``start`` and ``end``."""
        return copy.deepcopy([j for j in self._jobs.values() if j["status"] == "submitting" and not j.get("provider_id")
                              and j["backend"] in backends and start <= j["created_at"] <= end])

    async def update_batch_job(self, job_id: str, owner: str | None = None, release: bool = False, **fields) -> dict | None:
        """``owner``: change it only while this worker holds its lease. ``release``: give the lease back. Raises
        ProviderIdTaken when another job of the backend has the ``provider_id`` given (Postgres: its unique index)."""
        j = self._jobs.get(job_id)
        if j is None or (owner is not None and j.get("lease_owner") not in (owner, None)):
            return None
        pid = fields.get("provider_id")
        if pid and any(o["id"] != job_id and o["backend"] == j["backend"] and o.get("provider_id") == pid for o in self._jobs.values()):
            raise ProviderIdTaken(pid)
        j.update({k: v for k, v in fields.items() if k in JOB_FIELDS})
        if release:
            j["lease_owner"] = j["lease_until"] = None
        return copy.deepcopy(j)

    async def renew_batch_job(self, job_id: str, owner: str, lease_seconds: float = 900) -> bool:
        """Extend ``owner``'s lease on the job. False when another worker holds it now: this one must stop working on it."""
        j = self._jobs.get(job_id)
        if j is None or j.get("lease_owner") not in (owner, None):
            return False
        j["lease_owner"], j["lease_until"] = owner, datetime.now(UTC) + timedelta(seconds=lease_seconds)
        return True

    async def hand_on_batch_lines(self, batch_id: str, from_job: str, owner: str, new_job: dict, updates: list[dict]) -> list[int] | None:
        """Move unsettled lines from ``from_job`` to ``new_job``, made in the same write, while ``owner`` holds the lease on
        ``from_job``: a second worker that takes ``from_job`` afterwards finds nothing left on it to hand on. Returns the
        lines moved (no job is made for none), or None when another worker holds the lease."""
        j = self._jobs.get(from_job)
        if j is None or j.get("lease_owner") not in (owner, None):
            return None
        lines = self._lines.get(batch_id, {})
        moved = [u for u in updates if u["idx"] in lines and lines[u["idx"]]["job_id"] == from_job and not lines[u["idx"]]["settled"]]
        if not moved:
            return []
        for u in moved:
            lines[u["idx"]].update({k: v for k, v in u.items() if k in LINE_FIELDS and k not in ("batch_id", "idx")}, job_id=new_job["id"])
        await self.add_batch_jobs([{**new_job, "request_count": len(moved), "estimated_cost": sum(u.get("estimated_cost") or 0 for u in moved)}])
        return [u["idx"] for u in moved]

    async def claim_batch_jobs(self, owner: str, limit: int = 20, lease_seconds: float = 900) -> list[dict]:
        now = datetime.now(UTC)
        due = sorted((j for j in self._jobs.values() if j["status"] in OPEN_JOBS and j["next_poll_at"] <= now
                      and (j["lease_until"] is None or j["lease_until"] < now)), key=lambda j: j["next_poll_at"])[:limit]
        for j in due:
            j["lease_owner"], j["lease_until"] = owner, now + timedelta(seconds=lease_seconds)
        return copy.deepcopy(due)

    async def batch_lines(self, batch_id: str, job_id: str | None = None) -> list[dict]:
        lines = self._lines.get(batch_id, {})
        return copy.deepcopy([ln for _, ln in sorted(lines.items()) if job_id is None or ln["job_id"] == job_id])

    async def update_batch_lines(self, batch_id: str, updates: list[dict]) -> None:
        lines = self._lines.get(batch_id, {})
        for u in updates:
            if u["idx"] in lines:
                lines[u["idx"]].update({k: v for k, v in u.items() if k in LINE_FIELDS and k not in ("batch_id", "idx")})

    async def settle_batch_lines(self, batch_id: str, settled: list[dict]) -> tuple[float, float, list[dict]]:
        """Mark lines settled with how they ended, write their ledger rows, and move their estimates off the batch's
        reservation, once per line however often it's called. Returns (estimates released, actual cost added, the ledger
        rows this call wrote: whoever settles a line counts it once in its metrics)."""
        from ..store import complete_row

        lines = self._lines.get(batch_id, {})
        fresh = [s for s in settled if s["idx"] in lines and not lines[s["idx"]]["settled"]]
        released = 0.0
        rows = []
        for s in fresh:
            ln = lines[s["idx"]]
            ln.update(settled=True, status=s["status"], error=s.get("error"))
            released += ln["estimated_cost"] or 0.0
            if s.get("row"):
                rows.append(complete_row(s["row"]))
        self.ledger.extend(rows)  # type: ignore[attr-defined]  (MemoryStore's)
        t = _totals(rows)
        b = self._batches.get(batch_id)
        if b is not None:
            b["reserved_cost"] = max(0.0, b["reserved_cost"] - released)
            for k, v in t.items():
                b[k] += v
        return released, t["actual_cost"], rows

    async def add_batch_reserved(self, batch_id: str, amount: float) -> None:
        """Change a batch's reservation by ``amount``, whatever settling has released from it meanwhile."""
        b = self._batches.get(batch_id)
        if b is not None:
            b["reserved_cost"] = max(0.0, b["reserved_cost"] + amount)

    async def batch_reserved(self, month: str, field: str | None = None, value: str | None = None) -> float:
        """What running batches have reserved, as it counts in ``month``: everyone's, or one person's or team's (``field``
        user_id or team). A reservation counts in every month it's outstanding: a batch made on October 31 that settles in
        November is charged in November, so November's budgets hold room for it until it does."""
        return sum(b["reserved_cost"] for b in self._batches.values()
                   if b.get("reserve_month") and b["reserve_month"] <= month and (field is None or b.get(field) == value))

    async def batches_to_purge(self, before: datetime) -> list[dict]:
        return copy.deepcopy([b for b in self._batches.values() if b["status"] == "ended" and b["ended_at"] and b["ended_at"] < before
                              and b["purged_at"] is None])

    # --- uploaded files

    async def create_batch_file(self, meta: dict, chunks: list[bytes]) -> dict:
        f = _complete(meta, FILE_FIELDS)
        self._files[f["id"]] = f
        self._chunks[f["id"]] = list(chunks)
        return dict(f)

    async def get_batch_file(self, file_id: str) -> dict | None:
        f = self._files.get(file_id)
        return dict(f) if f else None

    async def batch_file_chunks(self, file_id: str) -> list[bytes]:
        return list(self._chunks.get(file_id, []))

    async def drop_batch_file(self, file_id: str) -> None:
        """Delete the file's content and mark it deleted (its row stays, so the batch that used it can still name it)."""
        self._chunks.pop(file_id, None)
        if file_id in self._files:
            self._files[file_id]["deleted_at"] = self._files[file_id]["deleted_at"] or datetime.now(UTC)

    async def list_batch_files(self, user_id: str, purpose: str | None = None, limit: int | None = 10000, team: str | None = None,
                               after: str | None = None, newest_first: bool = True) -> list[dict]:
        """A person's files that aren't deleted, on ``team`` and with ``purpose`` when given, by (created_at, id).
        ``after``: the id of the last file of the previous page. A cursor that names no file gives an empty page. The
        limit applies to what's left after every filter."""
        rows = sorted((f for f in self._files.values() if f["user_id"] == user_id and f["deleted_at"] is None
                       and (purpose is None or f["purpose"] == purpose) and (team is None or f["team"] == team)),
                      key=lambda f: (f["created_at"], f["id"]), reverse=newest_first)
        if after:
            cursor = self._files.get(after)
            if cursor is None:
                return []
            key = (cursor["created_at"], cursor["id"])
            rows = [f for f in rows if ((f["created_at"], f["id"]) < key if newest_first else (f["created_at"], f["id"]) > key)]
        return [dict(f) for f in rows[:limit]]

    async def stale_batch_files(self, before: datetime) -> list[dict]:
        return [dict(f) for f in self._files.values() if f["kind"] == "input" and f["deleted_at"] is None and f["created_at"] < before]

    async def held_batch_files(self) -> list[dict]:
        """Uploads whose content is still held (where, and which key sealed them)."""
        return [dict(f) for f in self._files.values() if f["kind"] == "input" and f["deleted_at"] is None]

    # --- held GPU work (content.py)

    async def put_batch_blob(self, name: str, chunks: list[bytes]) -> None:
        self._blobs[name] = list(chunks)

    async def get_batch_blob(self, name: str) -> list[bytes] | None:
        b = self._blobs.get(name)
        return list(b) if b is not None else None

    async def batch_blob_names(self, prefix: str) -> list[str]:
        return sorted(n for n in self._blobs if n.startswith(prefix))

    async def delete_batch_blobs(self, prefix: str) -> None:
        for n in [n for n in self._blobs if n.startswith(prefix)]:
            del self._blobs[n]


def _jsonable(row: dict) -> dict:
    return {k: (v.isoformat() if isinstance(v, datetime) else v) for k, v in row.items()}


class PostgresBatches:
    """The Postgres store's batches."""

    pool: Any

    @staticmethod
    def _insert(table: str, fields: list[str]) -> str:
        return f"INSERT INTO {table} ({', '.join(fields)}) VALUES ({', '.join(f'${i + 1}' for i in range(len(fields)))})"

    async def create_batch(self, batch: dict, lines: list[dict], jobs: list[dict]) -> dict:
        b = _complete(batch, BATCH_FIELDS)
        rows = [_complete({**ln, "batch_id": b["id"]}, LINE_FIELDS) for ln in lines]
        async with self.pool.acquire() as c:
            async with c.transaction():
                await c.execute(self._insert("batches", BATCH_FIELDS), *[b[f] for f in BATCH_FIELDS])
                if jobs:
                    await c.executemany(self._insert("batch_jobs", JOB_FIELDS), [[_complete(j, JOB_FIELDS)[f] for f in JOB_FIELDS] for j in jobs])
                if rows:
                    await c.copy_records_to_table("batch_lines", records=[tuple(r[f] for f in LINE_FIELDS) for r in rows], columns=LINE_FIELDS)
        return await self.get_batch(b["id"])

    async def get_batch(self, batch_id: str) -> dict | None:
        async with self.pool.acquire() as c:
            row = await c.fetchrow("SELECT * FROM batches WHERE id=$1", batch_id)
        return dict(row) if row else None

    async def list_batches(self, user_id=None, team=None, limit=50, after=None, start=None, end=None, client_format=None) -> list[dict]:
        where, args = [], []
        for col, v in (("user_id", user_id), ("team", team), ("client_format", client_format)):
            if v is not None:
                args.append(v)
                where.append(f"{col} = ${len(args)}")
        if start is not None:
            args.append(start)
            where.append(f"created_at >= ${len(args)}")
        if end is not None:
            args.append(end)
            where.append(f"created_at < ${len(args)}")
        if after:
            args.append(after)
            where.append(f"(created_at, id) < (SELECT created_at, id FROM batches WHERE id = ${len(args)})")
        args.append(limit)
        sql = (f"SELECT * FROM batches {'WHERE ' + ' AND '.join(where) if where else ''} "
               f"ORDER BY created_at DESC, id DESC LIMIT ${len(args)}")
        async with self.pool.acquire() as c:
            return [dict(r) for r in await c.fetch(sql, *args)]

    async def update_batch(self, batch_id: str, **fields) -> dict | None:
        fields = {k: v for k, v in fields.items() if k in BATCH_FIELDS and k != "id"}
        if not fields:
            return await self.get_batch(batch_id)
        sets = ", ".join(f"{k}=${i}" for i, k in enumerate(fields, 2))
        async with self.pool.acquire() as c:
            row = await c.fetchrow(f"UPDATE batches SET {sets} WHERE id=$1 RETURNING *", batch_id, *fields.values())
        return dict(row) if row else None

    async def add_batch_jobs(self, jobs: list[dict]) -> None:
        if not jobs:
            return
        async with self.pool.acquire() as c:
            await c.executemany(self._insert("batch_jobs", JOB_FIELDS), [[_complete(j, JOB_FIELDS)[f] for f in JOB_FIELDS] for j in jobs])

    async def batch_jobs(self, batch_id: str) -> list[dict]:
        async with self.pool.acquire() as c:
            return [dict(r) for r in await c.fetch("SELECT * FROM batch_jobs WHERE batch_id=$1 ORDER BY created_at, id", batch_id)]

    async def get_batch_job(self, job_id: str) -> dict | None:
        async with self.pool.acquire() as c:
            row = await c.fetchrow("SELECT * FROM batch_jobs WHERE id=$1", job_id)
        return dict(row) if row else None

    async def batch_job_for_provider(self, backend: str, provider_id: str) -> dict | None:
        async with self.pool.acquire() as c:
            row = await c.fetchrow("SELECT * FROM batch_jobs WHERE backend=$1 AND provider_id=$2 LIMIT 1", backend, provider_id)
        return dict(row) if row else None

    async def open_batch_intents(self, backends: list[str], start: datetime, end: datetime) -> list[dict]:
        async with self.pool.acquire() as c:
            rows = await c.fetch("SELECT * FROM batch_jobs WHERE status='submitting' AND provider_id IS NULL AND backend = ANY($1::text[]) "
                                 "AND created_at BETWEEN $2 AND $3", list(backends), start, end)
        return [dict(r) for r in rows]

    async def update_batch_job(self, job_id: str, owner: str | None = None, release: bool = False, **fields) -> dict | None:
        import asyncpg

        fields = {k: v for k, v in fields.items() if k in JOB_FIELDS and k != "id"}
        sets = [f"{k}=${i}" for i, k in enumerate(fields, 3)]
        if release:
            sets += ["lease_owner=NULL", "lease_until=NULL"]
        if not sets:
            return await self.get_batch_job(job_id)
        sql = f"UPDATE batch_jobs SET {', '.join(sets)} WHERE id=$1 AND ($2::text IS NULL OR lease_owner IS NULL OR lease_owner=$2) RETURNING *"
        async with self.pool.acquire() as c:
            try:
                row = await c.fetchrow(sql, job_id, owner, *fields.values())
            except asyncpg.exceptions.UniqueViolationError:
                raise ProviderIdTaken(fields.get("provider_id")) from None
        return dict(row) if row else None

    async def renew_batch_job(self, job_id: str, owner: str, lease_seconds: float = 900) -> bool:
        sql = ("UPDATE batch_jobs SET lease_owner=$2, lease_until=now() + make_interval(secs => $3) "
               "WHERE id=$1 AND (lease_owner IS NULL OR lease_owner=$2) RETURNING id")
        async with self.pool.acquire() as c:
            return await c.fetchrow(sql, job_id, owner, float(lease_seconds)) is not None

    async def hand_on_batch_lines(self, batch_id: str, from_job: str, owner: str, new_job: dict, updates: list[dict]) -> list[int] | None:
        cols = ("model", "upstream_model", "backend", "route_reason")
        async with self.pool.acquire() as c:
            async with c.transaction():
                held = await c.fetchrow("SELECT lease_owner FROM batch_jobs WHERE id=$1 FOR UPDATE", from_job)
                if held is None or held["lease_owner"] not in (owner, None):
                    return None
                rows = await c.fetch(
                    "UPDATE batch_lines l SET job_id=$3, model=u.model, upstream_model=u.upstream_model, backend=u.backend, "
                    "route_reason=u.route_reason, estimated_cost=u.estimated_cost "
                    "FROM unnest($4::int[], $5::text[], $6::text[], $7::text[], $8::text[], $9::float8[]) "
                    "AS u(idx, model, upstream_model, backend, route_reason, estimated_cost) "
                    "WHERE l.batch_id=$1 AND l.idx=u.idx AND l.job_id=$2 AND NOT l.settled RETURNING l.idx, l.estimated_cost",
                    batch_id, from_job, new_job["id"], [u["idx"] for u in updates], *[[u.get(k) for u in updates] for k in cols],
                    [float(u.get("estimated_cost") or 0) for u in updates])
                if not rows:
                    return []
                job = _complete({**new_job, "request_count": len(rows), "estimated_cost": sum(float(r["estimated_cost"] or 0) for r in rows)},
                                JOB_FIELDS)
                await c.execute(self._insert("batch_jobs", JOB_FIELDS), *[job[f] for f in JOB_FIELDS])
        return sorted(r["idx"] for r in rows)

    async def claim_batch_jobs(self, owner: str, limit: int = 20, lease_seconds: float = 900) -> list[dict]:
        sql = """UPDATE batch_jobs SET lease_owner=$1, lease_until=now() + make_interval(secs => $3) WHERE id IN (
                     SELECT id FROM batch_jobs WHERE status = ANY($4::text[]) AND next_poll_at <= now()
                     AND (lease_until IS NULL OR lease_until < now()) ORDER BY next_poll_at LIMIT $2 FOR UPDATE SKIP LOCKED)
                 RETURNING *"""
        async with self.pool.acquire() as c:
            return [dict(r) for r in await c.fetch(sql, owner, limit, float(lease_seconds), list(OPEN_JOBS))]

    async def batch_lines(self, batch_id: str, job_id: str | None = None) -> list[dict]:
        async with self.pool.acquire() as c:
            rows = await c.fetch("SELECT * FROM batch_lines WHERE batch_id=$1 AND ($2::text IS NULL OR job_id=$2) ORDER BY idx", batch_id, job_id)
        return [dict(r) for r in rows]

    async def update_batch_lines(self, batch_id: str, updates: list[dict]) -> None:
        groups: dict[tuple[str, ...], list[dict]] = {}
        for u in updates:
            keys = tuple(sorted(k for k in u if k in LINE_FIELDS and k not in ("batch_id", "idx")))
            if keys:
                groups.setdefault(keys, []).append(u)
        async with self.pool.acquire() as c:
            async with c.transaction():
                for keys, rows in groups.items():
                    sets = ", ".join(f"{k}=${i}" for i, k in enumerate(keys, 3))
                    await c.executemany(f"UPDATE batch_lines SET {sets} WHERE batch_id=$1 AND idx=$2",
                                        [[batch_id, r["idx"], *[r[k] for k in keys]] for r in rows])

    async def settle_batch_lines(self, batch_id: str, settled: list[dict]) -> tuple[float, float, list[dict]]:
        from ..store import LEDGER_FIELDS, complete_row

        by_idx = {s["idx"]: s for s in settled}
        async with self.pool.acquire() as c:
            async with c.transaction():
                fresh = await c.fetch("UPDATE batch_lines SET settled=true WHERE batch_id=$1 AND idx = ANY($2::int[]) AND NOT settled "
                                      "RETURNING idx, estimated_cost", batch_id, list(by_idx))
                if not fresh:
                    return 0.0, 0.0, []
                await c.executemany("UPDATE batch_lines SET status=$3, error=$4 WHERE batch_id=$1 AND idx=$2",
                                    [[batch_id, r["idx"], by_idx[r["idx"]]["status"], by_idx[r["idx"]].get("error")] for r in fresh])
                rows = [complete_row(by_idx[r["idx"]]["row"]) for r in fresh if by_idx[r["idx"]].get("row")]
                if rows:
                    await c.executemany(self._insert("requests", LEDGER_FIELDS), [[r[f] for f in LEDGER_FIELDS] for r in rows])
                released = sum(float(r["estimated_cost"] or 0) for r in fresh)
                t = _totals(rows)
                await c.execute("UPDATE batches SET reserved_cost=greatest(reserved_cost - $2, 0), actual_cost=actual_cost + $3, "
                                "baseline_cost=baseline_cost + $4, savings_batch=savings_batch + $5, savings_total=savings_total + $6, "
                                "savings_self_hosting=savings_self_hosting + $7 WHERE id=$1",
                                batch_id, released, t["actual_cost"], t["baseline_cost"], t["savings_batch"], t["savings_total"],
                                t["savings_self_hosting"])
        return released, t["actual_cost"], rows

    async def add_batch_reserved(self, batch_id: str, amount: float) -> None:
        async with self.pool.acquire() as c:
            await c.execute("UPDATE batches SET reserved_cost=greatest(reserved_cost + $2, 0) WHERE id=$1", batch_id, amount)

    async def batch_reserved(self, month: str, field: str | None = None, value: str | None = None) -> float:
        if field not in (None, "user_id", "team"):
            raise ValueError(field)
        cond = f" AND {field} = $2" if field else ""
        async with self.pool.acquire() as c:
            return float(await c.fetchval(f"SELECT coalesce(sum(reserved_cost), 0) FROM batches WHERE reserve_month <= $1 AND reserved_cost > 0{cond}",
                                          month, *([value] if field else [])))

    async def batches_to_purge(self, before: datetime) -> list[dict]:
        async with self.pool.acquire() as c:
            return [dict(r) for r in await c.fetch("SELECT * FROM batches WHERE status='ended' AND ended_at < $1 AND purged_at IS NULL", before)]

    async def create_batch_file(self, meta: dict, chunks: list[bytes]) -> dict:
        f = _complete(meta, FILE_FIELDS)
        async with self.pool.acquire() as c:
            async with c.transaction():
                await c.execute(self._insert("batch_files", FILE_FIELDS), *[f[k] for k in FILE_FIELDS])
                if chunks:
                    await c.executemany("INSERT INTO batch_file_chunks (file_id, seq, data) VALUES ($1, $2, $3)",
                                        [(f["id"], i, chunk) for i, chunk in enumerate(chunks)])
        return f

    async def get_batch_file(self, file_id: str) -> dict | None:
        async with self.pool.acquire() as c:
            row = await c.fetchrow("SELECT * FROM batch_files WHERE id=$1", file_id)
        return dict(row) if row else None

    async def batch_file_chunks(self, file_id: str) -> list[bytes]:
        async with self.pool.acquire() as c:
            return [bytes(r["data"]) for r in await c.fetch("SELECT data FROM batch_file_chunks WHERE file_id=$1 ORDER BY seq", file_id)]

    async def drop_batch_file(self, file_id: str) -> None:
        async with self.pool.acquire() as c:
            async with c.transaction():
                await c.execute("DELETE FROM batch_file_chunks WHERE file_id=$1", file_id)
                await c.execute("UPDATE batch_files SET deleted_at=coalesce(deleted_at, now()) WHERE id=$1", file_id)

    async def list_batch_files(self, user_id: str, purpose: str | None = None, limit: int | None = 10000, team: str | None = None,
                               after: str | None = None, newest_first: bool = True) -> list[dict]:
        op, order = ("<", "DESC") if newest_first else (">", "ASC")
        async with self.pool.acquire() as c:
            rows = await c.fetch(
                "SELECT * FROM batch_files WHERE user_id=$1 AND deleted_at IS NULL AND ($2::text IS NULL OR purpose=$2) "
                "AND ($4::text IS NULL OR team=$4) "
                f"AND ($5::text IS NULL OR (created_at, id) {op} (SELECT created_at, id FROM batch_files WHERE id=$5)) "
                f"ORDER BY created_at {order}, id {order} LIMIT $3", user_id, purpose, limit, team, after)
        return [dict(r) for r in rows]

    async def stale_batch_files(self, before: datetime) -> list[dict]:
        async with self.pool.acquire() as c:
            return [dict(r) for r in await c.fetch("SELECT * FROM batch_files WHERE kind='input' AND deleted_at IS NULL AND created_at < $1",
                                                   before)]

    async def held_batch_files(self) -> list[dict]:
        async with self.pool.acquire() as c:
            return [dict(r) for r in await c.fetch("SELECT * FROM batch_files WHERE kind='input' AND deleted_at IS NULL")]

    async def put_batch_blob(self, name: str, chunks: list[bytes]) -> None:
        async with self.pool.acquire() as c:
            async with c.transaction():
                await c.execute("DELETE FROM batch_blobs WHERE name=$1", name)
                await c.executemany("INSERT INTO batch_blobs (name, seq, data) VALUES ($1, $2, $3)", [(name, i, x) for i, x in enumerate(chunks)])

    async def get_batch_blob(self, name: str) -> list[bytes] | None:
        async with self.pool.acquire() as c:
            rows = await c.fetch("SELECT data FROM batch_blobs WHERE name=$1 ORDER BY seq", name)
        return [bytes(r["data"]) for r in rows] if rows else None

    async def batch_blob_names(self, prefix: str) -> list[str]:
        async with self.pool.acquire() as c:
            rows = await c.fetch("SELECT DISTINCT name FROM batch_blobs WHERE left(name, length($1)) = $1 ORDER BY name", prefix)
        return [r["name"] for r in rows]

    async def delete_batch_blobs(self, prefix: str) -> None:
        async with self.pool.acquire() as c:
            await c.execute("DELETE FROM batch_blobs WHERE left(name, length($1)) = $1", prefix)
