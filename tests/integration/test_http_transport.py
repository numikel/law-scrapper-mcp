"""Integration tests for HTTP transport."""

from __future__ import annotations

import json
import os
import socket
import subprocess
import sys
import time
from collections.abc import Iterator
from datetime import date
from pathlib import Path

import httpx
import pytest
from mcp import Client
from mcp.types import CLIENT_CAPABILITIES_META_KEY, LATEST_PROTOCOL_VERSION, PROTOCOL_VERSION_META_KEY
from starlette.testclient import TestClient

from law_scrapper_mcp import server as server_module
from law_scrapper_mcp.config import settings
from mcp_helpers import CORE_ONLY_ENV, EXPECTED_TOOLS

pytestmark = pytest.mark.integration
PROJECT_ROOT = Path(__file__).parents[2]
PROTOCOL_FLOOR = date(2026, 7, 28)
PROTOCOL_FLOOR_VERSION = "2026-07-28"
MAX_PORT_BIND_ATTEMPTS = 10
LOOPBACK_HOST_HEADER = "127.0.0.1:7683"
# Since Task 1, `Settings` refuses `host="0.0.0.0"` under `auth_mode="none"` — the
# live-server fixture below binds "0.0.0.0" to mirror the Docker default, so it
# must configure a real auth mode too.
LIVE_SERVER_TOKEN = "k" * 32


@pytest.fixture
def asgi_app(monkeypatch: pytest.MonkeyPatch):
    """The app exactly as `build_http_app()` assembles it, bound like production.

    host="0.0.0.0" mirrors the production bind address (Docker port publishing).
    The SDK only auto-enables Host/Origin validation for a literal loopback
    `host`, so a fixture bound to the default 127.0.0.1 would pass the forged
    Host/Origin tests even if `build_http_app()` stopped passing
    `transport_security`. `Settings` refuses that bind under `auth_mode=none`
    at construction, which is why the attribute is patched on the live instance
    rather than passed to `Settings()`. Going through `build_http_app()` rather
    than calling `streamable_http_app()` by hand means the middleware stack
    (credential stripper, rate limiter) and the auth derivation are the ones
    that actually run — not a hand-rolled approximation of them.
    """
    monkeypatch.setattr(server_module.settings, "host", "0.0.0.0")
    # `build_http_app()` writes the derived auth pair onto the shared `app` singleton,
    # so registering the current values first is what makes that write reversible —
    # otherwise this fixture leaks the last derivation into every later test in the
    # session. The same idiom guards `test_http_auth.bearer_app`.
    monkeypatch.setattr(server_module.app.settings, "auth", server_module.app.settings.auth)
    monkeypatch.setattr(server_module.app, "_token_verifier", server_module.app._token_verifier)
    return server_module.build_http_app()


def _rpc(
    client: TestClient,
    method: str,
    params: dict[str, object],
    request_id: int,
    extra_meta: dict[str, object] | None = None,
):
    headers = {
        "Accept": "application/json, text/event-stream",
        "Content-Type": "application/json",
        "Mcp-Method": method,
        "Mcp-Protocol-Version": LATEST_PROTOCOL_VERSION,
        "Host": LOOPBACK_HOST_HEADER,
    }
    if method == "tools/call":
        headers["Mcp-Name"] = str(params["name"])
    return client.post(
        "/mcp",
        headers=headers,
        json={
            "jsonrpc": "2.0",
            "id": request_id,
            "method": method,
            "params": {
                **params,
                "_meta": {
                    PROTOCOL_VERSION_META_KEY: LATEST_PROTOCOL_VERSION,
                    CLIENT_CAPABILITIES_META_KEY: {},
                    **(extra_meta or {}),
                },
            },
        },
    )


def test_health_endpoint(asgi_app) -> None:
    """GET /health returns status, version, server name and upstream state."""
    with TestClient(asgi_app) as client:
        response = client.get("/health")

    assert response.status_code == 200
    data = response.json()
    assert data["status"] == "ok"
    assert data["version"] == settings.server_version
    assert data["server"] == settings.server_name
    # The lifespan ran inside the context manager, so the handle is populated.
    assert data["upstream"]["circuit_state"] == "closed"
    assert data["upstream"]["failure_count"] == 0
    # The Sejm is registered with the egress hub, so it is the one active source.
    assert data["sources"] == [{"name": "api.sejm.gov.pl", "circuit_state": "closed"}]


def test_stateless_http_protocol_matrix(asgi_app) -> None:
    with TestClient(asgi_app) as client:
        discover = _rpc(client, "server/discover", {}, 1)
        listed = _rpc(client, "tools/list", {}, 2)
        success = _rpc(
            client,
            "tools/call",
            {
                "name": "calculate_legal_date",
                "arguments": {"days": 1, "base_date": "2026-01-01"},
            },
            3,
        )
        failure = _rpc(
            client,
            "tools/call",
            {"name": "get_act_details", "arguments": {"eli": "INVALID"}},
            4,
        )

    for response in (discover, listed, success, failure):
        assert response.status_code == 200
        assert "Mcp-Session-Id" not in response.headers

    discover_result = discover.json()["result"]
    supported_versions = discover_result["supportedVersions"]
    assert supported_versions
    assert any(date.fromisoformat(version) >= PROTOCOL_FLOOR for version in supported_versions)
    assert PROTOCOL_FLOOR_VERSION in supported_versions

    assert len(listed.json()["result"]["tools"]) == len(EXPECTED_TOOLS)

    success_result = success.json()["result"]
    assert success_result["isError"] is False
    assert success_result["structuredContent"]["data"]["calculated_date"] == "2026-01-02"

    failure_result = failure.json()["result"]
    assert failure_result["isError"] is True
    failure_messages = [
        item["text"] for item in failure_result["content"] if item.get("type") == "text" and item.get("text")
    ]
    assert failure_messages
    assert any("Nieprawidłowy format ELI" in message for message in failure_messages)


# The protocol era before 2026-07-28: a client opens with `initialize` and sends no `_meta`
# envelope. Hosts that have not moved to the stateless era still connect this way.
HANDSHAKE_ERA_VERSION = "2025-11-25"


def _handshake_era_rpc(client: TestClient, method: str, params: dict[str, object]) -> dict[str, object]:
    """One request of the handshake era; the answer arrives as a single SSE `message` event."""
    response = client.post(
        "/mcp",
        headers={
            "Accept": "application/json, text/event-stream",
            "Content-Type": "application/json",
            "Mcp-Protocol-Version": HANDSHAKE_ERA_VERSION,
            "Host": LOOPBACK_HOST_HEADER,
        },
        json={"jsonrpc": "2.0", "id": 1, "method": method, "params": params},
    )
    assert response.status_code == 200
    assert response.headers["content-type"].startswith("text/event-stream")
    events = [line for line in response.text.splitlines() if line.startswith("data: ")]
    assert len(events) == 1
    return json.loads(events[0].removeprefix("data: "))["result"]


def test_handshake_era_client_initializes_and_calls_a_tool(asgi_app) -> None:
    """A 2025-11-25 client gets the same server: its handshake, the 13 tools and a tool result.

    The capabilities are compared whole. They are the server's promise to a host, and the SDK
    builds them: mcp 2.3.0 stopped sending an empty `experimental` object here, and a release
    that starts advertising something this server does not serve should fail this test too.
    """
    with TestClient(asgi_app) as client:
        handshake = _handshake_era_rpc(
            client,
            "initialize",
            {
                "protocolVersion": HANDSHAKE_ERA_VERSION,
                "capabilities": {},
                "clientInfo": {"name": "handshake-era-test", "version": "0"},
            },
        )
        listed = _handshake_era_rpc(client, "tools/list", {})
        called = _handshake_era_rpc(
            client,
            "tools/call",
            {"name": "calculate_legal_date", "arguments": {"days": 1, "base_date": "2026-01-01"}},
        )

    assert handshake["protocolVersion"] == HANDSHAKE_ERA_VERSION
    assert handshake["serverInfo"] == {"name": settings.server_name, "version": settings.server_version}
    assert handshake["capabilities"] == {
        "prompts": {"listChanged": False},
        "resources": {"listChanged": False, "subscribe": False},
        "tools": {"listChanged": False},
    }
    assert handshake["instructions"]
    assert sorted(tool["name"] for tool in listed["tools"]) == EXPECTED_TOOLS  # type: ignore[union-attr]
    assert called["isError"] is False
    assert called["structuredContent"]["data"]["calculated_date"] == "2026-01-02"  # type: ignore[index]


# The SDK reads W3C trace context from `params._meta` on every request, so the propagator of
# `opentelemetry-api` parses a string the caller chooses. Unlike an HTTP header, a JSON string
# may hold a newline, which is what the two cases below depend on.
WELL_FORMED_TRACEPARENT = "00-" + "ab" * 16 + "-" + "cd" * 8 + "-01"
# Seconds. `opentelemetry-api` 1.45.1 spent about 8 s of event-loop time on this value on a
# developer machine (quadratic in the padding, GHSA-mf5v-w3w3-f6cg); a fixed release answers in
# milliseconds, so the bound has two orders of magnitude of slack on a slow runner.
TRACEPARENT_TIME_BOUND = 2.0
TRACEPARENT_PADDING = 48_000


def _call_with_traceparent(client: TestClient, traceparent: str) -> tuple[dict[str, object], float]:
    started = time.perf_counter()
    response = _rpc(
        client,
        "tools/call",
        {"name": "calculate_legal_date", "arguments": {"days": 1, "base_date": "2026-01-01"}},
        1,
        extra_meta={"traceparent": traceparent},
    )
    elapsed = time.perf_counter() - started
    assert response.status_code == 200
    return response.json()["result"], elapsed


def test_well_formed_traceparent_in_meta_is_accepted(asgi_app) -> None:
    """Positive control for the test below: trace context in `_meta` is read, and a valid one changes nothing."""
    with TestClient(asgi_app) as client:
        result, _ = _call_with_traceparent(client, WELL_FORMED_TRACEPARENT)

    assert result["isError"] is False
    assert result["structuredContent"]["data"]["calculated_date"] == "2026-01-02"  # type: ignore[index]


def test_malformed_traceparent_in_meta_does_not_stall_the_server(asgi_app) -> None:
    """One request must not buy seconds of the event loop with a 48 kB `traceparent`.

    The value is a valid prefix, a long run of spaces, a newline and one more character:
    the shape that made the propagator's regular expression backtrack quadratically. The
    server is single-threaded per event loop, so every other client waited for as long.
    """
    crafted = WELL_FORMED_TRACEPARENT + "-" + " " * TRACEPARENT_PADDING + "\nx"

    with TestClient(asgi_app) as client:
        result, elapsed = _call_with_traceparent(client, crafted)

    # The malformed context is ignored, not answered with an error: the call itself is fine.
    assert result["isError"] is False
    assert elapsed < TRACEPARENT_TIME_BOUND, f"a crafted traceparent held the server for {elapsed:.1f} s"


def test_oversized_baggage_in_meta_does_not_stall_the_server(asgi_app) -> None:
    """`opentelemetry-api` 1.46.2 bounds raw `baggage` scanning in W3C context extraction (#6029)."""
    crafted_baggage = ",".join(f"k{i}={'v' * 256}" for i in range(250))
    started = time.perf_counter()
    with TestClient(asgi_app) as client:
        response = _rpc(
            client,
            "tools/call",
            {"name": "calculate_legal_date", "arguments": {"days": 1, "base_date": "2026-01-01"}},
            1,
            extra_meta={"baggage": crafted_baggage},
        )
    elapsed = time.perf_counter() - started

    assert response.status_code == 200
    assert response.json()["result"]["isError"] is False
    assert elapsed < TRACEPARENT_TIME_BOUND, f"an oversized baggage header held the server for {elapsed:.1f} s"


@pytest.mark.anyio
async def test_stateless_http_rejects_get_on_mcp_with_405(live_http_server: str) -> None:
    """`mcp` >= 2.4.0 answers `GET /mcp` with 405 on stateless servers instead of opening an SSE stream."""
    async with (
        httpx.AsyncClient(timeout=5) as client,
        client.stream(
            "GET",
            live_http_server,
            headers={
                "Accept": "text/event-stream",
                "Authorization": f"Bearer {LIVE_SERVER_TOKEN}",
            },
        ) as response,
    ):
        assert response.status_code == 405


def test_deeply_nested_json_body_is_rejected_with_parse_error(asgi_app) -> None:
    """`mcp` >= 2.4.1 decodes `2026-07-28` HTTP bodies with `pydantic_core.from_json()`, bounding nesting."""
    nested = '{"a":' * 300 + "1" + "}" * 300
    with TestClient(asgi_app) as client:
        response = client.post(
            "/mcp",
            headers={
                "Accept": "application/json, text/event-stream",
                "Content-Type": "application/json",
                "Mcp-Method": "server/discover",
                "Mcp-Protocol-Version": LATEST_PROTOCOL_VERSION,
                "Host": LOOPBACK_HOST_HEADER,
            },
            content=nested,
        )

    assert response.status_code in (200, 400)
    payload = response.json()
    assert payload["error"]["code"] == -32700


def test_duplicate_host_or_origin_headers_are_rejected(asgi_app) -> None:
    """`mcp` >= 2.4.0 rejects duplicate `Host` (421) and `Origin` (403) headers in TransportSecurityMiddleware."""
    body = {
        "jsonrpc": "2.0",
        "id": 1,
        "method": "server/discover",
        "params": {
            "_meta": {
                PROTOCOL_VERSION_META_KEY: LATEST_PROTOCOL_VERSION,
                CLIENT_CAPABILITIES_META_KEY: {},
            },
        },
    }
    base_headers = [
        ("Accept", "application/json, text/event-stream"),
        ("Content-Type", "application/json"),
        ("Mcp-Method", "server/discover"),
        ("Mcp-Protocol-Version", LATEST_PROTOCOL_VERSION),
    ]
    with TestClient(asgi_app) as client:
        dup_host = client.post(
            "/mcp",
            headers=[*base_headers, ("Host", LOOPBACK_HOST_HEADER), ("Host", LOOPBACK_HOST_HEADER)],
            json=body,
        )
        dup_origin = client.post(
            "/mcp",
            headers=[
                *base_headers,
                ("Host", LOOPBACK_HOST_HEADER),
                ("Origin", "http://127.0.0.1:5173"),
                ("Origin", "http://127.0.0.1:5173"),
            ],
            json=body,
        )

    assert dup_host.status_code == 421
    assert dup_origin.status_code == 403


def test_tools_list_serializes_annotation_hints_in_camel_case(asgi_app) -> None:
    """A4: the alias generator reaches the wire; hosts only read the camelCase keys."""
    with TestClient(asgi_app) as client:
        listed = _rpc(client, "tools/list", {}, 1)

    assert listed.status_code == 200
    tools = listed.json()["result"]["tools"]
    assert len(tools) == len(EXPECTED_TOOLS)
    for tool in tools:
        hints = tool["annotations"]
        assert set(hints) >= {"readOnlyHint", "destructiveHint", "idempotentHint", "openWorldHint"}, tool["name"]
        assert not any("_" in key for key in hints), tool["name"]
        assert tool["title"], tool["name"]


def test_forged_host_header_is_rejected(asgi_app) -> None:
    """A Host header outside the loopback allowlist must be rejected with 421.

    Regression test: binding host="0.0.0.0" (this project's Docker default)
    disables the SDK's auto-enabled DNS-rebinding protection, because the SDK
    only auto-enables it for a literal loopback `host` value. Without the
    explicit `transport_security` passed in `build_http_app()`, this request
    returned 200.
    """
    with TestClient(asgi_app) as client:
        response = client.post(
            "/mcp",
            headers={
                "Accept": "application/json, text/event-stream",
                "Content-Type": "application/json",
                "Mcp-Method": "server/discover",
                "Mcp-Protocol-Version": LATEST_PROTOCOL_VERSION,
                "Host": "evil.example.com",
            },
            json={
                "jsonrpc": "2.0",
                "id": 1,
                "method": "server/discover",
                "params": {
                    "_meta": {
                        PROTOCOL_VERSION_META_KEY: LATEST_PROTOCOL_VERSION,
                        CLIENT_CAPABILITIES_META_KEY: {},
                    },
                },
            },
        )

    assert response.status_code == 421


def test_forged_origin_header_is_rejected(asgi_app) -> None:
    """An Origin header outside the loopback allowlist must be rejected with 403."""
    with TestClient(asgi_app) as client:
        response = client.post(
            "/mcp",
            headers={
                "Accept": "application/json, text/event-stream",
                "Content-Type": "application/json",
                "Mcp-Method": "server/discover",
                "Mcp-Protocol-Version": LATEST_PROTOCOL_VERSION,
                "Host": LOOPBACK_HOST_HEADER,
                "Origin": "http://evil.example.com",
            },
            json={
                "jsonrpc": "2.0",
                "id": 1,
                "method": "server/discover",
                "params": {
                    "_meta": {
                        PROTOCOL_VERSION_META_KEY: LATEST_PROTOCOL_VERSION,
                        CLIENT_CAPABILITIES_META_KEY: {},
                    },
                },
            },
        )

    assert response.status_code == 403


def test_legitimate_loopback_origin_is_accepted(asgi_app) -> None:
    """A loopback Origin must still be accepted; the allowlist is not empty-passes-all."""
    with TestClient(asgi_app) as client:
        response = client.post(
            "/mcp",
            headers={
                "Accept": "application/json, text/event-stream",
                "Content-Type": "application/json",
                "Mcp-Method": "server/discover",
                "Mcp-Protocol-Version": LATEST_PROTOCOL_VERSION,
                "Host": LOOPBACK_HOST_HEADER,
                "Origin": "http://127.0.0.1:5173",
            },
            json={
                "jsonrpc": "2.0",
                "id": 1,
                "method": "server/discover",
                "params": {
                    "_meta": {
                        PROTOCOL_VERSION_META_KEY: LATEST_PROTOCOL_VERSION,
                        CLIENT_CAPABILITIES_META_KEY: {},
                    },
                },
            },
        )

    assert response.status_code == 200


def _allocate_loopback_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as probe:
        probe.bind(("127.0.0.1", 0))
        return probe.getsockname()[1]


def _stop_http_server(process: subprocess.Popen[str]) -> None:
    if process.poll() is None:
        process.terminate()
        try:
            process.wait(timeout=5)
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait(timeout=5)


def _wait_for_http_server(
    process: subprocess.Popen[str],
    *,
    port: int,
    deadline_seconds: float = 10,
) -> bool:
    health_url = f"http://127.0.0.1:{port}/health"
    deadline = time.monotonic() + deadline_seconds
    while time.monotonic() < deadline:
        if process.poll() is not None:
            return False
        try:
            if httpx.get(health_url, timeout=0.25).status_code == 200:
                return process.poll() is None
        except httpx.HTTPError:
            time.sleep(0.1)
    return False


def _serve_live(tmp_path: Path, overrides: dict[str, str] | None = None) -> Iterator[str]:
    """Run `python -m law_scrapper_mcp` over HTTP and yield its `/mcp` URL; `overrides` wins over the defaults."""
    log_path = tmp_path / "http-server.log"
    startup_errors: list[str] = []

    for _ in range(MAX_PORT_BIND_ATTEMPTS):
        port = _allocate_loopback_port()
        environment = {
            **os.environ,
            **CORE_ONLY_ENV,
            "LAW_MCP_TRANSPORT": "streamable-http",
            # Mirror the production bind address. A literal loopback host would
            # make the SDK enable Host/Origin validation on its own, so the
            # explicit `transport_security` in `build_http_app()` could be
            # deleted without any test noticing.
            "LAW_MCP_HOST": "0.0.0.0",
            "LAW_MCP_PORT": str(port),
            # Required since Task 1: a non-loopback bind is refused under auth_mode="none".
            "LAW_MCP_AUTH_MODE": "bearer",
            "LAW_MCP_AUTH_TOKEN": LIVE_SERVER_TOKEN,
            # These tests gate protocol behaviour, not throttling, and every request
            # in a test comes from the same loopback peer. Leaving the per-client
            # bucket on (burst 10) would turn a future extra call into a 429 that
            # reads like a transport failure; throttling keeps its own unit tests.
            "LAW_MCP_RATE_LIMIT_ENABLED": "false",
            **(overrides or {}),
        }
        with log_path.open("w", encoding="utf-8") as log:
            process = subprocess.Popen(
                [sys.executable, "-m", "law_scrapper_mcp"],
                cwd=PROJECT_ROOT,
                env=environment,
                stdout=log,
                stderr=subprocess.STDOUT,
                text=True,
            )
            try:
                if _wait_for_http_server(process, port=port):
                    yield f"http://127.0.0.1:{port}/mcp"
                    return
                startup_errors.append(f"port {port} failed:\n{log_path.read_text(encoding='utf-8')}")
            finally:
                _stop_http_server(process)

    pytest.fail(
        "HTTP server did not bind and become ready after "
        f"{MAX_PORT_BIND_ATTEMPTS} attempts:\n" + "\n---\n".join(startup_errors)
    )


@pytest.fixture
def live_http_server(tmp_path: Path) -> Iterator[str]:
    yield from _serve_live(tmp_path)


@pytest.fixture
def throttled_live_http_server(tmp_path: Path) -> Iterator[str]:
    """The live server with the per-client limiter on: two requests, no refill within the test."""
    yield from _serve_live(
        tmp_path,
        {
            "LAW_MCP_RATE_LIMIT_ENABLED": "true",
            "LAW_MCP_RATE_LIMIT_BURST": "2",
            "LAW_MCP_RATE_LIMIT_REQUESTS": "1",
            "LAW_MCP_RATE_LIMIT_WINDOW": "3600",
        },
    )


@pytest.mark.anyio
async def test_live_http_discovery_tools_success_and_error(live_http_server: str) -> None:
    import httpx2
    from mcp.client.streamable_http import streamable_http_client

    async with httpx2.AsyncClient(headers={"Authorization": f"Bearer {LIVE_SERVER_TOKEN}"}) as http_client:
        transport = streamable_http_client(live_http_server, http_client=http_client)
        async with Client(transport) as client:
            assert date.fromisoformat(client.protocol_version) >= PROTOCOL_FLOOR
            tools = (await client.list_tools()).tools
            success = await client.call_tool(
                "calculate_legal_date",
                {"days": 1, "base_date": "2026-01-01"},
            )
            failure = await client.call_tool("get_act_details", {"eli": "INVALID"})

    assert len(tools) == len(EXPECTED_TOOLS)
    assert success.is_error is False
    assert success.structured_content["data"]["calculated_date"] == "2026-01-02"
    assert failure.is_error is True


@pytest.mark.anyio
async def test_handshake_era_concurrent_sse_streams_and_error_payloads(live_http_server: str) -> None:
    """Concurrent 2025-11-25 SSE streams and clean post-burst reuse over live uvicorn.

    Guards the `sse-starlette` 5.x (shared per-loop shutdown poll task, strict event/id validation,
    closing-body send_timeout), `anyio` 4.17 and `httpx2` 2.18.4 boundary on real SSE frames
    carrying both structured success payloads and Polish UTF-8 error text.
    """
    import asyncio

    import httpx2

    headers = {
        "Accept": "application/json, text/event-stream",
        "Content-Type": "application/json",
        "Mcp-Protocol-Version": HANDSHAKE_ERA_VERSION,
        "Authorization": f"Bearer {LIVE_SERVER_TOKEN}",
    }

    async def post_sse(client: httpx2.AsyncClient, request_id: int, params: dict[str, object]) -> dict[str, object]:
        response = await client.post(
            live_http_server,
            headers=headers,
            json={"jsonrpc": "2.0", "id": request_id, "method": "tools/call", "params": params},
        )
        assert response.status_code == 200
        assert response.headers["content-type"].startswith("text/event-stream")
        events = [line for line in response.text.splitlines() if line.startswith("data: ")]
        assert len(events) == 1
        return json.loads(events[0].removeprefix("data: "))["result"]

    async with httpx2.AsyncClient(timeout=10) as client:
        burst = await asyncio.gather(
            post_sse(client, 1, {"name": "calculate_legal_date", "arguments": {"days": 1, "base_date": "2026-01-01"}}),
            post_sse(client, 2, {"name": "calculate_legal_date", "arguments": {"days": 5, "base_date": "2026-01-01"}}),
            post_sse(client, 3, {"name": "get_act_details", "arguments": {"eli": "INVALID"}}),
            post_sse(client, 4, {"name": "calculate_legal_date", "arguments": {"days": 10, "base_date": "2026-01-01"}}),
        )
        followup = await post_sse(
            client, 5, {"name": "calculate_legal_date", "arguments": {"days": 2, "base_date": "2026-01-01"}}
        )

    assert burst[0]["isError"] is False
    assert burst[0]["structuredContent"]["data"]["calculated_date"] == "2026-01-02"  # type: ignore[index]
    assert burst[1]["isError"] is False
    assert burst[1]["structuredContent"]["data"]["calculated_date"] == "2026-01-06"  # type: ignore[index]
    assert burst[2]["isError"] is True
    assert any("Nieprawidłowy format ELI" in item.get("text", "") for item in burst[2]["content"])  # type: ignore[attr-defined]
    assert burst[3]["isError"] is False
    assert burst[3]["structuredContent"]["data"]["calculated_date"] == "2026-01-11"  # type: ignore[index]
    assert followup["isError"] is False
    assert followup["structuredContent"]["data"]["calculated_date"] == "2026-01-03"  # type: ignore[index]


@pytest.mark.anyio
async def test_live_server_enforces_allowlist_and_statelessness(live_http_server: str) -> None:
    """Guard the real process, `main()` → `build_uvicorn_config()` → `build_http_app()`.

    The in-process tests above go through `build_http_app()` too, but with a
    patched bind address and no uvicorn in the stack. This test drives the
    real subprocess so that the wiring `main()` performs on top —
    `proxy_headers=False`, `ws="none"`, the graceful window — is exercised at
    least once, not only the ASGI app underneath it.
    """
    body = {
        "jsonrpc": "2.0",
        "id": 1,
        "method": "tools/list",
        "params": {
            "_meta": {
                PROTOCOL_VERSION_META_KEY: LATEST_PROTOCOL_VERSION,
                CLIENT_CAPABILITIES_META_KEY: {},
            },
        },
    }
    headers = {
        "Accept": "application/json, text/event-stream",
        "Content-Type": "application/json",
        "Mcp-Method": "tools/list",
        "Mcp-Protocol-Version": LATEST_PROTOCOL_VERSION,
        "Authorization": f"Bearer {LIVE_SERVER_TOKEN}",
    }
    async with httpx.AsyncClient(timeout=10) as client:
        forged_host = await client.post(
            live_http_server,
            headers={**headers, "Host": "evil.example.com"},
            json=body,
        )
        forged_origin = await client.post(
            live_http_server,
            headers={**headers, "Origin": "http://evil.example.com"},
            json=body,
        )
        legitimate = await client.post(live_http_server, headers=headers, json=body)

    assert forged_host.status_code == 421
    assert forged_origin.status_code == 403
    assert legitimate.status_code == 200
    assert "Mcp-Session-Id" not in legitimate.headers


@pytest.mark.anyio
async def test_live_server_does_not_let_a_forged_forwarded_for_mint_buckets(throttled_live_http_server: str) -> None:
    """A caller rotating `X-Forwarded-For` must still share one bucket when no proxy is trusted.

    The limiter keys on `scope["client"]`, and uvicorn is what fills it in. `build_uvicorn_config()`
    switches uvicorn's ProxyHeadersMiddleware off because that middleware would rewrite the peer from
    the forged header before the limiter runs — and uvicorn trusts loopback by default (0.53 added
    `::1` to that default). The unit tests only read the `uvicorn.Config` attributes; this drives the
    real process, so a uvicorn release that stopped honouring them would surface here as three
    successes in a row instead of a 429.
    """
    body = {
        "jsonrpc": "2.0",
        "id": 1,
        "method": "tools/list",
        "params": {
            "_meta": {
                PROTOCOL_VERSION_META_KEY: LATEST_PROTOCOL_VERSION,
                CLIENT_CAPABILITIES_META_KEY: {},
            },
        },
    }
    headers = {
        "Accept": "application/json, text/event-stream",
        "Content-Type": "application/json",
        "Mcp-Method": "tools/list",
        "Mcp-Protocol-Version": LATEST_PROTOCOL_VERSION,
        "Authorization": f"Bearer {LIVE_SERVER_TOKEN}",
    }
    statuses: list[int] = []
    async with httpx.AsyncClient(timeout=10) as client:
        for forged in ("203.0.113.1", "203.0.113.2", "203.0.113.3"):
            response = await client.post(
                throttled_live_http_server,
                headers={**headers, "X-Forwarded-For": forged},
                json=body,
            )
            statuses.append(response.status_code)

    assert statuses == [200, 200, 429]
    assert response.headers["Retry-After"].isdigit()


@pytest.mark.asyncio
async def test_health_answers_while_a_document_is_converting(
    mock_client,
    document_store,
    act_detail,
    monkeypatch,
) -> None:
    """Spec 5.1, second bullet: `/health` answers in under 1 s mid-conversion.

    The unit-level ticker test proves the event loop stays free, but it drives a
    bare `ActService`. Only this test proves the composition the cluster
    actually rebuilt: a conversion burning a worker thread while a request
    travels the Starlette app from `build_http_app()`, through the
    `custom_route` registration, into the handler that reads the health handle.
    """
    import asyncio

    from law_scrapper_mcp import server as server_module
    from law_scrapper_mcp.services.act_service import ActService
    from law_scrapper_mcp.services.content_processor import ContentProcessor

    class SlowProcessor(ContentProcessor):
        """Burns wall-clock time synchronously, the way markdownify does."""

        def html_to_markdown(self, html: str) -> str:
            time.sleep(1.5)
            return "# Art. 1. Test section"

    async def fake_get_json(path: str, **kwargs: object) -> object:
        if path.endswith("/struct"):
            raise RuntimeError("no structure for this act")
        return act_detail

    async def fake_get_act_html(publisher: str, year: int, pos: int, *, max_bytes: int | None = None) -> str:
        return "<html><body><h1>Ustawa</h1></body></html>"

    monkeypatch.setattr(mock_client, "get_json", fake_get_json)
    monkeypatch.setattr(mock_client, "get_act_html", fake_get_act_html)

    service = ActService(
        client=mock_client,
        document_store=document_store,
        content_processor=SlowProcessor(),
    )

    load_task = asyncio.create_task(service.get_details("DU/2024/1", load_content=True))
    await asyncio.sleep(0.1)
    assert not load_task.done(), "conversion already finished: it ran on the event loop, not a worker thread"

    transport = httpx.ASGITransport(app=server_module.build_http_app())
    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        started = time.perf_counter()
        response = await client.get("/health")
        elapsed = time.perf_counter() - started

    assert response.status_code == 200
    assert elapsed < 1.0
    assert not load_task.done(), "the probe must have overtaken the conversion, not waited it out"

    await load_task
