# Merit Order on AWS (production)

> [!WARNING]
> **A draft, not yet applied.** `terraform plan` succeeds against a real, empty account (93 resources to add), but no
> one has applied it yet. The first `apply` is a [live check](../../../docs/reference/live-checks.md#kubernetes-and-helm):
> EKS, External Secrets, Reloader and workload identity on a real cluster.

Terraform for one production deployment in one region:

![Production on Kubernetes](../../../docs/img/deployment-production.svg)

| Piece | What | Why |
|---|---|---|
| Network | A VPC over three zones: public subnets for the load balancer, private ones for everything else, NAT out | Nothing but the load balancer is reachable from the internet |
| Kubernetes | EKS in **Auto Mode** | AWS runs the nodes (sized as pods need them), the load balancer controller and Pod Identity: no node groups or controllers to upgrade |
| Postgres | RDS for PostgreSQL 17, Multi-AZ, encrypted, 14 days of backups, deletion protection | The record: people, keys, config, the ledger |
| Redis | ElastiCache for Valkey 8 with a replica in another zone, TLS and a password, no snapshots | Sessions and counters; an empty one rebuilds from the ledger |
| Secrets | Two Secrets Manager secrets, synced into the cluster by External Secrets; Reloader rolls the pods when they change | Provider keys never enter Terraform's state |
| Identity | EKS Pod Identity for External Secrets, ExternalDNS and Merit Order (Claude on Bedrock with no key) | No AWS keys anywhere |
| Load balancer | An ALB from the chart's Ingress: TLS 1.3 from ACM, 900 s idle timeout, 600 s deregistration delay | Long streams and WebSockets survive, and a stopping gateway's streams can finish |
| DNS | ExternalDNS writes the gateway's record in your Route 53 zone | |
| Merit Order | This repository's chart: 2 to 10 gateways on CPU, the worker, migrations on each upgrade | |

Not included: the GPU controller (`controller.enabled`), the compressor, the embedder, ClickHouse, and Prometheus or
Grafana. Each is a value on the chart: see [Helm values worth knowing](../../../docs/guides/deployment.md#helm-values-worth-knowing).

## What it costs

These are AWS list prices in us-east-1, at idle, with the defaults. Check them with the
[AWS Pricing Calculator](https://calculator.aws/) before you apply.

| Item | About a month |
|---|---|
| EKS cluster | $73 |
| Auto Mode nodes: two or three `large` Intel or AMD nodes at idle, with Auto Mode's fee | $125–250 |
| RDS db.t4g.medium, Multi-AZ, 50 GB | $107 |
| ElastiCache cache.t4g.small × 2 | $37 |
| NAT gateway (one), plus $0.045 per GB out | $33 |
| ALB | $20–25 |
| Public IPv4 addresses (NAT, ALB) | $15 |
| Secrets Manager, Route 53 queries | $1 |
| **Total** | **about $410–540** |

`db_multi_az = false` and `cache_replicas = 0` save about $75 a month; a database or Redis failure then means minutes
to an hour of downtime instead of one or two. Provider tokens are billed by each provider, as always.

## Deploy

You need Terraform 1.5.7 or newer (1.10 or newer to lock the state in S3), the AWS CLI, kubectl and helm, and an
existing public Route 53 zone.

1. **State.** Uncomment the `backend "s3"` block in `versions.tf` and point it at an encrypted, versioned bucket. The
   state holds the database password and the shared keys.
2. **Variables.** `cp terraform.tfvars.example terraform.tfvars`, then set `zone_name` and `domain`. Check
   `kubernetes_version` against `aws eks describe-cluster-versions`, and `valkey_version` against
   `aws elasticache describe-cache-engine-versions --engine valkey`.
3. **Apply.**

   ```bash
   terraform init
   terraform plan -out tf.plan      # read it before applying
   terraform apply tf.plan          # 20 to 30 minutes, most of it EKS and RDS
   ```

   If the first plan fails on the Helm releases because the cluster doesn't exist yet, create the cluster on its own
   first (`terraform apply -target=module.eks`), then plan and apply the rest.

4. **kubectl.** Run the `kubeconfig_command` output, then check that everything is up:
   `kubectl -n meritorder get pods,ingress`.

## After the first apply

**Provider keys.** Write a JSON object of the environment variables your config reads, e.g.
`{"ANTHROPIC_API_KEY": "…", "OPENAI_API_KEY": "…"}`, to a file only you can read. Then:

```bash
aws secretsmanager put-secret-value --secret-id meritorder/providers --secret-string file://providers.json
rm providers.json
kubectl -n meritorder annotate externalsecret meritorder-env force-sync=$(date +%s) --overwrite   # or wait up to an hour
```

Reloader rolls the pods when the synced Secret changes. Claude on Bedrock needs no key: the pods' identity is
allowed to call it.

**The first admin.**

```bash
kubectl -n meritorder exec -it deploy/meritorder-gateway -- meritorder accounts create you@example.com --role admin
```

Then sign in at `https://<domain>/ui/`, and set up SSO and the rest from
[Access and budgets](../../../docs/guides/access-and-budgets.md).

**Check it.** Run a capacity test from the console's Load test page (free: a built-in fake answers). Then run the
provider smoke test against `https://<domain>`
([live checks](../../../docs/reference/live-checks.md)).

## Changing it

- **A new Merit Order version.** Set `image_tag`, then `terraform apply`. Migrations run before the new pods start.
- **Your own config.** Set `config_file`. A config saved from the console takes over from it once saved: see
  [Configuration](../../../docs/guides/deployment.md#configuration).
- **Rotating a shared key.** `terraform apply -replace='random_password.key["MERITORDER_METRICS_TOKEN"]'`. For the
  batch and responses keys, follow [Rotating keys](../../../docs/guides/deployment.md#rotating-keys) first: an abrupt
  change makes sealed data unreadable.
- **More people on the cluster.** Add EKS access entries; the person who applied is the only admin at first.

## Removing it

1. Set `db_deletion_protection = false` and apply.
2. Run `terraform destroy`. RDS keeps a final snapshot (`meritorder-final`); delete it once you no longer need it.
3. Delete the gateway's DNS record and its TXT owner record from the zone. ExternalDNS runs `upsert-only`, so it never
   deletes them.
4. The secrets wait 7 days before they're gone, and can be restored until then.
