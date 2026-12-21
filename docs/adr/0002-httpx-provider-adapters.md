# ADR-0002: Provider adapters on raw HTTPX instead of vendor SDKs

**Status:** Accepted (2026-12-22)

## Context
The gateway needs uniform control over timeouts, connection pools, retries (none hidden inside a
client), error classification and streaming parsing across providers. Vendor SDKs each carry their
own retry logic, exception hierarchies and dependency trees. They also differ in how they expose
headers such as `retry-after`.

## Decision
Implement OpenAI, Anthropic and Gemini adapters directly against their REST APIs with a shared
`httpx.AsyncClient` per provider:
- SDK retries are not used; every retry goes through the reliability engine.
- Redirects are disabled.
- Pool limits are explicit.

Adapters are tested with `respx`, using recorded response fixtures, including streaming fixtures.

## Consequences
- **+** One retry, timeout and error model across providers.
- **+** Smaller dependency footprint.
- **+** Easy to add OpenAI-compatible endpoints (Groq, Together, vLLM, Ollama) by subclassing the
  OpenAI adapter with a different base URL.
- **−** Vendor API changes must be tracked by hand. This is mitigated by contract fixtures and
  optional live tests (`pytest -m live`).
- **−** No SDK conveniences, such as typed models for every vendor field. Only the fields used are
  modeled.

## Alternatives
- Vendor SDKs with retries disabled: viable, but SDK exceptions would hide raw response details
  needed for normalization, and there would be three dependency trees.
- An existing abstraction library: rejected, because the adapter layer is a core part of what this
  project demonstrates, and depending on another gateway library would blur that.
