import httpx
from fastapi import FastAPI
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.time import utcnow
from app.database.models import AuditLog, RefreshToken, User
from tests.conftest import PASSWORD, create_user, login, signup_and_login


async def test_login_issues_access_token_and_refresh_cookie(
    app: FastAPI, client: httpx.AsyncClient
) -> None:
    await create_user(app, "a@example.com")
    resp = await client.post(
        "/admin/v1/auth/login", json={"email": "A@Example.com", "password": PASSWORD}
    )
    assert resp.status_code == 200
    body = resp.json()
    assert body["token_type"] == "bearer"
    assert body["expires_in"] == 900
    cookie = resp.headers["set-cookie"]
    assert "mm_refresh=" in cookie
    assert "HttpOnly" in cookie
    assert "SameSite=strict" in cookie
    assert "Path=/admin/v1/auth" in cookie


async def test_login_wrong_password_and_unknown_user_look_identical(
    app: FastAPI, client: httpx.AsyncClient
) -> None:
    await create_user(app, "a@example.com")
    wrong = await client.post(
        "/admin/v1/auth/login", json={"email": "a@example.com", "password": "nope"}
    )
    unknown = await client.post(
        "/admin/v1/auth/login", json={"email": "ghost@example.com", "password": "nope"}
    )
    assert wrong.status_code == unknown.status_code == 401
    assert wrong.json()["error"]["message"] == unknown.json()["error"]["message"]


async def test_deactivated_user_cannot_log_in(
    app: FastAPI, client: httpx.AsyncClient, session: AsyncSession
) -> None:
    await create_user(app, "a@example.com")
    await session.execute(update(User).values(deactivated_at=utcnow()))
    await session.commit()
    resp = await client.post(
        "/admin/v1/auth/login", json={"email": "a@example.com", "password": PASSWORD}
    )
    assert resp.status_code == 401


async def test_login_is_throttled(app: FastAPI, client: httpx.AsyncClient) -> None:
    await create_user(app, "a@example.com")
    limit = app.state.settings.login_max_attempts_per_minute
    for _ in range(limit):
        await client.post("/admin/v1/auth/login", json={"email": "a@example.com", "password": "x"})
    resp = await client.post(
        "/admin/v1/auth/login", json={"email": "a@example.com", "password": PASSWORD}
    )
    assert resp.status_code == 429
    assert resp.json()["error"]["code"] == "login_throttled"
    assert resp.headers["retry-after"] == "60"


async def test_refresh_rotates_token(app: FastAPI, client: httpx.AsyncClient) -> None:
    user = await signup_and_login(app, client, "a@example.com")
    client.cookies.set("mm_refresh", user.refresh_cookie, path="/admin/v1/auth")
    resp = await client.post("/admin/v1/auth/refresh")
    assert resp.status_code == 200
    new_cookie = resp.cookies["mm_refresh"]
    assert new_cookie != user.refresh_cookie
    me = await client.get(
        "/admin/v1/auth/me", headers={"Authorization": f"Bearer {resp.json()['access_token']}"}
    )
    assert me.status_code == 200


async def test_refresh_token_reuse_revokes_whole_family(
    app: FastAPI, client: httpx.AsyncClient, session: AsyncSession
) -> None:
    user = await signup_and_login(app, client, "a@example.com")
    first = user.refresh_cookie
    client.cookies.set("mm_refresh", first, path="/admin/v1/auth")
    rotated = (await client.post("/admin/v1/auth/refresh")).cookies["mm_refresh"]

    # Attacker replays the old token.
    client.cookies.clear()
    client.cookies.set("mm_refresh", first, path="/admin/v1/auth")
    assert (await client.post("/admin/v1/auth/refresh")).status_code == 401

    # The legitimate (rotated) token is now dead too.
    client.cookies.clear()
    client.cookies.set("mm_refresh", rotated, path="/admin/v1/auth")
    assert (await client.post("/admin/v1/auth/refresh")).status_code == 401

    active = await session.scalars(select(RefreshToken).where(RefreshToken.revoked_at.is_(None)))
    assert active.all() == []
    actions = await session.scalars(select(AuditLog.action))
    assert "auth.refresh_token_reuse" in actions.all()


async def test_logout_revokes_refresh_token(app: FastAPI, client: httpx.AsyncClient) -> None:
    user = await signup_and_login(app, client, "a@example.com")
    client.cookies.set("mm_refresh", user.refresh_cookie, path="/admin/v1/auth")
    assert (await client.post("/admin/v1/auth/logout")).status_code == 204
    client.cookies.set("mm_refresh", user.refresh_cookie, path="/admin/v1/auth")
    assert (await client.post("/admin/v1/auth/refresh")).status_code == 401


async def test_refresh_without_cookie(client: httpx.AsyncClient) -> None:
    assert (await client.post("/admin/v1/auth/refresh")).status_code == 401


async def test_me_requires_valid_token(client: httpx.AsyncClient) -> None:
    resp = await client.get("/admin/v1/auth/me", headers={"Authorization": "Bearer garbage"})
    assert resp.status_code == 401
    assert resp.json()["error"]["code"] == "invalid_token"


async def test_deactivated_user_token_stops_working(
    app: FastAPI, client: httpx.AsyncClient, session: AsyncSession
) -> None:
    user = await signup_and_login(app, client, "a@example.com")
    await session.execute(update(User).values(deactivated_at=utcnow()))
    await session.commit()
    assert (await client.get("/admin/v1/auth/me", headers=user.headers)).status_code == 401


async def test_change_password_revokes_sessions(app: FastAPI, client: httpx.AsyncClient) -> None:
    user = await signup_and_login(app, client, "a@example.com")
    resp = await client.post(
        "/admin/v1/auth/change-password",
        json={"current_password": PASSWORD, "new_password": "a-brand-new-password"},
        headers=user.headers,
    )
    assert resp.status_code == 204
    client.cookies.set("mm_refresh", user.refresh_cookie, path="/admin/v1/auth")
    assert (await client.post("/admin/v1/auth/refresh")).status_code == 401
    await login(client, "a@example.com", "a-brand-new-password")


async def test_change_password_requires_current_password(
    app: FastAPI, client: httpx.AsyncClient
) -> None:
    user = await signup_and_login(app, client, "a@example.com")
    resp = await client.post(
        "/admin/v1/auth/change-password",
        json={"current_password": "wrong", "new_password": "a-brand-new-password"},
        headers=user.headers,
    )
    assert resp.status_code == 401


async def test_signup_disabled_by_default(client: httpx.AsyncClient) -> None:
    resp = await client.post(
        "/admin/v1/auth/signup", json={"email": "new@example.com", "password": PASSWORD}
    )
    assert resp.status_code == 403
    assert resp.json()["error"]["code"] == "signup_disabled"


async def test_signup_when_enabled(app: FastAPI, client: httpx.AsyncClient) -> None:
    app.state.settings.allow_signup = True
    try:
        resp = await client.post(
            "/admin/v1/auth/signup", json={"email": "New@Example.com", "password": PASSWORD}
        )
        assert resp.status_code == 201
        assert resp.json()["email"] == "new@example.com"
        assert resp.json()["is_platform_admin"] is False
        dup = await client.post(
            "/admin/v1/auth/signup", json={"email": "new@example.com", "password": PASSWORD}
        )
        assert dup.status_code == 409
    finally:
        app.state.settings.allow_signup = False


async def test_signup_rejects_short_password(app: FastAPI, client: httpx.AsyncClient) -> None:
    resp = await client.post(
        "/admin/v1/auth/signup", json={"email": "new@example.com", "password": "short"}
    )
    assert resp.status_code == 422


async def test_only_platform_admin_can_create_users(
    app: FastAPI, client: httpx.AsyncClient
) -> None:
    admin = await signup_and_login(app, client, "root@example.com", platform_admin=True)
    regular = await signup_and_login(app, client, "user@example.com")
    body = {"email": "made@example.com", "password": PASSWORD}
    denied = await client.post("/admin/v1/users", json=body, headers=regular.headers)
    assert denied.status_code == 403
    created = await client.post("/admin/v1/users", json=body, headers=admin.headers)
    assert created.status_code == 201
    assert "password" not in created.text
