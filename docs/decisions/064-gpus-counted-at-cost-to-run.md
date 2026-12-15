# 064. GPUs counted at what they cost to run; savings after GPU cost; one budget total for every surface

**Status:** Accepted

## Context
After a Lambda run, Dispatch showed spend of $0.0001 while the GPU had accrued $1.62: spend summed only requests' GPU
shares, and the org budget left GPU idle time out. Admission, Controls and alerts also counted budgets differently.

## Decision
Total org spend = the ledger + GPU idle (accrued GPU time − served requests' shares, per hour and backend). Self-hosting
savings lose GPU idle and can go below zero. Rows carry `api_cost`, `gpu_cost` and `gpu_idle_cost`. Teams and people pay
their requests' shares; GPU idle is the organization's alone ("GPU idle, unallocated"), counted in the org budget and
never shown to team leads. `spend.budget_spend` is the one budget total (ledger, running batch reservations, org GPU
idle; a person's across teams), used by admission, Controls, alerts and the eval budget check.
`meritorder_cost_usd_total` gets a `kind` label (`api`, `gpu_share`, `gpu`).

**Rejected:**
- Charging teams GPU-hours by token share: one request could pay a whole hour.
- GPU time as ledger rows: no person or team, and counts would change.
- A per-row `gpu_cost` column: the backend already says it.
- Reservations in reports: not spent yet.

## Consequences
Revisit if teams ask to pay their GPUs' idle time, or capacity is far off measured throughput.
