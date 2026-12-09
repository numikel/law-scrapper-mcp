"""WAF block-page detection and path-scoped cooldown tracking.

Pure, clock-injectable helpers shared by `EgressClient` across all upstream hosts.
The Sejm API (behind an F5 BIG-IP ASM WAF) can reject specific endpoint patterns
with HTTP 200 and a short HTML "Request Rejected" page carrying a Support ID while
other endpoints on the same host keep working. This module detects those pages
without rejecting legitimate HTML legal acts and tracks cooldowns per normalized
endpoint scope so blocked listings never silence working single-act endpoints.
"""

from __future__ import annotations

import re
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from time import monotonic

import httpx

# Inspect only the leading slice of a body: WAF rejection pages are tiny (< 1 KB),
# so bounding the scan keeps large valid HTML acts and binary payloads cheap.
_WAF_SNIFF_BYTES = 8192

_TITLE_REJECTED_RE = re.compile(r"<title>\s*request rejected\s*</title>", re.IGNORECASE)
_SUPPORT_ID_RE = re.compile(r"Your support ID is:\s*<?(\d+)>?", re.IGNORECASE)

_TEXTUAL_MEDIA_TYPES = frozenset({"", "text/html", "text/plain", "application/xhtml+xml"})


@dataclass(frozen=True, slots=True)
class WafDetection:
    """Result of identifying an upstream WAF block page."""

    support_id: str | None
    reason: str = "request_rejected"


def media_type_of(content_type: str | None) -> str:
    """Return the lowercased MIME media type without parameters (e.g., charset)."""
    if not content_type:
        return ""
    return content_type.split(";", 1)[0].strip().lower()


def is_json_content_type(content_type: str | None) -> bool:
    """Return whether `content_type` permits a JSON response body.

    An absent header is allowed through to `response.json()` so synthetic unit-test
    responses without headers keep working; an explicit non-JSON type such as
    `text/html` or `text/plain` is refused before decoding.
    """
    media_type = media_type_of(content_type)
    if media_type == "":
        return True
    return media_type == "application/json" or media_type.endswith("+json")


def detect_waf_block(response: httpx.Response) -> WafDetection | None:
    """Inspect an HTTP response for an upstream WAF rejection page.

    Returns a `WafDetection` when the response carries an F5 BIG-IP ASM style
    "Request Rejected" page, or `None` for normal JSON, legitimate HTML acts,
    and binary payloads.
    """
    media_type = media_type_of(response.headers.get("content-type"))
    prefix = response.content[:_WAF_SNIFF_BYTES]
    if media_type not in _TEXTUAL_MEDIA_TYPES and not prefix.lstrip().startswith(b"<"):
        return None

    sample = prefix.decode("utf-8", errors="replace")
    lowered = sample.lower()
    is_rejected = bool(_TITLE_REJECTED_RE.search(sample)) or (
        "the requested url was rejected" in lowered and "support id" in lowered
    )
    if not is_rejected:
        return None

    match = _SUPPORT_ID_RE.search(sample)
    support_id = match.group(1) if match is not None else None
    return WafDetection(support_id=support_id)


def normalize_waf_scope(path: str) -> str:
    """Map a relative API path onto its endpoint-family scope for WAF cooldowns.

    Keeps listing/search scopes separate from single-act scopes so a WAF block on
    `acts/search` or `acts` never blocks `acts/{pub}/{year}/{pos}`:
    - `acts/search` -> `acts/search`
    - `acts` -> `acts`
    - `statuses` -> `statuses`
    - `acts/DU/2026` -> `acts/*/*`
    - `acts/DU/2024/1692` -> `acts/*/*/*`
    - `acts/DU/2024/1692/text.pdf` -> `acts/*/*/*/text.pdf`
    - `judgments/554697` -> `judgments/*`
    """
    clean = path.split("?", 1)[0].strip("/")
    if not clean:
        return "/"
    segments = clean.split("/")
    normalized: list[str] = []
    for idx, segment in enumerate(segments):
        is_publisher_before_year = idx == 1 and segments[0] == "acts" and len(segments) >= 3 and segments[2].isdigit()
        if segment.isdigit() or is_publisher_before_year:
            normalized.append("*")
        else:
            normalized.append(segment)
    return "/".join(normalized)


def _utc_now() -> datetime:
    return datetime.now(UTC)


def _format_utc_iso(when: datetime) -> str:
    return when.astimezone(UTC).replace(microsecond=0).isoformat().replace("+00:00", "Z")


class WafCooldownTracker:
    """Tracks per-scope WAF cooldowns for a single upstream host.

    Critical sections contain no `await`, matching `CircuitBreaker` and `RateLimiter`
    so state mutations are atomic on the asyncio event loop.
    """

    def __init__(
        self,
        cooldown_seconds: float = 3600.0,
        *,
        clock: Callable[[], float] = monotonic,
        wall_clock: Callable[[], datetime] = _utc_now,
    ) -> None:
        self._cooldown_seconds = cooldown_seconds
        self._clock = clock
        self._wall_clock = wall_clock
        # scope -> (monotonic_expiry, wall_clock_expiry)
        self._blocked: dict[str, tuple[float, datetime]] = {}

    @property
    def cooldown_seconds(self) -> float:
        """Configured cooldown duration in seconds (`0.0` disables cooldown)."""
        return self._cooldown_seconds

    def remaining(self, scope: str) -> float | None:
        """Seconds remaining in cooldown for `scope`, or `None` if not blocked."""
        entry = self._blocked.get(scope)
        if entry is None:
            return None
        expiry_mono, _ = entry
        left = expiry_mono - self._clock()
        if left <= 0:
            self._blocked.pop(scope, None)
            return None
        return left

    def record_block(self, scope: str) -> datetime | None:
        """Start or refresh the cooldown window for `scope` when cooldown is enabled."""
        if self._cooldown_seconds <= 0:
            return None
        expiry_mono = self._clock() + self._cooldown_seconds
        expiry_wall = self._wall_clock() + timedelta(seconds=self._cooldown_seconds)
        self._blocked[scope] = (expiry_mono, expiry_wall)
        return expiry_wall

    def active_blocked_until(self) -> str | None:
        """Latest active cooldown expiry as UTC ISO-8601, or `None` when no scope is blocked.

        Side-effect-free: never mutates internal state so `/health` probes stay read-only.
        """
        now = self._clock()
        latest: datetime | None = None
        for expiry_mono, expiry_wall in self._blocked.values():
            if expiry_mono > now and (latest is None or expiry_wall > latest):
                latest = expiry_wall
        return _format_utc_iso(latest) if latest is not None else None
