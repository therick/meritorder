# 012. Reporting UI in React/TypeScript

**Status:** Amended by [018](018-control-panel-monitoring-first.md)

## Context
Reports need interactive filters and charts.

## Decision
A React/TypeScript UI that talks only to the gateway's HTTP APIs (`/v1/reports`, `/v1/console`, `/v1/admin`), so it
stays replaceable. The rest of the project stays Python. [18](018-control-panel-monitoring-first.md) grew it into the
full console.

**Rejected:**
- Server-rendered pages with htmx: all-Python, but clunkier interactivity.
