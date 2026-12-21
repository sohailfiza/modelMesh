# ADR-0011: Logic-free prompt templates

**Status:** Accepted (2026-12-22)

## Context
Prompt templates are edited by users and filled with variables that may come from end users.
Full template engines such as Jinja2 bring sandbox-escape and attribute-access risks, and they make
templates harder to diff and evaluate.

## Decision
- Templates are message lists with `{{ name }}` placeholders only.
- Rendering is a single-pass substitution, and inserted values are never re-scanned.
- Variables are declared with a JSON Schema and validated before rendering. Missing or undeclared
  variables fail with 400.

## Consequences
- **+** No template-injection surface.
- **+** Versions are easy to diff.
- **−** No conditionals or loops. Callers compose variables instead. A constrained `{{#if}}` may be
  considered later behind the same renderer interface.
