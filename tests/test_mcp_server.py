"""Tests for the Rechtsprechung official MCP v2 server."""

from __future__ import annotations

import json
import os
from unittest import mock

import httpx
import pytest
from opensearchpy.exceptions import NotFoundError

from rechtssprechung_mcp import server
from rechtssprechung_mcp.config import Settings


def _extract_data(tool_result) -> dict:
    if getattr(tool_result, "structured_content", None) is not None:
        return tool_result.structured_content
    content_blocks = getattr(tool_result, "content", tool_result)
    if isinstance(content_blocks, list) and content_blocks:
        first = content_blocks[0]
        return json.loads(getattr(first, "text", str(first)))
    raise AssertionError(f"Could not extract JSON dict from {tool_result}")


def test_helper_functions() -> None:
    assert server.compact_az("IX ZB 72/08") == "ixzb7208"
    assert server.split_court_prefix("BGH IX ZB 72/08") == ("BGH", "IX ZB 72/08")
    assert server.split_court_prefix("IX ZB 72/08") == ("", "IX ZB 72/08")
    assert server.format_date("20250304") == "2025-03-04"
    assert server.clamp_limit(0) == 1
    assert server.clamp_limit(999) == server.MAX_LIMIT

    # Date normalization
    assert server.normalize_date_bound("2024", is_end=False) == "20240101"
    assert server.normalize_date_bound("2024", is_end=True) == "20241231"
    assert server.normalize_date_bound("2024-02", is_end=True) == "20240229"
    assert server.normalize_date_bound("2025-06-15", is_end=False) == "20250615"
    assert server.normalize_date_bound("20250615", is_end=True) == "20250615"
    with pytest.raises(ValueError):
        server.normalize_date_bound("2025-13-01")


def test_settings_accepts_port_and_legacy_mcp_port() -> None:
    with mock.patch.dict(os.environ, {"MCP_PORT": "9123", "MCP_DEBUG": "true"}, clear=False):
        os.environ.pop("PORT", None)
        os.environ.pop("DEBUG", None)
        cfg = Settings(_env_file=None)
        assert cfg.port == 9123
        assert cfg.debug is True

    with mock.patch.dict(os.environ, {"PORT": "9456", "MCP_PORT": "9123"}, clear=False):
        cfg = Settings(_env_file=None)
        assert cfg.port == 9456

    # Explicit Python override still works with populate_by_name=True
    cfg_override = Settings(_env_file=None, port=9999)
    assert cfg_override.port == 9999


@pytest.mark.asyncio
async def test_server_metadata_annotations_and_resource() -> None:
    fake_client = mock.MagicMock()
    fake_client.search.return_value = {
        "hits": {"total": {"value": 83913}, "hits": []},
        "aggregations": {
            "earliest_date": {"value_as_string": "20100104"},
            "latest_date": {"value_as_string": "20260815"},
            "courts": {
                "buckets": [
                    {"key": "BGH", "doc_count": 35000},
                    {"key": "BFH", "doc_count": 12000},
                ]
            },
        },
    }

    mcp = server.create_server(client=fake_client)
    assert mcp.title == "Rechtsprechung MCP"
    assert mcp.description and "OpenSearch" in mcp.description
    assert mcp.instructions and "NOT decompounded" in mcp.instructions

    tools = await mcp.list_tools()
    assert {t.name for t in tools} == {
        "search_by_aktenzeichen",
        "search_decisions",
        "get_decision_by_doknr",
        "get_corpus_info",
    }
    for tool in tools:
        assert tool.annotations is not None
        assert tool.annotations.read_only_hint is True

    resources = await mcp.list_resources()
    assert any(str(r.uri) == "decisions://corpus" for r in resources)
    corpus_res = await mcp.read_resource("decisions://corpus")
    corpus_data = json.loads(corpus_res[0].content)
    assert corpus_data["total_decisions"] == 83913
    assert corpus_data["courts"]["BGH"] == 35000


@pytest.mark.asyncio
async def test_search_decisions_filters_projection_and_sorting() -> None:
    captured: dict = {}

    def fake_search(*, index, body):
        captured["index"] = index
        captured["body"] = body
        return {
            "hits": {
                "total": {"value": 42},
                "hits": [
                    {
                        "_id": "KORE1",
                        "_score": 5.5,
                        "_source": {
                            "title": "Schadensersatz Urteil",
                            "az": ["VI ZR 10/24"],
                            "gericht": "BGH",
                            "spruchkoerper": "6. Zivilsenat",
                            "normen": "§ 823 BGB",
                            "doknr": "KORE1",
                            "ecli": "ECLI:DE:BGH:2024:KORE1",
                            "datum": "20240510",
                        },
                        "highlight": {"full_text": ["<em>Schadensersatz</em> wegen Verletzung"]},
                    }
                ],
            }
        }

    fake_client = mock.MagicMock()
    fake_client.search.side_effect = fake_search
    mcp = server.create_server(client=fake_client)

    parsed = _extract_data(
        await mcp.call_tool(
            "search_decisions",
            {
                "query": "Schadensersatz",
                "gericht": "BGH",
                "norm": "§ 823 BGB",
                "date_from": "2024-01-01",
                "date_to": "2024",
                "sort_by": "date_desc",
                "limit": 50,
            },
        )
    )

    body = captured["body"]
    assert body["size"] == server.MAX_LIMIT
    assert "full_text" not in body["_source"]
    assert body["sort"] == [{"datum": {"order": "desc", "missing": "_last"}}]
    filters = body["query"]["bool"]["filter"]
    assert {"prefix": {"gericht.folded": {"value": "bgh"}}} in filters
    assert {"range": {"datum": {"gte": "20240101", "lte": "20241231"}}} in filters

    assert parsed["total_hits"] == 42
    assert parsed["returned"] == 1
    assert parsed["results"][0]["date"] == "2024-05-10"
    assert "jb-KORE1" in parsed["results"][0]["url"]


@pytest.mark.asyncio
async def test_search_decisions_validation_and_filter_only_browse() -> None:
    captured: dict = {}

    def fake_search(*, index, body):
        captured["body"] = body
        return {"hits": {"total": {"value": 0}, "hits": []}}

    fake_client = mock.MagicMock()
    fake_client.search.side_effect = fake_search
    mcp = server.create_server(client=fake_client)

    assert "Please provide" in _extract_data(await mcp.call_tool("search_decisions", {}))["error"]
    assert (
        "Invalid sort_by"
        in _extract_data(await mcp.call_tool("search_decisions", {"query": "test", "sort_by": "random"}))["error"]
    )
    assert (
        "Invalid date range"
        in _extract_data(
            await mcp.call_tool("search_decisions", {"query": "test", "date_from": "2025", "date_to": "2024"})
        )["error"]
    )

    res = _extract_data(await mcp.call_tool("search_decisions", {"gericht": "BVerfG", "date_from": "2025"}))
    assert res["total_hits"] == 0
    assert res["results"] == []
    assert res["message"] == "No results found."
    assert "must" not in captured["body"]["query"]["bool"]
    assert captured["body"]["sort"] == [{"datum": {"order": "desc", "missing": "_last"}}]


@pytest.mark.asyncio
async def test_search_by_aktenzeichen_ecli_and_fallback() -> None:
    calls = []

    def fake_search(*, index, body):
        calls.append(body)
        if len(calls) == 1:
            return {"hits": {"total": {"value": 0}, "hits": []}}
        return {
            "hits": {
                "total": {"value": 1},
                "hits": [
                    {
                        "_id": "D1",
                        "_score": 2.0,
                        "_source": {
                            "title": "Fallback",
                            "az": ["IX ZB 72/08"],
                            "gericht": "BGH",
                            "doknr": "D1",
                            "datum": "20100114",
                        },
                    }
                ],
            }
        }

    fake_client = mock.MagicMock()
    fake_client.search.side_effect = fake_search
    mcp = server.create_server(client=fake_client)

    parsed = _extract_data(await mcp.call_tool("search_by_aktenzeichen", {"aktenzeichen": "BGH IX ZB 73/08"}))
    assert len(calls) == 2
    assert "similar Aktenzeichen" in parsed["results"][0]["match"]

    # ECLI path
    ecli_calls = []

    def fake_ecli_search(*, index, body):
        ecli_calls.append(body)
        return {
            "hits": {
                "total": {"value": 1},
                "hits": [
                    {
                        "_id": "D1",
                        "_score": 1.0,
                        "_source": {"doknr": "D1", "ecli": "ECLI:DE:BGH:2010:D1", "datum": "20100114"},
                    }
                ],
            }
        }

    fake_client.search.side_effect = fake_ecli_search
    parsed_ecli = _extract_data(
        await mcp.call_tool("search_by_aktenzeichen", {"aktenzeichen": "ECLI:DE:BGH:2010:D1"})
    )
    assert ecli_calls[0]["query"] == {"term": {"ecli.folded": "ecli:de:bgh:2010:d1"}}
    assert parsed_ecli["results"][0]["doknr"] == "D1"


@pytest.mark.asyncio
async def test_get_decision_by_doknr_deduplicated_paginated_and_sections() -> None:
    fake_client = mock.MagicMock()
    long_text = "A" * 1000
    fake_client.get.return_value = {
        "found": True,
        "_source": {
            "doknr": "KARE123",
            "ecli": "ECLI:DE:BGH:2025:KARE123",
            "title": "Test",
            "gericht": "BGH",
            "spruchkoerper": "1. Senat",
            "datum": "20250110",
            "az": ["I ZR 1/25"],
            "normen": "§ 1 BGB",
            "leitsatz": "Leitsatz Text",
            "tenor": "Tenor Text",
            "gruende": "Gruende Text",
            "full_text": long_text,
        },
    }

    mcp = server.create_server(client=fake_client)

    # Strips jb- prefix and deduplicates section fields out of top-level payload
    parsed = _extract_data(
        await mcp.call_tool("get_decision_by_doknr", {"doknr": "jb-KARE123", "offset": 0, "max_chars": 400})
    )
    fake_client.get.assert_called_with(index=server.INDEX_NAME, id="KARE123")
    assert "gruende" not in parsed
    assert "tenor" not in parsed
    assert parsed["available_sections"] == ["leitsatz", "tenor", "gruende"]
    assert len(parsed["full_text"]) == 400
    assert parsed["truncated"] is True
    assert parsed["next_offset"] == 400

    # Section-only retrieval
    parsed_sec = _extract_data(
        await mcp.call_tool("get_decision_by_doknr", {"doknr": "KARE123", "sections": "leitsatz,tenor"})
    )
    assert "full_text" not in parsed_sec
    assert parsed_sec["sections"] == {"leitsatz": "Leitsatz Text", "tenor": "Tenor Text"}

    # Invalid section name rejected cleanly as structured JSON error
    err = _extract_data(await mcp.call_tool("get_decision_by_doknr", {"doknr": "KARE123", "sections": "bogus"}))
    assert "Unknown section" in err["error"]


@pytest.mark.asyncio
async def test_get_decision_by_doknr_not_found() -> None:
    fake_client = mock.MagicMock()
    fake_client.get.side_effect = NotFoundError(404, "not_found", {})
    fake_client.search.return_value = {"hits": {"hits": []}}

    mcp = server.create_server(client=fake_client)
    res = _extract_data(await mcp.call_tool("get_decision_by_doknr", {"doknr": "MISSING"}))
    assert "No decision found" in res["error"]


@pytest.mark.asyncio
async def test_get_corpus_info() -> None:
    fake_client = mock.MagicMock()
    fake_client.search.return_value = {
        "hits": {"total": {"value": 83913}, "hits": []},
        "aggregations": {
            "earliest_date": {"value_as_string": "20100104"},
            "latest_date": {"value_as_string": "20260815"},
            "courts": {
                "buckets": [
                    {"key": "BGH", "doc_count": 35000},
                    {"key": "BFH", "doc_count": 12000},
                ]
            },
        },
    }

    mcp = server.create_server(client=fake_client)
    parsed = _extract_data(await mcp.call_tool("get_corpus_info", {}))
    assert parsed["total_decisions"] == 83913
    assert parsed["earliest_date"] == "2010-01-04"
    assert parsed["latest_date"] == "2026-08-15"
    assert parsed["courts"]["BGH"] == 35000


@pytest.mark.asyncio
async def test_http_health_and_mcp_endpoint() -> None:
    fake_client = mock.MagicMock()
    fake_client.count.return_value = {"count": 83913}

    http_app = server.create_app(client=fake_client, cfg=Settings(_env_file=None))
    transport = httpx.ASGITransport(app=http_app)

    async with http_app.router.lifespan_context(http_app):
        async with httpx.AsyncClient(transport=transport, base_url="http://127.0.0.1") as client:
            resp = await client.get("/health")
            assert resp.status_code == 200
            data = resp.json()
            assert data["status"] == "ok"
            assert data["server"] == "rechtssprechung-mcp"
            assert data["ready"] is True
            assert data["total_decisions"] == 83913

            init_resp = await client.post(
                "/mcp",
                headers={
                    "Content-Type": "application/json",
                    "Accept": "application/json, text/event-stream",
                },
                json={
                    "jsonrpc": "2.0",
                    "id": 1,
                    "method": "initialize",
                    "params": {
                        "protocolVersion": "2025-03-26",
                        "capabilities": {},
                        "clientInfo": {"name": "pytest", "version": "1.0"},
                    },
                },
            )
            assert init_resp.status_code == 200
            assert "rechtssprechung-mcp" in init_resp.text

            # Degraded health when OpenSearch fails
            fake_client.count.side_effect = RuntimeError("connection refused")
            bad_resp = await client.get("/health")
            assert bad_resp.status_code == 503
            bad_data = bad_resp.json()
            assert bad_data["status"] == "degraded"
            assert bad_data["ready"] is False
