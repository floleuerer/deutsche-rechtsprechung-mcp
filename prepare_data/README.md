# Pipeline zur Datenaufbereitung & Ingestion

Dieses Verzeichnis enthält die automatisierte, **inkrementelle** Pipeline zum Beschaffen, Aufbereiten und Indizieren deutscher Gerichtsurteile für den MCP-Server.

## Architektur

Die Pipeline läuft in einem eigenen Docker-Container (`data-preparer`) und wird von einem Scheduler gesteuert. Der Prozess läuft **einmal täglich um 03:00 Uhr** (konfigurierbar über `SCHEDULE_TIME`) und arbeitet streng inkrementell über eine lokale SQLite-Datenbank (`data/sync_state.db`):

1.  **Inhaltsverzeichnis prüfen (`extract_links.py`)**: Lädt `rii-toc.xml` per HTTP Conditional GET (`If-None-Match` / `If-Modified-Since`) in eine temporäre Datei, validiert XML-Struktur und Bestandsgröße (Schutz gegen abgeschnittene TOC-Antworten), aktualisiert den Zustand anhand der `<modified>`-Zeitstempel und ersetzt `rii-toc.xml` atomar. Ist das TOC unverändert (`304 Not Modified`) und liegen keine offenen Aufgaben vor, endet der Lauf sofort.
2.  **Downloads (`download_files.py`)**: Lädt ausschließlich neue oder geänderte ZIP-Dateien über wiederverwendete HTTP-Sessions herunter. Jede Datei wird atomar geschrieben und per `zipfile.testzip()` validiert, bevor sie übernommen wird.
3.  **Extraktion (`extract_zips.py`)**: Entpackt nur neue/aktualisierte ZIPs atomar mit Path-Traversal-Schutz. Defekte ZIPs werden entfernt und automatisch für einen erneuten Download vorgemerkt.
4.  **Konvertierung (`convert_all_to_md.py`)**: Wandelt nur neue/aktualisierte XML-Dateien atomar in Markdown und JSON-Metadaten um.
5.  **Ingestion & Bereinigung (`ingest.py`)**: Indiziert ausschließlich neue/aktualisierte Dokumente per `streaming_bulk` in OpenSearch, entfernt aus dem TOC gestrichene Entscheidungen aus Index und Dateisystem und unterstützt unterbrechungsfreie Mapping-Upgrades über den OpenSearch-Alias `court-decisions`.

### Zuverlässigkeit & Upgrade-Migration

*   **Bestehende Volumes**: Beim ersten Lauf nach einem Upgrade ohne `sync_state.db` wird der Zustand automatisch aus den vorhandenen Dateien (`downloads/`, `extracted/`, `markdown/`) und den vorhandenen OpenSearch-Dokument-IDs abgeglichen, ohne die ~84.000 Dateien erneut herunterzuladen oder neu zu indizieren. Fehlende oder geänderte Dateien werden automatisch nachgezogen.
*   **Locking & Retries**: Ein exklusives Lockfile (`data/.pipeline.lock`) verhindert parallele Läufe. Bei temporären Fehlern wiederholt der Scheduler den Lauf mit Backoff (Standard: 5 Min., 15 Min., 30 Min.) und reagiert sauber auf `SIGTERM`/`SIGINT`.

## Skripte

*   **`sync_state.py`**: Gemeinsame SQLite-Zustandsverwaltung, TOC-Parser, atomare Dateioperationen und Bootstrap-Logik.
*   **`scheduler.py`**: Hauptprozess mit Zeitplanung, Lockfile, Backoff-Retries, Graceful Shutdown und `--once`-Modus.
*   **`extract_links.py`**: Conditional GET von `rii-toc.xml`, Validierung, Diff gegen `sync_state.db` (`--force`, `--local-only`).
*   **`download_files.py`**: Paralleler, atomarer und validierter Download ausstehender ZIPs (`--force`, `--workers`, `--delay`).
*   **`extract_zips.py`**: Atomares, sicheres Entpacken ausstehender ZIPs (`--force`).
*   **`convert_all_to_md.py`**: Konvertierung ausstehender XML-Dateien zu Markdown und JSON (`--force`, `--workers`).
*   **`ingest.py`**: Inkrementelle OpenSearch-Ingestion, Löschung entfernter Entscheidungen und unterbrechungsfreier Alias-Swap (`--force`).

## Datenstruktur (Docker Volumes)

*   `/app/prepare_data/data`: Persistenter Cache für `rii-toc.xml`, `sync_state.db`, Downloads und extrahierte XMLs.
*   `/app/mcp/markdown`: Persistenter Speicher der konvertierten Markdown- und JSON-Dateien.

## Konfiguration

Die Konfiguration erfolgt über Umgebungsvariablen im `docker-compose.yml`:

| Variable | Beschreibung | Standard |
| :--- | :--- | :--- |
| `OPENSEARCH_HOST` | Hostname des OpenSearch-Servers | `opensearch-node1` |
| `OPENSEARCH_PORT` | Port des OpenSearch-Servers | `9200` |
| `OPENSEARCH_USER` | Benutzername | `admin` |
| `OPENSEARCH_PASSWORD` | Passwort | `ComplexPassword123!` |
| `MARKDOWN_DIR` | Zielverzeichnis der Markdown-Dateien | `../mcp/markdown` |
| `SCHEDULE_TIME` | Tägliche Startzeit (`HH:MM`) | `03:00` |
| `RUN_ON_STARTUP` | Pipeline zusätzlich beim Containerstart ausführen | `false` |
| `MAX_WORKERS` | Prozesse für die XML-Konvertierung | halbe CPU-Anzahl |
| `DOWNLOAD_WORKERS` | Parallele Download-Threads | `5` |
| `DOWNLOAD_DELAY` | Basis-Verzögerung zwischen Downloads (Sek.) | `0.3` |
| `PIPELINE_RETRY_DELAYS` | Backoff-Wartezeiten bei Fehlern in Sek. (kommasepariert) | `300,900,1800` |
| `ALLOW_LARGE_DELETION` | Sicherheitsprüfung (>10 % weniger TOC-Einträge) überschreiben | `false` |

### Verhalten beim Start

Beim Start prüft der Scheduler, ob bereits Daten vorhanden sind. Als vorhanden gilt der Bestand nur, wenn **beide** Ausgaben gefüllt sind: Markdown-Dateien im `MARKDOWN_DIR` **und** Dokumente im OpenSearch-Index `court-decisions`.

*   **Keine Daten**: Die Pipeline läuft sofort (Bootstrap-Lauf) — unabhängig von `RUN_ON_STARTUP`.
*   **Daten vorhanden**: `RUN_ON_STARTUP=true` erzwingt einen sofortigen inkrementellen Lauf, `false` (Standard) wartet auf den nächsten regulären Termin.

## Manuelle Ausführung

```bash
# Einen vollständigen inkrementellen Lauf sofort ausführen
docker exec -it data-preparer python scheduler.py --once

# Einzelne Schritte gezielt ausführen
docker exec -it data-preparer python extract_links.py
docker exec -it data-preparer python download_files.py
docker exec -it data-preparer python extract_zips.py
docker exec -it data-preparer python convert_all_to_md.py
docker exec -it data-preparer python ingest.py

# Vollständige Neukonvertierung oder Neuindizierung erzwingen
docker exec -it data-preparer python convert_all_to_md.py --force
docker exec -it data-preparer python ingest.py --force
```
