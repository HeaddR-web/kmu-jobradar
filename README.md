# JobRadar

[![Tests](https://github.com/HeaddR-web/kmu-jobradar/actions/workflows/tests.yml/badge.svg)](https://github.com/HeaddR-web/kmu-jobradar/actions/workflows/tests.yml)

Viele Stellen kleiner und mittlerer Firmen stehen in keinem großen Jobportal. JobRadar sucht deshalb vom Ort aus: Es holt das lokale Stellen-Inventar im Umkreis, findet die Karriereseiten und Bewerbungs-Boards der Firmen dort und sortiert die Treffer nach Passung zu einem Profil.

Ein privates Werkzeug für die eigene Jobsuche. Dieses Repository ist eine bereinigte Fassung zum Ansehen.

![Job-Screener mit sieben Stellen, bewertet nach Passung zum Suchbegriff IT Prozessautomatisierung](bilder/screener.png)

Demo-Modus mit erfundenen Firmen und Stellen, die Bewertung rechnet echt.

## Wie es arbeitet

1. **Standort zuerst.** Ort und Radius bestimmen das Inventar, der eingegebene Beruf wird auf Berufsfelder der Bundesagentur für Arbeit abgebildet und dient als Filter und Ranking-Signal, nicht als wörtlicher Suchbegriff.
2. **Quellen.** Bundesagentur für Arbeit als Hauptquelle, dazu Firmen aus OpenStreetMap und deren Karriereseiten sowie strukturierte Bewerbungs-Boards (u. a. Personio, Greenhouse, Lever, Recruitee, SmartRecruiters). Aggregatoren wie Stepstone oder Indeed sind bewusst ausgeschlossen.
3. **Gestufte Extraktion.** Erst `JobPosting`-Daten nach schema.org, dann `sitemap.xml`, dann Haupttext. Kein Headless-Browser im Normalfall.
4. **Ranking in zwei Stufen.** Ein günstiger Vor-Rank (Kosinus-Ähnlichkeit, scikit-learn) über alle Kandidaten, danach eine genauere Bewertung nur der besten Treffer. Zeitarbeits-Anzeigen werden erkannt und abgewertet, aber nicht gelöscht.
5. **Links, die funktionieren.** Ausgeliefert wird die stabile Detailseite der Bundesagentur. Der direkte Link zur Firma ersetzt sie nur, wenn er vorher als erreichbar geprüft und von Tracking-Parametern bereinigt wurde.

Die Begriffe dazu stehen in [CONCEPTS.md](CONCEPTS.md), Pläne und Entscheidungen in [`docs/`](docs).

## Sicherheit

Der Crawler ruft fremde Adressen auf, deshalb:

- **Schutz vor SSRF:** Nur `http`/`https`, private und interne Adressen werden abgewiesen, die aufgelöste IP wird für die Verbindung festgehalten (kein DNS-Rebinding).
- **Gespeichertes XSS:** Links aus fremden Quellen werden vor der Anzeige geprüft.
- **Mehrere Nutzer:** Anmeldung, getrennte Daten je Nutzer, Fortschrittsmeldungen nur an den Besitzer einer Suche.

## Tests

13 Testdateien unter [`backend/`](backend) kommen ohne Netz aus, darunter URL-Sicherheit, Nutzer-Isolation, Migration, Suchlauf und Quellen. Sie laufen alle bei jedem Push auf GitHub. Lokal startet man sie einzeln:

```bash
cd backend
python3 -m venv .venv && .venv/bin/pip install -r requirements.txt
.venv/bin/python3 test_quality.py --unit
.venv/bin/python3 test_integration.py
```

Zwei Live-Tests gegen echte Quellen (`test_e2e_live.py`, `test_egress_live.py`) sind getrennt und laufen nur von Hand.

## Starten

```bash
cd backend
.venv/bin/python3 main.py
```

Danach `http://localhost:8000` öffnen. Nur ansehen geht mit `.venv/bin/python3 demo.py`: eigene Datenbank, sieben erfundene Stellen, Adresse und Zugang stehen in der Ausgabe.

Unter Windows geht es auch per `start.bat`, unter macOS per `start.command`. Einstellungen sind optional, die Vorlage liegt in [`backend/.env.example`](backend/.env.example).

## Technik

Python · FastAPI · WebSockets · httpx · BeautifulSoup · scikit-learn · SQLite (FTS5) · Vanilla JS

---

Alle Rechte vorbehalten. Ansehen ausdrücklich erwünscht, für eine Nutzung bitte kurz melden.
