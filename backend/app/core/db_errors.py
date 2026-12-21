"""Helpers for interpreting database integrity errors precisely.

Catching ``IntegrityError`` wholesale hides real bugs (e.g. a foreign-key violation reported as
"slug taken"). Callers check for the specific constraint they expect and re-raise otherwise.
"""

from __future__ import annotations

from sqlalchemy.exc import IntegrityError

UNIQUE_VIOLATION = "23505"


def violated_constraint(exc: IntegrityError) -> tuple[str | None, str | None]:
    """Return (sqlstate, constraint_name) from an asyncpg-backed IntegrityError."""
    orig = exc.orig
    cause = getattr(orig, "__cause__", None)
    sqlstate = getattr(orig, "sqlstate", None) or getattr(cause, "sqlstate", None)
    constraint = getattr(cause, "constraint_name", None) or getattr(orig, "constraint_name", None)
    return sqlstate, constraint


def is_unique_violation(exc: IntegrityError, constraint: str) -> bool:
    sqlstate, name = violated_constraint(exc)
    return sqlstate == UNIQUE_VIOLATION and name == constraint
