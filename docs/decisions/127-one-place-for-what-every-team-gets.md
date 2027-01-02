# 127. One place for what every team gets

**Status:** Accepted\
**Related:** [017](017-config-versions-in-postgres.md), [072](072-tiers-route-listing-data-policy.md), [118](118-count-the-fee-for-buying-credits.md), [126](126-who-may-sign-in-and-what-keys-may-do.md)

## Context
A company with forty teams had to write the same limits forty times, and nothing stopped one team's settings from dropping
them. Several providers at the same list price were chosen by speed, though the company had committed its spending to one.
Negotiated discounts weren't counted. Spend could be charged back only by team, or by tags that clients send themselves.

## Decision
- **`team_defaults` and `team_rules`** hold team settings. Defaults lie under each team's own, section by section; rules lie over
  them. Both apply to teams that aren't in the configuration too.
- **A team that contradicts a rule is an error**, and so is a misspelled rule. Overruling quietly would make the team's settings
  say something that isn't so.
- **`backend_order`** (organization or team) decides which backend a model goes to first. It doesn't decide the model, and a
  session stays where its prompt cache is warm. Empty, the default: the cheapest, then the fastest.
- **`discount_pct`** on a backend comes off every price there, as the fee for credits goes on.
- **Tags from `teams.<name>.tags`, and the department and cost centre SCIM sends**, go on every request. They win over what a key
  or a client says: charge-back mustn't be something the spender can edit.
- **The configuration can live in a file**: `meritorder config export`, `diff` and `apply`, or `MERITORDER_CONFIG_SOURCE=file`, where
  nothing can be saved on the console.
- **`MERITORDER_UPSTREAM_HOSTS`** limits where requests, and the provider keys on them, may go. It's set where the gateway is
  deployed, so taking over a console admin isn't enough to redirect a key.

**Rejected:**
- Rules as upper limits (a team may set less): "lower" has no meaning for most settings, and two kinds of rule are hard to read.
- A price penalty to express a preference: it would distort the ledger.
- Two admins for every change: a small team has one, and with the file in Git the review already takes two people.

## Consequences
Prices for an overflow provider count only when the preferred one is full or failing. The console edits defaults and rules as
YAML only. Discounts apply from the day they're set; earlier rows keep their cost.
