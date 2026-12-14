---
date: 2026-06-26
type: feat
title: "feat: No-Auth-ATS-Extraktoren erweitern (SmartRecruiters, Teamtailor, BambooHR)"
origin: docs/brainstorms/2026-06-18-kmu-discovery-ats-board-sourcing-requirements.md
---

# feat: No-Auth-ATS-Extraktoren erweitern (SmartRecruiters, Teamtailor, BambooHR)

## Summary

Die No-Auth-ATS-Abdeckung über die heutigen 6 Provider hinaus erweitern: dedizierte Extraktoren für die drei live-bestätigten, anonym erreichbaren ATS — **SmartRecruiters**, **Teamtailor**, **BambooHR** — in den bestehenden Detection-first-Router einhängen. Softgarden entfällt (Live-Check: auth-pflichtig). Jeder neue Provider fällt bei Fehlschlag sauber auf den gestuften Extraktor zurück (R3), und jeder neue Netzpfad erbt die bestehenden Egress-/SSRF-Schutzmaßnahmen.

---

## Problem Frame

Das Produktversprechen ist „Jobs bei lokalen KMU, die du nicht kennst" — Firmen, die nur auf der eigenen Karriereseite/ihrem ATS posten. Heute zieht der Detection-first-Router (`backend/ats_router.py`) Stellen aus genau 6 No-Auth-Feeds (Personio, Greenhouse, Lever, Recruitee, Ashby, Workable); vier weitere ATS — Softgarden, Teamtailor, BambooHR, d.vinci — sind in `OUT_OF_SCOPE_PROVIDERS` als auth-pflichtig markiert und werden nur geloggt, dann fällt die Pipeline auf den generischen Crawl zurück. Jeder zusätzliche sauber abgreifbare ATS erhöht die Jobs-pro-entdeckter-Firma und damit die Trefferdichte im KMU-Segment (siehe origin: `docs/brainstorms/2026-06-18-kmu-discovery-ats-board-sourcing-requirements.md`).

Die Live-Recherche hat die Brainstorm-Annahme korrigiert: Softgarden ist **nicht** slug-only crawlbar (Frontend-API v3 antwortet ohne Client-Token mit 401), während Teamtailor (öffentlicher `.rss`-Feed) und BambooHR (`/careers/list`-JSON) anonym erreichbar sind. Der Build folgt deshalb der bestätigten Erreichbarkeit, nicht der ursprünglichen Provider-Wahl.

Weil die neuen Provider untrusted Inhalt von externen Hosts ziehen (JSON + RSS/XML, teils mit Detail-Folgeaufrufen), trägt dieser Plan die Egress-/Parse-Sicherheit explizit als Anforderung — der bestehende Egress-Guard schützt nur den Client, den `extract_jobs` selbst erzeugt, nicht zwingend einen caller-übergebenen.

---

## Requirements

**Extraktion**
- R1. Für SmartRecruiters, Teamtailor und BambooHR werden Stellen aus dem jeweiligen öffentlichen No-Auth-Feed gezogen und im bestehenden Job-Format (`List[Tuple[job_text, job_url]]`) zurückgegeben. (Origin R5)
- R2. Der Extraktionsaufwand richtet sich nach der Feed-Verlässlichkeit: dedizierte Extraktoren nur für diese live-bestätigten Feeds; Softgarden bleibt mangels No-Auth-Pfad ausgeschlossen. (Origin R11)
- R3. Ein erkannter, aber nicht erreichbarer Provider (Feed leer, Redirect, oder Fehler) fällt auf den gestuften Extraktor (`__NEXT_DATA__` / JSON-LD / generischer Crawl) zurück und führt nie in eine Sackgasse. (Origin R12, R6)
- R4. Voller Anzeigentext für Listen-Provider (SmartRecruiters, BambooHR) wird über gedeckelte Detail-Abrufe geholt; das pro-Domain-Abrufvolumen bleibt im Rahmen von Origin-R9. (Origin R5, R9)

**Sicherheit & Egress**
- R5. Jeder ausgehende Abruf (Liste **und** Detail) läuft über einen Client mit Redirect-/Egress-Guard (`_guard_redirect_hook`) oder revalidiert jedes Redirect-Ziel mit `is_safe_public_url`; ein 30x auf eine interne/Metadaten-IP wird nie gefolgt. (Origin R9)
- R6. Untrusted Feed-Inhalt wird sicher geparst: RSS/XML ohne Auflösung externer Entities/DTDs (XXE-/Billion-Laughs-fest), und jeder Antwort-Body wird vor dem Parsen auf eine feste Byte-Obergrenze gedeckelt. (Origin R8)
- R7. `TRUSTED_ATS_HOSTS`-Treffer werden per exaktem bzw. Suffix-Host-Match bestimmt (`host == h or host.endswith("." + h)`), nicht per Substring-Containment — sonst gälte `teamtailor.com.evil.example` als vertrauenswürdig.

**Link-Auslieferung**
- R8. BA-Treffer mit `externeUrl` auf eine der drei neuen ATS-Domains werden direkt verlinkt (nicht auf die BA-Detailseite herabgestuft) — die Hosts werden der ATS-Allowlist hinzugefügt. (Origin R8; siehe `docs/solutions/architecture-patterns/failsafe-link-resolution-verify-then-upgrade.md`)
- R9. Keine neue Laufzeit-Abhängigkeit außer einem XXE-sicheren XML-Parser (`defusedxml`), falls der vorhandene Stack nicht hart abgesichert werden kann (R6).

**Success Criteria (aus Origin)**
- Für eine Testfirma auf SmartRecruiters, Teamtailor bzw. BambooHR werden Stellen ohne Auth aus dem öffentlichen Feed gezogen.
- Ein erkannter, aber nicht erreichbarer Provider degradiert sichtbar zum gestuften Extraktor, statt nichts zu liefern.
- Ein hoch gerankter Treffer zeigt nie auf einen toten oder gefälschten Link (Verify-then-upgrade + exakter Host-Match bleiben gültig).

---

## Key Technical Decisions

- **KTD1 — Build folgt bestätigter Erreichbarkeit, nicht der Brainstorm-Wahl.** SmartRecruiters (`GET api.smartrecruiters.com/v1/companies/{slug}/postings`, live 200), BambooHR (`{subdomain}.bamboohr.com/careers/list`, live 200) und Teamtailor (`{company}.teamtailor.com/jobs.rss`, dokumentiert öffentlich — **vor dem Build live zu verifizieren**, siehe U3-Vorbedingung) werden gebaut. Softgarden entfällt: Frontend-API v3 erfordert einen pro-Mandant anzulegenden Client-Token (live 401), kein Slug-only-Pfad.
- **KTD2 — Gedeckelte Detail-Anreicherung mit committetem Startwert.** SmartRecruiters- und BambooHR-Listen liefern nur Kurzfassungen; der volle Anzeigentext kommt über einen Detail-Call pro Stelle. Startwert: **max. 15 Detail-Calls pro Firma** (in der Umsetzung gegen reale Firmen nachjustierbar). Wichtig: der Cap begrenzt die **Anzahl**, nicht die **Rate** — da Origin-R9 (Domain-Rate-Limit) noch offen ist, ist ein pro-Domain-Throttle eine explizite Abhängigkeit (siehe Risks), nicht eine bereits vorhandene Garantie. Ein gemeinsamer Anreicherungs-Helfer (`_enrich_with_detail`, Kontrakt in U1) wird in U1 eingeführt und in U2/U3 wiederverwendet.
- **KTD3 — Bestehenden Router erweitern, nicht neu erfinden, inkl. Guard-Client.** Jeder neue Extraktor folgt dem bestehenden Kontrakt: `async def extract_x(client, identifier) -> List[Tuple[str,str]]`, SSRF-Check vor jedem GET, defensive `isinstance`-Guards, `_safe_url`/`_compose_text`, fail-safe `[]`. Verdrahtung über Provider-Konstante → `_SUFFIX_PATTERNS`/`_FINGERPRINT_PATTERNS` → `_EXTRACTORS`. Zusatz gegenüber den 6 Bestandsextraktoren: der an die Extraktoren gereichte Client **muss** `_guard_redirect_hook` tragen (R5) — die Liste-vs-Detail-Statusprüfung (z. B. BambooHR-302) erfolgt über einen dedizierten `follow_redirects=False`-Probe-Client bzw. `resp.history`, nicht durch Auswertung eines bereits gefolgten Redirects.
- **KTD4 — Teamtailor über öffentlichen RSS + JSON-LD, XXE-sicher geparst.** Der `.rss`-Feed ist auth-frei; Job-Seiten tragen zusätzlich JSON-LD `JobPosting`, das `DOMSegmenter._extract_json_ld_jobs` bereits liest. Geparst wird mit einem XXE-sicheren Parser (`defusedxml`, oder stdlib mit deaktivierter Entity-/DTD-Auflösung) — kein API-Key (R6, R9).
- **KTD5 — Trust-Allowlist erweitern und Match härten.** `teamtailor.com` und `bamboohr.com` werden zu `TRUSTED_ATS_HOSTS` (`backend/matching_engine.py`) ergänzt; `smartrecruiters.com` ist dort **bereits vorhanden** (Zeile 61) — für SmartRecruiters ist nur ein Verify/No-Op nötig. Zugleich wird der Match in `is_trusted_ats_url` von Substring-Containment auf exakten/Suffix-Host-Match umgestellt (R7), sonst weitet die Allowlist-Ergänzung die Trust-Fläche auf gefälschte Hosts aus.

---

## High-Level Technical Design

Die drei neuen Provider klinken sich in den bestehenden, dreistufigen Detection-first-Fluss ein. Neue Bausteine **fett**.

```mermaid
flowchart TB
  A[extract_jobs: aufgelöste Firmen-URL, Guard-Client] --> B[detect: Suffix dann Fingerprint]
  B -->|bekannter In-Scope-Provider| C[run_extractor]
  C --> D{Provider}
  D -->|Personio/GH/Lever/Recruitee/Ashby/Workable| E[bestehende Extraktoren]
  D -->|**SmartRecruiters**| F[**Liste + gedeckelter Detail-Call**]
  D -->|**BambooHR**| G[**careers/list, 302-Probe + Detail-Call**]
  D -->|**Teamtailor**| H[**jobs.rss XXE-sicher parsen**]
  E --> I{Jobs gefunden?}
  F --> I
  G --> I
  H --> I
  I -->|ja| Z[zurückgeben]
  I -->|nein| J[Fallback: __NEXT_DATA__ / JSON-LD aus Probe-HTML]
  B -->|out-of-scope: Softgarden/dvinci| J
  B -->|kein ATS erkannt| J
  J -->|nichts| K[generischer DOM-Crawl beim Caller]
```

---

## Implementation Units

### U1. SmartRecruiters No-Auth-Extraktor + Anreicherungs-Helfer

- **Goal:** Stellen aus der öffentlichen SmartRecruiters Posting-API ziehen, den gemeinsamen Detail-Anreicherungs-Helfer einführen und den Provider in den Router einhängen.
- **Requirements:** R1, R2, R3, R4, R5, R6, R8
- **Dependencies:** keine
- **Files:**
  - `backend/ats_router.py` — Konstante `SMARTRECRUITERS`; Suffix-/Fingerprint-Pattern; `extract_smartrecruiters`; Helfer `_enrich_with_detail`; Antwort-Größen-Cap-Helfer; Eintrag in `_EXTRACTORS`.
  - `backend/matching_engine.py` — `smartrecruiters.com` ist bereits in `TRUSTED_ATS_HOSTS` (Verify/No-Op).
  - `backend/test_discovery_ats.py` — Tests im Bestandsstil.
- **Approach:** Liste über `https://api.smartrecruiters.com/v1/companies/{slug}/postings` (JSON, `{content:[…]}`, `offset`/`limit`-Paginierung). Voller Text per Detail-Call `…/postings/{id}` über `_enrich_with_detail`. Detection: Suffix für `jobs.`/`careers.smartrecruiters.com/{slug}`, Fingerprint für `api.smartrecruiters.com/v1/companies/{id}` im Seiten-HTML. **Identifier-Konsistenz:** Suffix- und Fingerprint-Pfad müssen denselben, gegen `/v1/companies/{x}/postings` gültigen Identifier liefern (`company.identifier`); falls der lesbare Slug ≠ API-`id`, normalisiert die Detection auf den API-gültigen Token, bevor `run_extractor` ihn weiterreicht.
- **Technical design (direktional, keine Implementierungsvorgabe):**
  - `_enrich_with_detail(client, items, detail_url_fn, cap=15) -> items` — ruft für bis zu `cap` Listeneinträge die Detailseite ab und ergänzt den Volltext. Fehlt/scheitert ein Detail-Call (Timeout, non-200), **fällt der Eintrag auf die Listen-Kurzfassung zurück statt zu entfallen**.
  - Vor jedem GET `is_safe_public_url`; Body vor dem Parsen auf eine feste Byte-Obergrenze prüfen/abschneiden (R6).
- **Patterns to follow:** `extract_greenhouse` (JSON-Extraktor mit `_safe_url`/`_compose_text`, SSRF-Guard, defensive `isinstance`-Checks).
- **Test scenarios:**
  - Listen-JSON-Mock (2 Postings) → 2 Tupel mit gültigen String-URLs. Covers AE „Stellen ohne Auth aus öffentlichem Feed".
  - Suffix-Match-URL routet zu SmartRecruiters ohne HTML-GET (billig-zuerst).
  - Fingerprint-Erkennung extrahiert den API-gültigen Identifier, wenn kein Suffix matcht.
  - `_enrich_with_detail`: Detail-Mock ergänzt Volltext; bei >`cap` Einträgen nur `cap` Detail-Calls; Detail-404 → Fallback auf Listen-Kurzfassung (Job bleibt erhalten).
  - Leere `content`-Liste → `[]`; HTTP 401/500 → `[]`.
  - SSRF: GET auf interne IP → `[]`, kein Request; **30x-Redirect auf private IP → `[]`, kein interner Request** (Liste und Detail).
  - Body über der Größen-Obergrenze → abgeschnitten/abgelehnt, kein OOM.
- **Verification:** Erkennung routet korrekt, Liste+Detail liefern Stellen mit String-URLs, Redirect-/Größen-/Fehlerpfade liefern `[]` ohne internen Abruf; Offline-Suite grün.

### U2. BambooHR No-Auth-Extraktor

- **Goal:** Stellen aus dem öffentlichen BambooHR-Careers-Feed ziehen; Nicht-Mandanten und Leer-Mandanten sauber unterscheiden.
- **Requirements:** R1, R2, R3, R4, R5, R6, R8
- **Dependencies:** U1 (nutzt `_enrich_with_detail`, Größen-Cap)
- **Files:**
  - `backend/ats_router.py` — Konstante `BAMBOOHR`; Suffix-Pattern `{subdomain}.bamboohr.com`; `extract_bamboohr`; Eintrag in `_EXTRACTORS`; `bamboohr` aus `OUT_OF_SCOPE_PROVIDERS` entfernen.
  - `backend/matching_engine.py` — `bamboohr.com` in `TRUSTED_ATS_HOSTS`.
  - `backend/test_discovery_ats.py` — Tests.
- **Approach:** Liste über `https://{subdomain}.bamboohr.com/careers/list` mit `Accept: application/json` (`{meta:{totalCount}, result:[…]}`). Volltext per `…/careers/{id}/detail` über den gedeckelten Helfer. **302-Erkennung trotz `follow_redirects=True`:** der Listen-Probe-GET nutzt einen dedizierten `follow_redirects=False`-Client (bzw. wertet `resp.history`/`resp.status_code` vor dem Folgen aus) — **302 = kein BambooHR-Careers-Mandant → `[]`**. **`totalCount:0`** = Mandant ohne offene Stellen → `[]` (kein Fehler, nicht mit „falscher Subdomain" verwechseln).
- **Patterns to follow:** `extract_greenhouse`; Detail-Helfer aus U1.
- **Test scenarios:**
  - Listen-JSON 200 (`result` mit 2 Einträgen) → 2 Tupel.
  - **HTTP 302 auf der Liste → `[]`** (Nicht-Mandant), über den `follow_redirects=False`-Probe-Pfad nachweisbar.
  - `{"meta":{"totalCount":0},"result":[]}` → `[]` ohne Fehler.
  - Detail-Anreicherung ergänzt Beschreibung/Ort; Cap greift.
  - Non-200 / Exception / 30x auf private IP → `[]`, kein interner Request.
- **Verification:** Liste, Detail, 302- und Leer-Fall korrekt unterschieden; Redirect-Guard greift; Offline-Suite grün.

### U3. Teamtailor No-Auth-Extraktor (RSS + JSON-LD, XXE-sicher)

- **Goal:** Stellen aus dem öffentlichen Teamtailor-`.rss`-Feed ziehen, mit JSON-LD als gedeckelter Anreicherung.
- **Requirements:** R1, R2, R3, R5, R6, R8, R9
- **Vorbedingung (Resolve before building):** Teamtailor `.rss` live per curl verifizieren — 200 ohne Auth für einen `*.teamtailor.com`-Host **und** eine Custom-Domain-Career-Site. Schlägt der Live-Check fehl, wandert Teamtailor in den Folge-Plan (konsistent mit der Origin-Deferral-Bedingung), statt blind gebaut zu werden.
- **Dependencies:** U1 (JSON-LD-Anreicherung nutzt `_enrich_with_detail` für die Detail-Fetches)
- **Files:**
  - `backend/ats_router.py` — Konstante `TEAMTAILOR`; Suffix-Pattern `{company}.teamtailor.com`; Fingerprint für Custom-Domain-Career-Sites; `extract_teamtailor`; Eintrag in `_EXTRACTORS`; `teamtailor` aus `OUT_OF_SCOPE_PROVIDERS` entfernen.
  - `backend/matching_engine.py` — `teamtailor.com` in `TRUSTED_ATS_HOSTS`.
  - `backend/requirements.txt` — ggf. `defusedxml` (nur falls stdlib-Härtung nicht ausreicht, R9).
  - `backend/test_discovery_ats.py` — Tests.
- **Approach:** `https://{company}.teamtailor.com/jobs.rss` (RSS/XML) **XXE-sicher** parsen — `defusedxml` oder stdlib mit deaktivierter Entity-/DTD-Auflösung; nicht das ungehärtete `ET.fromstring` auf untrusted Input. `offset`/`per_page`-Paginierung. Reicht der RSS-Inhalt nicht, werden bis zu `cap` Job-Detailseiten über `_enrich_with_detail` geholt und per `DOMSegmenter._extract_json_ld_jobs` ausgewertet (kein unbegrenztes Per-Job-Fetching, R4). Custom-Domains per Fingerprint; bei Fehlschlag greift R3.
- **Patterns to follow:** `extract_personio` (Feed-Extraktor-Struktur), aber mit hartem/sicherem Parser statt `ET.fromstring`; `DOMSegmenter._extract_json_ld_jobs` für JSON-LD.
- **Test scenarios:**
  - RSS-XML-Mock (2 `<item>`) → 2 Tupel mit Titel + Job-URL.
  - Suffix-Erkennung `acme.teamtailor.com` routet zu Teamtailor; Custom-Domain-Fingerprint extrahiert die Quelle.
  - **XXE-Payload (externe Entity / Billion-Laughs) → `[]`, kein Dateizugriff, keine unbegrenzte Expansion.**
  - Leerer Feed → `[]`; malformed XML → `[]` (kein Crash).
  - JSON-LD-Anreicherung über den gedeckelten Helfer liefert Stellen, wenn RSS dünn ist; Cap greift.
- **Verification:** RSS-Parse (sicher) + Erkennung liefern Stellen; XXE/defekter Feed crasht nicht und liest keine lokalen Dateien; JSON-LD-Anreicherung gedeckelt; Offline-Suite grün.

### U4. Out-of-Scope-Konsolidierung, Trust-Host-Härtung + Graceful-Degradation-Regression

- **Goal:** Provider-Liste und Trust-Match in den Endzustand bringen und absichern, dass ein erkannter, aber fehlschlagender Provider sauber degradiert.
- **Requirements:** R3, R7
- **Dependencies:** U1, U2, U3
- **Files:**
  - `backend/ats_router.py` — `OUT_OF_SCOPE_PROVIDERS` reduziert auf `("softgarden", "dvinci")` (beide auth-pflichtig), mit kurzem Kommentar zum Live-Befund Softgarden.
  - `backend/matching_engine.py` — `is_trusted_ats_url` von Substring- auf exakten/Suffix-Host-Match umstellen (`host == h or host.endswith("." + h)`).
  - `backend/test_discovery_ats.py` — Regressionstests.
- **Approach:** Konsolidierung der in U1–U3 erfolgten Entfernungen aus `OUT_OF_SCOPE_PROVIDERS` (verbleibend nur Softgarden/d.vinci). Trust-Match härten (R7). Regressionstest für den dokumentierten Fallthrough: ein erkannter In-Scope-Provider mit Feed-Fehler läuft über `extract_jobs` in den `__NEXT_DATA__`/JSON-LD-Fallback und gibt `([], detection)` zurück (keine Sackgasse, kein Crash).
- **Patterns to follow:** bestehender „unbekanntes/bespoke System → generischer Fallback"-Test in `backend/test_discovery_ats.py`.
- **Test scenarios:**
  - Erkannter SmartRecruiters/BambooHR/Teamtailor-Host, Feed antwortet 500 → `extract_jobs` fällt auf JSON-LD/Probe-HTML zurück, Rückgabe `([], detection)`, kein Raise.
  - `OUT_OF_SCOPE_PROVIDERS` enthält nach dem Build nur noch `softgarden`, `dvinci`; Softgarden-Marker im HTML wird geloggt und fällt auf den generischen Pfad.
  - **`teamtailor.com.evil.example` (und `bamboohr.com.evil.example`) wird NICHT als trusted gewertet**; `acme.teamtailor.com` und `teamtailor.com` werden getrustet.
- **Verification:** Provider-Liste im Endzustand; Trust-Match exakt/suffix-anchored; Fallthrough-Regression grün; Gesamt-Suite grün.

---

## Scope Boundaries

**Deferred for later** (aus Origin)
- **Softgarden** — Live-Check ergab Auth-Pflicht (Frontend-API v3, 401 ohne Client-Token); kein Slug-only-Pfad. Erst wieder aufnehmen, falls ein pro-Mandant öffentlicher ClientID-Pfad praktikabel wird.
- **robots.txt-Auswertung & dedizierter pro-Domain-Rate-Limiter** (Origin R9) — bleiben offen; dieser Plan deckelt das Detail-Abrufvolumen (R4/KTD2), mechanisiert robots.txt aber nicht und setzt den pro-Domain-Throttle als Abhängigkeit voraus.
- Headless-Rendering (`Zendriver`) für den SPA-Schwanz.
- Bezahlte Firmendaten-APIs als optionale Anreicherung.
- Hintergrund-Radar (zeitgesteuerter Lauf + Benachrichtigung).

**Outside this product's identity** (aus Origin)
- Aggregatoren als Quelle (Stepstone/Indeed/Xing/Adzuna/Arbeitnow).
- Die Suchmaschine als sichtbare Ergebnisquelle.

**Deferred to Follow-Up Work** (planlokal)
- Tuning des Detail-Fetch-Caps gegen reale Firmen (Startwert 15 in U1).
- d.vinci-Erschließung (auth-pflichtig, bleibt out-of-scope).

---

## Open Questions (Deferred to Implementation)

- Antwortet die Teamtailor `.rss` live ohne Auth — für `*.teamtailor.com` und eine Custom-Domain? (U3-Vorbedingung; entscheidet Build vs. Folge-Plan.)
- Ist der lesbare SmartRecruiters-Career-Slug gegen `/v1/companies/{x}/postings` gültig, oder muss die Detection auf `company.identifier` normalisieren? (U1)
- Host-Muster realer SmartRecruiters-/Teamtailor-KMU-Career-Sites (Suffix vs. Custom-Domain) — Detection-Patterns an echten Beispielen verifizieren.
- Welcher konkrete HTML-Marker identifiziert eine Teamtailor-Custom-Domain-Career-Site für den Fingerprint?
- Genauer Byte-Wert der Antwort-Größen-Obergrenze (R6) und Ebene der Durchsetzung (Transport vs. Parser).
- Detail-Inhalt zur Speicherzeit anreichern oder erst bei Anzeige nachladen — gegen die bestehende Crawl-/Matching-Pipeline entscheiden.

---

## Risks & Dependencies

- **Rate vs. Anzahl (R4/Origin-R9).** Der Detail-Cap begrenzt die Anzahl der Calls, nicht die Rate. Da ein pro-Domain-Throttle laut Origin-Status noch fehlt, können Bursts gegen Firmen mit vielen Stellen die ~1–2 Req/s/Domain reißen → IP-Block-Risiko. Abhängigkeit: pro-Domain-Throttle bzw. bewusste Serialisierung der Detail-Calls.
- **Egress über caller-übergebenen Client (R5).** `_guard_redirect_hook` hängt heute nur am selbst erzeugten Client von `extract_jobs`. Erhält ein Extraktor einen ungehookten Client, würde ein 30x auf eine interne IP gefolgt — der Pre-GET-`is_safe_public_url` prüft nur die Start-URL. Mitigation: Guard-Client erzwingen oder Redirect-Ziel pro Hop revalidieren; per Test abgesichert.
- **Untrusted XML/Body (R6).** RSS von externen Hosts kann XXE-/Entity-Expansion-Payloads oder übergroße Bodies tragen → Dateizugriff/DoS. Mitigation: XXE-sicherer Parser + Größen-Cap.
- **BambooHR 302/Leer-Ambiguität.** 302 ≠ leerer Mandant ≠ Fehler — explizit unterschieden (U2), sonst falsche „keine Jobs"-Schlüsse.
- **Punkt-in-Zeit-Erreichbarkeit.** „No-auth" ist live für 2026-06-26 bestätigt, aber nicht dauerhaft garantiert (Softgarden wanderte zwischen Brainstorm und Plan von „uncertain" zu auth-pflichtig). Fail-safe-`[]` + R3 begrenzen den Schaden, reduzieren die Abdeckung aber still — kein Alerting bei einem stumm versiegenden Provider (Folge-Beobachtung).
- **API-/Feed-Drift.** Externe Feed-Form kann sich ändern; alle Extraktoren sind fail-safe (`[]`) und degradieren über R3.

---

## Sources & Research

- **Externe Recherche (2026-06-26, live-verifiziert):** SmartRecruiters Posting-API no-auth ([list](https://developers.smartrecruiters.com/reference/v1listpostings-1) / [detail](https://developers.smartrecruiters.com/reference/v1getposting-1), live 200); BambooHR `/careers/list` + `/careers/{id}/detail` no-auth (live 200, 302 = Nicht-Mandant); Teamtailor öffentlicher [`.rss`-Feed](https://support.teamtailor.com/en/articles/11171756-rss-feed-how-to-guide) + JSON-LD (dokumentiert, U3-Vorbedingung verifiziert live); Softgarden [Frontend-API v3](https://dev.softgarden.de/frontend-v3/jobs-eines-kanals/) auth-pflichtig (live 401).
- **Code-Anker:** `backend/ats_router.py` (`_SUFFIX_PATTERNS`, `_FINGERPRINT_PATTERNS`, `OUT_OF_SCOPE_PROVIDERS`, `_EXTRACTORS`, `run_extractor`, `extract_jobs` mit `owns_client`-Guard, `is_safe_public_url`, `_guard_redirect_hook`, `_safe_url`, `_compose_text`); `backend/dom_segmenter.py` (`_extract_json_ld_jobs`, `_extract_next_data_jobs`); `backend/matching_engine.py` (`TRUSTED_ATS_HOSTS`, `is_trusted_ats_url`-Substring-Match → härten); `backend/test_discovery_ats.py` (Mock-Stil: `FakeAsyncClient`, monkeypatch, `[OK]/[FAIL]`).
- **Learnings:** `docs/solutions/architecture-patterns/failsafe-link-resolution-verify-then-upgrade.md` (Allowlist-Trust für externe Links → KTD5/R8).
- **Origin:** `docs/brainstorms/2026-06-18-kmu-discovery-ats-board-sourcing-requirements.md` (R5, R11, R12).
