# Rechtsprechung MCP Server

Ein [Model Context Protocol (MCP)](https://github.com/modelcontextprotocol/spec) Server, der die Daten von [Rechtsprechung im Internet](https://www.rechtsprechung-im-internet.de) (Entscheidungen des Bundesverfassungsgerichts, der obersten Gerichtshöfe des Bundes sowie des Bundespatentgerichts ab dem Jahr 2010) durchsuchbar und für LLMs (Large Language Models) zugänglich macht.

## Projektübersicht

Dieses Projekt stellt eine Schnittstelle bereit, über die KI-Agenten und Anwendungen auf eine umfangreiche Datenbank deutscher Rechtsprechung zugreifen können. Es besteht aus drei Hauptkomponenten:

1.  **MCP Server**: Der Kern des Projekts. Ein FastMCP-Server, der Tools zur Suche und zum Abruf von Volltexten bereitstellt.
2.  **Data Preprocessing**: Eine inkrementelle Pipeline, um Urteile von "Rechtsprechung im Internet" zuverlässig herunterzuladen, zu bereinigen und in OpenSearch zu indizieren.
3.  **Beispiel-Agent**: Ein Google ADK Agent, der demonstriert, wie man den MCP Server nutzen kann, um juristische Fragestellungen zu beantworten.

## 1. MCP Server

Der Server läuft in einem Docker-Container und nutzt OpenSearch als Backend für schnelle und flexible Volltextsuchen.

### Funktionen (Tools)

*   `search_decisions(query, gericht, norm, date_from, date_to, sort_by, limit)`: Sucht nach Urteilen basierend auf Volltext und/oder strukturierten Filtern (Gericht, Norm, Datumsbereich, Sortierung nach Relevanz oder Datum). Gibt Trefferzahl, Metadaten, offizielle URL und hervorgehobene Snippets zurück.
*   `search_by_aktenzeichen(aktenzeichen, gericht, limit)`: Sucht gezielt nach einem Aktenzeichen oder einer ECLI. Die Suche ist fehlertolerant: Groß-/Kleinschreibung, zusätzliche oder fehlende Leerzeichen und Satzzeichen werden ignoriert (`ixzb72/08` findet `IX ZB 72/08`), ein vorangestelltes Gerichtskürzel (`BGH IX ZB 72/08`) wird erkannt. Findet sich kein exakter Treffer, werden ähnliche Aktenzeichen bzw. Urteile, die das Aktenzeichen nur im Text erwähnen, zurückgegeben – gekennzeichnet über das Feld `match`.
*   `get_decision_by_doknr(doknr, sections, offset, max_chars)`: Ruft Metadaten und Volltext (oder ausgewählte Abschnitte wie `leitsatz,tenor`) einer Entscheidung anhand von DokNr (auch mit `jb-`-Präfix) oder ECLI ab. Sehr lange Entscheidungen werden sauber paginiert.
*   `get_corpus_info()`: Liefert Bestandsinformationen (Gesamtanzahl, frühestes/neuestes Entscheidungsdatum, Verteilung nach Gerichten).

> **Hinweis zum Index:** Die Aktenzeichen-Suche benötigt das Mapping ab Version 2 (`MAPPING_VERSION` in `prepare_data/ingest.py`). Bei einem Mapping-Upgrade baut `ingest.py` automatisch einen neuen Index im Hintergrund auf und schaltet den Alias `court-decisions` unterbrechungsfrei um.

### Technologie

*   **Python**: Implementierung des Servers mit dem offiziellen Python-SDK `mcp>=2.0` (`MCPServer`) und `uv`.
*   **OpenSearch**: Speicherung und Indizierung der Urteile.
*   **Docker Compose**: Orchestrierung von Server, Datenbank und Update-Pipeline.

### Starten des Servers

Optional `.env` aus `.env.example` anlegen (z. B. um `PORT`, `MCP_PATH` oder `MCP_STATELESS` anzupassen):

```bash
cp .env.example .env
docker compose up -d --build
```

**HTTP-Endpunkte:**
*   **MCP Streamable HTTP:** `http://localhost:${PORT:-8002}/mcp`
*   **Health-Check:** `GET http://localhost:${PORT:-8002}/health`

Lokal mit `uv` (Streamable HTTP oder `stdio`):

```bash
uv sync
uv run rechtssprechung-mcp
# oder für lokale stdio-Clients:
uv run rechtssprechung-mcp --transport stdio
```

Beim ersten Start ohne Bestand führt `data-preparer` automatisch den initialen Aufbau durch und aktualisiert danach täglich inkrementell.

## 2. Data Preprocessing

Die Skripte im Ordner `prepare_data/` beschaffen, konvertieren und indizieren nur neue, geänderte oder entfernte Entscheidungen auf Basis der `<modified>`-Zeitstempel in `rii-toc.xml` (getrackt in `prepare_data/data/sync_state.db`).

*   **Quelle**: [Rechtsprechung im Internet](https://www.rechtsprechung-im-internet.de/) (Open Data).
*   **Prozess**:
    1.  TOC per Conditional GET (`If-None-Match` / `If-Modified-Since`) abrufen, validieren und diffen (`extract_links.py`).
    2.  Nur neue/aktualisierte ZIPs atomar herunterladen und prüfen (`download_files.py`).
    3.  Nur neue/aktualisierte ZIPs atomar entpacken (`extract_zips.py`).
    4.  Nur neue/aktualisierte XMLs in Markdown & JSON konvertieren (`convert_all_to_md.py`).
    5.  Änderungen inkrementell in OpenSearch indizieren und entfernte Urteile bereinigen (`ingest.py`).

Detaillierte Anweisungen finden sich in `prepare_data/README.md`.

## 3. Beispiel-Agent (Google ADK)

Im Ordner `google-adk-agent/` befindet sich ein Referenz-Agent, der zeigt, wie man den MCP-Server in eine Anwendung integriert.

*   **Framework**: Google Agent Development Kit (ADK).
*   **Funktion**: Der Agent analysiert Sachverhalte, sucht selbstständig passende Urteile und gibt eine rechtliche Einschätzung ab.

Siehe `google-adk-agent/agent/README.md` für Details zur Einrichtung.

## Voraussetzung

*   Docker & Docker Compose
*   Python 3.11+ (für lokale Entwicklung/Preprocessing)
*   Zugriff auf Gemini API (für den Agenten)

## Lizenz

Dieses Projekt ist unter der [MIT License](LICENSE) lizenziert. Die Daten stammen vom Bundesministerium der Justiz und dem Bundesamt für Justiz.
