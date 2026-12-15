# 004. Docker Compose and Kubernetes both supported

**Status:** Accepted

## Context
An open-source project needs clone-and-run; enterprises at our target spend run Kubernetes in production.

## Decision
Support both Docker Compose and Kubernetes, with the same images and no Kubernetes-specific code in the app.

## Consequences
Details in [Deployment](../guides/deployment.md).
