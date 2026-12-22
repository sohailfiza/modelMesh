"""Logic-free prompt templates ([ADR-0011](../../../docs/adr/0011-logic-free-prompt-templates.md)).

A template is a list of ``{role, content}`` messages whose text may contain ``{{ name }}``
placeholders. Rendering is one ``re.sub`` pass: inserted values are never scanned again, so a
variable whose value contains ``{{ other }}`` stays literal text. There are no expressions,
filters, loops or attribute access.

Variables are declared with a JSON Schema of ``type: object``; its ``properties`` are the
declared names. Every placeholder must be declared, undeclared variables are rejected, and the
values are validated against the schema before rendering.
"""

from __future__ import annotations

import json
import re
from typing import Any

from jsonschema import Draft202012Validator
from jsonschema.exceptions import SchemaError

from app.providers.schemas import ChatMessage

NAME = r"[A-Za-z_][A-Za-z0-9_]{0,63}"
PLACEHOLDER = re.compile(r"\{\{\s*(" + NAME + r")\s*\}\}")
_NAME_RE = re.compile(NAME)
MAX_TEMPLATE_MESSAGES = 64
MAX_TEMPLATE_CHARS = 200_000
MAX_RENDERED_CHARS = 1_000_000


class TemplateError(ValueError):
    """The template or its variable schema is invalid (raised when a version is written)."""


class RenderError(ValueError):
    """The variables do not fit the version's schema (raised per request)."""

    def __init__(self, message: str, param: str | None = None) -> None:
        super().__init__(message)
        self.param = param


def placeholders(template: list[dict[str, Any]]) -> set[str]:
    return {m.group(1) for msg in template for m in PLACEHOLDER.finditer(msg["content"])}


def validate_template(template: list[dict[str, Any]], schema: dict[str, Any]) -> None:
    """Checks run when a version is created or a draft edited, so rendering never meets a
    malformed template."""
    if not 1 <= len(template) <= MAX_TEMPLATE_MESSAGES:
        raise TemplateError(f"template must have 1-{MAX_TEMPLATE_MESSAGES} messages")
    total = 0
    for i, msg in enumerate(template):
        if set(msg) - {"role", "content"} or not isinstance(msg.get("content"), str):
            raise TemplateError(f"template[{i}] must be {{role, content}} with text content")
        if msg.get("role") not in ("system", "developer", "user", "assistant"):
            raise TemplateError(f"template[{i}].role is not a valid role")
        total += len(msg["content"])
        # A brace pair that is not a well-formed placeholder is almost always a typo
        # ("{{ user name }}", "{{name}"); reject it instead of sending it to the model verbatim.
        stripped = PLACEHOLDER.sub("", msg["content"])
        if "{{" in stripped or "}}" in stripped:
            raise TemplateError(
                f"template[{i}] contains '{{{{' or '}}}}' that is not a valid "
                "placeholder ({{ name }} with letters, digits and underscores)"
            )
    if total > MAX_TEMPLATE_CHARS:
        raise TemplateError(f"template text exceeds {MAX_TEMPLATE_CHARS} characters")

    if schema.get("type") != "object":
        raise TemplateError("variables must be a JSON Schema with type 'object'")
    try:
        Draft202012Validator.check_schema(schema)
    except SchemaError as exc:
        raise TemplateError(f"variables is not a valid JSON Schema: {exc.message}") from exc
    declared = set(schema.get("properties", {}))
    bad = [n for n in declared if not _NAME_RE.fullmatch(n)]
    if bad:
        raise TemplateError(f"variable names must match {NAME}: {sorted(bad)}")
    undeclared = placeholders(template) - declared
    if undeclared:
        raise TemplateError(
            f"placeholders not declared in variables.properties: {sorted(undeclared)}"
        )


def _as_text(value: Any) -> str:
    return value if isinstance(value, str) else json.dumps(value, ensure_ascii=False)


def render(
    template: list[dict[str, Any]], schema: dict[str, Any], variables: dict[str, Any]
) -> list[ChatMessage]:
    declared = schema.get("properties", {})
    undeclared = sorted(set(variables) - set(declared))
    if undeclared:
        raise RenderError(f"undeclared variables: {undeclared}", "modelmesh.prompt.variables")
    values = {
        name: spec["default"]
        for name, spec in declared.items()
        if isinstance(spec, dict) and "default" in spec
    } | variables
    missing = sorted(placeholders(template) - set(values))
    if missing:
        raise RenderError(f"missing variables: {missing}", "modelmesh.prompt.variables")
    errors = sorted(Draft202012Validator(schema).iter_errors(values), key=lambda e: e.path)
    if errors:
        e = errors[0]
        where = ".".join(str(p) for p in e.path) or "variables"
        raise RenderError(f"{where}: {e.message}"[:300], "modelmesh.prompt.variables")

    text = {name: _as_text(v) for name, v in values.items()}
    out: list[ChatMessage] = []
    size = 0
    for msg in template:
        content = PLACEHOLDER.sub(lambda m: text[m.group(1)], msg["content"])
        size += len(content)
        out.append(ChatMessage(role=msg["role"], content=content))
    if size > MAX_RENDERED_CHARS:
        raise RenderError(
            f"rendered prompt exceeds {MAX_RENDERED_CHARS} characters",
            "modelmesh.prompt.variables",
        )
    return out
