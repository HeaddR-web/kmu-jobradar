---
title: "feat: Standort-first Radius-Suche mit Fit-Ranking"
type: feat
date: 2026-06-17
origin: docs/brainstorms/2026-06-17-comprehensive-radius-job-coverage-requirements.md
---

# feat: Standort-first Radius-Suche mit Fit-Ranking

## Summary

Die On-Demand-Suche wird von keyword-first auf standort-first umgestellt: die Bundesagentur wird nach Ort + Radius (ohne Suchbegriff) abgefragt, das gedeckelte lokale Inventar günstig vor-gerankt und nur die Top-Kandidaten teuer per KI nach Fit bewertet. Der getippte Beruf wird zum Ranking-Signal statt zum BA-Filter. Zeitarbeit/Personaldienstleister erscheinen, aber getaggt und abgewertet.

## Problem Frame

Heute fragt die Pipeline die Bundesagentur pro Roh-Stichwort ab (`fetch_portal_jobs` → `_build_portal_keywords`), und die BA matcht den `was`-Parameter weitgehend literal. „Business Analyst" ergab so 0 Treffer im 30-km-Umkreis Ingolstadt, während eine reine Orts-Abfrage ~6216 Jobs zurückgab — das Tool sah nur einen schmalen Ausschnitt. Der Beruf gehört nicht in den Quellfilter, sondern ins Ranking: erst alles Lokale holen, dann nach Passung sortieren. (Siehe origin: `docs/brainstorms/2026-06-17-comprehensive-radius-job-coverage-requirements.md`.)

---

## Requirements

**Quellen & Abdeckung**
- R1. Die On-Demand-Suche holt das BA-Inventar per Ort + Radius (ohne `was`-Filter) und deckt damit das lokale Inventar im Umkreis ab. (origin R1)
- R2. Aggregatoren bleiben ausgeschlossen; der Karriereseiten-Crawl bleibt diese Runde best-effort wie bisher. (origin R2)
- R3. Zeitarbeit-/Personaldienstleister-Anzeigen werden einbezogen, als solche getaggt und im Ranking unter direkten Arbeitgebern eingeordnet. (origin R3)

**Ranking & Relevanz**
- R4. Alle geholten lokalen Jobs werden nach Fit zum Profil (Kurzprofil + Freitext) gerankt; der getippte Beruf ist Ranking-Signal, nicht BA-Filter. (origin R4)
- R5. Ein günstiger Vor-Rank ordnet das volle (gedeckelte) Inventar; die teure KI-Fit-Bewertung trifft nur die Top-N Kandidaten. (origin R5)
- R6. Jobs klar außerhalb von Ort/Radius werden nicht angezeigt — der Standort bleibt hartes Relevanzsignal (bestehendes Verhalten erhalten). (origin R6)

**Transparenz**
- R7. Der Such-Report zeigt den erweiterten Trichter (lokales Inventar → vor-gerankt → KI-bewertet → angezeigt) und erklärt dünne/leere Ergebnisse mit Radius-Hinweis. (origin R7)

---

## Key Technical Decisions

- KTD1. Standort-first-Abfrage: Eine neue `BundesagenturClient`-Methode fragt Ort + Radius ohne `was` ab; der Beruf wandert ins Ranking. Begründung: der literal `was`-Match ließ reale lokale Jobs fallen (empirisch „Business Analyst" 0 @30 km vs. ~6216 ortsbasiert).
- KTD2. Gedeckelte Kosten über Vor-Rank + Top-N: die vorhandene `MatchingEngine.calculate_cosine_similarity` rankt das Inventar gegen das Profil; nur die Top-N gehen in `evaluate_fit_with_llm`. Begründung: ~6216 Jobs pro Suche per Gemini zu bewerten ist zu langsam/teuer (früherer Lauf ~13 Min). Der bestehende `MIN_SAVE_SCORE`-Gate filtert danach wie gehabt. **Achtung (Review):** `calculate_cosine_similarity` ist 2-Dokument-TF-IDF — rein lexikalische Token-Überlappung ohne Semantik. „Business Analyst" überlappt fast nicht mit „Requirements Engineer"/„Business Intelligence". Damit der Vor-Rank Nischen-Nachbarrollen nicht *vor* der KI wegkappt, MUSS der Profil-Referenztext über `JobThesaurus.get_synonyms` expandiert werden (gleicher Wortschatz wie der Deep-Scorer). Ohne das ist die Vor-Rank-Vokabular enger als der Scorer, den er gated.
- KTD3. Volumen-Deckel auf die Orts-Abfrage (`BA_LOCATION_MAX_RESULTS`, Start ~400): nicht das gesamte Inventar holen. Begründung: Latenz/Quota; echte Vollständigkeit über Zeit ist Aufgabe des Radars (Folge-Plan). Tunbare Konstante.
- KTD4. Zeitarbeit-Erkennung über Arbeitgebername-Muster + Ranking-Penalty, keine Ausschluss-Filterung. Begründung: BAs `zeitarbeit=false` fängt „Arbeitsvermittlung"/„… Arbeit GmbH" nicht (empirisch: DEKRA Arbeit, KMS Zeitarbeit kamen durch). Recall halten, abwerten.
- KTD5. Berufsfeld-Eingrenzung **zuerst validieren** (nicht als optionale Kür): wenn die BA-API einen nutzbaren `berufsfeld`-/Kategorie-Parameter bietet, schrumpft der Kandidaten-Pool auf thematisch nahe Jobs — dann reicht der lexikalische Vor-Rank und der Deckel deckt einen viel größeren Teil des *relevanten* Inventars. Der reine Vor-Rank-Fallback erbt das Recall-Risiko aus KTD2 + dem ungeordneten Deckel (KTD3). Begründung (Review): der vermeintlich „sichere" Fallback ist die riskantere Variante — also `berufsfeld` in U1 früh prüfen, nicht ans Ende schieben. Das Design darf trotzdem nicht hart davon abhängen (Fallback bleibt der expandierte Vor-Rank).
- KTD6. KI-Bewertung der Top-N im Voraus (nicht lazy beim Öffnen): behält das bestehende „Treffer streamen ein, schon bewertet"-Modell (`_persist_and_emit_job` + `job_scored`-Events) und den Report-Trichter. Begründung: minimaler Umbau, konsistente UX; Lazy-Scoring bleibt eine spätere Option.

---

## High-Level Technical Design

Der neue Such-Trichter für die On-Demand-Suche (Karriereseiten-Crawl bleibt als best-effort-Zweig parallel erhalten):

```mermaid
flowchart TB
  A[Suche: Ort + Radius + Profil/Beruf] --> B[BA Orts-Abfrage<br/>ohne was, gedeckelt]
  A --> C[Karriereseiten-Crawl<br/>best-effort, wie bisher]
  B --> D[Kandidaten-Pool<br/>dedupliziert]
  C --> D
  D --> E[Günstiger Vor-Rank<br/>Cosine gegen Profil]
  E --> F[Top-N Kandidaten]
  F --> G[KI-Fit-Bewertung<br/>evaluate_fit_with_llm]
  G --> H{Score >= MIN_SAVE_SCORE?}
  H -->|ja| I[Zeitarbeit taggen + Penalty<br/>speichern + streamen]
  H -->|nein| J[verworfen]
  I --> K[Report-Trichter:<br/>Inventar → vor-gerankt → bewertet → gezeigt]
```

Der Beruf fließt in E (Cosine) und G (Gemini-Prompt) als Ranking-Signal, nicht mehr in B als Filter.

---

## Implementation Units

### U1. Standort-first BA-Abfrage

- Goal: Eine Methode, die das BA-Inventar per Ort + Radius ohne `was` holt, paginiert bis zum Deckel, und dieselben Job-Dicts liefert wie die bestehende Abfrage.
- Requirements: R1, R6.
- Dependencies: keine.
- Files: `backend/job_portals.py` (neue Methode in `BundesagenturClient`, z. B. `search_jobs_by_location`; `BA_LOCATION_MAX_RESULTS`-Konstante), `backend/test_sources.py`.
- Approach: Die bestehende `search_jobs` als Vorlage nehmen, aber den `was`-Parameter weglassen, `wo`/`umkreis` setzen, über Seiten bis `BA_LOCATION_MAX_RESULTS` paginieren und an `maxErgebnisse` abbrechen. Parsing/Mapping (`titel`, `arbeitgeber`, `arbeitsort`, `externeUrl`-Aggregatorfilter via `is_aggregator_url`, `expires_at`) unverändert wiederverwenden. `source` bleibt `bundesagentur`. **Zwei review-getriebene Pflichtpunkte:** (1) `zeitarbeit:"false"` aus der Vorlage **entfernen** (sonst filtert die BA Vermittler-Anzeigen serverseitig weg, bevor U4 sie taggen kann → R3 gebrochen). (2) Die BA-API liefert heute **keinen Sort-Parameter** — die Default-Reihenfolge der ~6216 Treffer ist undokumentiert; in U1 empirisch bestimmen (vermutlich Recency). Ist sie recency-basiert, holt der ~400er-Deckel nur den „Kopf" der Liste → relevante ältere Jobs erreichen den Vor-Rank nie. Das ist der Grund, `berufsfeld` (KTD5) früh zu prüfen und den Deckel/Recall in den Risks zu führen.
- Patterns to follow: `BundesagenturClient.search_jobs` (Pagination, Header, `_city_to_plz`, Aggregator-Link-Filter).
- Test scenarios:
  - Covers R1. Mock der httpx-Antwort mit zwei Seiten Stellenangeboten → Methode gibt alle geparsten Jobs zurück, ohne `was` im Request (Param-Assertion).
  - Covers R3. Mock enthält eine Zeitarbeit-Anzeige → sie ist im Output vorhanden (kein `zeitarbeit:"false"` im Request — Param-Assertion), damit U4 sie überhaupt taggen kann.
  - Deckel: Mock liefert mehr als `BA_LOCATION_MAX_RESULTS` → Ergebnis ist auf den Deckel gekappt, Pagination stoppt.
  - Aggregator-`externeUrl` → URL fällt auf die `arbeitsagentur.de`-Detailseite zurück (bestehendes Verhalten erhalten).
  - Leere `stellenangebote`-Liste → leere Rückgabe, kein Crash.
- Verification: Die Methode liefert für einen gemockten Orts-Treffersatz das volle (gedeckelte) Inventar ohne Beruf-Filter; bestehende Aggregator-/Parsing-Tests bleiben grün.

### U2. Pipeline auf standort-first umstellen

- Goal: Im On-Demand-Lauf wird der BA-Teil über die Orts-Abfrage (U1) gespeist; der Beruf filtert die BA-Quelle nicht mehr, sondern bleibt Ranking-/Crawl-Signal.
- Requirements: R1, R2, R4.
- Dependencies: U1.
- Files: `backend/scheduler.py` (`_run_research_pipeline` — die `fetch_portal_jobs`/`portal_tasks`-Erzeugung), ggf. `backend/job_portals.py` (`fetch_portal_jobs` akzeptiert einen Standort-Modus).
- Approach: Den keyword-first-Portalpfad für die On-Demand-Suche durch die Orts-Abfrage ersetzen (`_build_portal_keywords` entfällt für die BA-Quelle; der Karriereseiten-Crawl + dessen `core_keywords`/`profession_keywords`-Filter bleiben unverändert best-effort). Die Orts-BA-Jobs landen wie bisher im Kandidaten-Pool vor Dedup/Matching. Pro Stadt eine Orts-Abfrage statt N Keyword-Abfragen. **Review-Guardrail:** Der Autopilot-Pfad (`_run_autopilot_loop`) ruft `fetch_portal_jobs` keyword-first und bleibt diese Runde bewusst unangetastet (deaktiviert, gehört zum Radar-Folge-Plan) — jede Signatur-Änderung an `fetch_portal_jobs` muss rückwärtskompatibel zum Autopilot-Aufrufer bleiben.
- Patterns to follow: bestehende `portal_tasks`-Erzeugung + `PORTAL_FETCH_BUDGET_S`-Timeout (bleibt), Merge in `all_scraped_jobs`.
- Test scenarios:
  - Covers R1, R4. Integrationstest (gemockte BA-Orts-Abfrage + gemockter `discover_jobs`): die Pipeline holt BA-Jobs ohne Beruf-Filter und führt sie mit Karriereseiten-Jobs im Pool zusammen.
  - Der Beruf-Freitext beeinflusst weiterhin den Karriereseiten-Crawl-Filter, nicht die BA-Quelle (Assertion: BA-Aufruf erhält keinen Beruf).
  - Aggregatoren bleiben außen vor (R2): kein Adzuna/Arbeitnow-Pfad reaktiviert.
- Verification: Ein On-Demand-Lauf zieht das lokale BA-Inventar standortbasiert; `test_integration.py` läuft mit angepasstem Mock grün.

### U3. Vor-Rank + gedeckelte KI-Bewertung

- Goal: Vor der teuren KI-Bewertung das gesamte Kandidaten-Set günstig nach Profil-Fit vorranken und nur die Top-N tief bewerten.
- Requirements: R4, R5.
- Dependencies: U2.
- Files: `backend/scheduler.py` (die `eval_results`/`_eval_job`-Phase), `backend/matching_engine.py` (Vor-Rank-Helfer falls nötig), `backend/test_quality.py` oder neu `backend/test_ranking.py`.
- Approach: Vor der `asyncio.gather`-KI-Bewertung alle `unique_jobs` per `calculate_cosine_similarity` gegen einen Profil-Referenztext ranken, absteigend sortieren und auf `PRERANK_TOP_N` (Start ~120, tunbare Konstante) kürzen. Nur diese gehen in `evaluate_fit_with_llm`; der bestehende `MIN_SAVE_SCORE`-Gate filtert danach. **Zwei review-getriebene Pflichtpunkte:** (1) Der Profil-Referenztext wird **per `JobThesaurus.get_synonyms` expandiert** (s. KTD2) — sonst rankt das lexikalische Cosine Nischen-Nachbarrollen nicht hoch genug und kappt sie weg. (2) Der heutige Vorfilter ist KEIN reiner Cosine-Cut, sondern zweistufig: `quick_sim < 0.04` **und dann** `_rule_based_matching(...).fit_score < 25` (eine Rettungsleine für lexikalisch unähnliche, aber relevante Jobs). Diese Rettungsleine NICHT ersatzlos streichen: entweder den Rule-Based-Score in den Vor-Rank einmischen, oder als Floor-Filter vor dem Top-N-Cut behalten. Eine reine Cosine-Trunkierung allein würde Recall verlieren.
- Patterns to follow: vorhandene `calculate_cosine_similarity`-Nutzung in `_eval_job`; `JOB_SAVE_COMMIT_BATCH`-Streaming bleibt.
- Test scenarios:
  - Covers R5. Kandidaten-Set größer als `PRERANK_TOP_N` → nur Top-N (nach Cosine) erreichen die KI-Bewertung; der Rest wird nicht teuer bewertet (Mock zählt `evaluate_fit_with_llm`-Aufrufe).
  - Covers R4. Bei nischigem Beruf ranken thematisch nahe Jobs (z. B. Business Intelligence) über fachfremde — Cosine-Ranking-Assertion mit Beispiel-Texten.
  - Kandidaten-Set kleiner als `PRERANK_TOP_N` → alle werden bewertet, kein Fehler.
  - `MIN_SAVE_SCORE`-Gate greift weiterhin auf den bewerteten Top-N.
- Verification: Pro Suche werden höchstens `PRERANK_TOP_N` KI-Bewertungen ausgelöst, unabhängig von der Inventar-Größe; die angezeigten Treffer sind die fit-stärksten. **Echtdaten-Falsifikation vor dem Bau-Abschluss (Review):** das reale Ingolstadt-Inventar holen, `profile_ref` für „Business Analyst" bauen, vor-ranken und prüfen, ob die bekannten Nachbarrollen (Business Intelligence, Requirements Engineer, Wirtschaftsinformatiker) tatsächlich in die Top-N fallen. Tun sie das nicht, muss das Vor-Rank-Signal geändert werden (mehr Synonym-Expansion oder Embedding-Cosine), bevor die Architektur steht — der synthetische Beispieltest allein beweist das nicht.

### U4. Zeitarbeit-Erkennung + Abwertung

- Goal: Personaldienstleister-Anzeigen erkennen, taggen und im Ranking unter direkten Arbeitgebern einordnen — ohne sie auszuschließen.
- Requirements: R3.
- Dependencies: U3.
- Files: `backend/scheduler.py` und/oder `backend/matching_engine.py` (Erkennung + Penalty), `backend/test_quality.py`.
- Approach: Eine `is_staffing_agency(name)`-Heuristik über eine dedizierte `STAFFING_KEYWORDS`-Konstante (im `BAD_COMPANY_KEYWORDS`/`is_excluded`-Stil, aber getrennte Liste). **Zwei review-getriebene Pflichtpunkte:** (1) **Wort-/Suffix-genaues** Matching, kein bloßes Substring — `zeitarbeit`, `personaldienstleist`, `arbeitsvermittlung`, `personalservice` als ganze Tokens; **niemals** bare `arbeit` oder bare `personal` (sonst False-Positives auf echte Arbeitgeber wie „Arbeiterwohlfahrt/AWO", „… Personal AG"). (2) Der Penalty darf einen Job **nie löschen**: Treffer bekommen ein `is_staffing`-Flag und werden NUR als nachgelagerte Sortier-Demotion behandelt (z. B. Tie-Break/Absenkung in der finalen `fetchJobs()`-Ordnung), angewandt **nach** dem `MIN_SAVE_SCORE`-Gate — kein Abzug, der den Score unter die Schwelle drückt und den Job aus dem Bestand wirft. Tag + Flag werden im `job_scored`-Payload mitgegeben.
- Patterns to follow: `BAD_COMPANY_KEYWORDS`-Modulkonstante + `is_excluded`-Stil; bestehendes `sourceBadge(source)` im Frontend; `_persist_and_emit_job`-Payload-Form.
- Test scenarios:
  - Covers AE2 / R3. Job von „KMS Zeitarbeit GmbH" → als Personaldienstleister getaggt und in der Ordnung unter vergleichbarem direktem Arbeitgeber, aber weiterhin im Bestand (nicht gelöscht).
  - Direkter Arbeitgeber („Surteco GmbH") → kein Tag, keine Demotion.
  - Grenzfall „DEKRA Arbeit GmbH" → erkannt (Suffix-Muster, nicht bare `arbeit`).
  - False-Positive-Schutz: „Arbeiterwohlfahrt (AWO)" und „… Personal AG" → NICHT getaggt (Wort-/Suffix-genaues Matching).
  - Score-Cliff: ein Vermittler-Job mit Fit knapp über `MIN_SAVE_SCORE` bleibt nach Demotion im Bestand (Demotion ist Sortierung, kein Score-Abzug unter die Schwelle).
- Verification: Vermittler-Anzeigen sind sichtbar getaggt und ranken unter direkten Arbeitgebern; kein echter Job wird durch die Heuristik gelöscht; legitime Arbeitgeber mit `arbeit`/`personal` im Namen werden nicht fälschlich getaggt.

### U5. Report-Trichter + Tag-Anzeige

- Goal: Der bestehende Such-Report zeigt den erweiterten Trichter, und Vermittler-Treffer sind im Dashboard als solche erkennbar.
- Requirements: R3, R7.
- Dependencies: U3, U4.
- Files: `backend/scheduler.py` (das `completed`-Event `stats`), `frontend/app.js` (`renderSearchReport`, `appendStreamedJob`), `frontend/index.html` (Report-Karte, vorhanden).
- Approach: Die `stats` im `completed`-Event um die neuen Trichterstufen erweitern (lokales Inventar geholt → vor-gerankt/Top-N → KI-bewertet → angezeigt). `renderSearchReport` um die zusätzlichen Chips ergänzen; der Leer-/Dünn-Hinweis bleibt und betont die Radius-Erweiterung. Das Vermittler-Tag (U4) als kleines Badge an der Job-Zeile rendern (Vorbild: bestehendes `sourceBadge`). **Zwei review-getriebene Pflichtpunkte:** (1) Das `is_staffing`-Flag **persistieren** (über das bestehende `parsed_json`-Feld, das `/api/jobs` ohnehin zurückgibt) — sonst verschwindet das Badge nach dem finalen `fetchJobs()`-Reconcile/Reload, weil das Streaming-Payload transient ist. (2) Wenn die KI-Bewertung das Zeit-Budget reißt und mitten in den Top-N abbricht, muss der Report „K von N bewertet (Zeitlimit)" statt eines scheinbar vollständigen Ergebnisses zeigen — sonst ist verlorener Recall unsichtbar (R7).
- Patterns to follow: die in dieser Session ergänzten `renderSearchReport`/`_reportChip` und das `stats`-Objekt im `completed`-Broadcast.
- Execution note: rein additiv zur bestehenden Report-Logik; keine neue Verkabelung des WebSocket-Pfads.
- Test scenarios:
  - Covers R7. `stats` mit Inventar=200, Top-N=120, bewertet=120, gezeigt=8 → Report zeigt die Trichter-Chips korrekt.
  - Covers R3. Job mit Vermittler-Tag → Badge erscheint an der Job-Zeile UND bleibt nach `fetchJobs()`-Reconcile/Reload erhalten (Flag aus `parsed_json`, nicht nur Stream-Payload).
  - 0 angezeigt trotz Inventar>0 → Hinweis erklärt „dünn/zu streng" und schlägt Radius-Erweiterung vor.
  - Zeit-Budget gerissen → Report zeigt „K von N bewertet (Zeitlimit)" statt scheinbar vollständig.
  - Test expectation: Frontend-Verhalten primär manuell/visuell verifiziert (kein JS-Testrunner im Repo); Backend-`stats` über einen Scheduler-Unit-Check.
- Verification: Nach einem Lauf zeigt der Report die vier Trichterstufen, Vermittler-Treffer tragen ein Badge, und der Leerfall ist selbsterklärend.

---

## Acceptance Examples

- AE1. Nischen-Titel (Covers R1, R4)
  - Given ein nischiger Beruf und ein Radius mit kaum exakten Titel-Treffern,
  - When die Suche läuft,
  - Then erscheinen verwandte lokale Rollen nach Fit gerankt (statt 0), weil die BA standortbasiert geholt und per Profil gerankt wird.
- AE2. Zeitarbeit sichtbar abgewertet (Covers R3)
  - Given Personaldienstleister-Anzeigen im Inventar,
  - When die Ergebnisse rendern,
  - Then sind sie getaggt und unter vergleichbaren direkten Arbeitgebern eingeordnet.
- AE3. Ehrlicher dünner Markt (Covers R7)
  - Given ein echt dünner lokaler Markt,
  - When wenige/keine Jobs die Fit-Schwelle erreichen,
  - Then nennt der Report den Grund und schlägt eine Radius-Erweiterung vor.

---

## Scope Boundaries

**Deferred for later (Folge-Plan)**
- Hintergrund-Radar: zeitgesteuerter Lauf, „nur neue Treffer", Benachrichtigung (E-Mail).
- Headless-Browser + echte Firmenliste für SPA-Karriereseiten.
- Bessere Firmen-Entdeckung jenseits von OSM.

**Deferred to Follow-Up Work (Implementierungs-Sequenzierung)**
- Lazy-Scoring (KI-Bewertung erst beim Öffnen) als Alternative zu KTD6.
- Tuning der Konstanten `BA_LOCATION_MAX_RESULTS` / `PRERANK_TOP_N` anhand echter Läufe.

**Outside this product's identity**
- Aggregatoren (Stepstone/Indeed/Xing/Adzuna/Arbeitnow) als Quelle — bleibt bezahlungsneutral.

---

## Risks & Dependencies

- Vor-Rank-Qualität ist die neue Recall-Obergrenze (Review-Schwerpunkt, von zwei Personas getroffen): das Cosine ist 2-Dokument-TF-IDF (rein lexikalisch, keine Semantik), und die BA-Orts-Abfrage liefert ~400 von ~6216 ohne Sort-Parameter. Beide kombiniert können relevante Nischen-Nachbarrollen verlieren, *bevor* die KI sie sieht — das 0-Treffer-Problem eine Ebene tiefer und unsichtbar. Mitigation: Synonym-Expansion des Profil-Referenztexts (KTD2), Rule-Based-Floor behalten (U3), `berufsfeld`-Vorab-Eingrenzung früh validieren (KTD5), und die Echtdaten-Falsifikation in U3 als Gate vor dem Bau.
- Latenz/Quota: die Orts-Abfrage holt deutlich mehr Jobs als die Keyword-Abfrage. Mitigation: `BA_LOCATION_MAX_RESULTS`-Deckel + bestehender `PORTAL_FETCH_BUDGET_S`-Timeout.
- BA-API-Stabilität: Verhalten von `wo`/`umkreis` ohne `was` wurde am 2026-06-17 verifiziert (~6216 @30 km Ingolstadt), kann sich aber ändern. Mitigation: defensive Pagination + leere-Liste-Abbruch.
- Abhängigkeit: baut auf der in dieser Session ergänzten Report-/Timeout-Infrastruktur (`stats`, `COMPANY_CRAWL_BUDGET_S`, `PORTAL_FETCH_BUDGET_S`) auf — bereits committet.

---

## Open Questions (Deferred to Implementation)

- Bietet die BA-`jobsuche`-API einen nutzbaren `berufsfeld`-/Kategorie-Parameter zum serverseitigen Eingrenzen, und wie wird ein Profil darauf gemappt? (KTD5 — früh in U1 prüfen, da es das Recall-Risiko von KTD2/KTD3 entschärft.)
- Welche Default-Reihenfolge liefert die BA-Orts-Abfrage (kein Sort-Parameter)? Recency? Das entscheidet, ob der ~400er-Deckel relevante Jobs verliert (in U1 empirisch klären).
- Latenz-Arithmetik: passt Gemini-Concurrency × Per-Call-Latenz × `PRERANK_TOP_N` ins Eval-Zeitbudget? `PRERANK_TOP_N` daraus ableiten statt „~120" zu raten.
- Startwerte für `BA_LOCATION_MAX_RESULTS` (~400) und `PRERANK_TOP_N` (~120) — anhand echter Läufe justieren.
- Bester Profil-Referenztext für den Cosine-Vor-Rank (Kurzprofil, Freitext, Beruf — Gewichtung).
- Exakte Muster-Liste für die Vermittler-Heuristik (False-Positive-Risiko bei Namen wie „… Personal AG", die echte Arbeitgeber sind).

---

## Sources & Research

- Empirische BA-Proben (2026-06-17, Umkreis Ingolstadt): Orts-Abfrage ohne Begriff → ~6216 Jobs/30 km; „Business Analyst" → 0 (30 km) / 2 (50 km); „Business Intelligence" 2/2; „Requirements Engineer" 4/4; „Wirtschaftsinformatiker" 1/6. SII-Karriereseite (`sii-group.com/de-DE/karriere`) → ATS-Erkennung kein Provider, Crawler 0 Segmente (JS-SPA → Headless nötig, Folge-Plan).
- Code-Anker: `backend/job_portals.py` (`BundesagenturClient.search_jobs`, `_city_to_plz`, `fetch_portal_jobs`, `is_aggregator_url`), `backend/scheduler.py` (`_run_research_pipeline`, `_build_portal_keywords`, `_eval_job`/`eval_results`-Phase, `_persist_and_emit_job`, `MIN_SAVE_SCORE`, `PORTAL_FETCH_BUDGET_S`, `completed`-Event-`stats`), `backend/matching_engine.py` (`calculate_cosine_similarity`, `JobThesaurus`, `is_aggregator_url`), `frontend/app.js` (`renderSearchReport`, `appendStreamedJob`).
- Origin: `docs/brainstorms/2026-06-17-comprehensive-radius-job-coverage-requirements.md`.
