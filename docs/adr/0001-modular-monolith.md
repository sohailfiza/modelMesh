# ADR-0001: Modular monolith with api and worker processes

**Status:** Accepted (2026-12-22)

## Context
The platform has many concerns (gateway, routing, billing, evaluation, and more), but it will be
built and run by a small team. Microservices would add network hops to the latency-sensitive hot
path, and would require distributed transactions for accounting and separate deploy pipelines.

## Decision
- Ship one Python package and one image, run as two process types: `api` (stateless HTTP) and
  `worker` (background jobs).
- Enforce module boundaries through the package layout and the dependency rules in the HLD §3.
  An import-linter check is planned in CI to catch violations.

## Consequences
- **+** One transaction can cover request, usage and budget records.
- **+** Simple local development and deployment.
- **+** Modules can be extracted later along existing boundaries. Evaluation is the most likely
  candidate.
- **−** Evaluation load shares the image with the gateway. This is mitigated by running evaluation
  only in `worker` processes, which scale separately.
- **−** Boundary discipline relies on review and lint rules rather than on network isolation.

## Alternatives
- Separate gateway, admin and eval services: rejected for now, because the operational cost
  outweighs the benefit at this scale.
