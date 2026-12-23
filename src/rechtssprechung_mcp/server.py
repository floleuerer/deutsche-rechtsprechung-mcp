"""Official MCP v2 server exposing German court decisions from OpenSearch."""

from __future__ import annotations

import calendar
import json
import logging
import re
from contextlib import asynccontextmanager
from typing import Annotated, Any, AsyncIterator

from mcp.server.mcpserver import MCPServer
from mcp.types import ToolAnnotations
from opensearchpy import OpenSearch
from opensearchpy.exceptions import NotFoundError
from pydantic import Field
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import JSONResponse

from rechtssprechung_mcp.config import Settings, settings as default_settings

logger = logging.getLogger(__name__)

READ_ONLY_ANNOTATIONS = ToolAnnotations(read_only_hint=True)

INDEX_NAME = "court-decisions"
MAX_LIMIT = 50
DEFAULT_MAX_CHARS = 80000

# Only fetch metadata fields during search; snippets come from OpenSearch highlights
# so we do not pull 20-260 KB of full_text per hit out of the 384m JVM heap.
SEARCH_SOURCE_FIELDS = [
    "title",
    "az",
    "gericht",
    "spruchkoerper",
    "normen",
    "doknr",
    "ecli",
    "datum",
    "leitsatz",
    "doktyp",
    "url",
]

SECTION_FIELDS = (
    "leitsatz",
    "sonstosatz",
    "tenor",
    "tatbestand",
    "entscheidungsgruende",
    "gruende",
    "abwmeinung",
    "sonstlt",
)

# Court abbreviations that users tend to put in front of a case number
# ('BGH IX ZB 72/08'). They are not part of the 'az' field and are turned
# into a filter on 'gericht' instead.
COURT_ABBREVIATIONS = ("BGH", "BFH", "BVerwG", "BPatG", "BAG", "BSG", "BVerfG")

SERVER_DESCRIPTION = (
    "Official German federal court decisions (Rechtsprechung im Internet: BVerfG, BGH, "
    "BVerwG, BFH, BAG, BSG, BPatG since 2010) backed by OpenSearch, with full-text search, "
    "fault-tolerant Aktenzeichen/ECLI lookup, and paginated decision retrieval."
)

# Guidance handed to the client LLM alongside the tool list. The compounding
# note lives here as well as in the search_decisions docstring because it
# affects how a whole research task should be planned, not just one call.
SERVER_INSTRUCTIONS = """\
Full-text search over German court decisions (Rechtsprechung im Internet:
BVerfG, BGH, BVerwG, BFH, BAG, BSG, BPatG since 2010).

IMPORTANT - the corpus is NOT decompounded. German legal writing forms long
compound nouns, and each one is indexed as a single token. 'Schadensersatz'
and 'Schadensersatzanspruch' are unrelated terms to this index: matching one
does not match the other. Inflection and umlauts ARE handled, so word forms
do not need to be varied by hand.

Because of this, a single query systematically under-retrieves. Treat text
search as an iterative task: issue several search_decisions calls covering
the compound and the base-word phrasings of the same concept, then merge the
results yourself. Use the gericht, norm, date_from, date_to, and sort_by
filters to narrow results precisely. See the search_decisions docstring for
the concrete procedure.
"""


def clamp_limit(limit: int, default: int = 10) -> int:
    try:
        val = int(limit)
    except (TypeError, ValueError):
        return default
    return max(1, min(MAX_LIMIT, val))


def compact_az(value: str) -> str:
    """Normalize a case number the way the 'az.compact' field does.

    'IX ZB 72/08', 'ix zb 72/08' and 'IXZB72/08' all become 'ixzb7208'.
    """
    return re.sub(r"[^0-9a-zA-Z]", "", value).lower()


def split_court_prefix(aktenzeichen: str) -> tuple[str, str]:
    """Split a leading court abbreviation off a case number.

    'BGH IX ZB 72/08' -> ('BGH', 'IX ZB 72/08'), 'IX ZB 72/08' -> ('', 'IX ZB 72/08').
    """
    text = aktenzeichen.strip()
    match = re.match(r"^([A-Za-z]+)[\s,:;.-]+(.+)$", text)
    if match:
        for court in COURT_ABBREVIATIONS:
            if match.group(1).lower() == court.lower():
                return court, match.group(2).strip()
    return "", text


def format_date(raw_date: Any) -> str:
    """Format OpenSearch basic_date ('20100114') as ISO '2010-01-14'."""
    if not raw_date:
        return "N/A"
    s = str(raw_date).strip()
    if len(s) == 8 and s.isdigit():
        return f"{s[:4]}-{s[4:6]}-{s[6:8]}"
    return s


def normalize_date_bound(value: str, is_end: bool = False) -> str | None:
    """Parse YYYY, YYYY-MM, YYYY-MM-DD, or YYYYMMDD into OpenSearch basic_date (YYYYMMDD).

    Raises ValueError on malformed dates.
    """
    text = (value or "").strip()
    if not text:
        return None

    m = re.fullmatch(r"(\d{4})(?:-?(\d{2})(?:-?(\d{2}))?)?", text)
    if not m:
        raise ValueError(
            f"Invalid date {value!r}. Expected YYYY, YYYY-MM, YYYY-MM-DD, or YYYYMMDD."
        )

    year = int(m.group(1))
    month = int(m.group(2)) if m.group(2) else (12 if is_end else 1)
    if not 1 <= month <= 12:
        raise ValueError(f"Invalid month in date {value!r}.")

    max_day = calendar.monthrange(year, month)[1]
    day = int(m.group(3)) if m.group(3) else (max_day if is_end else 1)
    if not 1 <= day <= max_day:
        raise ValueError(f"Invalid day in date {value!r}.")

    return f"{year:04d}{month:02d}{day:02d}"


def decision_url(source: dict[str, Any]) -> str:
    """Return the official Rechtsprechung-im-Internet URL for a decision."""
    url = (source.get("url") or "").strip()
    if url:
        if url.startswith("http://www.rechtsprechung-im-internet.de/"):
            return "https://" + url[len("http://") :]
        return url
    doknr = (source.get("doknr") or "").strip()
    if doknr:
        return (
            "https://www.rechtsprechung-im-internet.de/jportal/"
            f"?quelle=jlink&docid=jb-{doknr}&psml=bsjrsprod.psml&max=true"
        )
    return ""


def _total_hits_value(response: dict[str, Any]) -> int:
    total = response.get("hits", {}).get("total", 0)
    if isinstance(total, dict):
        return int(total.get("value", 0))
    return int(total or 0)


def format_hits(hits: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Turn OpenSearch hits into the compact result structure the tools return."""
    results_list: list[dict[str, Any]] = []
    for hit in hits:
        source = hit.get("_source", {})

        # 'az' is indexed as a list (a decision can carry several case numbers)
        az = source.get("az") or "N/A"
        if isinstance(az, list):
            az = ", ".join(az) if az else "N/A"

        highlight = hit.get("highlight") or {}
        if highlight.get("leitsatz") or highlight.get("full_text"):
            parts = highlight.get("leitsatz", []) + highlight.get("full_text", [])
            snippet = "... " + " ... ".join(parts) + " ..."
        elif source.get("leitsatz"):
            leitsatz = source["leitsatz"]
            snippet = leitsatz[:300] + ("..." if len(leitsatz) > 300 else "")
        elif source.get("full_text"):
            snippet = source["full_text"][:250] + "..."
        else:
            snippet = ""

        title = (source.get("title") or "").strip()
        if not title:
            gericht = (source.get("gericht") or "").strip()
            date_str = format_date(source.get("datum"))
            title = f"{gericht} {date_str} ({az})".strip()

        results_list.append(
            {
                "title": title,
                "az": az,
                "gericht": source.get("gericht") or "N/A",
                "spruchkoerper": source.get("spruchkoerper") or "",
                "normen": source.get("normen") or "N/A",
                "doknr": source.get("doknr") or hit.get("_id", "N/A"),
                "ecli": source.get("ecli") or "",
                "date": format_date(source.get("datum")),
                "score": hit.get("_score"),
                "snippet": snippet,
                "url": decision_url(source),
            }
        )
    return results_list


def _default_highlight() -> dict[str, Any]:
    return {
        "fields": {
            "leitsatz": {"fragment_size": 250, "number_of_fragments": 2},
            "full_text": {
                "fragment_size": 250,
                "number_of_fragments": 3,
                "no_match_size": 250,
            },
        }
    }


def _court_filter_clause(court: str) -> dict[str, Any] | None:
    cleaned = (court or "").strip()
    if not cleaned:
        return None
    # 'gericht' is stored as '<type> <city>' (e.g. 'BPatG München'),
    # so a prefix match resolves both 'BPatG' and 'BPatG München'.
    return {"prefix": {"gericht.folded": {"value": cleaned.lower()}}}


def _create_opensearch_client(cfg: Settings) -> OpenSearch:
    return OpenSearch(
        hosts=[{"host": cfg.opensearch_host, "port": cfg.opensearch_port, "scheme": "https"}],
        http_compress=True,
        http_auth=(cfg.opensearch_user, cfg.opensearch_password),
        use_ssl=True,
        verify_certs=False,
        ssl_assert_hostname=False,
        ssl_show_warn=False,
        timeout=30,
        max_retries=2,
        retry_on_timeout=True,
        maxsize=16,
    )


def _fetch_decision_source(client: Any, index_name: str, identifier: str) -> dict[str, Any] | None:
    """Fetch a decision's _source by DokNr (O(1) get), jb-DokNr, or ECLI."""
    cleaned = identifier.strip()
    if not cleaned:
        return None

    if cleaned.upper().startswith("ECLI:"):
        response = client.search(
            index=index_name,
            body={"size": 1, "query": {"term": {"ecli.folded": cleaned.lower()}}},
        )
        hits = response["hits"]["hits"]
        return hits[0]["_source"] if hits else None

    doknr = cleaned[3:] if cleaned.startswith("jb-") else cleaned

    # Fast O(1) lookup by document _id (ingest.py sets _id = doknr).
    try:
        doc = client.get(index=index_name, id=doknr)
        if doc.get("found"):
            return doc["_source"]
    except NotFoundError:
        pass

    # Fallback to term query on doknr field (e.g., if _id differed in legacy data).
    response = client.search(
        index=index_name,
        body={"size": 1, "query": {"term": {"doknr": doknr}}},
    )
    hits = response["hits"]["hits"]
    return hits[0]["_source"] if hits else None


def create_server(
    client: Any | None = None,
    cfg: Settings | None = None,
) -> MCPServer:
    """Create and configure the Rechtsprechung MCPServer."""
    cfg = cfg or default_settings
    index_name = cfg.index_name
    owns_client = client is None
    client_holder: list[Any | None] = [client]

    def get_client() -> Any:
        if client_holder[0] is None:
            client_holder[0] = _create_opensearch_client(cfg)
        return client_holder[0]

    def client_search(search_body: dict[str, Any]) -> dict[str, Any]:
        return get_client().search(index=index_name, body=search_body)

    def fetch_corpus_info() -> dict[str, Any]:
        search_body = {
            "size": 0,
            "aggs": {
                "earliest_date": {"min": {"field": "datum"}},
                "latest_date": {"max": {"field": "datum"}},
                "courts": {"terms": {"field": "gericht", "size": 50}},
            },
        }
        response = client_search(search_body)
        aggs = response.get("aggregations", {})
        courts = {
            bucket["key"]: bucket["doc_count"]
            for bucket in aggs.get("courts", {}).get("buckets", [])
        }
        return {
            "index": index_name,
            "total_decisions": _total_hits_value(response),
            "earliest_date": format_date(aggs.get("earliest_date", {}).get("value_as_string")),
            "latest_date": format_date(aggs.get("latest_date", {}).get("value_as_string")),
            "courts": courts,
        }

    @asynccontextmanager
    async def lifespan(_app: MCPServer) -> AsyncIterator[None]:
        try:
            yield
        finally:
            if owns_client and client_holder[0] is not None:
                close_fn = getattr(client_holder[0], "close", None)
                if callable(close_fn):
                    close_fn()
                client_holder[0] = None

    mcp = MCPServer(
        "rechtssprechung-mcp",
        title="Rechtsprechung MCP",
        description=SERVER_DESCRIPTION,
        instructions=SERVER_INSTRUCTIONS,
        debug=cfg.debug,
        lifespan=lifespan,
    )

    @mcp.custom_route("/health", methods=["GET"])
    async def health_check(_request: Request) -> JSONResponse:
        """Health check endpoint verifying OpenSearch connectivity and index count."""
        try:
            response = get_client().count(index=index_name)
            return JSONResponse(
                {
                    "status": "ok",
                    "server": "rechtssprechung-mcp",
                    "ready": True,
                    "index": index_name,
                    "total_decisions": int(response.get("count", 0)),
                },
                status_code=200,
            )
        except Exception as exc:
            return JSONResponse(
                {
                    "status": "degraded",
                    "server": "rechtssprechung-mcp",
                    "ready": False,
                    "index": index_name,
                    "error": str(exc),
                },
                status_code=503,
            )

    @mcp.resource("decisions://corpus")
    def resource_corpus_info() -> str:
        """Summary statistics about the indexed German court decision corpus."""
        return json.dumps(fetch_corpus_info(), ensure_ascii=False, indent=2)

    @mcp.tool(annotations=READ_ONLY_ANNOTATIONS)
    def search_by_aktenzeichen(
        aktenzeichen: Annotated[
            str,
            Field(description="Case number (e.g. 'IX ZB 72/08', 'BGH IX ZB 72/08') or ECLI."),
        ],
        gericht: Annotated[
            str,
            Field(description="Optional court filter, e.g. 'BGH', 'BFH', 'BPatG'."),
        ] = "",
        limit: Annotated[
            int,
            Field(ge=1, le=MAX_LIMIT, description="Number of results to return (1-50, default 10)."),
        ] = 10,
    ) -> dict[str, Any]:
        """Find German court decisions by their case number (Aktenzeichen) or ECLI.

        The lookup is fault tolerant: upper/lower case, additional or missing
        spaces and punctuation are ignored, so 'ixzb 72/08' also finds
        'IX ZB 72/08'. A leading court abbreviation ('BGH IX ZB 72/08') is
        detected automatically and used as a filter. Exact matches rank highest,
        followed by decisions whose case number starts with the given one.
        If an ECLI (starting with 'ECLI:') is passed, it is matched directly.

        If nothing matches exactly, near misses and decisions merely mentioning
        the case number are returned instead, marked with a 'match' field.
        """
        raw = (aktenzeichen or "").strip()
        safe_limit = clamp_limit(limit)

        if not raw:
            return {"error": "Please provide a case number (Aktenzeichen), e.g. 'IX ZB 72/08'."}

        # Direct ECLI lookup if the caller passed an ECLI string
        if raw.upper().startswith("ECLI:"):
            search_body = {
                "size": safe_limit,
                "_source": SEARCH_SOURCE_FIELDS,
                "query": {"term": {"ecli.folded": raw.lower()}},
                "highlight": _default_highlight(),
            }
            try:
                response = client_search(search_body)
                results_list = format_hits(response["hits"]["hits"])
                if not results_list:
                    return {
                        "total_hits": 0,
                        "returned": 0,
                        "results": [],
                        "message": f"No decision found with ECLI: {raw}",
                    }
                return {
                    "total_hits": _total_hits_value(response),
                    "returned": len(results_list),
                    "results": results_list,
                }
            except Exception as exc:
                logger.exception("Error searching OpenSearch by ECLI")
                return {"error": f"Error searching OpenSearch: {exc}"}

        detected_court, az_query = split_court_prefix(raw)
        court = (gericht or "").strip() or detected_court
        compact = compact_az(az_query)

        if not compact:
            return {"error": "Please provide a case number (Aktenzeichen), e.g. 'IX ZB 72/08'."}

        court_filter = []
        clause = _court_filter_clause(court)
        if clause:
            court_filter.append(clause)

        def az_query_body(should: list[dict[str, Any]]) -> dict[str, Any]:
            return {
                "size": safe_limit,
                "_source": SEARCH_SOURCE_FIELDS,
                "query": {
                    "bool": {
                        "should": should,
                        "minimum_should_match": 1,
                        "filter": court_filter,
                    }
                },
                "highlight": _default_highlight(),
            }

        # Tried in order; the first stage with results wins, so weaker matches
        # never displace real ones and are labelled for what they are.
        stages: list[tuple[dict[str, Any], str | None]] = [
            (
                az_query_body(
                    [
                        # Exact match, ignoring case/spacing/punctuation
                        {"term": {"az.compact": {"value": compact, "boost": 10}}},
                        # Case number with an addition, e.g. 'B 5 RS 3/14' -> 'B 5 RS 3/14 R'
                        {"prefix": {"az.compact": {"value": compact, "boost": 3}}},
                        # All parts present, order independent
                        {"match": {"az": {"query": az_query, "operator": "and"}}},
                    ]
                ),
                None,
            ),
            # Typos: one edit per part, first character must hold.
            (
                az_query_body(
                    [
                        {
                            "match": {
                                "az": {
                                    "query": az_query,
                                    "operator": "and",
                                    "fuzziness": "AUTO",
                                    "prefix_length": 1,
                                }
                            }
                        },
                    ]
                ),
                "similar Aktenzeichen - NOT an exact match, verify before citing",
            ),
            # Not a decision's own case number, but mentioned in its text
            # (cited decision, lower instance).
            (
                {
                    "size": safe_limit,
                    "_source": SEARCH_SOURCE_FIELDS,
                    "query": {
                        "bool": {
                            "must": [{"match_phrase": {"full_text": az_query}}],
                            "filter": court_filter,
                        }
                    },
                    "highlight": {
                        "fields": {
                            "full_text": {"fragment_size": 250, "number_of_fragments": 3}
                        }
                    },
                },
                "only mentioned in the full text, not the decision's own Aktenzeichen",
            ),
        ]

        try:
            for search_body, note in stages:
                response = client_search(search_body)
                results_list = format_hits(response["hits"]["hits"])
                if not results_list:
                    continue
                if note:
                    for result in results_list:
                        result["match"] = note
                return {
                    "total_hits": _total_hits_value(response),
                    "returned": len(results_list),
                    "results": results_list,
                }

            return {
                "total_hits": 0,
                "returned": 0,
                "results": [],
                "message": f"No decision found with Aktenzeichen: {aktenzeichen}",
            }

        except Exception as exc:
            logger.exception("Error searching OpenSearch by Aktenzeichen")
            return {"error": f"Error searching OpenSearch: {exc}"}

    @mcp.tool(annotations=READ_ONLY_ANNOTATIONS)
    def search_decisions(
        query: Annotated[
            str,
            Field(
                description=(
                    "One phrasing of the concept, e.g. 'Insolvenzverfahren'. Optional "
                    "if structured filters (gericht, norm, date_from/date_to) are given."
                )
            ),
        ] = "",
        gericht: Annotated[
            str,
            Field(
                description=(
                    "Optional court filter, e.g. 'BGH', 'BVerfG', 'BAG', 'BFH', "
                    "'BVerwG', 'BSG', 'BPatG'."
                )
            ),
        ] = "",
        norm: Annotated[
            str,
            Field(
                description=(
                    "Optional statutory provision filter matched against indexed norms, "
                    "e.g. '§ 823 BGB' or 'Art. 14 GG'."
                )
            ),
        ] = "",
        date_from: Annotated[
            str,
            Field(description="Optional lower decision date bound (YYYY, YYYY-MM, YYYY-MM-DD, or YYYYMMDD)."),
        ] = "",
        date_to: Annotated[
            str,
            Field(description="Optional upper decision date bound (YYYY, YYYY-MM, YYYY-MM-DD, or YYYYMMDD)."),
        ] = "",
        sort_by: Annotated[
            str,
            Field(description="Sort order: 'relevance' (default), 'date_desc', or 'date_asc'."),
        ] = "relevance",
        limit: Annotated[
            int,
            Field(ge=1, le=MAX_LIMIT, description="Number of results to return (1-50, default 10)."),
        ] = 10,
    ) -> dict[str, Any]:
        """Search for German court decisions by text and/or structured metadata filters.

        For looking up a known case number or ECLI, use search_by_aktenzeichen instead.

        COMPOUND WORDS - READ BEFORE SEARCHING
        This index is not decompounded: a compound noun is one indivisible token.
        'Schadensersatzanspruch' does NOT match 'Schadensersatz', and neither one
        matches the other's documents. In this corpus 1846 decisions contain
        'Schadensersatzanspruch' but never the bare word 'Schadensersatz', so a
        single query for 'Schadensersatz' silently misses all of them. The same
        holds for 'Kündigung' vs 'Kündigungsfrist', 'Miete' vs 'Mietvertrag',
        'Verjährung' vs 'Verjährungsfrist', and so on.

        Therefore: do not treat one call as the answer. For any substantive legal
        question, call this tool SEVERAL times, once per phrasing:
          1. The base term                      -> 'Kündigung'
          2. The likely compounds built on it   -> 'Kündigungsfrist',
                                                   'Kündigungsschutz',
                                                   'Kündigungserklärung'
          3. The compound's other head noun     -> 'Frist', 'Schutz'
          4. Synonyms and the statutory wording -> 'Beendigung des
                                                   Arbeitsverhältnisses'
        Then merge the result sets and deduplicate on 'doknr'. Coverage comes from
        the number of distinct phrasings tried, not from a larger 'limit'.

        Do NOT waste calls on inflection or umlaut spelling. The German analyzer
        stems and folds, so 'Mietverträge', 'Mietvertrag' and 'Mietvertrages' are
        already the same token, as are 'Verjährung' and 'Verjaehrung'.

        Multi-word queries are OR-matched and ranked, so an unusual extra word
        lowers precision rather than filtering. Keep each query to one concept and
        vary the concept across calls instead.
        """
        cleaned_query = (query or "").strip()
        cleaned_norm = (norm or "").strip()
        safe_limit = clamp_limit(limit)
        sort_mode = (sort_by or "relevance").strip().lower()

        if sort_mode not in ("relevance", "date_desc", "date_asc"):
            return {"error": "Invalid sort_by value. Use 'relevance', 'date_desc', or 'date_asc'."}

        try:
            start_date = normalize_date_bound(date_from, is_end=False)
            end_date = normalize_date_bound(date_to, is_end=True)
        except ValueError as exc:
            return {"error": str(exc)}

        if start_date and end_date and start_date > end_date:
            return {"error": f"Invalid date range: date_from ({date_from}) is after date_to ({date_to})."}

        filters: list[dict[str, Any]] = []
        court_clause = _court_filter_clause(gericht)
        if court_clause:
            filters.append(court_clause)
        if cleaned_norm:
            filters.append({"match": {"normen": {"query": cleaned_norm, "operator": "and"}}})
        if start_date or end_date:
            date_range: dict[str, str] = {}
            if start_date:
                date_range["gte"] = start_date
            if end_date:
                date_range["lte"] = end_date
            filters.append({"range": {"datum": date_range}})

        if not cleaned_query and not filters:
            return {
                "error": (
                    "Please provide a search query or at least one filter "
                    "(gericht, norm, date_from, date_to)."
                )
            }

        must = []
        if cleaned_query:
            must.append(
                {
                    "multi_match": {
                        "query": cleaned_query,
                        "fields": [
                            "title^2",
                            "leitsatz^2",
                            "full_text",
                            "az",
                            "doknr",
                            "normen",
                        ],
                    }
                }
            )

        bool_query: dict[str, Any] = {}
        if must:
            bool_query["must"] = must
        if filters:
            bool_query["filter"] = filters

        search_body: dict[str, Any] = {
            "size": safe_limit,
            "_source": SEARCH_SOURCE_FIELDS,
            "query": {"bool": bool_query},
            "highlight": _default_highlight(),
        }

        if sort_mode == "date_desc" or (not cleaned_query and sort_mode == "relevance"):
            search_body["sort"] = [{"datum": {"order": "desc", "missing": "_last"}}]
        elif sort_mode == "date_asc":
            search_body["sort"] = [{"datum": {"order": "asc", "missing": "_last"}}]

        try:
            response = client_search(search_body)
            results_list = format_hits(response["hits"]["hits"])

            if not results_list:
                return {
                    "total_hits": 0,
                    "returned": 0,
                    "results": [],
                    "message": "No results found.",
                }

            return {
                "total_hits": _total_hits_value(response),
                "returned": len(results_list),
                "results": results_list,
            }

        except Exception as exc:
            logger.exception("Error searching OpenSearch")
            return {"error": f"Error searching OpenSearch: {exc}"}

    @mcp.tool(annotations=READ_ONLY_ANNOTATIONS)
    def get_decision_by_doknr(
        doknr: Annotated[
            str,
            Field(description="Document number (e.g. 'KARE600052872' or 'jb-KARE600052872') or ECLI."),
        ],
        sections: Annotated[
            str,
            Field(
                description=(
                    "Optional comma-separated list of sections to return instead of full_text "
                    "(e.g. 'leitsatz,tenor'). Valid names: leitsatz, sonstosatz, tenor, "
                    "tatbestand, entscheidungsgruende, gruende, abwmeinung, sonstlt."
                )
            ),
        ] = "",
        offset: Annotated[
            int,
            Field(ge=0, description="Character offset into full_text for reading long decisions (default 0)."),
        ] = 0,
        max_chars: Annotated[
            int,
            Field(ge=0, description="Maximum characters of full_text to return (default 80000; pass 0 for no limit)."),
        ] = DEFAULT_MAX_CHARS,
    ) -> dict[str, Any]:
        """Get a court decision by its document number (DokNr) or ECLI.

        Returns structured metadata plus the decision text without duplicating
        section fields. Very long decisions (e.g. >80,000 characters) are
        paginated cleanly via 'offset' and 'max_chars'.
        """
        cleaned = (doknr or "").strip()
        if not cleaned:
            return {"error": "Please provide a DokNr (e.g. 'KARE600052872') or ECLI."}

        try:
            source = _fetch_decision_source(get_client(), index_name, cleaned)
            if source is None:
                return {"error": f"No decision found with DokNr/ECLI: {doknr}"}

            az = source.get("az") or []
            az_display = ", ".join(az) if isinstance(az, list) else str(az)
            available_sections = [s for s in SECTION_FIELDS if source.get(s)]

            payload: dict[str, Any] = {
                "doknr": source.get("doknr") or "",
                "ecli": source.get("ecli") or "",
                "title": source.get("title") or "",
                "gericht": source.get("gericht") or "",
                "spruchkoerper": source.get("spruchkoerper") or "",
                "date": format_date(source.get("datum")),
                "az": az_display,
                "normen": source.get("normen") or "",
                "url": decision_url(source),
                "available_sections": available_sections,
            }
            if source.get("doktyp"):
                payload["doktyp"] = source["doktyp"]

            requested_sections = [
                s.strip().lower() for s in (sections or "").split(",") if s.strip()
            ]
            if requested_sections:
                invalid = [s for s in requested_sections if s not in SECTION_FIELDS]
                if invalid:
                    return {
                        "error": (
                            f"Unknown section(s): {', '.join(invalid)}. "
                            f"Valid sections: {', '.join(SECTION_FIELDS)}."
                        )
                    }
                payload["sections"] = {
                    s: source.get(s) or "" for s in requested_sections if source.get(s)
                }
                return payload

            full_text = source.get("full_text") or ""
            total_chars = len(full_text)
            safe_offset = max(0, int(offset or 0))
            safe_max = max(0, int(max_chars if max_chars is not None else DEFAULT_MAX_CHARS))

            if safe_max > 0 and (safe_offset > 0 or total_chars > safe_max):
                chunk = full_text[safe_offset : safe_offset + safe_max]
                next_offset = safe_offset + len(chunk)
                payload["full_text"] = chunk
                payload["offset"] = safe_offset
                payload["total_chars"] = total_chars
                payload["truncated"] = next_offset < total_chars
                if next_offset < total_chars:
                    payload["next_offset"] = next_offset
            else:
                payload["full_text"] = full_text

            return payload

        except Exception as exc:
            logger.exception("Error retrieving decision %s", doknr)
            return {"error": f"Error retrieving decision: {exc}"}

    @mcp.tool(annotations=READ_ONLY_ANNOTATIONS)
    def get_corpus_info() -> dict[str, Any]:
        """Get summary statistics about the indexed court decision corpus.

        Returns total decision count, earliest and latest decision dates, and
        document counts per court so you know the exact scope and freshness of
        the database.
        """
        try:
            return fetch_corpus_info()
        except Exception as exc:
            logger.exception("Error retrieving corpus info")
            return {"error": f"Error retrieving corpus info: {exc}"}

    return mcp


def create_app(
    client: Any | None = None,
    cfg: Settings | None = None,
) -> Starlette:
    """Create the Streamable HTTP Starlette ASGI application."""
    cfg = cfg or default_settings
    server = create_server(client=client, cfg=cfg)
    return server.streamable_http_app(
        streamable_http_path=cfg.mcp_path,
        stateless_http=cfg.mcp_stateless,
        host=cfg.host,
    )


# Export ASGI app for direct deployment with uvicorn (`uvicorn rechtssprechung_mcp.server:app`)
app = create_app()


def run_server(cfg: Settings | None = None) -> None:
    cfg = cfg or default_settings
    server = create_server(cfg=cfg)
    if cfg.transport == "streamable-http":
        server.run(
            transport="streamable-http",
            host=cfg.host,
            port=cfg.port,
            streamable_http_path=cfg.mcp_path,
            stateless_http=cfg.mcp_stateless,
        )
    else:
        server.run(transport="stdio")


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    run_server()
