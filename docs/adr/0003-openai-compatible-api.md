# ADR-0003: OpenAI-compatible API with a `modelmesh` extension object

**Status:** Accepted (2026-12-22)

## Context
Most client code already uses the OpenAI chat-completions shape. Gateway-specific controls
(routing hints, cache mode, prompt references) need a home that doesn't collide with future OpenAI
fields.

## Decision
- Accept and return the OpenAI chat-completions schema.
- Put all gateway extensions under one top-level `modelmesh` object in the request (reachable
  through `extra_body` in OpenAI SDKs) and in the response.
- Use `X-ModelMesh-*` headers for metadata that clients may want without parsing bodies.
- Error envelopes follow OpenAI's `{error: {message, type, code, param}}`, plus `request_id`.

## Consequences
- **+** Existing OpenAI SDK clients work by changing `base_url` and the API key.
- **−** Some provider-specific features, such as Anthropic prompt-caching breakpoints and Gemini
  safety settings, are only reachable through `modelmesh.provider_options`, which is planned and
  passed through per adapter.
