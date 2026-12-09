"""Centralized error handling for MCP tools."""

from __future__ import annotations

import functools
import logging
from collections.abc import Awaitable, Callable
from typing import ParamSpec, TypeVar
from uuid import uuid4

import httpx
from mcp.server.mcpserver.exceptions import ToolError

from law_scrapper_mcp.client.exceptions import (
    SEJM_SOURCE,
    ActNotFoundError,
    ApiUnavailableError,
    ContentNotAvailableError,
    ContentTooLargeError,
    DocumentNotLoadedError,
    EgressRedirectRefusedError,
    InvalidEliError,
    SejmApiError,
    UpstreamBlockedError,
)
from law_scrapper_mcp.config import settings
from law_scrapper_mcp.logging_config import request_id_var
from law_scrapper_mcp.services.result_store import ResultSetNotFoundError, ResultSetTooLargeError

logger = logging.getLogger(__name__)
P = ParamSpec("P")
R = TypeVar("R")

# Order matters: `_classify_error` returns the first isinstance match, so the
# narrow subclasses of `SejmApiError` must precede it.
_ERROR_CATEGORIES: dict[type[Exception], str] = {
    ActNotFoundError: "not_found",
    InvalidEliError: "validation",
    DocumentNotLoadedError: "precondition",
    ResultSetNotFoundError: "precondition",
    ResultSetTooLargeError: "precondition",
    ContentNotAvailableError: "not_found",
    ContentTooLargeError: "content_too_large",
    ApiUnavailableError: "unavailable",
    UpstreamBlockedError: "upstream_blocked",
    EgressRedirectRefusedError: "source_address",
    SejmApiError: "upstream",
    httpx.TimeoutException: "upstream",
    ValueError: "validation",
    TypeError: "validation",
}

# `SejmApiError` embeds the upstream response body, so this category must never
# fall through to `str(exc)`. The retry advice lives in `_CATEGORY_GUIDANCE`, not
# here, so that every category's closing sentence is written in one place.
_UPSTREAM_MESSAGE = "Serwis api.sejm.gov.pl nie odpowiedział poprawnie."

_INTERNAL_MESSAGE = "Wystąpił wewnętrzny błąd narzędzia."

# Said about every failure of a source other than the Sejm: each source has its own pacing,
# breaker, cache namespace and connection, so one source failing says nothing about the rest.
# The Sejm's texts predate this sentence and stay byte-identical.
_OTHER_SOURCES_UNAFFECTED = "Pozostałe źródła nie są objęte tym błędem."

# A status from a source other than the Sejm that says "I refuse this server" rather than "I
# broke": unauthorized, forbidden, unavailable for legal reasons. The retry loop already treats
# them as terminal; what was missing is telling the agent so (the honest-identification NFR
# reports a host that blocks an honest client as unavailable). Chosen by status, not by
# exception type, because the client raises the same `SejmApiError` for every other 4xx.
_REFUSAL_STATUSES = frozenset({401, 403, 451})

# One fixed sentence per category, appended to every public message (D4). Fixed,
# because it enters the caller's context on every failure (O7); a sentence rather
# than the category name, because the name would read as leaked internals and
# would freeze an undocumented protocol in a free-text field.
#
# `content_too_large` is split out of `precondition` rather than sharing its
# "do a step first" wording (D9): `ContentTooLargeError` has no prior step —
# the act is simply too large, and the one actionable remedy (fetch the source
# file) is already the last sentence of the body. Reusing `precondition`'s
# guidance there would misdirect the model toward a step that does not exist.
_CATEGORY_GUIDANCE: dict[str, str] = {
    "not_found": "Ten zasób nie występuje w rejestrze — sprawdź identyfikator przed ponowieniem.",
    "validation": "Popraw parametr wywołania i spróbuj ponownie.",
    "precondition": "Wykonaj najpierw krok wymagany przez to narzędzie.",
    "content_too_large": "Ponowne wywołanie niczego nie zmieni — pobierz treść z podanego adresu.",
    "source_address": "Nie ponawiaj wywołania; zgłoś użytkownikowi lub operatorowi serwera, że konfiguracja adresu tego źródła jest błędna.",
    "source_refused": "Nie ponawiaj wywołania; zgłoś użytkownikowi lub operatorowi serwera, że źródło odmawia obsługi.",
    "upstream_blocked": "Ponowne wywołanie teraz nie pomoże — spróbuj później.",
    "unavailable": "Ponów wywołanie za chwilę.",
    "upstream": "Ponów wywołanie za chwilę.",
    "internal": "Ponów wywołanie; jeśli błąd wraca, zgłoś go opiekunowi serwera.",
}

# Categories whose exception text this project did not author, and which can
# therefore echo back what the caller submitted. `validation` messages quote
# caller input directly (a regex pattern, an act title); `upstream` messages
# carry the Sejm API response body, which a 4xx can fill with the parameters of
# the rejected request. Both are redacted from ERROR and stay recoverable at
# DEBUG. `TypeError` also lands in `validation` even though it usually signals
# an internal bug rather than caller input — narrowing that classification is
# out of scope here, and redacting it costs only log detail.
#
# `source_refused` is there for the same reason as `upstream`: its exception carries the host's
# response body, while its public message is built from the source label and the status only.
# `upstream_blocked` is redacted as well so raw WAF HTML, URLs and support IDs stay off ERROR
# and public messages (only the structured `support_id=` token is emitted for operators).
_REDACTED_DETAIL_CATEGORIES = frozenset({"validation", "upstream", "source_refused", "upstream_blocked"})

# Categories whose message body is `str(exc)` and therefore unbounded in
# length. `unavailable` is included even though its text is project-authored at
# every raise site (since #61 the transport branch no longer embeds the httpx
# text): the branch below is source-shaped, not provenance-shaped, and excluding
# it would mean two different boundaries doing almost the same job (D8).
# `content_too_large` inherits `precondition`'s truncation behaviour (D9 only
# splits the guidance sentence, not this boundary); what `_truncate` does keep
# whole, best effort, is its trailing PDF URL (#60).
_CALLER_SOURCED_CATEGORIES = frozenset(
    {"validation", "not_found", "precondition", "content_too_large", "unavailable", "source_address"}
)


class ToolExecutionError(ToolError):
    """Public, sanitized tool execution failure.

    Subclasses the SDK's `ToolError` so the SDK treats it as an anticipated failure
    and passes its text on to the client: since mcp 2.1 an arbitrary exception
    raised by a tool reaches the client as a bare `Error executing tool <name>`,
    dropping the Polish message built here.
    """


def _is_refusal(exc: Exception) -> bool:
    """Whether a source other than the Sejm answered 401, 403 or 451.

    The Sejm and an exception without a source keep the legacy `upstream` text, which a
    golden test pins byte for byte. A 5xx never lands here: those are `ApiUnavailableError`.
    A WAF block page never lands here either: those are `UpstreamBlockedError`.
    """
    return (
        isinstance(exc, SejmApiError)
        and not isinstance(exc, (ApiUnavailableError, UpstreamBlockedError))
        and getattr(exc, "status_code", None) in _REFUSAL_STATUSES
        and _named_source(exc) is not None
    )


def _classify_error(exc: Exception) -> str:
    # Before the table: it needs the status and the source, which an `isinstance` lookup cannot see.
    if _is_refusal(exc):
        return "source_refused"
    for exc_type, category in _ERROR_CATEGORIES.items():
        if isinstance(exc, exc_type):
            return category
    return "internal"


def _named_source(exc: Exception) -> str | None:
    """Label of the non-Sejm source an error came from, or `None` for the legacy texts.

    A missing source and the Sejm both mean "keep the wording this server has always used".
    The label is the hub-validated `EgressHost.name`, never text from a remote response.
    """
    source = getattr(exc, "source", None)
    return None if source is None or source == SEJM_SOURCE else str(source)


def _upstream_message(source: str | None) -> str:
    """Body of the `upstream` category; it never quotes the exception, whose text is remote."""
    if source is None:
        return _UPSTREAM_MESSAGE
    return f"Źródło {source} nie odpowiedziało poprawnie."


def _upstream_blocked_message(source: str | None) -> str:
    """Body of the `upstream_blocked` category; never quotes remote HTML or support IDs."""
    if source is None:
        return (
            "Źródło ELI (API Sejmu) odrzuciło zapytanie przez zabezpieczenie WAF. "
            "Dla pojedynczych aktów o znanym identyfikatorze ELI użyj get_act_details."
        )
    return f"Źródło {source} odrzuciło zapytanie przez zabezpieczenie WAF."


def _status_suffix(exc: Exception) -> str:
    """Render the HTTP status of an upstream failure, if it carries one.

    The status is the one part of an upstream failure that cannot echo back
    submitted parameters, so it stays on ERROR while the body drops to DEBUG.
    """
    status = getattr(exc, "status_code", None)
    return "" if status is None else f" (HTTP {status})"


def _source_suffix(exc: Exception) -> str:
    """` source=<name>` for a failure of a non-Sejm source, so an operator can tell which one."""
    source = _named_source(exc)
    return "" if source is None else f" source={source}"


def _support_id_suffix(exc: Exception) -> str:
    """Render the WAF support ID for operator logs, if present."""
    support_id = getattr(exc, "support_id", None)
    return "" if not support_id else f" support_id={support_id}"


_TRUNCATION_SUFFIX = " […] (komunikat przycięty)"


def _trailing_url(text: str) -> str | None:
    """Return the last whitespace-separated token if it is a URL, else `None`.

    Both `_truncate` and `_terminated` treat a trailing URL as atomic — neither
    a period nor a cut may land on it — so the detection lives in one place.
    """
    tokens = text.split()
    if tokens and tokens[-1].startswith(("http://", "https://")):
        return tokens[-1]
    return None


def _truncate(message: str) -> str:
    """Bound a message this project did not author.

    The cut is announced rather than silent: a model reading a sentence that
    simply stops has no way to tell truncation from the real end of the text,
    and would draw conclusions from a fragment (D8).

    A trailing URL is the one token the caller can act on (the source PDF of
    an oversized act), so when the text ends in one the cut lands in the prefix
    and the URL is kept whole. Best effort only: when even the URL plus the
    announcement would breach the cap, the cap wins and the plain cut applies —
    a bound that bends for a long URL is not a bound (#60).
    """
    limit = settings.error_message_max_chars
    if len(message) <= limit:
        return message
    url = _trailing_url(message)
    if url is not None:
        room = limit - len(_TRUNCATION_SUFFIX) - 1 - len(url)
        if room > 0:
            return f"{message[:room].rstrip()}{_TRUNCATION_SUFFIX} {url}"
    return message[: limit - len(_TRUNCATION_SUFFIX)] + _TRUNCATION_SUFFIX


def _terminated(text: str) -> str:
    """Close the body's clause so it does not run into the guidance sentence.

    Skips whitespace-only text (nothing to terminate), text that already ends
    in a sentence terminator, and text ending in a URL (a trailing period
    would fuse onto the address and become a copy/linkify hazard).
    """
    if not text.strip():
        return text
    if text[-1] in ".!?…" or _trailing_url(text) is not None:
        return text
    return text + "."


def _public_message(exc: Exception, category: str) -> str:
    # Punctuated before truncation, not after: truncating first would require
    # a separate case for "does the body already end on the truncation
    # announcement", since that announcement is itself a complete parenthetical.
    # A period appended past the cut point is simply discarded with the rest.
    source = _named_source(exc)
    if category in _CALLER_SOURCED_CATEGORIES:
        body = _truncate(_terminated(str(exc)))
    elif category == "upstream":
        body = _terminated(_upstream_message(source))
    elif category == "upstream_blocked":
        body = _terminated(_upstream_blocked_message(source))
    elif category == "source_refused":
        # Label and status only: the exception text is the host's own response.
        body = f"Źródło {source} jest niedostępne: odrzuciło zapytanie tego serwera{_status_suffix(exc)}."
    else:
        body = _terminated(_INTERNAL_MESSAGE)
    # After the cut, so truncation can never remove it; before the guidance, so every message
    # still ends with its category's closing sentence.
    if source is not None and category in ("unavailable", "source_address", "source_refused", "upstream_blocked"):
        body = f"{body} {_OTHER_SOURCES_UNAFFECTED}"
    return f"{body} {_CATEGORY_GUIDANCE[category]}".strip()


def handle_tool_errors(func: Callable[P, Awaitable[R]]) -> Callable[P, Awaitable[R]]:  # noqa: UP047
    """Log tool failures and re-raise them as a sanitized `ToolExecutionError`."""

    @functools.wraps(func)
    async def wrapper(*args: P.args, **kwargs: P.kwargs) -> R:
        # One id per tool call. The decorator wraps all 13 tools and behaves
        # identically on STDIO and Streamable HTTP, so this is the single
        # place both transports need.
        request_id_var.set(uuid4().hex[:8])
        try:
            return await func(*args, **kwargs)
        except Exception as exc:
            category = _classify_error(exc)
            if category in _REDACTED_DETAIL_CATEGORIES:
                logger.error(
                    "Tool %s failed [%s]%s%s%s",
                    func.__name__,
                    category,
                    _source_suffix(exc),
                    _status_suffix(exc),
                    _support_id_suffix(exc),
                )
                logger.debug("Tool %s failure detail [%s]: %s", func.__name__, category, exc)
            else:
                logger.error(
                    "Tool %s failed [%s]%s: %s",
                    func.__name__,
                    category,
                    _source_suffix(exc),
                    exc,
                    exc_info=category == "internal",
                )
                # The message above is project-authored; what it was raised from
                # need not be (an httpx transport error quotes hosts and errno
                # text), so the cause gets the same ERROR/DEBUG split as the
                # redacted categories' detail (#61).
                if exc.__cause__ is not None:
                    logger.debug("Tool %s failure cause [%s]: %r", func.__name__, category, exc.__cause__)
            raise ToolExecutionError(_public_message(exc, category)) from exc

    return wrapper
