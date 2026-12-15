# 017. Configuration versions in Postgres, YAML as the starting point

**Status:** Accepted

## Context
Containers mount config read-only, and a fleet of gateways needs one source of truth.

## Decision
Saving from the console validates the document and stores a new version (who, when, why); every gateway hot-reloads it
within seconds, and in-flight requests finish on the objects they started with. Restore is one click. The YAML file is
used until the first version is saved and stays the format for import, export and GitOps.

## Consequences
Secrets never enter the database: literal keys are refused and must stay `${ENV}` references.
