import json
import os
import re

from mcp.server.fastmcp import FastMCP
from opensearchpy import OpenSearch

# Configuration
OPENSEARCH_HOST = os.environ.get('OPENSEARCH_HOST', 'localhost')
OPENSEARCH_PORT = int(os.environ.get('OPENSEARCH_PORT', 9200))
OPENSEARCH_USER = os.environ.get('OPENSEARCH_USER', 'admin')
OPENSEARCH_PASSWORD = os.environ.get('OPENSEARCH_PASSWORD', 'ComplexPassword123!')
INDEX_NAME = 'court-decisions'

# Court abbreviations that users tend to put in front of a case number
# ('BGH IX ZB 72/08'). They are not part of the 'az' field and are turned
# into a filter on 'gericht' instead.
COURT_ABBREVIATIONS = ('BGH', 'BFH', 'BVerwG', 'BPatG', 'BAG', 'BSG', 'BVerfG')

# Initialize FastMCP
mcp = FastMCP("court-decisions-mcp", stateless_http=True, host='0.0.0.0', port=8002, debug=True)

def get_opensearch_client():
    return OpenSearch(
        hosts=[{'host': OPENSEARCH_HOST, 'port': OPENSEARCH_PORT, 'scheme': 'https'}],
        http_compress=True,
        http_auth=(OPENSEARCH_USER, OPENSEARCH_PASSWORD),
        use_ssl=True,
        verify_certs=False,
        ssl_assert_hostname=False,
        ssl_show_warn=False
    )

def client_search(search_body):
    return get_opensearch_client().search(index=INDEX_NAME, body=search_body)

def compact_az(value):
    """Normalize a case number the way the 'az.compact' field does.

    'IX ZB 72/08', 'ix zb 72/08' and 'IXZB72/08' all become 'ixzb7208'.
    """
    return re.sub(r'[^0-9a-zA-Z]', '', value).lower()

def split_court_prefix(aktenzeichen):
    """Split a leading court abbreviation off a case number.

    'BGH IX ZB 72/08' -> ('BGH', 'IX ZB 72/08'), 'IX ZB 72/08' -> ('', 'IX ZB 72/08').
    """
    text = aktenzeichen.strip()
    match = re.match(r'^([A-Za-z]+)[\s,:;.-]+(.+)$', text)
    if match:
        for court in COURT_ABBREVIATIONS:
            if match.group(1).lower() == court.lower():
                return court, match.group(2).strip()
    return "", text

def format_hits(hits):
    """Turn OpenSearch hits into the compact result structure the tools return."""
    results_list = []
    for hit in hits:
        source = hit['_source']

        # 'az' is indexed as a list (a decision can carry several case numbers)
        az = source.get('az') or 'N/A'
        if isinstance(az, list):
            az = ", ".join(az)

        # Get highlight if available
        if 'highlight' in hit and 'full_text' in hit['highlight']:
            snippet = "... " + " ... ".join(hit['highlight']['full_text']) + " ..."
        else:
            snippet = source.get('full_text', '')[:200] + "..."

        results_list.append({
            "title": source.get('title', 'No Title'),
            "az": az,
            "gericht": source.get('gericht', 'N/A'),
            "normen": source.get('normen', 'N/A'),
            "doknr": source.get('doknr', 'N/A'),
            "date": source.get('datum', 'N/A'),
            "score": hit['_score'],
            "snippet": snippet
        })
    return results_list

@mcp.tool()
def search_by_aktenzeichen(aktenzeichen: str, gericht: str = "", limit: int = 10) -> str:
    """Find German court decisions by their case number (Aktenzeichen).

    The lookup is fault tolerant: upper/lower case, additional or missing
    spaces and punctuation are ignored, so 'ixzb 72/08' also finds
    'IX ZB 72/08'. A leading court abbreviation ('BGH IX ZB 72/08') is
    detected automatically and used as a filter. Exact matches rank highest,
    followed by decisions whose case number starts with the given one.

    If nothing matches exactly, near misses and decisions merely mentioning
    the case number are returned instead, marked with a 'match' field.

    Args:
        aktenzeichen: The case number, e.g. 'IX ZB 72/08' or 'BGH IX ZB 72/08'.
        gericht: Optional court filter, e.g. 'BGH', 'BFH', 'BPatG'.
        limit: Number of results to return (default 10).
    """
    detected_court, az_query = split_court_prefix(aktenzeichen or "")
    court = gericht.strip() or detected_court
    compact = compact_az(az_query)

    if not compact:
        return "Please provide a case number (Aktenzeichen), e.g. 'IX ZB 72/08'."

    court_filter = []
    if court:
        # 'gericht' is stored as '<type> <city>' (e.g. 'BPatG München'),
        # so a prefix match is what resolves a plain 'BPatG'.
        court_filter = [{"prefix": {"gericht.folded": {"value": court.lower()}}}]

    def az_query_body(should):
        return {
            "size": limit,
            "query": {"bool": {"should": should, "minimum_should_match": 1,
                               "filter": court_filter}}
        }

    # Tried in order; the first stage with results wins, so weaker matches
    # never displace real ones and are labelled for what they are.
    stages = [
        (az_query_body([
            # Exact match, ignoring case/spacing/punctuation
            {"term": {"az.compact": {"value": compact, "boost": 10}}},
            # Case number with an addition, e.g. 'B 5 RS 3/14' -> 'B 5 RS 3/14 R'
            {"prefix": {"az.compact": {"value": compact, "boost": 3}}},
            # All parts present, order independent
            {"match": {"az": {"query": az_query, "operator": "and"}}},
        ]), None),
        # Typos: one edit per part, first character must hold.
        (az_query_body([
            {"match": {"az": {"query": az_query, "operator": "and",
                              "fuzziness": "AUTO", "prefix_length": 1}}},
        ]), "similar Aktenzeichen - NOT an exact match, verify before citing"),
        # Not a decision's own case number, but mentioned in its text
        # (cited decision, lower instance).
        ({
            "size": limit,
            "query": {"bool": {"must": [{"match_phrase": {"full_text": az_query}}],
                               "filter": court_filter}},
            "highlight": {"fields": {"full_text": {}}}
        }, "only mentioned in the full text, not the decision's own Aktenzeichen"),
    ]

    try:
        for search_body, note in stages:
            results_list = format_hits(client_search(search_body)['hits']['hits'])
            if not results_list:
                continue
            if note:
                for result in results_list:
                    result["match"] = note
            return json.dumps(results_list, ensure_ascii=False, indent=2)

        return f"No decision found with Aktenzeichen: {aktenzeichen}"

    except Exception as e:
        return f"Error searching OpenSearch: {str(e)}"

@mcp.tool()
def search_decisions(query: str, limit: int = 10) -> str:
    """Search for German court decisions by text or metadata.

    For looking up a known case number, use search_by_aktenzeichen instead.

    Args:
        query: The search query (e.g. 'Insolvenzverfahren', 'Verjährung Werklohn').
        limit: Number of results to return (default 10).
    """
    # Simple multi-match query
    search_body = {
        "size": limit,
        "query": {
            "multi_match": {
                "query": query,
                "fields": [
                    "title^2", "leitsatz^2", "full_text", 
                    "az", "doknr", "normen"
                ]
            }
        },
        "highlight": {
            "fields": {
                "full_text": {}
            }
        }
    }
    
    try:
        response = client_search(search_body)
        results_list = format_hits(response['hits']['hits'])

        if not results_list:
            return "No results found."

        return json.dumps(results_list, ensure_ascii=False, indent=2)
        
    except Exception as e:
        return f"Error searching OpenSearch: {str(e)}"

@mcp.tool()
def get_decision_by_doknr(doknr: str) -> str:
    """Get the full text of a court decision by its document number (DokNr).
    
    Args:
        doknr: The document number (e.g. 'KARE600052872').
    """
    client = get_opensearch_client()
    
    search_body = {
        "query": {
            "term": {
                "doknr": doknr
            }
        }
    }
    
    try:
        response = client.search(index=INDEX_NAME, body=search_body)
        hits = response['hits']['hits']
        
        if not hits:
            return f"No decision found with DokNr: {doknr}"
        
        # Return the first match (should be unique)
        source = hits[0]['_source']
        return json.dumps(source, ensure_ascii=False, indent=2)
        
    except Exception as e:
        return f"Error retrieving decision: {str(e)}"

if __name__ == "__main__":
    mcp.run(transport="streamable-http")