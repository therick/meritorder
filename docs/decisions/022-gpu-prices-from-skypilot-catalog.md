# 022. GPU prices come from SkyPilot's catalog; SkyPilot runs in its own environment

**Status:** Amended by [040](040-costs-checked-against-provider-cost-apis.md),
[050](050-cur-and-azure-exports-as-sources.md)

## Context
A hand-typed `gpu_cost_per_hour` is wrong as soon as SkyPilot places a replica elsewhere: 4×H100 spot ranges from about
$4/h to over $20/h across clouds and regions.

## Decision
The controller uses SkyPilot's catalog for break-even decisions, and each running replica's own cloud, region, instance
and spot price for burn rate, cost and chargeback. The configured price is the fallback, and the only price for your own
hardware. SkyPilot (about 150 packages, and it would downgrade uvicorn) lives only in the controller's `-gpu` image, in
a separate Python environment, reached through the `sky` CLI.

## Consequences
These are list prices; discounts, disks and egress aren't included. Bill checks
([40](040-costs-checked-against-provider-cost-apis.md), [50](050-cur-and-azure-exports-as-sources.md)) compare cloud
bills' GPU instance costs with recorded GPU time; the controller still decides on catalog prices.
