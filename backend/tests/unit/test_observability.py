import json
import logging
from typing import Any

import httpx
import pytest
import structlog
from starlette.types import Receive, Scope, Send

from app.observability.logging import configure_logging, get_logger
from app.observability.middleware import BodySizeLimitMiddleware, route_template
from app.observability.redaction import REDACTED, redact_event, redact_obj


def test_redacts_sensitive_keys_recursively() -> None:
    event = redact_event(
        None,
        "info",
        {
            "event": "x",
            "authorization": "Bearer abc",
            "nested": {"api_key": "k", "ok": "v", "items": [{"password": "p"}]},
        },
    )
    assert event["authorization"] == REDACTED
    assert event["nested"]["api_key"] == REDACTED
    assert event["nested"]["ok"] == "v"
    assert event["nested"]["items"][0]["password"] == REDACTED


@pytest.mark.parametrize(
    "secret",
    [
        "mm_live_ABCDEFGH_" + "a" * 43,
        "sk-proj-" + "b" * 30,
        "sk-ant-api03-" + "c" * 30,
        "AIza" + "d" * 35,
        "Bearer eyJhbGciOi.payload.sig",
    ],
)
def test_redacts_secret_values_in_free_text(secret: str) -> None:
    event = redact_event(
        None, "info", {"event": f"failed with {secret}", "detail": f"x {secret} y"}
    )
    assert secret not in event["event"]
    assert secret not in event["detail"]
    assert REDACTED in event["detail"]


def test_redact_obj_leaves_token_counts_alone() -> None:
    safe = {"model": "gpt", "tokens": 5, "input_tokens": 3, "max_tokens": 9, "token_count": 1}
    assert redact_obj(safe, 0) == safe


@pytest.mark.parametrize("key", ["access_token", "refresh_token", "token", "x-api-key", "Cookie"])
def test_redacts_credential_keys(key: str) -> None:
    assert redact_obj({key: "v"}, 0) == {key: REDACTED}


def test_json_log_line_is_redacted(capsys: pytest.CaptureFixture[str]) -> None:
    configure_logging("INFO", json_output=True)
    structlog.contextvars.bind_contextvars(request_id="req-1")
    get_logger("t").info("provider_call", api_key="sk-secret-value-123456789", model="m")
    logging.getLogger("stdlib").warning("leaked mm_live_ABCDEFGH_%s", "a" * 43)
    structlog.contextvars.clear_contextvars()
    lines = [json.loads(line) for line in capsys.readouterr().out.strip().splitlines()]
    assert lines[0]["api_key"] == REDACTED
    assert lines[0]["request_id"] == "req-1"
    assert lines[0]["model"] == "m"
    assert "mm_live_" not in lines[1]["event"]


class _FakeRoute:
    path = "/inner"


@pytest.mark.parametrize(
    ("scope", "expected"),
    [
        ({"path": "/x"}, "unmatched"),
        ({"path": "/health", "route": _FakeRoute()}, "/health"),
        (
            {
                "path": "/admin/v1/orgs/123/projects/456",
                "route": _FakeRoute(),
                "path_params": {"org_id": "123", "project_id": "456"},
            },
            "/admin/v1/orgs/{org_id}/projects/{project_id}",
        ),
    ],
)
def test_route_template(scope: dict[str, Any], expected: str) -> None:
    assert route_template(scope) == expected


async def _echo_app(scope: Scope, receive: Receive, send: Send) -> None:
    body = b""
    while True:
        message = await receive()
        body += message.get("body", b"")
        if not message.get("more_body"):
            break
    await send({"type": "http.response.start", "status": 200, "headers": []})
    await send({"type": "http.response.body", "body": str(len(body)).encode()})


async def test_body_limit_rejects_declared_oversize() -> None:
    app = BodySizeLimitMiddleware(_echo_app, max_bytes=10)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://t") as c:
        resp = await c.post("/", content=b"x" * 11)
    assert resp.status_code == 413
    assert resp.json()["error"]["code"] == "payload_too_large"


async def test_body_limit_rejects_streamed_oversize_without_content_length() -> None:
    async def chunks() -> Any:
        for _ in range(5):
            yield b"x" * 5

    app = BodySizeLimitMiddleware(_echo_app, max_bytes=10)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://t") as c:
        resp = await c.post("/", content=chunks())
    assert resp.status_code == 413


async def test_body_limit_allows_small_body() -> None:
    app = BodySizeLimitMiddleware(_echo_app, max_bytes=10)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://t") as c:
        resp = await c.post("/", content=b"x" * 10)
    assert resp.status_code == 200
    assert resp.text == "10"
