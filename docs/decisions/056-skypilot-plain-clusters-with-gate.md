# 056. SkyPilot as plain clusters, one per replica, each behind a keyed gate with a dead-man lease; no SkyServe

**Status:** Accepted

## Context
SkyServe's controller is a VM of its own, unpriced in the ledger and budgets (on Lambda, at GPU rates), and duplicated
what Merit Order already does. Nothing stopped a GPU whose controller had died, and a failed start left launched
machines untracked.

## Decision
Each replica is its own SkyPilot cluster (`sky.launch`/`sky.down`), named `mo-<install id>-<deployment>-<n>`. A small
gate runs in front of vLLM (on loopback): the only thing on the open port, it admits only the deployment's key (an HMAC
of a secret in Postgres and the deployment name) and holds a lease the controller renews every cycle. When the lease
runs out (15 minutes) the gate stops vLLM and SkyPilot's autostop with `down` deletes the machine 5 minutes later,
whatever became of the controller. Every cycle a sweep tears down this install's unwanted clusters. Failed starts are
torn down; failed scales keep what ran. Regions pair only with their own cloud. Unreachable ports (Lambda's
`us-south-1`) are tunneled over SSH. Clouds without Docker images or autodown (OCI, Cudo, Shadeform, SCP, vSphere, IBM,
Hyperbolic, PrimeIntellect, Verda, Yotta) are refused at config load.

**Rejected:**
- SkyServe with its controller priced: still duplicate, still no dead-man switch.
- Managed jobs: another controller VM.
- vLLM's `--api-key`: covers only `/v1`, and the key would land in SkyPilot's database.
- A self-shutdown watchdog: a powered-off VM still bills on several clouds.
- Lease renewal over SSH: needs the state that may be lost.

## Consequences
Revisit if `scripts/skypilot_check.py` finds autostop doesn't delete a finished machine, interrupted launches leave
machines behind, or fleets outgrow one controller.
