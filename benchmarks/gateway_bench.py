"""Reproducible gateway benchmarks against a running ModelMesh stack (mock providers only).

Usage (from the repository root, with `make up` running and an admin account created):

    MODELMESH_ADMIN_EMAIL=you@example.com MODELMESH_ADMIN_PASSWORD=... \
        uv run --project backend python benchmarks/gateway_bench.py [--quick]

Each run creates its own organizations (named ``bench-<timestamp>-...``) so it never touches other
tenants' data, and writes the raw results to ``benchmarks/results/<timestamp>.json``. No paid
provider is called: every scenario uses the built-in mock models.

Scenarios:
  overhead      mock/echo (no provider latency), non-streaming, sampled (not cacheable), at
                several concurrency levels. Client latency here is the full gateway cost as seen
                by a client on the same host (HTTP, auth, routing, limits, budget, provider
                adapter, request-log write).
  slow_provider mock/slow (300 ms provider latency): client latency minus 300 ms isolates the
                gateway's share while many requests wait on the provider concurrently.
  streaming     mock/slow streamed: time to first token versus the provider's 300 ms delay.
  cache         temperature 0 repeated prompt: miss latency versus exact-hit latency.
  rate_limit    an organization limited to 100 requests/minute receives a burst of 300.
  concurrency   an organization limited to 5 concurrent requests receives 40 slow requests
                from 20 parallel clients; the observed peak of admitted in-flight requests is
                reported.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import platform
import statistics
import time
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import httpx

BASE = os.environ.get("MODELMESH_URL", "http://localhost:8000")
RESULTS = Path(__file__).parent / "results"


def pct(values: list[float], q: float) -> float | None:
    if not values:
        return None
    ordered = sorted(values)
    k = (len(ordered) - 1) * q
    lo, hi = int(k), min(int(k) + 1, len(ordered) - 1)
    return ordered[lo] + (ordered[hi] - ordered[lo]) * (k - lo)


def summary(latencies_s: list[float]) -> dict[str, float | None]:
    ms = [x * 1000 for x in latencies_s]
    return {
        "n": len(ms),
        "mean_ms": statistics.fmean(ms) if ms else None,
        "p50_ms": pct(ms, 0.50),
        "p95_ms": pct(ms, 0.95),
        "p99_ms": pct(ms, 0.99),
        "max_ms": max(ms) if ms else None,
    }


@dataclass
class Tenant:
    org_id: str
    project_id: str
    key: str


@dataclass
class Admin:
    client: httpx.AsyncClient
    headers: dict[str, str] = field(default_factory=dict)

    async def login(self, email: str, password: str) -> None:
        resp = await self.client.post(
            "/admin/v1/auth/login", json={"email": email, "password": password}
        )
        resp.raise_for_status()
        self.headers = {"Authorization": f"Bearer {resp.json()['access_token']}"}

    async def tenant(self, name: str, limits: list[dict[str, Any]] | None = None) -> Tenant:
        org = await self.client.post("/admin/v1/orgs", json={"name": name}, headers=self.headers)
        org.raise_for_status()
        org_id = org.json()["id"]
        project = await self.client.post(
            f"/admin/v1/orgs/{org_id}/projects", json={"name": "bench"}, headers=self.headers
        )
        project.raise_for_status()
        project_id = project.json()["id"]
        key = await self.client.post(
            f"/admin/v1/orgs/{org_id}/projects/{project_id}/api-keys",
            json={"name": "bench"},
            headers=self.headers,
        )
        key.raise_for_status()
        if limits:
            put = await self.client.put(
                f"/admin/v1/orgs/{org_id}/limits", json={"limits": limits}, headers=self.headers
            )
            put.raise_for_status()
        return Tenant(org_id, project_id, key.json()["key"])


async def run_requests(
    key: str,
    body: dict[str, Any],
    *,
    total: int,
    concurrency: int,
    stream: bool = False,
) -> dict[str, Any]:
    latencies: list[float] = []
    ttfts: list[float] = []
    statuses: dict[int, int] = {}
    queue: asyncio.Queue[int] = asyncio.Queue()
    for i in range(total):
        queue.put_nowait(i)
    headers = {"Authorization": f"Bearer {key}"}
    limits = httpx.Limits(max_connections=concurrency, max_keepalive_connections=concurrency)
    async with httpx.AsyncClient(base_url=BASE, limits=limits, timeout=60) as client:

        async def worker() -> None:
            while True:
                try:
                    queue.get_nowait()
                except asyncio.QueueEmpty:
                    return
                t0 = time.perf_counter()
                if stream:
                    async with client.stream(
                        "POST", "/v1/chat/completions", json={**body, "stream": True}, headers=headers
                    ) as resp:
                        first = None
                        async for line in resp.aiter_lines():
                            if first is None and line.startswith("data:") and '"content":"' in line:
                                if '"content":""' not in line:
                                    first = time.perf_counter()
                        status = resp.status_code
                    if first is not None:
                        ttfts.append(first - t0)
                else:
                    resp = await client.post("/v1/chat/completions", json=body, headers=headers)
                    status = resp.status_code
                latencies.append(time.perf_counter() - t0)
                statuses[status] = statuses.get(status, 0) + 1

        started = time.perf_counter()
        await asyncio.gather(*(worker() for _ in range(concurrency)))
        elapsed = time.perf_counter() - started
    out: dict[str, Any] = {
        "total": total,
        "concurrency": concurrency,
        "elapsed_s": elapsed,
        "throughput_rps": total / elapsed,
        "statuses": statuses,
        "latency": summary(latencies),
    }
    if stream:
        out["ttft"] = summary(ttfts)
    return out


async def server_overhead(admin: Admin, org_id: str, since: datetime) -> dict[str, Any]:
    resp = await admin.client.get(
        f"/admin/v1/orgs/{org_id}/analytics/latency",
        params={"from": since.isoformat()},
        headers=admin.headers,
    )
    resp.raise_for_status()
    return resp.json()


MESSAGES = [{"role": "user", "content": "Summarize the benefits of request routing."}]


async def main(quick: bool, only: set[str] | None = None) -> None:
    email = os.environ["MODELMESH_ADMIN_EMAIL"]
    password = os.environ["MODELMESH_ADMIN_PASSWORD"]
    stamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%S")
    scale = 0.25 if quick else 1.0
    results: dict[str, Any] = {
        "started_at": datetime.now(UTC).isoformat(),
        "base_url": BASE,
        "quick": quick,
        "host": {
            "platform": platform.platform(),
            "python": platform.python_version(),
            "cpu_count": os.cpu_count(),
        },
        "scenarios": {},
    }
    async with httpx.AsyncClient(base_url=BASE, timeout=30) as http:
        admin = Admin(http)
        await admin.login(email, password)
        main_tenant = await admin.tenant(f"bench-{stamp}-main")

        # Warm-up: JIT-free Python still benefits from warm pools and caches.
        await run_requests(
            main_tenant.key, {"model": "mock/echo", "messages": MESSAGES}, total=50, concurrency=4
        )

        overhead: dict[str, Any] = {}
        for c in (1, 16, 64):
            since = datetime.now(UTC)
            total = max(100, int((400 if c == 1 else 2000) * scale))
            run = await run_requests(
                main_tenant.key,
                {"model": "mock/echo", "messages": MESSAGES},
                total=total,
                concurrency=c,
            )
            run["server"] = await server_overhead(admin, main_tenant.org_id, since)
            overhead[f"c{c}"] = run
            print(f"overhead c={c}: {json.dumps(run['latency'])} rps={run['throughput_rps']:.1f}")
        results["scenarios"]["overhead"] = overhead
        if only is not None and only <= {"overhead"}:
            await finish(results, stamp)
            return

        since = datetime.now(UTC)
        slow = await run_requests(
            main_tenant.key,
            {"model": "mock/slow", "messages": MESSAGES, "max_tokens": 16},
            total=max(64, int(640 * scale)),
            concurrency=64,
        )
        slow["server"] = await server_overhead(admin, main_tenant.org_id, since)
        results["scenarios"]["slow_provider"] = slow
        print(f"slow provider c=64: {json.dumps(slow['latency'])}")

        streaming = await run_requests(
            main_tenant.key,
            {"model": "mock/slow", "messages": MESSAGES, "max_tokens": 16},
            total=max(32, int(320 * scale)),
            concurrency=32,
            stream=True,
        )
        results["scenarios"]["streaming"] = streaming
        print(f"streaming c=32: ttft={json.dumps(streaming['ttft'])}")

        cache_body = {"model": "mock/echo", "messages": MESSAGES, "temperature": 0}
        miss = await run_requests(main_tenant.key, cache_body, total=1, concurrency=1)
        hits = await run_requests(
            main_tenant.key, cache_body, total=max(50, int(500 * scale)), concurrency=16
        )
        uncached = await run_requests(
            main_tenant.key,
            {"model": "mock/echo", "messages": MESSAGES},
            total=max(50, int(500 * scale)),
            concurrency=16,
        )
        results["scenarios"]["cache"] = {"first_miss": miss, "hits": hits, "uncached": uncached}
        print(
            f"cache: hit p50={hits['latency']['p50_ms']:.2f} ms, "
            f"uncached p50={uncached['latency']['p50_ms']:.2f} ms"
        )

        limited = await admin.tenant(
            f"bench-{stamp}-rpm", limits=[{"scope_type": "organization", "rpm": 100}]
        )
        burst = await run_requests(
            limited.key, {"model": "mock/echo", "messages": MESSAGES}, total=300, concurrency=20
        )
        results["scenarios"]["rate_limit"] = {"limit_rpm": 100, "burst": burst}
        print(f"rate limit 100 rpm, burst 300: statuses={burst['statuses']}")

        conc = await admin.tenant(
            f"bench-{stamp}-conc", limits=[{"scope_type": "organization", "max_concurrent": 5}]
        )
        peak = await concurrency_probe(conc.key)
        results["scenarios"]["concurrency"] = {"limit": 5, **peak}
        print(f"concurrency limit 5: {peak}")

    await finish(results, stamp)


async def finish(results: dict[str, Any], stamp: str) -> None:
    RESULTS.mkdir(exist_ok=True)
    path = RESULTS / f"{stamp}.json"
    path.write_text(json.dumps(results, indent=2))
    print(f"results: {path}")


async def concurrency_probe(key: str) -> dict[str, Any]:
    """20 clients send 2 slow requests each; track how many admitted requests overlap."""
    in_flight = 0
    peak = 0
    statuses: dict[int, int] = {}
    headers = {"Authorization": f"Bearer {key}"}
    body = {"model": "mock/slow", "messages": MESSAGES, "max_tokens": 8}
    limits = httpx.Limits(max_connections=20, max_keepalive_connections=20)
    async with httpx.AsyncClient(base_url=BASE, limits=limits, timeout=60) as client:

        async def one() -> None:
            nonlocal in_flight, peak
            # A response arrives only after the provider's 300 ms, so an admitted request is in
            # flight from send until response; rejected ones return immediately.
            t0 = time.perf_counter()
            resp = await client.post("/v1/chat/completions", json=body, headers=headers)
            statuses[resp.status_code] = statuses.get(resp.status_code, 0) + 1
            if resp.status_code == 200:
                spans.append((t0, time.perf_counter()))

        spans: list[tuple[float, float]] = []

        async def client_loop() -> None:
            for _ in range(2):
                await one()

        await asyncio.gather(*(client_loop() for _ in range(20)))
    # Peak overlap of admitted requests from their client-side intervals (an upper bound on the
    # server-side overlap, since client intervals include network time on both ends).
    events = sorted([(s, 1) for s, _ in spans] + [(e, -1) for _, e in spans])
    for _, delta in events:
        in_flight += delta
        peak = max(peak, in_flight)
    return {"statuses": statuses, "peak_admitted_overlap": peak}


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--quick", action="store_true", help="a quarter of the request counts")
    parser.add_argument("--only", choices=["overhead"], help="run only this scenario")
    args = parser.parse_args()
    asyncio.run(main(args.quick, {args.only} if args.only else None))
