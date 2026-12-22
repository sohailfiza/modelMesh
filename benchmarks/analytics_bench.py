"""Analytics query benchmark on a synthetic request log (separate database, never the dev data).

Usage (from the repository root, with the Compose Postgres running):

    uv run --project backend python benchmarks/analytics_bench.py [--rows 500000] [--drop]

Creates the database ``modelmesh_bench`` on the same server (override with
``BENCH_DATABASE_URL``), migrates it, and seeds two organizations with ``--rows`` requests each,
spread over 90 days, with time-ordered (UUIDv7-style) ids, several models, a 3% error rate and
latencies drawn from a skewed distribution. Then it runs the dashboard's analytics queries for
one organization over a 30-day window, through the same functions the admin API uses, and
reports the median and worst of 5 runs after one warm-up. ``--drop`` removes the database after.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import statistics
import subprocess
import sys
import time
import uuid
from datetime import timedelta
from pathlib import Path
from typing import Any

import asyncpg
from sqlalchemy import func, select, text
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "backend"))

from app.catalog.sync import sync_catalog  # noqa: E402
from app.core.ids import uuid7  # noqa: E402
from app.core.time import utcnow  # noqa: E402
from app.database.models import LLMModel, Organization, Project, RequestLog  # noqa: E402
from app.usage.analytics import (  # noqa: E402
    Filters,
    Window,
    latency,
    overview,
    provider_availability,
    usage_series,
)
from app.usage.requests import list_requests  # noqa: E402

URL = os.environ.get(
    "BENCH_DATABASE_URL", "postgresql+asyncpg://modelmesh:modelmesh@localhost:5432/modelmesh_bench"
)
RESULTS = Path(__file__).parent / "results"

SEED_SQL = """
INSERT INTO requests (
    id, organization_id, project_id, source, endpoint, requested_model, final_provider,
    final_model_id, status, http_status, stream, attempt_count, fallback_used, latency_ms,
    gateway_overhead_ms, input_tokens, output_tokens, usage_source, cost_usd, cache_result,
    created_at
)
SELECT
    -- UUIDv7 layout: 48-bit millisecond timestamp, version 7, variant bits.
    encode(
        set_bit(set_bit(set_bit(
            overlay(uuid_send(gen_random_uuid())
                placing substring(int8send((extract(epoch FROM ts) * 1000)::bigint) FROM 3)
                FROM 1 FOR 6),
            52, 1), 53, 1), 54, 0), 'hex')::uuid,
    $1, $2, 'gateway', '/v1/chat/completions', m.name, m.provider, m.id,
    CASE WHEN r < 0.03 THEN 'error' ELSE 'success' END,
    CASE WHEN r < 0.03 THEN 502 ELSE 200 END,
    r > 0.7, 1, false,
    (50 + 2000 * power(random(), 3))::int,
    (1 + 4 * random())::int,
    (100 + 900 * random())::int, (20 + 300 * random())::int,
    'provider', round((0.0001 + 0.01 * random())::numeric, 10),
    CASE WHEN r BETWEEN 0.5 AND 0.6 THEN 'exact' WHEN r > 0.6 THEN 'miss' ELSE NULL END,
    ts
FROM (
    SELECT now() - (random() * interval '90 days') AS ts, random() AS r,
           (random() * ($4 - 1))::int + 1 AS mi
    FROM generate_series(1, $3)
) g
JOIN (
    SELECT id, name, provider, row_number() OVER (ORDER BY name) AS n FROM models_for_bench
) m ON m.n = g.mi
"""


def migrate() -> None:
    env = {**os.environ, "DATABASE_URL": URL}
    subprocess.run(
        ["uv", "run", "alembic", "upgrade", "head"], cwd=ROOT / "backend", env=env, check=True
    )


async def ensure_database() -> None:
    dsn = URL.replace("postgresql+asyncpg://", "postgresql://")
    admin_dsn, dbname = dsn.rsplit("/", 1)
    conn = await asyncpg.connect(admin_dsn + "/postgres")
    try:
        if not await conn.fetchval("SELECT 1 FROM pg_database WHERE datname = $1", dbname):
            await conn.execute(f'CREATE DATABASE "{dbname}"')
    finally:
        await conn.close()


async def drop_database() -> None:
    dsn = URL.replace("postgresql+asyncpg://", "postgresql://")
    admin_dsn, dbname = dsn.rsplit("/", 1)
    conn = await asyncpg.connect(admin_dsn + "/postgres")
    try:
        await conn.execute(f'DROP DATABASE IF EXISTS "{dbname}" WITH (FORCE)')
    finally:
        await conn.close()


async def seed(sm: async_sessionmaker[Any], rows: int) -> tuple[uuid.UUID, uuid.UUID]:
    async with sm() as s:
        existing = await s.scalar(select(Organization.id).where(Organization.slug == "bench-a"))
        if existing is not None:
            pid = await s.scalar(select(Project.id).where(Project.organization_id == existing))
            n = await s.scalar(select(func.count()).where(RequestLog.organization_id == existing))
            if n == rows:
                print(f"reusing seeded data: {n} requests per organization")
                return existing, pid  # type: ignore[return-value]
            raise SystemExit("bench database has a different row count; rerun with --drop first")
        await sync_catalog(s)
        ids = {}
        for slug in ("bench-a", "bench-b"):
            org = Organization(id=uuid7(), name=slug, slug=slug)
            s.add(org)
            await s.flush()
            project = Project(id=uuid7(), organization_id=org.id, name="p", slug="p")
            s.add(project)
            ids[slug] = (org.id, project.id)
        await s.commit()
        models = (await s.execute(select(LLMModel.id, LLMModel.name))).all()
    raw = await asyncpg.connect(URL.replace("postgresql+asyncpg://", "postgresql://"))
    try:
        await raw.execute(
            "CREATE TEMP TABLE models_for_bench AS SELECT m.id, p.slug || '/' || m.name AS name, "
            "p.slug AS provider FROM models m JOIN providers p ON p.id = m.provider_id"
        )
        count = await raw.fetchval("SELECT count(*) FROM models_for_bench")
        for slug, (org_id, project_id) in ids.items():
            t0 = time.perf_counter()
            await raw.execute(SEED_SQL, org_id, project_id, rows, count)
            print(f"seeded {rows} requests for {slug} in {time.perf_counter() - t0:.1f}s")
        await raw.execute("ANALYZE requests")
    finally:
        await raw.close()
    del models
    return ids["bench-a"]


async def timed(fn: Any, runs: int = 5) -> dict[str, float]:
    await fn()  # warm-up
    samples = []
    for _ in range(runs):
        t0 = time.perf_counter()
        await fn()
        samples.append((time.perf_counter() - t0) * 1000)
    return {"median_ms": statistics.median(samples), "max_ms": max(samples)}


async def main(rows: int, drop: bool) -> None:
    await ensure_database()
    migrate()
    engine = create_async_engine(URL, pool_size=2)
    sm = async_sessionmaker(engine, expire_on_commit=False)
    org_id, project_id = await seed(sm, rows)
    end = utcnow()
    window = Window(end - timedelta(days=30), end)
    filters = Filters(organization_id=org_id)
    by_project = Filters(organization_id=org_id, project_id=project_id)
    results: dict[str, Any] = {"rows_per_org": rows, "orgs": 2, "window_days": 30, "queries": {}}

    async def run(name: str, call: Any) -> None:
        async def once() -> None:
            async with sm() as s:
                await call(s)

        results["queries"][name] = await timed(once)
        print(f"{name:34} {json.dumps(results['queries'][name])}")

    page: dict[str, Any] = {}

    async def first_page(s: Any) -> None:
        page["first"] = await list_requests(s, organization_id=org_id, limit=50)

    await run("overview", lambda s: overview(s, filters, window))
    await run("usage by day", lambda s: usage_series(s, filters, window, "day"))
    await run("usage by model", lambda s: usage_series(s, filters, window, "model"))
    await run("usage by day, one project", lambda s: usage_series(s, by_project, window, "day"))
    await run("latency percentiles by model", lambda s: latency(s, filters, window))
    await run("provider availability", lambda s: provider_availability(s, filters, window))
    await run("request log, first page", first_page)
    await run(
        "request log, page 2 (cursor)",
        lambda s: list_requests(
            s, organization_id=org_id, limit=50, cursor=page["first"]["next_cursor"]
        ),
    )
    async with sm() as s:
        in_window = await s.scalar(
            select(func.count()).where(*filters.where(window))
        )
        plan = (
            await s.execute(
                text(
                    "EXPLAIN (ANALYZE, BUFFERS, FORMAT TEXT) SELECT count(*) FROM requests "
                    "WHERE organization_id = :org AND created_at >= :s AND created_at < :e"
                ),
                {"org": org_id, "s": window.start, "e": window.end},
            )
        ).scalars().all()
    results["rows_in_window"] = in_window
    results["count_plan"] = plan
    print(f"rows in the 30-day window: {in_window}")
    print("\n".join(plan[:8]))
    await engine.dispose()
    if drop:
        await drop_database()
    RESULTS.mkdir(exist_ok=True)
    path = RESULTS / f"analytics-{utcnow().strftime('%Y%m%dT%H%M%S')}.json"
    path.write_text(json.dumps(results, indent=2, default=str))
    print(f"results: {path}")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--rows", type=int, default=500_000, help="requests per organization")
    parser.add_argument("--drop", action="store_true", help="drop the bench database afterwards")
    args = parser.parse_args()
    asyncio.run(main(args.rows, args.drop))
