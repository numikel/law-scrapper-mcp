"""Configuration settings for Law Scrapper MCP."""

from __future__ import annotations

import contextlib
import json
import logging
import re
from ipaddress import ip_network
from pathlib import Path
from typing import Annotated, Literal
from urllib.parse import urlsplit

from pydantic import (
    AnyHttpUrl,
    Field,
    SecretStr,
    ValidationError,
    ValidationInfo,
    ValidatorFunctionWrapHandler,
    field_validator,
    model_validator,
)
from pydantic_settings import BaseSettings, NoDecode, SettingsConfigDict

from .config_primitives import MIN_AUTH_TOKEN_BYTES, _host_of, is_loopback_entry
from .config_validation import enforce_security_boundary

# Re-exported: `_host_of`, `is_loopback_entry` and `MIN_AUTH_TOKEN_BYTES` live in
# `config_primitives.py` (dependency-free, importable by `config_validation.py`
# without a cycle), but stay accessible as `law_scrapper_mcp.config.*` because
# `log_remote_bind_warning` below uses `is_loopback_entry`, and existing tests
# (`test_config_helpers.py`, `test_auth_settings_validation.py`) import all three
# straight from this module.
__all__ = [
    "MIN_AUTH_TOKEN_BYTES",
    "Settings",
    "USER_AGENT_CONTACT",
    "_host_of",
    "is_loopback_entry",
    "log_default_contact_warning",
    "log_pattern_limit_clamping",
    "log_remote_bind_warning",
    "settings",
]

MAX_PATTERN_LENGTH_FLOOR = 64
MAX_PATTERN_LENGTH_CEILING = 4096
FILTER_MAX_RECORDS_FLOOR = 1

# Default contact advertised to every upstream host; an operator replaces it with
# `LAW_MCP_CONTACT`. The Sejm API is run by a state institution, so its administrator needs
# a way to reach us that is not a ban.
USER_AGENT_CONTACT = "https://github.com/numikel/law-scrapper-mcp"

# What `LAW_MCP_CONTACT` may hold: a plain `http(s)` URL or an e-mail address, in printable
# ASCII with no whitespace, parentheses or backslash. The contact sits inside an RFC 9110
# comment of the `User-Agent`, where those characters would end or escape it; CR/LF is
# rejected by h11 only when the first request is sent, and a non-ASCII character fails while
# the request is built, so the check belongs at startup.
CONTACT_MAX_LENGTH = 200
# 0x21-0x7e without `(` `)` (0x28-0x29) and `\` (0x5c).
_CONTACT_URL = re.compile(r"https?://[\x21-\x27\x2a-\x5b\x5d-\x7e]+")
_CONTACT_EMAIL = re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}")
_CONTACT_INVALID = (
    "LAW_MCP_CONTACT musi być adresem http(s):// albo adresem e-mail "
    f"(tylko znaki ASCII, bez spacji i nawiasów, do {CONTACT_MAX_LENGTH} znaków). "
    "Aby użyć kontaktu domyślnego, usuń zmienną zamiast ustawiać ją jako pustą."
)
_CONTACT_EMAIL_INVALID = (
    "LAW_MCP_CONTACT_EMAIL musi być adresem e-mail "
    f"(tylko znaki ASCII, bez spacji i nawiasów, do {CONTACT_MAX_LENGTH} znaków). "
    "Aby pominąć dodatkowy e-mail kontaktowy, usuń zmienną zamiast ustawiać ją jako pustą."
)


def _is_contact_url(value: str) -> bool:
    """A contact URL with a host and without credentials.

    The character class alone lets `https://user:pw@host/` through, and the value is sent as
    written to every upstream host on every request, so a password pasted by mistake would
    leak; `https:///` has nothing to contact. `urlsplit` can refuse a malformed netloc.
    """
    if not _CONTACT_URL.fullmatch(value):
        return False
    try:
        parts = urlsplit(value)
    except ValueError:
        return False
    return parts.username is None and bool(parts.hostname)


LOOPBACK_ALLOWED_HOSTS = ["127.0.0.1:*", "localhost:*", "[::1]:*"]
LOOPBACK_ALLOWED_ORIGINS = ["http://127.0.0.1:*", "http://localhost:*", "http://[::1]:*"]

# One `LAW_MCP_SOURCE_MODULES` token: `name`, `-name`, `*` or `-*`. The name shape is the one an
# entry-point name must have (`source_modules/contract.py`).
_SOURCE_MODULE_TOKEN = re.compile(r"-?(?:[a-z][a-z0-9-]*|\*)")

# Human-readable bands for the egress knobs, quoted by the validator below. Kept next
# to the fields they describe would be nicer, but a `Field` cannot carry a message.
_EGRESS_BANDS = {
    "api_rate_per_second": "0.1-100",
    "api_rate_burst": "1-1000",
    "api_max_server_pause": "0-600 (powyżej zera)",
    "api_max_attempts": "1-20",
    "api_waf_cooldown": "0-86400",
}


class Settings(BaseSettings):
    """Application settings with environment variable support."""

    model_config = SettingsConfigDict(env_prefix="LAW_MCP_", hide_input_in_errors=True)

    # Transport
    transport: Literal["stdio", "streamable-http"] = "stdio"
    # Loopback by default (D7). This is a safe bind, not an access-control
    # mechanism — exposure is a deliberate act requiring an authentication mode.
    host: str = "127.0.0.1"
    port: int = 7683

    @field_validator(
        "api_rate_per_second",
        "api_rate_burst",
        "api_max_server_pause",
        "api_max_attempts",
        "api_waf_cooldown",
        mode="wrap",
    )
    @classmethod
    def _describe_egress_bounds(
        cls, value: object, handler: ValidatorFunctionWrapHandler, info: ValidationInfo
    ) -> object:
        """Name the variable and its band instead of pydantic's bare "less than" line.

        The constraints stay on the `Field` so the schema tells the truth; this only
        rewrites the failure so an operator reading a startup crash knows which
        `LAW_MCP_*` variable to fix without opening the source. The input is not
        echoed, matching `hide_input_in_errors`.
        """
        try:
            return handler(value)
        except ValidationError as error:
            name = info.field_name or ""
            band = _EGRESS_BANDS[name]
            raise ValueError(f"LAW_MCP_{name.upper()} musi być liczbą z zakresu {band}.") from error

    @field_validator("trusted_proxies")
    @classmethod
    def _validate_trusted_proxies(cls, value: list[str]) -> list[str]:
        """Reject malformed CIDR entries at startup instead of on the first request.

        `RateLimitMiddleware.__init__` also calls `ip_network()` on this list —
        without this validator, a bad entry there raises a raw `ValueError`
        instead of a clean, Polish-language `ValidationError`.
        """
        for entry in value:
            try:
                ip_network(entry, strict=False)
            except ValueError as error:
                raise ValueError(f"LAW_MCP_TRUSTED_PROXIES zawiera nieprawidłowy wpis '{entry}': {error}") from error
        return value

    @field_validator("transport", mode="before")
    @classmethod
    def _reject_unsupported_transport(cls, value: object) -> object:
        """Fail loudly instead of silently falling back to stdio."""
        if value in ("stdio", "streamable-http"):
            return value
        if value == "sse":
            raise ValueError(
                "Transport 'sse' został usunięty w wersji 3.0.0. "
                "Ustaw LAW_MCP_TRANSPORT na 'stdio' albo 'streamable-http'."
            )
        raise ValueError(f"Nieobsługiwany transport '{value}'. Dozwolone wartości: 'stdio', 'streamable-http'.")

    def resolve_auth_token(self) -> str:
        """Return the bearer secret from whichever source is configured.

        Read on demand rather than cached on the model: the validator needs it
        before the model exists, and `build_auth()` needs it exactly once more.
        """
        if self.auth_token is not None:
            return self.auth_token.get_secret_value().strip()
        if self.auth_token_file is not None:
            return self.auth_token_file.read_text(encoding="utf-8").strip()
        return ""

    @model_validator(mode="after")
    def _enforce_security_boundary(self) -> Settings:
        """Delegates to `config_validation.enforce_security_boundary`."""
        return enforce_security_boundary(self)

    # Graceful shutdown window handed to uvicorn as `timeout_graceful_shutdown`.
    # Shorter than `api_timeout` on purpose: the trade-off between restart speed
    # and the share of requests allowed to finish is settled in favour of a fast
    # restart. Deployments that want it the other way round raise the value.
    # An int, because uvicorn's knob is whole seconds: a float here with an
    # `int()` cast downstream silently truncated `2.5` to `2` (#31). Pydantic
    # rejects a fractional value outright and `ge=1` keeps zero out. The
    # deployment contract is `stop_grace_period >= 2 * shutdown_grace` — see
    # docker-compose.yml.
    shutdown_grace: int = Field(default=15, ge=1)

    # Network boundary (F18). The defaults reproduce, value for value, the
    # constant that used to be hardcoded in server.py:43-47 — introducing the
    # fields changes nothing but the ability to override them.
    allowed_hosts: Annotated[list[str], NoDecode] = Field(default_factory=lambda: list(LOOPBACK_ALLOWED_HOSTS))
    allowed_origins: Annotated[list[str], NoDecode] = Field(default_factory=lambda: list(LOOPBACK_ALLOWED_ORIGINS))

    # Authentication (F17)
    auth_mode: Literal["none", "bearer", "oauth"] = "none"
    auth_token: SecretStr | None = None
    auth_token_file: Path | None = None
    auth_issuer: AnyHttpUrl | None = None
    auth_audience: str | None = None
    auth_jwks_uri: AnyHttpUrl | None = None
    auth_resource_server_url: AnyHttpUrl | None = None
    auth_required_scopes: Annotated[list[str], NoDecode] = Field(default_factory=list)
    # An allowlist handed to the decoder, never read from the token header:
    # a decoder honouring `alg` accepts `none`, or HS256 verified with the
    # public JWKS key the attacker already has.
    auth_algorithms: Annotated[list[str], NoDecode] = Field(default_factory=lambda: ["RS256", "ES256"])
    auth_jwks_cache_ttl: int = 3600

    # Inbound rate limiting (F26). Outbound throttling towards api.sejm.gov.pl
    # is a different budget in a different layer — see cluster 8.
    rate_limit_enabled: bool = True
    rate_limit_requests: int = Field(default=60, ge=1)
    rate_limit_window: float = Field(default=60.0, gt=0)
    rate_limit_burst: int = Field(default=10, ge=1)
    trusted_proxies: Annotated[list[str], NoDecode] = Field(default_factory=list)

    @field_validator(
        "allowed_hosts",
        "allowed_origins",
        "auth_required_scopes",
        "auth_algorithms",
        "trusted_proxies",
        mode="before",
    )
    @classmethod
    def _accept_comma_separated_list(cls, value: object) -> object:
        """Read a list setting from the environment as comma-separated text.

        Without this, pydantic-settings decodes every complex field from the
        environment as JSON, and does it inside the settings source — before any
        validator on this model runs. `LAW_MCP_ALLOWED_HOSTS=mcp.example.com:*`
        therefore died with a bare `SettingsError` naming `EnvSettingsSource`,
        never reaching the Polish diagnostics below, and the reverse-proxy recipe
        in README.md could not work as written. `NoDecode` on the fields hands us
        the raw string instead, so both spellings are accepted here: JSON stays
        valid for anyone already using it, comma-separated is what the docs show.
        """
        if not isinstance(value, str):
            return value
        text = value.strip()
        if text.startswith("[") and text.endswith("]"):
            try:
                return json.loads(text)
            except json.JSONDecodeError:
                # Not JSON after all. A bracketed IPv6 literal opens and closes
                # with the same characters as a JSON array — `[::1]:*` is this
                # project's own default allowlist entry, and a lone `[::1]` in
                # LAW_MCP_TRUSTED_PROXIES is indistinguishable by shape. Falling
                # through to the comma reading keeps those working.
                pass
        return [item.strip() for item in text.split(",") if item.strip()]

    # Source modules. One variable holding an ordered token list: every installed module
    # starts active and the tokens are applied left to right (`source_modules/discovery.py`).
    # Only the syntax is checked here; whether a name is installed is known at discovery.
    source_modules: Annotated[list[str], NoDecode] = Field(default_factory=list)

    @field_validator("source_modules", mode="before")
    @classmethod
    def _parse_source_module_tokens(cls, value: object) -> object:
        """Split `LAW_MCP_SOURCE_MODULES` into tokens and reject malformed ones.

        Deliberately not folded into `_accept_comma_separated_list`: that helper drops empty
        items, and here `a,,b` or a trailing comma is a typo worth a startup error. A blank
        value or `[]` means "no tokens", which leaves every installed module active.
        """
        items: object = value
        if isinstance(value, str):
            text = value.strip()
            if not text:
                return []
            items = text.split(",")
            if text.startswith("[") and text.endswith("]"):
                # Not JSON: the comma reading stays and rejects it as a malformed token.
                with contextlib.suppress(json.JSONDecodeError):
                    items = json.loads(text)
        if not isinstance(items, (list, tuple)):
            return value
        tokens: list[str] = []
        for item in items:
            token = item.strip() if isinstance(item, str) else item
            if token == "":
                raise ValueError(
                    "LAW_MCP_SOURCE_MODULES zawiera pusty token (podwójny, początkowy lub końcowy przecinek). "
                    "Usuń nadmiarowy przecinek albo zostaw zmienną pustą."
                )
            if not isinstance(token, str) or not _SOURCE_MODULE_TOKEN.fullmatch(token):
                raise ValueError(
                    f"LAW_MCP_SOURCE_MODULES zawiera nieprawidłowy token {token!r}. Dozwolone: nazwa modułu "
                    "(małe litery, cyfry i myślniki, zaczyna się od litery), -nazwa, * albo -*."
                )
            tokens.append(token)
        return tokens

    # API client
    api_timeout: float = 30.0
    # Two classes of outbound traffic (D4): this bounds the light JSON calls,
    # `api_max_concurrent_content` the heavy HTML/PDF downloads. The sum is the peak
    # the Sejm API sees, and the split keeps it at the pre-split ten.
    api_max_concurrent: int = Field(default=8, ge=1)
    api_max_concurrent_content: int = Field(default=2, ge=1)
    # Egress pace (D1). Concurrency alone bounds nothing: a sequential loop reaches any
    # rate at all, because a released slot is taken again immediately. A zero rate is
    # rejected rather than clamped — it would wedge every request on a bucket that
    # never refills. Bounded above as well: `inf` used to pass `gt=0` and turned the
    # bucket into no limiter at all, `nan` poisoned every refill comparison, and a
    # burst of a million tokens is a limiter that never engages.
    api_rate_per_second: float = Field(default=5.0, ge=0.1, le=100, allow_inf_nan=False)
    api_rate_burst: int = Field(default=10, ge=1, le=1000)
    # Longest client-wide pause one `Retry-After` header may impose. The request that
    # received the header has its own give-up check; this bounds what it costs every
    # other caller. Ten minutes is already past what any MCP client waits.
    api_max_server_pause: float = Field(default=60.0, gt=0, le=600, allow_inf_nan=False)
    # Bounded so that a misconfigured value degrades loudly at startup instead of
    # silently turning the retry loop into zero attempts. Capped as well: twenty
    # attempts already outlast any retry budget, and a larger count only reaches the
    # `backoff` exponent guard, never the API.
    api_max_attempts: int = Field(default=3, ge=1, le=20)
    api_retry_budget: float = Field(default=45.0, gt=0)
    # Cooldown in seconds for an endpoint scope rejected by an upstream WAF (0 disables cooldown).
    api_waf_cooldown: float = Field(default=3600.0, ge=0.0, le=86400.0, allow_inf_nan=False)

    # Cache TTL (seconds)
    cache_metadata_ttl: int = 86400
    cache_search_ttl: int = 600
    cache_browse_ttl: int = 3600
    cache_details_ttl: int = 3600
    cache_changes_ttl: int = 300
    cache_max_entries: int = 1000

    # Document Store
    doc_store_max_documents: int = 10
    doc_store_max_size_bytes: int = 5 * 1024 * 1024
    doc_store_ttl: int = 7200

    # Filtering
    max_pattern_length: int = 512
    filter_max_records: int = 100

    # Error messages. The cap is a context budget, not a security boundary: the
    # categories it covers are built from `str(exc)`, which quotes caller input of
    # unbounded length, and every character lands in the caller's context window.
    # Configurable rather than a module constant because that budget differs
    # between models and deployments (D8).
    error_message_max_chars: int = Field(default=500, ge=80, le=10_000)

    @property
    def effective_max_pattern_length(self) -> int:
        """Return max pattern length clamped to the allowed range"""
        return min(
            max(self.max_pattern_length, MAX_PATTERN_LENGTH_FLOOR),
            MAX_PATTERN_LENGTH_CEILING,
        )

    @property
    def max_pattern_length_was_clamped(self) -> bool:
        """Return whether the configured max pattern length was clamped."""
        return self.effective_max_pattern_length != self.max_pattern_length

    @property
    def effective_filter_max_records(self) -> int:
        """Return filter max records raised to the minimum allowed value.

        Asymmetric vs `max_pattern_length` — no separate log warning: the
        effective value is already visible in the ResultSetTooLargeError message
        on the first filter_results call, so a silent floor does not hide the issue.
        """
        return max(self.filter_max_records, FILTER_MAX_RECORDS_FLOOR)

    # Circuit breaker
    circuit_breaker_threshold: int = 5
    circuit_breaker_recovery_timeout: float = 60.0
    circuit_breaker_half_open_max_calls: int = 3

    # Logging. A closed set rather than `str`: `setup_logging` used to fall back
    # to INFO for anything `logging` did not know, so `WARN` or `FATAL` quietly
    # produced INFO output on both transports (#31).
    log_level: Literal["DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"] = "INFO"
    log_format: Literal["text", "json"] = "text"

    @field_validator("log_level", mode="before")
    @classmethod
    def _normalise_log_level(cls, value: object) -> object:
        """Accept `info` as well as `INFO`; anything else is left to the Literal."""
        if isinstance(value, str):
            upper = value.strip().upper()
            if upper not in ("DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"):
                raise ValueError(
                    f"LAW_MCP_LOG_LEVEL={value!r} nie jest obsługiwanym poziomem. "
                    "Dozwolone wartości: DEBUG, INFO, WARNING, ERROR, CRITICAL."
                )
            return upper
        return value

    # Server info
    server_name: str = "law-scrapper-mcp"
    server_version: str = "4.6.0"
    # The operator's contact in the identity header (FR-016). The default is the project
    # repository; `log_default_contact_warning` nudges HTTP deployments to replace it.
    # Operators running a hosted service may set `contact` to their own service URL and
    # optionally pair it with `contact_email` so upstream admins see `(+<URL>; <email>)`.
    contact: str = USER_AGENT_CONTACT
    contact_email: str | None = None

    @field_validator("contact")
    @classmethod
    def _validate_contact(cls, value: str) -> str:
        """Refuse a contact that is not a safe URL or e-mail, naming the variable.

        The input is not echoed (`hide_input_in_errors`), and an empty value is an error
        rather than "unset": silently falling back would send somebody else's contact.
        """
        if len(value) <= CONTACT_MAX_LENGTH and (_is_contact_url(value) or _CONTACT_EMAIL.fullmatch(value)):
            return value
        raise ValueError(_CONTACT_INVALID)

    @field_validator("contact_email")
    @classmethod
    def _validate_contact_email(cls, value: str | None) -> str | None:
        """Refuse an optional contact e-mail that is empty or not a plain ASCII e-mail address."""
        if value is None:
            return None
        if len(value) <= CONTACT_MAX_LENGTH and _CONTACT_EMAIL.fullmatch(value):
            return value
        raise ValueError(_CONTACT_EMAIL_INVALID)

    @property
    def user_agent(self) -> str:
        """Identity sent to every upstream host on every request.

        Derived rather than written out, so the header cannot drift away from
        the version the server actually reports — which is exactly what happened
        while it was a literal in the client. The primary contact is written as a URI
        after the plus sign (an e-mail appears as `mailto:`). When `contact_email` is
        also set and differs from `contact`, it is appended after a semicolon:
        `law-scrapper-mcp/<version> (+<uri>; <email>)`.
        """
        uri = self.contact if self.contact.startswith(("http://", "https://")) else f"mailto:{self.contact}"
        if self.contact_email is not None and self.contact_email.lower() != self.contact.lower():
            return f"{self.server_name}/{self.server_version} (+{uri}; {self.contact_email})"
        return f"{self.server_name}/{self.server_version} (+{uri})"


def log_pattern_limit_clamping(current: Settings, log: logging.Logger) -> None:
    """Log a warning when the max pattern length setting was clamped"""
    if not current.max_pattern_length_was_clamped:
        return
    log.warning(
        "LAW_MCP_MAX_PATTERN_LENGTH=%d jest poza dozwolonym zakresem %d-%d; serwer używa wartości efektywnej %d.",
        current.max_pattern_length,
        MAX_PATTERN_LENGTH_FLOOR,
        MAX_PATTERN_LENGTH_CEILING,
        current.effective_max_pattern_length,
    )


def log_remote_bind_warning(current: Settings, log: logging.Logger) -> None:
    """Warn when the HTTP listener reaches beyond the loopback.

    Reaching this point means the configuration already passed validation, so
    authentication is configured. The warning is not an error — it is the line
    an operator greps for when asking what a container actually exposes.
    """
    if current.transport != "streamable-http" or is_loopback_entry(current.host):
        return
    log.warning(
        "Serwer HTTP nasłuchuje na %s:%d — poza pętlą zwrotną. Tryb uwierzytelniania: %s.",
        current.host,
        current.port,
        current.auth_mode,
    )


def log_default_contact_warning(current: Settings, log: logging.Logger) -> None:
    """Warn when an HTTP deployment beyond the loopback still sends the default contact.

    Beyond the loopback the traffic is usually somebody else's, and an upstream
    administrator who wants to report a problem would write to the project's authors
    instead of the operator (FR-016). STDIO and loopback HTTP are a person running the
    server for themselves and stay quiet. An operator who sets the default URL on
    purpose is indistinguishable from one who never set it, and sees the warning too.
    """
    if current.transport != "streamable-http" or is_loopback_entry(current.host):
        return
    if current.contact != USER_AGENT_CONTACT or current.contact_email is not None:
        return
    log.warning(
        "Serwer HTTP wysyła domyślny kontakt w nagłówku User-Agent (%s). "
        "Zgłoszenia administratorów zewnętrznych serwisów trafią wtedy do autorów projektu, nie do ciebie. "
        "Ustaw LAW_MCP_CONTACT na własny adres URL lub e-mail.",
        USER_AGENT_CONTACT,
    )


settings = Settings()
