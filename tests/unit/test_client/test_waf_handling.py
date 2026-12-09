"""Unit tests for upstream WAF detection, path-scoped cooldowns, and response validation."""

from __future__ import annotations

import logging
from datetime import UTC, datetime
from pathlib import Path

import httpx
import pytest
import respx

from law_scrapper_mcp.client.cache import TTLCache
from law_scrapper_mcp.client.circuit_breaker import CircuitBreaker, CircuitState
from law_scrapper_mcp.client.egress import CallerIdentity, EgressDefaults, EgressHost, EgressHub
from law_scrapper_mcp.client.exceptions import SEJM_SOURCE, SejmApiError, UpstreamBlockedError
from law_scrapper_mcp.client.sejm_client import SejmApiClient
from law_scrapper_mcp.client.waf import (
    WafCooldownTracker,
    WafDetection,
    detect_waf_block,
    is_json_content_type,
    normalize_waf_scope,
)
from law_scrapper_mcp.services.act_service import ActService
from law_scrapper_mcp.services.content_processor import ContentProcessor
from law_scrapper_mcp.services.document_store import DocumentStore
from test_client.conftest import FakeClock

SEARCH_URL = f"{SejmApiClient.BASE_URL}/acts/search"
ACT_URL = f"{SejmApiClient.BASE_URL}/acts/DU/2024/1692"
ACT_HTML_URL = f"{SejmApiClient.BASE_URL}/acts/DU/2024/1692/text.html"
ACT_PDF_URL = f"{SejmApiClient.BASE_URL}/acts/DU/2024/1692/text.pdf"
SAOS_URL = "https://saos.example.test/api"


@pytest.fixture
def waf_rejected_html(fixtures_dir: Path) -> str:
    """Load the F5 BIG-IP ASM WAF rejection HTML fixture."""
    return (fixtures_dir / "waf_rejected.html").read_text(encoding="utf-8")


def _make_sejm_client(
    clock: FakeClock,
    *,
    circuit_breaker: CircuitBreaker | None = None,
    max_attempts: int = 3,
    waf_cooldown: float = 3600.0,
) -> SejmApiClient:
    """Build a SejmApiClient wired to the injected monotonic clock."""
    return SejmApiClient(
        cache=TTLCache(max_entries=100),
        circuit_breaker=circuit_breaker,
        max_attempts=max_attempts,
        clock=clock,
        waf_cooldown=waf_cooldown,
    )


# --- Pure waf.py helpers ----------------------------------------------------------------


class TestNormalizeWafScope:
    """Tests for `normalize_waf_scope` path-to-scope mapping."""

    @pytest.mark.parametrize(
        ("path", "expected"),
        [
            ("acts/search", "acts/search"),
            ("acts", "acts"),
            ("statuses", "statuses"),
            ("acts/DU/2026", "acts/*/*"),
            ("acts/DU/2024/1692", "acts/*/*/*"),
            ("acts/DU/2024/1692/struct", "acts/*/*/*/struct"),
            ("acts/DU/2024/1692/text.html", "acts/*/*/*/text.html"),
            ("acts/DU/2024/1692/text.pdf", "acts/*/*/*/text.pdf"),
            ("acts/POL_WOJ_PM/2025/5051", "acts/*/*/*"),
            ("search/judgments", "search/judgments"),
            ("judgments/554697", "judgments/*"),
            ("acts/search?title=vat&limit=20", "acts/search"),
            ("acts/DU/2024/1692?format=json", "acts/*/*/*"),
            ("/acts/search/", "acts/search"),
            ("", "/"),
            ("/", "/"),
            ("/?foo=bar", "/"),
        ],
    )
    def test_normalizes_paths_to_endpoint_family_scopes(self, path: str, expected: str) -> None:
        """Listing/search scopes remain distinct from parameterized single-act scopes."""
        assert normalize_waf_scope(path) == expected


class TestIsJsonContentType:
    """Tests for `is_json_content_type` MIME checks."""

    @pytest.mark.parametrize(
        ("content_type", "expected"),
        [
            ("application/json", True),
            ("application/json; charset=utf-8", True),
            ("application/problem+json", True),
            ("", True),
            (None, True),
            ("text/html", False),
            ("text/html; charset=utf-8", False),
            ("text/plain", False),
        ],
    )
    def test_content_type_classification(self, content_type: str | None, expected: bool) -> None:
        """Accepts JSON, +json, and missing headers; rejects explicit non-JSON media types."""
        assert is_json_content_type(content_type) is expected


class TestDetectWafBlock:
    """Tests for `detect_waf_block` response inspection."""

    def test_detects_waf_fixture_and_extracts_support_id(self, waf_rejected_html: str) -> None:
        """Extracts the numeric Support ID from the F5 BIG-IP ASM block page."""
        response = httpx.Response(200, text=waf_rejected_html, headers={"content-type": "text/html"})

        detection = detect_waf_block(response)

        assert detection == WafDetection(support_id="1234567890123456789", reason="request_rejected")

    def test_detects_waf_html_without_support_id(self) -> None:
        """Detects a WAF block page even when the Support ID is absent."""
        body = "<html><head><title>Request Rejected</title></head><body>The requested URL was rejected.</body></html>"
        response = httpx.Response(200, text=body, headers={"content-type": "text/html"})

        detection = detect_waf_block(response)

        assert detection == WafDetection(support_id=None, reason="request_rejected")

    def test_ignores_normal_json_response(self) -> None:
        """Normal JSON responses are never flagged as WAF blocks."""
        response = httpx.Response(200, json={"items": [], "count": 0})

        assert detect_waf_block(response) is None

    def test_ignores_legitimate_html_legal_act(self, sample_act_html: str) -> None:
        """Legitimate HTML legal acts are not misclassified as WAF rejections."""
        response = httpx.Response(
            200,
            text=sample_act_html,
            headers={"content-type": "text/html; charset=utf-8"},
        )

        assert detect_waf_block(response) is None

    def test_ignores_pdf_binary_payload(self) -> None:
        """Binary PDF payloads return None immediately."""
        response = httpx.Response(
            200,
            content=b"%PDF-1.4\n1 0 obj\n<< /Type /Catalog >>\nendobj\n",
            headers={"content-type": "application/pdf"},
        )

        assert detect_waf_block(response) is None


class TestWafCooldownTracker:
    """Tests for `WafCooldownTracker` with injected monotonic and wall clocks."""

    def test_records_tracks_and_prunes_expired_cooldown(self, clock: FakeClock) -> None:
        """Tracks remaining duration, formats UTC ISO-8601 expiry, and prunes once expired."""
        fixed_wall = datetime(2026, 4, 20, 12, 0, 0, tzinfo=UTC)
        tracker = WafCooldownTracker(
            cooldown_seconds=3600.0,
            clock=clock,
            wall_clock=lambda: fixed_wall,
        )

        assert tracker.remaining("acts/search") is None
        assert tracker.active_blocked_until() is None

        expiry = tracker.record_block("acts/search")

        assert expiry == datetime(2026, 4, 20, 13, 0, 0, tzinfo=UTC)
        assert tracker.remaining("acts/search") == pytest.approx(3600.0)
        assert tracker.active_blocked_until() == "2026-04-20T13:00:00Z"

        clock.now += 1500.0
        assert tracker.remaining("acts/search") == pytest.approx(2100.0)
        assert tracker.active_blocked_until() == "2026-04-20T13:00:00Z"

        clock.now += 2100.0
        # active_blocked_until is side-effect-free: reports None without mutating internal map.
        assert tracker.active_blocked_until() is None
        assert "acts/search" in tracker._blocked
        # remaining() prunes the expired entry.
        assert tracker.remaining("acts/search") is None
        assert "acts/search" not in tracker._blocked

    def test_zero_cooldown_disables_tracking(self, clock: FakeClock) -> None:
        """Setting `cooldown_seconds=0.0` disables cooldown recording completely."""
        fixed_wall = datetime(2026, 4, 20, 12, 0, 0, tzinfo=UTC)
        tracker = WafCooldownTracker(
            cooldown_seconds=0.0,
            clock=clock,
            wall_clock=lambda: fixed_wall,
        )

        assert tracker.record_block("acts/search") is None
        assert tracker.remaining("acts/search") is None
        assert tracker.active_blocked_until() is None


# --- EgressClient / SejmApiClient WAF handling ------------------------------------------


class TestEgressClientWafAndResponseValidation:
    """Tests for WAF detection, content validation, breaker neutrality, and cooldowns."""

    @pytest.mark.asyncio
    @respx.mock
    async def test_get_json_waf_html_raises_upstream_blocked_and_logs_without_raw_html(
        self,
        clock: FakeClock,
        waits: list[float],
        waf_rejected_html: str,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        """WAF HTML on get_json raises UpstreamBlockedError with metadata and logs safely."""
        respx.get(SEARCH_URL).mock(
            return_value=httpx.Response(200, text=waf_rejected_html, headers={"content-type": "text/html"})
        )
        client = _make_sejm_client(clock)

        try:
            with (
                caplog.at_level(logging.WARNING, logger="law_scrapper_mcp.client.egress"),
                pytest.raises(UpstreamBlockedError) as exc_info,
            ):
                await client.get_json("acts/search")
        finally:
            await client.close()

        err = exc_info.value
        assert err.support_id == "1234567890123456789"
        assert err.status_code == 200
        assert err.scope == "acts/search"
        assert err.source == SEJM_SOURCE
        assert waits == []

        warnings = [r.getMessage() for r in caplog.records if r.levelno == logging.WARNING]
        assert len(warnings) == 1
        assert "1234567890123456789" in warnings[0]
        assert "<html>" not in warnings[0]
        assert "Request Rejected" not in warnings[0]
        assert "javascript:history.back" not in warnings[0]

    @pytest.mark.asyncio
    @respx.mock
    async def test_get_json_valid_application_json_parses_and_caches(
        self, clock: FakeClock, waits: list[float]
    ) -> None:
        """Regression: valid application/json responses parse and cache as before."""
        route = respx.get(ACT_URL).mock(
            return_value=httpx.Response(
                200,
                json={"ELI": "DU/2024/1692", "title": "Ustawa testowa"},
                headers={"content-type": "application/json; charset=utf-8"},
            )
        )
        client = _make_sejm_client(clock)

        try:
            first = await client.get_json("acts/DU/2024/1692", cache_ttl=60)
            second = await client.get_json("acts/DU/2024/1692", cache_ttl=60)
        finally:
            await client.close()

        assert first == {"ELI": "DU/2024/1692", "title": "Ustawa testowa"}
        assert second == first
        assert route.call_count == 1
        assert waits == []

    @pytest.mark.asyncio
    @respx.mock
    async def test_get_json_non_waf_html_raises_sejm_api_error(self, clock: FakeClock, waits: list[float]) -> None:
        """Non-WAF HTML returned for a JSON endpoint raises SejmApiError, not UpstreamBlockedError."""
        respx.get(SEARCH_URL).mock(
            return_value=httpx.Response(
                200,
                text="<html><body>Service maintenance notice</body></html>",
                headers={"content-type": "text/html"},
            )
        )
        client = _make_sejm_client(clock)

        try:
            with pytest.raises(SejmApiError) as exc_info:
                await client.get_json("acts/search")
        finally:
            await client.close()

        assert not isinstance(exc_info.value, UpstreamBlockedError)
        assert exc_info.value.status_code == 200
        assert exc_info.value.source == SEJM_SOURCE
        assert waits == []

    @pytest.mark.asyncio
    @respx.mock
    async def test_get_json_corrupt_json_body_raises_sejm_api_error(self, clock: FakeClock, waits: list[float]) -> None:
        """Malformed JSON with application/json header raises SejmApiError rather than ValueError."""
        respx.get(SEARCH_URL).mock(
            return_value=httpx.Response(
                200,
                content=b"{not valid json",
                headers={"content-type": "application/json"},
            )
        )
        client = _make_sejm_client(clock)

        try:
            with pytest.raises(SejmApiError) as exc_info:
                await client.get_json("acts/search")
        finally:
            await client.close()

        assert not isinstance(exc_info.value, UpstreamBlockedError)
        assert exc_info.value.status_code == 200
        assert exc_info.value.source == SEJM_SOURCE
        assert waits == []

    @pytest.mark.asyncio
    @respx.mock
    async def test_get_text_rejects_waf_html_and_accepts_legitimate_act_html(
        self,
        clock: FakeClock,
        waits: list[float],
        waf_rejected_html: str,
        sample_act_html: str,
    ) -> None:
        """get_text raises UpstreamBlockedError on WAF HTML while accepting legitimate HTML acts."""
        respx.get(ACT_HTML_URL).mock(
            side_effect=[
                httpx.Response(200, text=waf_rejected_html, headers={"content-type": "text/html"}),
                httpx.Response(200, text=sample_act_html, headers={"content-type": "text/html;charset=utf-8"}),
            ]
        )
        client = _make_sejm_client(clock, waf_cooldown=0.0)

        try:
            with pytest.raises(UpstreamBlockedError) as exc_info:
                await client.get_text("acts/DU/2024/1692/text.html")
            assert exc_info.value.support_id == "1234567890123456789"

            html = await client.get_text("acts/DU/2024/1692/text.html")
        finally:
            await client.close()

        assert "USTAWA z dnia 1 stycznia 2024 r." in html
        assert waits == []

    @pytest.mark.asyncio
    @respx.mock
    async def test_get_bytes_validates_waf_and_expected_magic(
        self,
        clock: FakeClock,
        waits: list[float],
        waf_rejected_html: str,
    ) -> None:
        """get_bytes detects WAF HTML, enforces optional expected_magic, and preserves raw mode."""
        pdf_payload = b"%PDF-1.4\n1 0 obj\n<<>>\nendobj\n"
        respx.get(ACT_PDF_URL).mock(
            side_effect=[
                httpx.Response(200, text=waf_rejected_html, headers={"content-type": "text/html"}),
                httpx.Response(200, text="<html><body>Not a PDF</body></html>", headers={"content-type": "text/html"}),
                httpx.Response(200, content=pdf_payload, headers={"content-type": "application/pdf"}),
                httpx.Response(200, content=b"raw-bytes", headers={"content-type": "application/octet-stream"}),
            ]
        )
        client = _make_sejm_client(clock, waf_cooldown=0.0)

        try:
            with pytest.raises(UpstreamBlockedError):
                await client.get_bytes("acts/DU/2024/1692/text.pdf", expected_magic=b"%PDF-")

            with pytest.raises(SejmApiError) as non_pdf_exc:
                await client.get_bytes("acts/DU/2024/1692/text.pdf", expected_magic=b"%PDF-")
            assert not isinstance(non_pdf_exc.value, UpstreamBlockedError)

            loaded_pdf = await client.get_bytes("acts/DU/2024/1692/text.pdf", expected_magic=b"%PDF-")
            raw_bytes = await client.get_bytes("acts/DU/2024/1692/text.pdf", expected_magic=None)
        finally:
            await client.close()

        assert loaded_pdf == pdf_payload
        assert raw_bytes == b"raw-bytes"
        assert waits == []

    @pytest.mark.asyncio
    @respx.mock
    async def test_waf_block_is_neutral_to_closed_circuit_breaker(
        self,
        clock: FakeClock,
        waits: list[float],
        waf_rejected_html: str,
    ) -> None:
        """In CLOSED state with 2 prior failures, WAF leaves failure_count at 2 and state CLOSED."""
        breaker = CircuitBreaker(failure_threshold=3, recovery_timeout=60.0, half_open_max_calls=2)
        for _ in range(2):
            assert breaker.try_acquire()
            breaker.release_failure()
        assert breaker.state == CircuitState.CLOSED
        assert breaker.failure_count == 2

        respx.get(SEARCH_URL).mock(
            return_value=httpx.Response(200, text=waf_rejected_html, headers={"content-type": "text/html"})
        )
        client = _make_sejm_client(clock, circuit_breaker=breaker)

        try:
            with pytest.raises(UpstreamBlockedError):
                await client.get_json("acts/search")
        finally:
            await client.close()

        assert breaker.state == CircuitState.CLOSED
        assert breaker.failure_count == 2
        assert waits == []

    @pytest.mark.asyncio
    @respx.mock
    async def test_waf_block_releases_half_open_probe_without_verdict(
        self,
        clock: FakeClock,
        waits: list[float],
        waf_rejected_html: str,
    ) -> None:
        """In HALF_OPEN, WAF calls release_probe(): frees slot without incrementing successes or reopening."""
        breaker = CircuitBreaker(failure_threshold=1, recovery_timeout=0.0, half_open_max_calls=2)
        assert breaker.try_acquire()
        breaker.release_failure()
        assert breaker.state == CircuitState.OPEN
        # Transition OPEN -> HALF_OPEN via try_acquire() and immediately release probe slot.
        assert breaker.try_acquire()
        breaker.release_probe()
        assert breaker.state == CircuitState.HALF_OPEN
        assert breaker._half_open_in_flight == 0
        assert breaker._half_open_successes == 0

        respx.get(SEARCH_URL).mock(
            return_value=httpx.Response(200, text=waf_rejected_html, headers={"content-type": "text/html"})
        )
        client = _make_sejm_client(clock, circuit_breaker=breaker)

        try:
            with pytest.raises(UpstreamBlockedError):
                await client.get_json("acts/search")
        finally:
            await client.close()

        assert breaker.state == CircuitState.HALF_OPEN
        assert breaker._half_open_in_flight == 0
        assert breaker._half_open_successes == 0
        assert waits == []

    @pytest.mark.asyncio
    @respx.mock
    async def test_waf_block_triggers_zero_retries(
        self,
        clock: FakeClock,
        waits: list[float],
        waf_rejected_html: str,
    ) -> None:
        """Even with max_attempts=3, a WAF rejection is never retried."""
        route = respx.get(SEARCH_URL).mock(
            return_value=httpx.Response(200, text=waf_rejected_html, headers={"content-type": "text/html"})
        )
        client = _make_sejm_client(clock, max_attempts=3)

        try:
            with pytest.raises(UpstreamBlockedError):
                await client.get_json("acts/search")
        finally:
            await client.close()

        assert route.call_count == 1
        assert waits == []

    @pytest.mark.asyncio
    @respx.mock
    async def test_path_scoped_cooldown_blocks_only_affected_scope_until_expiry(
        self,
        clock: FakeClock,
        waits: list[float],
        waf_rejected_html: str,
    ) -> None:
        """Cooldown short-circuits the blocked scope, leaves other scopes working, and clears after expiry."""
        search_route = respx.get(SEARCH_URL).mock(
            side_effect=[
                httpx.Response(200, text=waf_rejected_html, headers={"content-type": "text/html"}),
                httpx.Response(200, json={"items": [{"ELI": "DU/2024/1692"}], "count": 1}),
            ]
        )
        act_route = respx.get(ACT_URL).mock(return_value=httpx.Response(200, json={"ELI": "DU/2024/1692"}))
        client = _make_sejm_client(clock, waf_cooldown=3600.0)

        try:
            with pytest.raises(UpstreamBlockedError) as first_exc:
                await client.get_json("acts/search")
            assert first_exc.value.retry_after is None
            assert search_route.call_count == 1

            # Second call to the same scope short-circuits without hitting the wire.
            with pytest.raises(UpstreamBlockedError) as second_exc:
                await client.get_json("acts/search")
            assert search_route.call_count == 1
            assert second_exc.value.scope == "acts/search"
            assert second_exc.value.retry_after is not None
            assert second_exc.value.retry_after > 0

            # Single-act scope (`acts/*/*/*`) remains completely unaffected.
            act = await client.get_json("acts/DU/2024/1692")
            assert act == {"ELI": "DU/2024/1692"}
            assert act_route.call_count == 1

            # Advancing the clock past the cooldown allows the search request through again.
            clock.now += 3600.0
            result = await client.get_json("acts/search")
            assert result == {"items": [{"ELI": "DU/2024/1692"}], "count": 1}
            assert search_route.call_count == 2
        finally:
            await client.close()

        assert waits == []

    @pytest.mark.asyncio
    @respx.mock
    async def test_zero_waf_cooldown_sends_subsequent_requests_to_wire(
        self,
        clock: FakeClock,
        waits: list[float],
        waf_rejected_html: str,
    ) -> None:
        """With waf_cooldown=0.0, subsequent calls to a blocked scope still reach the upstream."""
        route = respx.get(SEARCH_URL).mock(
            return_value=httpx.Response(200, text=waf_rejected_html, headers={"content-type": "text/html"})
        )
        client = _make_sejm_client(clock, waf_cooldown=0.0)

        try:
            with pytest.raises(UpstreamBlockedError):
                await client.get_json("acts/search")
            with pytest.raises(UpstreamBlockedError):
                await client.get_json("acts/search")
        finally:
            await client.close()

        assert route.call_count == 2
        assert waits == []

    @pytest.mark.asyncio
    @respx.mock
    async def test_egress_hub_isolates_waf_cooldowns_per_host(
        self,
        clock: FakeClock,
        waits: list[float],
        waf_rejected_html: str,
    ) -> None:
        """A WAF block on Sejm has zero effect on a SAOS client registered in the same EgressHub."""
        respx.get(SEARCH_URL).mock(
            return_value=httpx.Response(200, text=waf_rejected_html, headers={"content-type": "text/html"})
        )
        saos_route = respx.get(f"{SAOS_URL}/search/judgments").mock(
            return_value=httpx.Response(200, json={"items": []})
        )

        cache = TTLCache(max_entries=50)
        sejm = SejmApiClient(cache=cache, clock=clock, waf_cooldown=3600.0)
        hub = EgressHub(cache, EgressDefaults(waf_cooldown=3600.0), clock=clock)
        hub.adopt(sejm)
        saos = hub.client_for(
            EgressHost(name="SAOS", base_url=SAOS_URL),
            CallerIdentity("law-scrapper-saos", "0.1.0"),
        )

        try:
            with pytest.raises(UpstreamBlockedError):
                await sejm.get_json("acts/search")

            saos_data = await saos.get_json("search/judgments")
            assert saos_data == {"items": []}
            assert saos_route.call_count == 1

            states = {state.name: state for state in hub.source_states()}
            assert states[SEJM_SOURCE].waf_blocked_until is not None
            assert states["SAOS"].waf_blocked_until is None
        finally:
            await sejm.close()
            await hub.close()

        assert waits == []


# --- ActService PDF negative-cache regression -------------------------------------------


class TestActServicePdfNegativeCacheRegression:
    """Ensure WAF and non-PDF errors never poison `ActService._known_unavailable`."""

    @staticmethod
    def _pdf_only_act_payload() -> dict[str, object]:
        return {
            "ELI": "DU/2024/1",
            "publisher": "DU",
            "year": 2024,
            "pos": 1,
            "title": "Ustawa testowa",
            "status": "akt obowiązujący",
            "textHTML": False,
            "textPDF": True,
        }

    @pytest.mark.asyncio
    @respx.mock
    async def test_waf_html_on_pdf_raises_and_does_not_negative_cache(
        self,
        clock: FakeClock,
        waits: list[float],
        waf_rejected_html: str,
        document_store: DocumentStore,
        content_processor: ContentProcessor,
    ) -> None:
        """WAF HTML returned for text.pdf raises UpstreamBlockedError and skips _known_unavailable."""
        respx.get(f"{SejmApiClient.BASE_URL}/acts/DU/2024/1").mock(
            return_value=httpx.Response(200, json=self._pdf_only_act_payload())
        )
        respx.get(f"{SejmApiClient.BASE_URL}/acts/DU/2024/1/struct").mock(return_value=httpx.Response(404))
        respx.get(f"{SejmApiClient.BASE_URL}/acts/DU/2024/1/text.pdf").mock(
            return_value=httpx.Response(200, text=waf_rejected_html, headers={"content-type": "text/html"})
        )

        client = _make_sejm_client(clock)
        service = ActService(client=client, document_store=document_store, content_processor=content_processor)

        try:
            with pytest.raises(UpstreamBlockedError):
                await service.get_details("DU/2024/1", load_content=True)
            assert await service._known_unavailable.get("DU/2024/1") is None
        finally:
            await client.close()

        assert waits == []

    @pytest.mark.asyncio
    @respx.mock
    async def test_non_waf_html_on_pdf_raises_sejm_api_error_and_does_not_negative_cache(
        self,
        clock: FakeClock,
        waits: list[float],
        document_store: DocumentStore,
        content_processor: ContentProcessor,
    ) -> None:
        """Non-WAF HTML (missing %PDF-) raises SejmApiError and skips _known_unavailable."""
        respx.get(f"{SejmApiClient.BASE_URL}/acts/DU/2024/1").mock(
            return_value=httpx.Response(200, json=self._pdf_only_act_payload())
        )
        respx.get(f"{SejmApiClient.BASE_URL}/acts/DU/2024/1/struct").mock(return_value=httpx.Response(404))
        respx.get(f"{SejmApiClient.BASE_URL}/acts/DU/2024/1/text.pdf").mock(
            return_value=httpx.Response(
                200,
                text="<html><body>Upstream gateway error page</body></html>",
                headers={"content-type": "text/html"},
            )
        )

        client = _make_sejm_client(clock)
        service = ActService(client=client, document_store=document_store, content_processor=content_processor)

        try:
            with pytest.raises(SejmApiError) as exc_info:
                await service.get_details("DU/2024/1", load_content=True)
            assert not isinstance(exc_info.value, UpstreamBlockedError)
            assert await service._known_unavailable.get("DU/2024/1") is None
        finally:
            await client.close()

        assert waits == []
