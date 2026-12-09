"""End-to-end integration tests for upstream WAF block handling over the MCP protocol."""

from __future__ import annotations

import json
import logging
from pathlib import Path
from typing import Any

import httpx
import pytest
import respx
from mcp import Client

from law_scrapper_mcp import server as server_module
from mcp_helpers import parse_tool_result

pytestmark = [pytest.mark.asyncio, pytest.mark.integration]

FIXTURES_DIR = Path(__file__).resolve().parents[1] / "fixtures"
WAF_HTML = (FIXTURES_DIR / "waf_rejected.html").read_text(encoding="utf-8")
ACT_DETAIL_1692 = {
    **json.loads((FIXTURES_DIR / "act_detail.json").read_text(encoding="utf-8")),
    "ELI": "DU/2024/1692",
    "pos": 1692,
    "textPDF": "/eli/acts/DU/2024/1692/text.pdf",
    "textHTML": "/eli/acts/DU/2024/1692/text.html",
}
ACT_STRUCTURE = json.loads((FIXTURES_DIR / "act_structure.json").read_text(encoding="utf-8"))

SEARCH_URL = "https://api.sejm.gov.pl/eli/acts/search"
ACT_DETAIL_URL = "https://api.sejm.gov.pl/eli/acts/DU/2024/1692"
ACT_STRUCT_URL = f"{ACT_DETAIL_URL}/struct"
SUPPORT_ID = "1234567890123456789"


def _error_text(result: Any) -> str:
    """Assert an MCP error result and return its text blocks joined."""
    assert result.is_error is True
    assert result.structured_content is None
    return "\n".join(getattr(block, "text", str(block)) for block in result.content)


async def test_waf_blocked_search_cools_down_without_blocking_single_act_details() -> None:
    """A WAF block on `acts/search` does not retry, cools down, and leaves `get_act_details` working."""
    with respx.mock(assert_all_called=False, assert_all_mocked=True) as router:
        search_route = router.get(SEARCH_URL).mock(
            return_value=httpx.Response(200, text=WAF_HTML, headers={"content-type": "text/html"})
        )
        detail_route = router.get(ACT_DETAIL_URL).mock(return_value=httpx.Response(200, json=ACT_DETAIL_1692))
        struct_route = router.get(ACT_STRUCT_URL).mock(return_value=httpx.Response(200, json=ACT_STRUCTURE))

        async with Client(server_module.app) as client:
            first_result = await client.call_tool("search_legal_acts", {"publisher": "DU", "year": 2026})
            first_text = _error_text(first_result)
            assert "WAF" in first_text
            assert "get_act_details" in first_text
            assert "Expecting value" not in first_text
            assert "Request Rejected" not in first_text
            assert SUPPORT_ID not in first_text
            assert search_route.call_count == 1

            second_result = await client.call_tool("search_legal_acts", {"publisher": "DU", "year": 2026})
            second_text = _error_text(second_result)
            assert "WAF" in second_text
            assert "get_act_details" in second_text
            assert SUPPORT_ID not in second_text
            assert search_route.call_count == 1

            detail_result = await client.call_tool("get_act_details", {"eli": "DU/2024/1692"})
            payload = parse_tool_result(detail_result)
            assert payload["data"]["eli"] == "DU/2024/1692"
            assert "hints" in payload
            assert detail_route.call_count == 1
            assert struct_route.call_count == 1
            assert server_module._health_state.snapshot() == {"circuit_state": "closed", "failure_count": 0}


async def test_waf_support_id_is_logged_server_side_and_never_exposed_to_mcp_client(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Server logs record `support_id=...` for operators while MCP error text omits it."""
    with respx.mock(assert_all_called=False, assert_all_mocked=True) as router:
        router.get(SEARCH_URL).mock(
            return_value=httpx.Response(200, text=WAF_HTML, headers={"content-type": "text/html"})
        )

        with caplog.at_level(logging.WARNING, logger="law_scrapper_mcp"):
            async with Client(server_module.app) as client:
                result = await client.call_tool("search_legal_acts", {"publisher": "DU", "year": 2026})

    error_text = _error_text(result)
    assert SUPPORT_ID not in error_text
    assert "Request Rejected" not in error_text

    tool_error_records = [
        record
        for record in caplog.records
        if record.levelno == logging.ERROR and record.name == "law_scrapper_mcp.tools.error_handling"
    ]
    assert len(tool_error_records) == 1
    assert f"support_id={SUPPORT_ID}" in tool_error_records[0].getMessage()
    assert "Request Rejected" not in tool_error_records[0].getMessage()
    assert not tool_error_records[0].exc_info
