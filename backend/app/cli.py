"""Operator CLI.

    python -m app.cli create-admin --email admin@example.com [--org-name "Acme"]
    python -m app.cli sync-catalog

The password is read from the MODELMESH_ADMIN_PASSWORD env var or prompted for (never an argv
flag, which would leak into shell history and process listings).
"""

from __future__ import annotations

import argparse
import asyncio
import getpass
import os
import sys

from sqlalchemy import select

from app.audit.service import SYSTEM_ACTOR, RequestMeta
from app.catalog.sync import sync_catalog
from app.core.redis import RedisClient
from app.core.settings import get_settings
from app.database.models import User
from app.database.session import Database
from app.tenants.auth_service import AuthService
from app.tenants.organizations import OrganizationService
from app.tenants.principals import UserPrincipal


async def _create_admin(email: str, org_name: str | None) -> int:
    password = os.environ.get("MODELMESH_ADMIN_PASSWORD") or getpass.getpass("Password: ")
    if len(password) < 12:
        print("error: password must be at least 12 characters", file=sys.stderr)
        return 2
    settings = get_settings()
    db, redis = Database(settings), RedisClient(settings)
    try:
        async with db.sessionmaker() as session:
            existing = await session.scalar(select(User).where(User.email == email.lower()))
            if existing is not None:
                print(f"user {email} already exists", file=sys.stderr)
                return 1
            user = await AuthService(session, redis, settings).create_user(
                email=email,
                password=password,
                display_name=None,
                is_platform_admin=True,
                actor=SYSTEM_ACTOR,
            )
            print(f"created platform admin {user.email} ({user.id})")
            if org_name:
                principal = UserPrincipal(user.id, user.email, True, RequestMeta())
                org = await OrganizationService(session).create(principal, org_name, None)
                print(f"created organization {org.slug} ({org.id}) with {user.email} as owner")
    finally:
        await redis.close()
        await db.dispose()
    return 0


async def _sync_catalog() -> int:
    db = Database(get_settings())
    try:
        async with db.sessionmaker() as session:
            result = await sync_catalog(session)
    finally:
        await db.dispose()
    print(
        f"catalog synced: {result.providers_added} providers, {result.models_added} models, "
        f"{result.prices_added} prices added"
    )
    return 0


async def _budgets_maintenance() -> int:
    from app.budgets.maintenance import run_once
    from app.budgets.manager import BudgetManager
    from app.core.redis import RedisClient

    settings = get_settings()
    db = Database(settings)
    redis = RedisClient(settings)
    try:
        result = await run_once(
            BudgetManager(redis, db.sessionmaker), db.sessionmaker, reconcile=True
        )
    finally:
        await redis.close()
        await db.dispose()
    print(
        f"budgets: {result.expired} reservations expired, {result.reconciled} budgets "
        f"reconciled; cache: {result.cache_rows_expired} expired semantic rows deleted"
    )
    return 0


async def _worker(once: bool) -> int:
    from app.observability.logging import configure_logging
    from app.workers.runtime import run_worker

    settings = get_settings()
    configure_logging(settings.log_level, json_output=settings.log_json)
    return await run_worker(settings, once=once)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="modelmesh")
    sub = parser.add_subparsers(dest="command", required=True)
    admin = sub.add_parser("create-admin", help="Create a platform admin user")
    admin.add_argument("--email", required=True)
    admin.add_argument("--org-name", help="Also create an organization owned by this user")
    sub.add_parser("sync-catalog", help="Insert missing providers, models and prices")
    sub.add_parser(
        "budgets-maintenance", help="Expire abandoned reservations and reconcile budget counters"
    )
    worker = sub.add_parser("worker", help="Run the background job worker")
    worker.add_argument("--once", action="store_true", help="Run at most one job, then exit")
    args = parser.parse_args(argv)
    if args.command == "create-admin":
        return asyncio.run(_create_admin(args.email, args.org_name))
    if args.command == "sync-catalog":
        return asyncio.run(_sync_catalog())
    if args.command == "budgets-maintenance":
        return asyncio.run(_budgets_maintenance())
    if args.command == "worker":
        return asyncio.run(_worker(args.once))
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
