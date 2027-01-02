# Operations

Running Merit Order day to day on Kubernetes: what to watch, what to back up, how to upgrade and go back, and what to do
when something it depends on fails. Installing it is in [Deployment](deployment.md). Commands assume the release `mo` in
the namespace `meritorder`.

> [!NOTE]
> Nobody has run Merit Order in production yet. The behavior below is from the code and its tests. The restore and
> rollback steps haven't been rehearsed on a managed database: rehearse yours before you depend on them.

## What holds what

| Part | Holds | If you lose it |
|---|---|---|
| **Postgres** | Everything that matters: people, teams they're in, keys (hashed), saved configurations, every request's cost, batches, sign-ins | You need the backup |
| **The Secret** (your secret store) | Provider keys, and the keys that seal data in Postgres: `MERITORDER_AUTH_KEY`, `MERITORDER_BATCH_KEY`, `MERITORDER_RESPONSES_KEY` | A database backup without these can't be read in full: two-factor secrets, uploaded batch files and stored responses stay sealed |
| **Redis** | Live counters, sessions, rate limits, alerts on the console | Nothing lasting. Spend counters are read back from Postgres; warm sessions start cold, so some prompts are cached again |
| **Gateways, worker** | Nothing, except usage rows waiting for Postgres to come back (up to 10,000 per gateway) | Those rows, if a gateway is killed while they wait |
| **Your values file** | How it's installed | Keep it in git |

## Alerts

With the Prometheus Operator:

```yaml
metrics:
  tokenKey: MERITORDER_METRICS_TOKEN
  serviceMonitor: true
  prometheusRule:
    enabled: true
    labels: {release: kube-prometheus-stack}   # whatever your Prometheus selects rules by
```

| Alert | Severity | Fires when | Go to |
|---|---|---|---|
| `MeritOrderGatewayDown` | critical | No gateway has answered Prometheus for 2 minutes | [No gateway answers](#no-gateway-answers) |
| `MeritOrderServerErrors` | critical | Over 5% of requests end in a 5xx for 5 minutes (`errorRate`) | [Many 5xx answers](#many-5xx-answers) |
| `MeritOrderBackendUnavailable` | warning | No gateway can use a provider that worked in the last day, for 10 minutes | [A provider is unavailable](#a-provider-is-unavailable) |
| `MeritOrderLedgerRowsWaiting` | warning | Usage rows can't be written and wait in memory | [Postgres is down](#postgres-is-down) |
| `MeritOrderLedgerRowsLost` | critical | Usage rows were dropped: spend is under-counted | [Postgres is down](#postgres-is-down) |
| `MeritOrderWorkerDown` | critical | The worker hasn't answered for 10 minutes | [The worker has stopped](#the-worker-has-stopped) |
| `MeritOrderWorkerStale` | critical | It runs, but hasn't finished a cycle for 15 minutes (`workerStaleSeconds`) | [The worker has stopped](#the-worker-has-stopped) |
| `MeritOrderBatchChecksFailing` | warning | Batch jobs can't be checked at a provider for 30 minutes | [A provider is unavailable](#a-provider-is-unavailable) |

`metrics.prometheusRule.extraRules` adds your own. Budget, spend-spike, price and bill alerts are separate: the worker
sends them to `MERITORDER_ALERT_WEBHOOK_URL` and the console. So when the worker is down, those stop too, which is why
its own two alerts are critical.

Watch the database and Redis with your cloud's own alerts: storage, connections, memory and failovers. Merit Order's
metrics don't cover them.

## Backup and restore

**Back up** Postgres, with point-in-time recovery, and the secret store. Redis needs no backup: turn its persistence off
([why](deployment.md#redis)).

Choose how long to keep backups by how late you might notice a mistake. Managed services often keep 7 days unless you ask
for more. For a copy outside the database, export the ledger on a schedule: `meritorder export --out s3://…`.

**Restore** to a new database, in this order:

1. Stop everything that writes, so the old and new databases don't diverge. Note the replica counts first. The
   autoscaler ignores a Deployment scaled to zero.

   ```bash
   kubectl -n meritorder scale deploy mo-meritorder-gateway mo-meritorder-worker --replicas=0   # and -controller, if you run it
   ```

2. Restore Postgres to the moment you want.
3. Put the new address in `MERITORDER_DATABASE_URL` in your secret store, and check the three sealing keys there are the
   ones from that time.
4. Empty Redis (`FLUSHDB`, if it's Merit Order's alone), or its counters still include spend the restored ledger doesn't have.
5. Run `helm upgrade` with the version you were running. Its hook applies any migration the restored database lacks.
6. Scale back up, and check [that it works](#check-that-it-works).
7. **Revoke again what was revoked since.** A restore brings back keys, sign-ins and people exactly as they were then: a
   key revoked an hour after that moment works again, and so does an account disabled since. Your identity provider's
   next SCIM cycle fixes people it manages. Keys and local accounts are yours to check.

Usage between that moment and the restore is missing from the reports. Your providers' bills still have it
([Reports → Bills](reporting.md)).

## Upgrade and roll back

**The rule: one minor version at a time, and back by one at most.** While a rollout runs, old and new pods share one
database, so a release may only add to what the last one reads. So far every migration has only added tables, columns and
indexes. Nothing checks a bigger jump.

**Before**

- Read the [changelog](../../CHANGELOG.md) for upgrade notes.
- Take a database backup, or note the time if you have point-in-time recovery.
- Note the version number of the saved configuration (Config → History).
- Upgrade staging first, with a copy of production's configuration.

**Upgrade**

```bash
helm upgrade mo charts/meritorder -n meritorder -f values.yaml --set image.digest=sha256:…
kubectl -n meritorder rollout status deploy/mo-meritorder-gateway --timeout=30m
```

Pin the digest [you verified](deployment.md#verifying-an-image). Migrations run first, as a hook. If that fails, the old
pods keep serving: read `kubectl -n meritorder logs job/mo-meritorder-migrate`, fix it, and run the upgrade again. A
migration waits at most 10 seconds at a time for a table's lock (`MERITORDER_MIGRATE_LOCK_SECONDS`), six times, then gives up, so
a long report can't stop traffic behind it.

A stopping gateway lets its streams finish, for up to ten minutes ([details](deployment.md#stopping-a-gateway)), so a
rollout is slow on purpose.

### Check that it works

```bash
kubectl -n meritorder exec deploy/mo-meritorder-gateway -- meritorder check      # which models and providers are usable
kubectl -n meritorder logs -l app.kubernetes.io/component=gateway --tail=-1 --since=10m | grep -i 'stored configuration'
```

Then send one request with a real key, and see it in Reports → Requests under the right person. **The second
command must print nothing.** "could not load the stored configuration; the YAML file's is in effect" means the new gateway can't load your
saved configuration, so it isn't ready and gets no traffic (unless `MERITORDER_ALLOW_FILE_CONFIG=1`, which serves the file's
instead): roll back.

**Roll back**

1. If anyone saved a configuration since the upgrade, restore the earlier version in Config → History first. An older
   gateway refuses a configuration with settings it doesn't know.
2. Upgrade to the old version with the old values file. Don't use `helm rollback`: it
   [doesn't restore](deployment.md#kubernetes-three-ways-to-provide-the-secret) the Secret or the config files.
3. Leave the database as it is. The previous version works with the newer tables. Restoring a backup would lose every
   request since.

## When something fails

Start here:

```bash
kubectl -n meritorder get pods -o wide
kubectl -n meritorder logs deploy/mo-meritorder-gateway --since=15m | grep -E 'WARNING|ERROR'
kubectl -n meritorder exec deploy/mo-meritorder-gateway -- python -c "import http.client as h; c=h.HTTPConnection('127.0.0.1',8080); c.request('GET','/readyz'); print(c.getresponse().read())"
```

`/readyz` says whether the gateway reaches Postgres and Redis, and its log says which one failed. `/healthz` only says the
process runs.

### No gateway answers

1. `get pods`. **Not ready:** it's Redis, or a saved configuration that can't be loaded (a gateway that's starting needs Postgres for it).
   `/readyz` says which. **Pending:** no room, or a node pool is gone.
   **CrashLoopBackOff:** `logs --previous`. Usually it's a missing variable or a database that refuses the password.
   **CreateContainerConfigError:** the Secret or one of its keys is missing.
2. Pods fine: look at the ingress, its certificate and DNS, then at a NetworkPolicy that doesn't name the ingress
   controller's namespace (`networkPolicy.gatewayFrom`), or Prometheus's (`metricsFrom`).
3. It will take a while: tell people how to [work without it](#let-people-work-without-it).

### Many 5xx answers

Split them by backend and status:

```text
topk(10, sum by (backend, status) (increase(meritorder_requests_total{status=~"5.."}[10m])))
sum by (status, reason) (increase(meritorder_rejected_requests_total{status=~"5.."}[10m]))
```

- **One backend:** [a provider is unavailable](#a-provider-is-unavailable).
- **503s with reason `api_error` in the second query:** Redis or Postgres ([Redis is down](#redis-is-down)).
- **503s with reason `overloaded_error`:** no route was left: all of a model's providers are down, over capacity, or without a price.
- **It began with a deploy or a saved configuration:** go back to the one before.

### Postgres is down

| | What happens |
|---|---|
| First 15 minutes | Keys and sign-ins checked lately go on working (`auth.outage_grace_minutes`). Others get a 503 and try again |
| After that | Keys people were issued stop working. Static keys go on |
| Gateways | Stay ready: `/readyz` answers 200 and says `degraded` |
| Usage rows | Wait in each gateway's memory (10,000 at most) and are written when it's back |
| Console, reports, alerts, prices | Stop |

1. Check your cloud's status for the database. A managed failover takes a minute or two and needs nothing from you: the
   gateways reconnect.
2. **Don't restart gateways.** They hold the unwritten rows.
3. Refusing connections, not down: count them. Each gateway and worker process may open 10 (`MERITORDER_DB_POOL_SIZE`);
   20 pods can want 200.
4. Disk full: grow it, then drop the oldest months of `requests_YYYY_MM`
   ([storage and scale](reporting.md#storage-and-scale)) once you've exported them.
5. Afterwards: was `meritorder_ledger_rows_dropped_total` above zero? Then reports are short by that many requests. Each
   lost row's cost is in the gateway's log ("is lost").

### Redis is down

Every request gets a 503 with `Retry-After`: budgets, rate limits and sessions live there. Kill switches hold, and one you set now reaches every gateway within about 30 seconds, through Postgres.

1. Check the service. After a failover the gateways reconnect.
2. **It won't come back:** make a new, empty one (6.2 or newer, not clustered), put its address in
   `MERITORDER_REDIS_URL` and restart the pods. Nothing needs restoring.
3. **`CROSSSLOT` or `MOVED` in the log:** it's a clustered Redis, which Merit Order can't use.
   [Azure's default](deployment.md#azure-aks) is clustered.
4. **Out of memory:** make it bigger. Evicted counters are read from the ledger again, but evicted sessions lose their
   place and their warm cache.

### A provider is unavailable

Requests already go to the model's next route, so people may notice nothing but a higher cost. Look at it when a model
has one route, or the alert stays.

1. Console → Backends shows the last error. **401 or 403:** the key expired or lost access. **402:** the account has no
   credit. **429:** you're at the quota. **5xx, timeouts:** look at the provider's status page.
2. To stop using it at once: Controls → Stop something → A provider, or `meritorder stop backend <name>`
   ([kill switches](security.md#kill-switches)).
3. Everything fails together: suspect your side. An egress rule, proxy or certificate change breaks every provider at
   once ([the list of hosts](deployment.md#proxies-private-certificates-and-egress)).

### The worker has stopped

Requests and hard budgets don't depend on it. Budget alerts, price updates, reports, batch results and bill checks do.

1. `kubectl -n meritorder logs deploy/mo-meritorder-worker --tail=200`. A failed step says `worker: <step> failed` and the
   rest of the cycle goes on.
2. It's stuck: `kubectl -n meritorder rollout restart deploy/mo-meritorder-worker`. That's always safe: each step picks
   up where the last one ended.
3. Out of memory: raise `worker.resources.limits.memory`.

### The identity provider is down

People who are signed in stay signed in: a console session lasts 12 hours, and keys work until they expire. New sign-ins
fail. Keep one local admin account with two-factor sign-in for this, and try it twice a year
([emergency access](access-and-budgets.md#emergency-access)). In a terminal it signs in with
`meritorder login --password --admin`.

### A key leaked

1. Revoke it: console → Keys. Every gateway refuses it within seconds. You don't know which key: `meritorder revoke --user
   <person>` ends all of theirs ([what to do when](security.md#kill-switches)).
2. See what it did: Reports → Requests, for that person, since the leak, and Reports → Audit trail if the key was an admin's.
3. A **provider's** key: make a new one there, put it in the secret store, and wait until every pod has it
   ([rotating keys](deployment.md#rotating-keys)). Then revoke the old one at the provider.

### Someone asks "why was I refused?"

Every answer carries `x-meritorder-request-id`. Reports → Refused has the latest refusals by that id, with the reason.
Reports → Requests finds a request that reached a model (More filters → Request id).

### Let people work without it

Decide this before the pilot, and write it in your own runbook. Claude Code and Codex read the gateway's address from
settings, so taking those settings away puts them back on their own sign-in. That traffic then has no budget, policy or
record here. Push the change the way you pushed the settings.

## Regular checks

| How often | What |
|---|---|
| Weekly | Reports → Bills: does what Merit Order counted match what providers charged? |
| Monthly | Admin keys and who holds the admin role; keys nobody uses |
| Quarterly | Restore a backup into a scratch database; roll staging back one version; sign in with the emergency account |
| Before each budget season | Ledger size against the disk, and how many months you keep |
