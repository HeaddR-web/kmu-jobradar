# JobRadar

[![Tests](https://github.com/HeaddR-web/kmu-jobradar/actions/workflows/tests.yml/badge.svg)](https://github.com/HeaddR-web/kmu-jobradar/actions/workflows/tests.yml)

> **In short:** Many jobs at small companies never reach the big job boards. JobRadar starts from a location instead: it combines the public employment agency's listings with the career pages of local companies, removes duplicates and ranks what is left against a profile. The ranking is rule-based and runs locally, only location, radius and job field or search term are sent to the listing services. Because the crawler opens third-party addresses, company and application pages are fetched through an SSRF guard with a pinned IP.

Viele Stellen kleiner und mittlerer Firmen stehen in keinem großen Jobportal. JobRadar sucht deshalb vom Ort aus: Es holt das lokale Stellen-Inventar im Umkreis, findet die Karriereseiten und Bewerbungs-Boards der Firmen dort und sortiert die Treffer nach Passung zu einem Profil.

Ein privates Werkzeug für die eigene Jobsuche. Dieses Repository ist eine bereinigte Fassung zum Ansehen.

![Job-Screener mit sieben Stellen, bewertet nach Passung zum Suchbegriff IT Prozessautomatisierung](bilder/screener.png)

Demo-Modus mit erfundenen Firmen und Stellen, die Bewertung rechnet echt.

## Wie es arbeitet

```mermaid
flowchart TD
  O[Ort, Radius, Beruf] --> BA[Bundesagentur für Arbeit]
  O --> OSM[Firmen aus OpenStreetMap]
  OSM --> D[Domain finden] --> K[Karriereseite lesen]
  BA -->|höchstens 15 Arbeitgeber| K
  BA --> X[Dubletten entfernen]
  K --> X
  X --> V[Vor-Rang: beste 120] --> B[Bewertung nach Regeln]
  B --> DB[(SQLite)]
  B -->|jede Stelle sofort| W[Browser per WebSocket]
```

1. **Standort zuerst.** Ort und Radius bestimmen das Inventar. Der eingegebene Beruf wird auf Berufsfelder der Bundesagentur abgebildet und dient als Filter und Ranking-Signal. Nur wenn kein Berufsfeld passt, wird wörtlich gesucht, mit Synonymen.
2. **Zwei Wege zur Stelle.** Die Bundesagentur ist die Hauptquelle. Parallel sucht JobRadar Firmen aus OpenStreetMap und liest deren Karriereseiten.
3. **Strukturiert vor geraten.** Erkennt das Programm ein Bewerbungssystem (Personio, Greenhouse, Lever, Recruitee, Ashby, Workable, SmartRecruiters, BambooHR, Teamtailor, softgarden), nutzt es dessen öffentliche Daten. Sonst liest es `JobPosting`-Angaben nach schema.org, und erst danach zerlegt es den Seitentext.
4. **Ranking in zwei Stufen.** Ein günstiger Vor-Rang über alle Kandidaten (TF-IDF und Kosinus-Ähnlichkeit), danach die genauere Bewertung der besten 120. Zeitarbeits-Anzeigen werden erkannt und abgewertet, aber nicht gelöscht.

| Datei | Aufgabe |
|---|---|
| [`scheduler.py`](backend/scheduler.py) | Ablauf eines Suchlaufs, Zeitbudgets, Speichern |
| [`job_portals.py`](backend/job_portals.py) | Bundesagentur, Prüfung der Links |
| [`discovery_engine.py`](backend/discovery_engine.py), [`domain_resolver.py`](backend/domain_resolver.py) | Firmen im Umkreis und ihre Domains |
| [`ats_router.py`](backend/ats_router.py) | Bewerbungssysteme erkennen und auslesen |
| [`egress.py`](backend/egress.py) | Abruf fremder Seiten: SSRF-Schutz, Größenlimit für Feeds und Schnittstellen |
| [`career_crawler.py`](backend/career_crawler.py), [`dom_segmenter.py`](backend/dom_segmenter.py) | übrige Karriereseiten |
| [`matching_engine.py`](backend/matching_engine.py) | Dubletten, Vor-Rang, Bewertung |
| [`main.py`](backend/main.py), [`auth.py`](backend/auth.py) | API, WebSocket, Anmeldung |

Die Begriffe dazu stehen in [CONCEPTS.md](CONCEPTS.md), Pläne und Anforderungen in [`docs/`](docs).

## Entscheidungen

- **Bewertung ohne Sprachmodell.** Eine frühere Fassung ließ Gemini bewerten und schickte dafür das Profil an Google. Das ist ausgebaut. Die Regeln sind gröber, dafür nachvollziehbar, kostenlos und lokal.
- **Fester Rückfall-Link.** Ausgeliefert wird die Detailseite der Bundesagentur. Links zu bekannten Bewerbungssystemen ersetzen sie direkt, andere Links zur Firma nur, wenn sie beim Speichern erreichbar waren. Stellensammler wie Stepstone oder Indeed kommen nur zum Zug, wenn es sonst gar keinen Link gibt.
- **Der alte Bestand bleibt, bis neuer da ist.** Löschen und erste neue Stelle stehen in einer Transaktion. Findet ein Lauf nichts, wird zurückgerollt. Fällt die Bundesagentur aus, wird nur ergänzt.
- **Zeitbudget je Quelle.** 45 Sekunden je Firma, 60 für die Portale. Hängt eine Seite, bleiben die Treffer der anderen erhalten.
- **SQLite statt Datenbankserver.** Für ein Werkzeug mit wenigen Nutzern reicht eine Datei, die Volltextsuche (FTS5) ist schon dabei.

## Sicherheit

Der Crawler ruft fremde Adressen auf, deshalb:

- **Schutz vor SSRF** bei Firmen- und Bewerbungsseiten: Nur `http`/`https`, private und interne Adressen werden abgewiesen, die aufgelöste IP wird für die Verbindung festgehalten (kein DNS-Rebinding). Feste Dienste wie Bundesagentur und OpenStreetMap laufen über normale Verbindungen.
- **Bewusste Ausnahme:** Beim Lesen gewöhnlicher Firmenseiten und beim Prüfen der Links wird das TLS-Zertifikat nicht geprüft, weil viele kleine Firmen abgelaufene Zertifikate haben. Übertragen werden dabei keine Nutzerdaten. Bei den Schnittstellen der Bewerbungssysteme bleibt die Prüfung an. Liefern sie nichts, liest der gewöhnliche Crawler die Seite, dann ohne Prüfung.
- **Gespeichertes XSS:** Links aus fremden Quellen werden vor der Anzeige geprüft.
- **Anmeldung:** Passwörter als gesalzener scrypt-Hash, von Sitzungen steht nur der Hash des Tokens in der Datenbank, Anmeldeversuche sind je IP und E-Mail begrenzt.
- **Mehrere Nutzer:** Getrennte Daten je Nutzer, Fortschrittsmeldungen nur an den Besitzer einer Suche.

## Tests

Bei jedem Push laufen auf GitHub, ohne Zugriff auf echte Quellen:

| Prüfung | Was sie belegt |
|---|---|
| 13 Testdateien | URL-Sicherheit, getrennte Nutzer, Migration, der ganze Suchlauf mit nachgestellten Quellen, kaputte und feindliche Feeds |
| Sabotage-Lauf | 29 absichtlich kaputte Fassungen, zum Beispiel „leerer Lauf löscht den Bestand“. Die Tests bemerken 29 von 29. Ein Absturz zählt nicht als bemerkt. |
| Linter und Typprüfung | `ruff` für alles, `mypy` für den Programmcode, dort haben alle Funktionen Typangaben |

Die Tests decken 77 % des Codes ab (mit Verzweigungen gemessen). Wenig geprüft sind die Teile, die vor allem fremde Dienste befragen: die Suche nach Firmen und Domains (46 und 37 %) und das Lesen gewöhnlicher Karriereseiten (22 %).

```bash
cd backend
python3 -m venv .venv && .venv/bin/pip install -r requirements.txt -r requirements-dev.txt
.venv/bin/python3 test_integration.py
.venv/bin/python3 sabotage.py
```

Zwei Live-Tests gegen echte Quellen (`test_e2e_live.py`, `test_egress_live.py`) sind getrennt und laufen nur von Hand.

## Starten

Nötig ist Python 3.12 oder neuer.

```bash
cd backend
python3 -m venv .venv && .venv/bin/pip install -r requirements.txt
.venv/bin/python3 main.py
```

Danach `http://localhost:8000` öffnen. Nur ansehen geht mit `.venv/bin/python3 demo.py`: eigene Datenbank, sieben erfundene Stellen, Adresse und Zugang stehen in der Ausgabe.

Unter Windows geht es auch per `start.bat`, unter macOS per `start.command`. Einstellungen sind optional, die Vorlage liegt in [`backend/.env.example`](backend/.env.example).

## Technik

Python · FastAPI · WebSockets · httpx · BeautifulSoup · scikit-learn · SQLite (FTS5) · Vanilla JS

## Grenzen

- Karriereseiten ohne strukturierte Daten werden nach Mustern zerlegt. Dabei rutschen auch Texte durch, die keine Stellen sind.
- Seiten, die ihre Stellen erst per JavaScript laden, bleiben oft leer. Einen Headless-Browser gibt es nicht.
- Beim Lesen gewöhnlicher Karriereseiten gibt es kein Größenlimit.
- Der Vermerk „beworben“ geht verloren, wenn ein neuer Lauf den alten Bestand ersetzt.
- Zwei gleichzeitige Suchläufe desselben Kontos sind nicht abgesichert.
- Der SSRF-Schutz hängt an einem internen Attribut von `httpcore`. Die Versionen sind deshalb gedeckelt, und bricht die Struktur, startet der Abruf nicht.
- Gebaut für die private Nutzung auf dem eigenen Rechner, nicht für den Betrieb im offenen Netz.

## Wie es entstanden ist

Problem, Regeln und Abnahme kommen von mir, den Code hat überwiegend Claude Code geschrieben, Codex hat gegengelesen.

---

Alle Rechte vorbehalten. Ansehen ausdrücklich erwünscht, für eine Nutzung bitte kurz melden.
