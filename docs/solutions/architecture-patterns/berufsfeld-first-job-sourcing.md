---
title: "Standort-/Berufsfeld-first Job-Sourcing und die BA-Recency-Falle"
date: 2026-06-17
problem_type: architecture_pattern
category: architecture-patterns
track: knowledge
module: "backend/job_portals.py, backend/berufsfeld_map.py, backend/scheduler.py"
tags: ["bundesagentur", "job-sourcing", "berufsfeld", "fit-ranking", "api-gotcha", "falsifikations-gate"]
applies_when: "Jobs aus der Bundesagentur-API nach Standort holen und ranken; Entscheidung zwischen keyword-first und standort-first Sourcing"
---

# Standort-/Berufsfeld-first Job-Sourcing und die BA-Recency-Falle

## Context

JobRadar soll „möglichst alle passenden Jobs im Radius" finden, nicht nur einen keyword-limitierten Ausschnitt. Die alte Pipeline fragte die Bundesagentur pro Roh-Stichwort ab (`was`-Parameter). Das matcht literal und verfehlt Nischen-/Variantentitel: „Business Analyst" → 0 Treffer im 30-km-Umkreis Ingolstadt, obwohl dort nachweislich passende Stellen offen sind.

Naheliegende „Lösung": die BA nur nach **Ort+Radius** abfragen (das volle lokale Inventar holen) und alles nach Profil-Fit ranken. Beim Bau stellte sich heraus, dass die naive Variante davon scheitert — dokumentiert hier, damit der nächste Anlauf direkt den funktionierenden Weg nimmt.

## Guidance

**1. Die BA-Orts-Abfrage ist recency-sortiert und hat KEINEN Sort-Parameter.**
Eine reine Orts-Abfrage (`wo`+`umkreis`, ohne `was`) an `rest.arbeitsagentur.de/jobboerse/jobsuche-service/pc/v6/jobs` liefert die Treffer **nach Aktualität** (neueste zuerst). Es gibt keinen Relevanz-/Sort-Parameter. Folge: ein „fetch top-N und ranke"-Ansatz schneidet relevante Nischenrollen weg, **bevor** das Fit-Ranking sie überhaupt sieht.
Empirisch (Ingolstadt, 30 km, letzte 90 Tage): **4799** Jobs total, in den **neuesten 600** kein einziger Analyst-/BI-/Requirements-Titel (nur 7 Controller, erster auf Rang 112).

**2. Stattdessen serverseitig per `berufsfeld` eingrenzen — die gültigen Werte liefert die API selbst.**
Mit `facetten=berufsfeld` gibt die API alle gültigen Berufsfeld-Werte als Facetten zurück (116 KldB-basierte Felder mit Treffer-Counts für den Radius). `berufsfeld=Informatik` grenzt 4799→71 ein. Ein Beruf→Berufsfeld-Mapping (`backend/berufsfeld_map.py`) wählt die passenden Felder; pro Feld wird das (kleine, on-topic) Inventar geholt, vereinigt und **komplett** gerankt. Der Beruf wird so zum **Ranking-Signal + Feld-Selektor**, nicht zum literalen Quellfilter.

**3. Vor-Rank braucht Synonym-Expansion (das Cosine ist nur lexikalisch).**
`MatchingEngine.calculate_cosine_similarity` ist 2-Dokument-TF-IDF — reine Token-Überlappung. „Business Analyst" überlappt fast nicht mit „Requirements Engineer". Den Profil-Referenztext daher mit `JobThesaurus.get_synonyms` anreichern, sonst kappt der Vor-Rank Nachbarrollen weg.

**4. Zeitarbeit/Vermittler: Marken + Anzeigentext, nicht nur Namensmuster. Und Flags read-time ableiten.**
Generische Namensmuster (`zeitarbeit`, `…arbeit GmbH`) verfehlen die größten Agenturen (Randstad, Hays, Manpower, Orizon…). Brauchen eine **Marken-Liste** + **Anzeigentext-Signale** („Arbeitnehmerüberlassung", „für unseren Kunden"). Das `is_staffing`-Flag **zur Lesezeit** ableiten (`matching_engine.is_staffing_agency` in `main.get_jobs`), nicht persistieren — sonst überschreibt ein Sibling-Schreibpfad (`recalculate_all_job_scores` rewritet `parsed_json`) es still.

## Why This Matters

Der teuerste Fehler wäre gewesen, die gesamte „location + Deckel + Vor-Rank"-Architektur zu bauen und erst im Betrieb zu merken, dass sie Nischenrollen unsichtbar verschluckt — schlimmer als das alte 0-Treffer-Problem, weil der Verlust *innerhalb* des Vor-Ranks passiert und nicht sichtbar ist.

**Der eigentliche Hebel ist ein Prozess-Muster: das Echtdaten-Falsifikations-Gate.** Der Plan hatte in der betreffenden Unit eine Verifikation, die **vor** dem Bau an echten Daten prüft, ob die geplante Mechanik die bekannten Nachbarrollen überhaupt in die Top-N hebt. Dieses Gate hat die ursprüngliche Architektur widerlegt und den Pivot zu berufsfeld-first ausgelöst — bevor Code verschwendet wurde. Wenn eine Architektur auf einer unbewiesenen Annahme über externes Verhalten (hier: BA-Sortierung) ruht, gehört diese Annahme an echten Daten falsifiziert, bevor man darauf baut.

## When to Apply

- Beim Sourcing aus der BA-jobsuche-API: immer prüfen, ob ein Filter serverseitig existiert (`facetten=<feld>` listet gültige Werte), statt clientseitig zu deckeln.
- Wenn eine Rank-/Filter-Architektur darauf beruht, dass eine externe API „relevant genug" sortiert: diese Annahme falsifizieren, bevor gebaut wird.
- Bei lexikalischem Matching gegen Freitext-Profile: Synonym-Expansion einplanen (TF-IDF kann keine Semantik).
- Bei „getaggt + abgewertet, nie gelöscht"-Anforderungen: Demotion nur im Display-/Sort-Wert, nie im gespeicherten Score; abgeleitete Flags read-time berechnen, wenn mehrere Schreibpfade die Zeile anfassen.

## Examples

**Gültige Berufsfeld-Werte entdecken (statt raten):**
```
GET …/jobs?wo=85049&umkreis=30&size=1&facetten=berufsfeld
→ facetten.berufsfeld: { "Informatik": 71, "Rechnungswesen, Controlling und Revision": 76,
                          "IT-Systemanalyse, -Anwendungsberatung und -Vertrieb": 21, … }  (116 Felder)
```
`berufsfeld=IT` und `berufsfeld=Wirtschaft` liefern 0 — nur die exakten Facetten-Strings sind gültig.

**Vorher/Nachher (Sourcing-Modell):**
- Vorher: `search_jobs(was="Business Analyst", wo, umkreis)` → 0 Treffer (literal-Match).
- Nachher: `map_profession_to_berufsfelder("Business Analyst")` → `[Informatik, IT-Systemanalyse…, Unternehmensorganisation…, Rechnungswesen/Controlling, Softwareentwicklung]` → pro Feld `search_jobs_by_location(wo, umkreis, berufsfeld=…)` → vereinigen → synonym-expandierter Vor-Rank → KI-Fit-Bewertung der Top-N. Fokussiertes, relevantes Pool statt Recency-Firehose.
