---
title: "Fail-safe Link-Resolution: verlässliche kanonische URL als Default, Direktlink nur nach Live-Verifikation"
date: 2026-06-18
problem_type: architecture_pattern
category: architecture-patterns
track: knowledge
module: "backend/job_portals.py, backend/matching_engine.py, backend/scheduler.py"
tags: ["bundesagentur", "url-resolution", "dead-link", "allowlist", "verify-then-upgrade", "link-rot", "ats", "404"]
applies_when: "Eine externe Quelle liefert pro Eintrag mehrere Kandidaten-URLs (stabile kanonische vs. volatile Direkt-URL) und der ausgelieferte Link darf nie tot (404/410) sein"
---

# Fail-safe Link-Resolution: verlässliche kanonische URL als Default, Direktlink nur nach Live-Verifikation

## Context

JobRadar sourct Stellen über das Bundesagentur-Netz (BA-jobsuche-API). Jeder Treffer hat eine **stabile BA-Detailseite** (`https://www.arbeitsagentur.de/jobsuche/jobdetail/{refnr}`, löst zu 200 auf) UND oft eine vom Arbeitgeber angegebene `externeUrl` (Bewerbungslink). Ziel: der Nutzer soll **direkt beim Job landen** — aber ein hoch gerankter Treffer darf **NIE** auf einen toten Link (404) zeigen.

Konkreter Auslöser: „IT-Produktkoordinator" (Fit 85 %) verlinkte beim Klick auf eine 404-Seite. `BundesagenturClient._parse_stellenangebot` bevorzugte die `externeUrl`, die auf ein kleines, volatiles Job-Portal (`online-stellenmarkt.net`) zeigte, das 404te. Die Vertrauensentscheidung lief über eine **Blocklist** (`AGGREGATOR_HOSTS`), die diesen Host nicht kannte → der Link wurde blind als „direkt" akzeptiert. Der Verlust passierte sichtbar genau bei den attraktivsten (höchstgerankten) Treffern, die der Nutzer am ehesten klickt.

## Guidance

**1. Allowlist statt Blocklist für „darf dieser externe Link direkt gezeigt werden?" (fail-safe Default).**
Die Menge schlechter/volatiler Job-Portale ist offen und ändert sich ständig — eine Blocklist scheitert *offen*: jeder noch nicht erfasste Host gilt als vertrauenswürdig und kann einen 404 ausliefern. Stattdessen eine **Allowlist** bekannter direkter Arbeitgeber-/ATS-Hosts (`TRUSTED_ATS_HOSTS`: Personio/Workday/Softgarden/SmartRecruiters/Greenhouse/Lever/Ashby…) in `backend/matching_engine.py`. Unbekannter Host → Default ist die verlässliche BA-Detailseite. Eine unvollständige Allowlist degradiert sanft (ein echter, noch nicht gelisteter Direktlink zeigt eben die 200-BA-Seite); eine unvollständige Blocklist degradiert in einen 404. Die Kosten des Irrtums sind asymmetrisch → der sichere Zustand muss der Default sein.

**2. Verify-then-upgrade: Direktlink nur nach bestätigter Liveness, aufgelöst auf die finale Bewerbungsseite.**
Der ausgelieferte `url` bleibt per Default die BA-Detailseite. Erst kurz vor dem Speichern wird für die kleine, gerankte Save-Menge der externe Direktlink live **aufgelöst** (`job_portals.resolve_live_url`, HEAD mit GET-Fallback bei 405; **lenient**: nur 404/410/5xx/Verbindungsfehler = tot). Die Funktion folgt Redirects und gibt die **finale, bereinigte URL** zurück — Tracking-Parameter (`utm_*`/`gclid`/`fbclid`…) entfernt, sodass der Nutzer auf der „letzten" kanonischen Bewerbungsseite landet statt auf einem Redirector/Tracking-Link. Kommt eine URL zurück → der `url` des Jobs wird darauf **hochgestuft** (`scheduler._resolve_direct_urls`, nebenläufig gedeckelt via `URL_VERIFY_CONCURRENCY`/`URL_VERIFY_TIMEOUT_S`, gecrawlte Jobs ohne `ba_url` unberührt). Es ist ein **striktes Upgrade**: der schlechteste Fall ist „bleibt auf der funktionierenden BA-Seite". Das erlaubt auch, die Allowlist konservativ zu halten, ohne echte Direktlinks zu verlieren — selbst nicht-gelistete Kandidaten bekommen eine Chance, aber nur wenn sie verifizieren.

**2a. Aggregator-Check NACH dem Redirect.** Die Aggregator-Prüfung muss auf der *finalen* URL laufen, nicht nur auf der Ausgangs-`externeUrl`: manche Redirector (z. B. `persy.jobs`) leiten auf Xing/Stepstone weiter. `resolve_live_url` gibt daher "" zurück, wenn die finale URL ein Aggregator ist → der Job bleibt auf der bezahlungsneutralen BA-Seite (R4/AE1). Ein Echtdaten-Live-Test hat genau diesen Fall aufgedeckt — wäre nur die Ausgangs-URL geprüft worden, hätte das Redirect-Following still Aggregator-Links eingeschleust.

**3. refnr url-enkodieren.**
`quote(ref_nr, safe='')` beim Bauen der BA-URL — manche refnrs enthalten Sonderzeichen (z. B. `/`), die roh eingesetzt den Pfad zerlegen und selbst die „stabile" Seite 404en lassen würden.

## Why This Matters

Die Grundursache war ein **fail-open Default**: ein unbekannter Host wurde vertraut. Beide Schichten invertieren den Default auf fail-safe — direkt verlinkt wird nur bei *bekannt vertrauenswürdig* (Allowlist) **oder** *bestätigt lebend* (Verify), sonst die verlässliche kanonische Seite. Weil das Upgrade strikt von einem funktionierenden Baseline aus erfolgt, kann die Korrektur die Erreichbarkeit nie verschlechtern, nur verbessern.

„Verifiziere das Verhalten eines externen Systems, bevor du darauf baust" ist dasselbe Prozess-Muster wie im Schwester-Learning [berufsfeld-first-job-sourcing.md](berufsfeld-first-job-sourcing.md) — dort wird das BA-Sortierverhalten an Echtdaten falsifiziert, bevor eine Architektur darauf ruht; hier wird die Link-Liveness verifiziert, bevor ein Link über den verlässlichen Default hochgestuft wird.

## When to Apply

- Eine externe Quelle liefert pro Eintrag **mehrere Kandidaten-URLs**: eine stabile kanonische und eine volatile „direktere".
- Der ausgelieferte Link darf nicht tot sein, aber „direkt beim Ziel" ist die klar bessere UX.
- Vertrauensentscheidung über externe Hosts allgemein: **Allowlist**, wenn die schlechte Menge offen/volatil ist und ein Fehlvertrauen nutzer-sichtbar bricht; der Default-Ausgang für Unbekanntes muss der sichere sein.

**Grenzen (ehrlich dokumentiert):**
- Die Prüfung läuft zur **Speicherzeit** → späterer **Link-Rot** kann erneut einen toten Link erzeugen. Rot-fest wäre ein **Klick-Zeit-Redirect-Endpunkt** (`/api/jobs/{id}/go`, der erst beim Klick prüft und sonst auf die BA-Seite zurückfällt) — als Folge-Option vorgemerkt; kostet dann nur bei echtem Klick Rechenleistung.
- **Soft-404** (eine entfernte Stelle, die trotzdem HTTP 200 liefert) ist per Statuscode nicht erkennbar und entkommt `url_is_alive`.

## Examples

**Allowlist statt Blocklist (`backend/matching_engine.py`):**
```python
TRUSTED_ATS_HOSTS = (
    "personio.de", "personio.com", "jobs.personio.de",
    "myworkdayjobs.com", "softgarden.io", "softgarden.de",
    "smartrecruiters.com", "greenhouse.io", "lever.co", "ashbyhq.com", ...
)

def is_trusted_ats_url(url: str) -> bool:
    host = urlparse(url).netloc.lower()
    return any(h in host for h in TRUSTED_ATS_HOSTS)
```

**Default fail-safe auf die BA-Seite (`BundesagenturClient._parse_stellenangebot`):**
```python
ba_url = f"https://www.arbeitsagentur.de/jobsuche/jobdetail/{quote(ref_nr, safe='')}" if ref_nr else ""
if externe_url and is_trusted_ats_url(externe_url) and not is_aggregator_url(externe_url):
    url = externe_url            # vertrauenswürdiger Direktlink
elif ba_url:
    url = ba_url                 # verlässliche arbeitsagentur.de-Detailseite (Default)
else:
    url = externe_url            # letzter Ausweg (refnr-los)
```

**Auflösen auf die finale, bereinigte URL (`job_portals.resolve_live_url`):**
```python
resp = await client.head(url, headers=headers)
if resp.status_code == 405:                        # HEAD nicht erlaubt -> GET
    resp = await client.get(url, headers=headers)
if resp.status_code in (404, 410) or resp.status_code >= 500:
    return ""                                      # tot -> Aufrufer bleibt bei BA
final = _strip_tracking(str(resp.url))             # finale URL nach Redirects, ohne utm/gclid/...
return "" if is_aggregator_url(final) else final   # Aggregator-Redirect (z.B. persy->xing) -> BA
```

**Verify-then-upgrade auf der Save-Menge (`scheduler._resolve_direct_urls`):**
```python
targets = [j for j in jobs
           if j.get("externe_url") and j.get("ba_url")
           and j.get("url") == j.get("ba_url")          # aktuell BA-Default
           and not is_aggregator_url(j["externe_url"])]  # Vorfilter auf Ausgangs-URL
async def _upgrade(job):
    async with sem:
        final = await resolve_live_url(job["externe_url"], URL_VERIFY_TIMEOUT_S)
        if final:
            job["url"] = final                          # finale, bereinigte Bewerbungs-URL
```

**Regressionstests (`backend/test_sources.py`):**
- `test_ba_aggregator_url_falls_back_to_ba_detail` — u. a. der exakte 404-Host `online-stellenmarkt.net` → BA-Detail-Fallback; Stepstone (Aggregator) → BA; Personio (Trusted-ATS) → bleibt direkt; kein Aggregator-Link überlebt.
- `test_direct_url_upgrade` — mockt `url_is_alive` (nur `acme.de` „lebt"): lebender Link → Upgrade auf Direktlink, toter → bleibt BA (kein 404), Aggregator → nie hochgestuft, gecrawlter Job ohne `ba_url` → unberührt.

**Verifiziert:** Live am echten „IT-Produktkoordinator" — `externeUrl` antwortete 200 → Link auf den Direktlink hochgestuft (statt vorher 404).
