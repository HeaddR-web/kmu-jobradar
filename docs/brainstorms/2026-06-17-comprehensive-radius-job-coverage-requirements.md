---
date: 2026-06-17
topic: comprehensive-radius-job-coverage
---

# Umfassende Job-Abdeckung im Radius (BA-Standort-first + Fit-Ranking)

## Summary

Die On-Demand-Suche wird von keyword-first auf standort-first umgestellt: das volle lokale Bundesagentur-Inventar im gewählten Umkreis holen und **alles nach Fit zum Profil ranken**, statt es vorab durch ein Stichwort-Raster zu filtern. So landen die besten lokalen Treffer oben — auch bei nischigen Jobtiteln. Zeitarbeit/Personaldienstleister erscheinen, aber getaggt und unter direkten Arbeitgebern.

## Problem Frame

Echte Testläufe in dieser Phase zeigten die Kernschwäche: „business analyst ingolstadt" lieferte 0–1 Treffer, obwohl im Radius nachweislich passende Stellen offen sind. Ursache war nicht ein Bug, sondern das Abfragemodell: die Bundesagentur wird heute pro Roh-Stichwort abgefragt und matcht den Titel weitgehend literal. „Business Analyst" ergab so 0 Treffer (30 km), während eine reine Orts-Abfrage **~6216 Jobs** im selben Umkreis zurückgab — praktisch das komplette lokale Inventar. Das Tool sah also nur einen schmalen Ausschnitt dessen, was tatsächlich da ist.

Die Folge ist ein Vertrauensbruch: Wer ein Tool für „Jobs in meiner Nähe" öffnet und 0 Treffer sieht, obwohl er weiß, dass es welche gibt, hält das Produkt für kaputt — unabhängig davon, wie sauber Account, Report und Pipeline sonst laufen. Das eigentliche Versprechen ist „zeig mir, was hier offen ist und zu mir passt", und das löst nur ein Modell ein, das zuerst das ganze lokale Inventar erfasst und dann nach Passung sortiert.

## Key Decisions

- **Standort-first statt keyword-first.** Das lokale Inventar wird per Ort+Radius geholt und gerankt, nicht vorab per Roh-Stichwort gefiltert. Der literal-Match übersah reale lokale Jobs; Ranking des ganzen Inventars findet sie.
- **Vollständigkeit über günstigen Vor-Rank, nicht über Brute-Force-Bewertung.** Das volle Inventar wird billig vor-gerankt; die teure KI-Fit-Bewertung trifft nur die Top-Kandidaten. Tausende Jobs pro Suche zu bewerten wäre zu langsam/teuer (ein früherer Lauf ging auf ~13 Min).
- **„Alle Jobs im Radius" heißt diese Runde „alle BA-gelisteten Jobs im Radius".** Firmen, die ausschließlich auf der eigenen (oft JS-gerenderten) Karriereseite posten, bleiben bis zum Headless-Folgeplan unsichtbar. Bewusst benannt, damit der Erfolg nicht gegen unerreichbare 100 % gemessen wird.
- **Zeitarbeit: zeigen, taggen, abwerten.** Personaldienstleister-Anzeigen bleiben sichtbar (es sind echte Jobs), werden aber als solche markiert und unter direkten Arbeitgebern gerankt — hält Recall in dünnen Märkten, ohne das „echte-Firma"-Versprechen zu verraten.
- **Hybrid-Sequenzierung: erst die Suche, dann das Radar.** Diese Runde macht die On-Demand-Suche umfassend; der zeitgesteuerte Hintergrund-Radar plus Benachrichtigung baut auf derselben Engine auf und ist der direkte Folge-Plan.

## Requirements

**Quellen & Abdeckung**
- R1. Die On-Demand-Suche ruft die Bundesagentur nach **Ort + Radius** ab und holt das volle lokale Inventar im Umkreis, statt vorab nach dem Roh-Berufsbegriff zu filtern.
- R2. Aggregatoren bleiben als Quelle ausgeschlossen (Stepstone/Indeed/Xing/Adzuna/Arbeitnow); der Karriereseiten-Crawl bleibt diese Runde best-effort wie bisher.
- R3. Zeitarbeit-/Personaldienstleister-Anzeigen werden einbezogen, aber sichtbar als solche getaggt und im Ranking unter direkten Arbeitgebern eingeordnet.

**Ranking & Relevanz**
- R4. Alle geholten lokalen Jobs werden nach Fit zum Nutzerprofil (Kurzprofil + Freitext) gerankt, sodass die besten Treffer unabhängig vom exakten Jobtitel oben erscheinen.
- R5. Ein günstiger Vor-Rank ordnet das volle Inventar; die teure KI-Fit-Bewertung wird nur auf die Top-Kandidaten angewandt, damit Kosten und Laufzeit gedeckelt bleiben.
- R6. Jobs klar außerhalb von Ort/Radius werden nicht angezeigt — der Standort bleibt ein hartes Relevanzsignal (bestehendes Verhalten bleibt erhalten).

**Transparenz & Erwartung**
- R7. Der Such-Report zeigt den Abdeckungs-Trichter ehrlich (gefundenes lokales Inventar → bewertet → angezeigt); bei dünnem/leerem Ergebnis erklärt er den Grund (z. B. dünner lokaler Markt) und schlägt vor, den Radius zu erweitern.

## Key Flows

- F1. Umfassende lokale Suche
  - **Trigger:** Nutzer startet eine Suche mit Profil + Radius.
  - **Schritte:** Ort auflösen → volles BA-Inventar im Radius holen (ggf. vorab eingegrenzt) → günstiger Vor-Rank gegen das Profil → teure KI-Fit-Bewertung der Top-Kandidaten → Zeitarbeit taggen/abwerten → Treffer streamend ins Dashboard → Report zeigt den Trichter.
  - **Outcome:** Best-Fit-Treffer im Radius erscheinen, auch bei Nischen-Titeln; der Report macht die Abdeckung transparent.
  - **Covers:** R1, R3, R4, R5, R7.

## Acceptance Examples

- AE1. Nischen-Titel
  - **Covers R1, R4.**
  - **Given** ein nischiger (z. B. englischer) Rollentitel und ein Radius mit kaum exakten Titel-Treffern,
  - **When** die Suche läuft,
  - **Then** erscheinen verwandte/angrenzende lokale Rollen nach Fit gerankt (statt 0 Treffer).
- AE2. Zeitarbeit sichtbar abgewertet
  - **Covers R3.**
  - **Given** Personaldienstleister-Anzeigen im Inventar,
  - **When** die Ergebnisse gerendert werden,
  - **Then** erscheinen sie als „Personaldienstleister/Zeitarbeit" getaggt und unter vergleichbaren direkten Arbeitgebern.
- AE3. Ehrlicher dünner Markt
  - **Covers R7.**
  - **Given** ein echt dünner lokaler Markt,
  - **When** wenige/keine Jobs die Fit-Schwelle erreichen,
  - **Then** nennt der Report den Grund und schlägt eine Radius-Erweiterung vor, statt nur einen leeren Zustand zu zeigen.

## Success Criteria

- Der reale Fall „business analyst ingolstadt" liefert die tatsächlich vorhandenen angrenzenden lokalen Jobs (Business Intelligence, Requirements Engineer, Wirtschaftsinformatiker …) nach Fit gerankt — nicht 0–1.
- Der schnelle Durchlauf liefert brauchbare Treffer in etwa einer Minute, nicht in vielen Minuten; die Kosten pro Suche bleiben durch die gedeckelte KI-Bewertung beschränkt.
- Kein Lauf friert ein (bereits adressiert über die Pro-Firma-/Portal-Timeouts).

## Scope Boundaries

**Aufgeschoben (Folge-Plan)**
- Hintergrund-Radar: zeitgesteuerter Lauf, „nur neue Treffer"-Logik und Benachrichtigung (E-Mail) — das „einmal anlegen, dann melden"-Erlebnis, das diese Engine wiederverwendet.
- Headless-Browser + echte Firmenliste für SPA-Karriereseiten (Firmen wie SII, die nicht bei der BA posten).
- Bessere Firmen-Entdeckung jenseits von OSM (Register, BA-Arbeitgeberdaten) für den Karriereseiten-Pfad.

**Außerhalb der Produkt-Identität**
- Aggregatoren (Stepstone/Indeed/Xing/Adzuna/Arbeitnow) als Quelle — das Produkt bleibt bezahlungsneutral.

## Dependencies / Assumptions

- Die BA-API lässt sich nach Ort+Radius ohne Berufsbegriff abfragen und gibt das lokale Inventar zurück (verifiziert: ~6216 Treffer/30 km um Ingolstadt am 2026-06-17).
- Ein günstiges Vor-Rank-Signal auf Jobtext gegen Profil ist verfügbar (die Pipeline nutzt bereits eine Cosine-Ähnlichkeit).
- **Annahme:** Serverseitiges Eingrenzen vor dem Ranking (z. B. nach Berufsfeld) ist evtl. möglich — in der Planung zu prüfen; Fallback ist der Vor-Rank über das volle Inventar.

## Outstanding Questions

**Resolve Before Planning**
- Keine blockierenden offenen Punkte — die Richtung ist bestätigt.

**Deferred to Planning**
- Ob die BA-API einen nutzbaren Berufsfeld-/Kategorie-Filter bietet und wie ein Nutzer-Profil darauf gemappt wird.
- Deep-Score der Top-N im Voraus vs. „alles billig ranken + KI-Bewertung erst beim Öffnen" (UX-/Kosten-Gabel).
- Vor-Rank-Schwelle bzw. wie viele Top-Kandidaten die teure KI-Bewertung bekommen.
- Zuverlässige Erkennung von Personaldienstleistern (Arbeitgebername-Muster vs. BA-Klassifikation).
- Volumen-/Pagination-Obergrenze für die Orts-Abfrage.

## Sources / Research

- **Empirische Proben (2026-06-17, Umkreis Ingolstadt, diese Session):** Orts-Abfrage ohne Begriff → ~6216 Jobs/30 km. „Business Analyst" → 0 (30 km) / 2 (50 km); „Business Intelligence" 2/2; „Requirements Engineer" 4/4; „Wirtschaftsinformatiker" 1/6; „Controller" 8/16. SII-Karriereseite (`sii-group.com/de-DE/karriere`) → ATS-Erkennung kein Provider, Crawler 0 Segmente (JS-SPA).
- **Code-Anker:** `backend/job_portals.py` (`BundesagenturClient.search_jobs` — heutige keyword-first-Abfrage), `backend/scheduler.py` (`_run_research_pipeline`, `_build_portal_keywords`, `fetch_portal_jobs`-Aufruf), `backend/matching_engine.py` (`JobThesaurus`, `calculate_cosine_similarity`), `backend/discovery_engine.py` (`search_osm_companies` — OSM-`office`-Tag-Grenze).
- **Verwandt:** `docs/brainstorms/2026-06-16-local-company-job-radar-requirements.md` (Produkt-Pivot, Ursprung).
