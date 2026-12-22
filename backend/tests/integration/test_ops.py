import httpx
from asgi_lifespan import LifespanManager

from app.main import create_app
from tests.conftest import make_settings


async def test_health(client: httpx.AsyncClient) -> None:
    resp = await client.get("/health")
    assert resp.status_code == 200
    assert resp.json() == {"status": "ok"}


async def test_ready_reports_all_checks(client: httpx.AsyncClient) -> None:
    resp = await client.get("/ready")
    body = resp.json()
    assert resp.status_code == 200, body
    assert body["status"] == "ready"
    assert body["checks"]["database"]["status"] == "ok"
    assert body["checks"]["migrations"]["current"] == body["checks"]["migrations"]["expected"]
    assert body["checks"]["redis"]["status"] == "ok"
    assert body["checks"]["providers"]["configured"] == ["mock"]
    assert body["checks"]["tenant_rls"]["status"] == "ok"


async def test_ready_is_degraded_when_redis_is_down(migrated_db: str) -> None:
    app = create_app(make_settings(redis_url="redis://127.0.0.1:1/0", redis_socket_timeout_s=0.2))
    async with LifespanManager(app):
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://t") as c:
            resp = await c.get("/ready")
    assert resp.status_code == 200
    assert resp.json()["status"] == "degraded"
    assert resp.json()["checks"]["redis"]["status"] == "error"


async def test_ready_is_not_ready_when_database_is_down() -> None:
    app = create_app(
        make_settings(
            database_url="postgresql+asyncpg://nobody:nothing@127.0.0.1:1/none",
            database_pool_timeout_s=0.5,
        )
    )
    async with LifespanManager(app):
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://t") as c:
            resp = await c.get("/ready")
    assert resp.status_code == 503
    assert resp.json()["status"] == "not_ready"


async def test_request_ids_are_returned_and_client_id_echoed(client: httpx.AsyncClient) -> None:
    resp = await client.get("/health", headers={"X-Request-ID": "client-abc.1"})
    assert resp.headers["x-request-id"] == "client-abc.1"
    assert len(resp.headers["x-modelmesh-request-id"]) == 36


async def test_unsafe_client_request_id_is_not_echoed(client: httpx.AsyncClient) -> None:
    resp = await client.get("/health", headers={"X-Request-ID": "bad id\twith spaces"})
    assert "x-request-id" not in resp.headers


async def test_error_envelope_includes_request_id(client: httpx.AsyncClient) -> None:
    resp = await client.get("/admin/v1/auth/me")
    body = resp.json()
    assert resp.status_code == 401
    assert body["error"]["type"] == "authentication_error"
    assert body["error"]["request_id"] == resp.headers["x-modelmesh-request-id"]


async def test_unknown_route_uses_error_envelope(client: httpx.AsyncClient) -> None:
    resp = await client.get("/nope")
    assert resp.status_code == 404
    assert resp.json()["error"]["type"] == "not_found_error"


async def test_validation_error_envelope(client: httpx.AsyncClient) -> None:
    resp = await client.post("/admin/v1/auth/login", json={"email": "not-an-email"})
    assert resp.status_code == 422
    assert resp.json()["error"]["code"] == "validation_error"


async def test_oversized_body_rejected(client: httpx.AsyncClient) -> None:
    resp = await client.post("/admin/v1/auth/login", content=b"x" * 2_000_000)
    assert resp.status_code == 413


async def test_metrics_exposes_route_templates(client: httpx.AsyncClient) -> None:
    await client.get("/admin/v1/orgs/00000000-0000-0000-0000-000000000000")
    body = (await client.get("/metrics")).text
    assert "mm_http_requests_total" in body
    assert 'route="/admin/v1/orgs/{org_id}"' in body
    assert "00000000-0000-0000-0000-000000000000" not in body
