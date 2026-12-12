from __future__ import annotations

from types import SimpleNamespace

from app.core.observability import ObservabilityMiddleware, apply_response_headers
from app.core.ratelimit import _ADMIN_PREFIXES, ClientBuckets, _parse_rate_limit, setup_rate_limiter
from fastapi import FastAPI
from fastapi.testclient import TestClient
from starlette.requests import Request
from starlette.responses import Response


def test_buckets_are_per_client_and_bounded() -> None:
    buckets = ClientBuckets(rate=0.0, burst=2, max_clients=2)
    assert buckets.consume("a") and buckets.consume("a")
    assert not buckets.consume("a")
    # another client still has its own budget
    assert buckets.consume("b")
    buckets.consume("c")  # evicts the least recently used client ("a")
    assert buckets.consume("a")


def test_parse_rate_limit_supports_second_minute_hour() -> None:
    assert _parse_rate_limit("10/second") == (10.0, 10)
    assert _parse_rate_limit("60/minute") == (1.0, 60)
    assert _parse_rate_limit("3600/hour") == (1.0, 3600)


def test_consume_with_retry_returns_dynamic_retry_after() -> None:
    buckets = ClientBuckets(rate=0.5, burst=1, max_clients=10)
    assert buckets.consume_with_retry("a") == (True, 0)
    allowed, retry_after = buckets.consume_with_retry("a")
    assert allowed is False
    assert 1 <= retry_after <= 2


def test_sensitive_paths_in_admin_prefixes() -> None:
    for path in (
        "/api/v1/auth/password",
        "/api/v1/users",
        "/api/v1/marketplace-credentials",
        "/api/v1/bidder",
        "/api/v1/repricer",
        "/api/v1/sync",
        "/api/v1/pricing",
        "/api/v1/costs",
        "/api/v1/ai",
        "/api/v1/reviews",
    ):
        assert path.startswith(_ADMIN_PREFIXES)


def test_rate_limited_api_response_keeps_security_and_no_store_headers() -> None:
    limited_app = FastAPI()

    @limited_app.get("/api/v1/ping")
    def ping() -> dict[str, bool]:
        return {"ok": True}

    settings = SimpleNamespace(
        rate_limit_per_minute="1/minute", admin_rate_limit_per_minute="1/minute"
    )
    setup_rate_limiter(limited_app, settings)  # type: ignore[arg-type]
    limited_app.add_middleware(ObservabilityMiddleware)

    with TestClient(limited_app) as client:
        first = client.get("/api/v1/ping", headers={"X-Request-ID": "rl-1"})
        second = client.get("/api/v1/ping", headers={"X-Request-ID": "rl-2"})

    assert first.status_code == 200
    assert second.status_code == 429
    assert second.headers["Cache-Control"] == "no-store"
    assert second.headers["Content-Security-Policy"] == "default-src 'none'; frame-ancestors 'none'"
    assert second.headers["X-Content-Type-Options"] == "nosniff"
    assert second.headers["X-Request-ID"] == "rl-2"
    assert int(second.headers["Retry-After"]) >= 1


def test_apply_response_headers_resolves_request_id_when_state_unset() -> None:
    scope_with_id = {
        "type": "http",
        "method": "GET",
        "path": "/api/v1/sales/daily",
        "headers": [(b"x-request-id", b"early-500")],
    }
    response_with_id = Response(status_code=500)
    apply_response_headers(Request(scope_with_id), response_with_id)
    assert response_with_id.headers["X-Request-ID"] == "early-500"
    assert response_with_id.headers["Cache-Control"] == "no-store"

    scope_without_id = {
        "type": "http",
        "method": "GET",
        "path": "/api/v1/sales/daily",
        "headers": [],
    }
    response_without_id = Response(status_code=500)
    apply_response_headers(Request(scope_without_id), response_without_id)
    assert len(response_without_id.headers["X-Request-ID"]) == 32
