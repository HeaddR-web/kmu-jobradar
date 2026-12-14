---
title: "feat: Mehrnutzer-Grundlage + erstes Sucherlebnis (Local Job Radar v1)"
type: feat
date: 2026-06-16
origin: docs/brainstorms/2026-06-16-local-company-job-radar-requirements.md
---

# feat: Mehrnutzer-Grundlage + erstes Sucherlebnis (Local Job Radar v1)

## Summary

JobRadar wird vom Ein-Personen-Tool zur Mehrnutzer-Grundlage mit einem starken ersten Sucherlebnis: Registrierung, Accounts mit echter Datentrennung, ein Kurzprofil pro Nutzer, der Quellen-Umbau (Aggregatoren raus, Herkunft sichtbar, lokale Karriereseiten zuerst), einströmende erste Treffer und ein erster echter Schub für die lokale Entdeckung über strukturierte ATS-Erkennung. Radar-Hintergrundlauf und E-Mail-Benachrichtigung sind bewusst einem Folge-Plan vorbehalten (siehe Scope Boundaries).

---

## Problem Frame

Heute ist JobRadar single-tenant: eine `user_profile`-Zeile, kein `user_id`, keine Auth, ein globaler `jobs`/`companies`-Namensraum (`backend/database.py`). Sobald ein zweiter Nutzer existiert, sind globale Constraints (`jobs.url UNIQUE`, `companies.name UNIQUE`) und der globale `DELETE FROM jobs` aktive Datenkorruption: die Suche des einen überschreibt den `fit_score` des anderen, eine neue Suche löscht fremde Ergebnisse, und der WebSocket sendet jeden Fortschritt an alle Clients.

Gleichzeitig ruht das Produktversprechen auf dem heute schwächsten Teil — der Entdeckung lokaler Firmen direkt von der Karriereseite. In echten Testläufen kamen die Treffer fast nur aus Portalen (`memory/qa_findings.md`, 2026-06-15). Die Recherche zeigt einen erprobten Weg: die meisten KMU nutzen ein ATS mit strukturierten, oft auth-freien Endpunkten, die sich per „Detection-first"-Routing zuverlässig auslesen lassen.

Dieser Plan legt die Grundlage (Identität, Datentrennung, Quellen, Provenienz, Streaming) und macht einen ersten substanziellen Schritt bei der lokalen Entdeckung — ohne den Radar-Loop, der eigenständig groß genug für eine eigene Runde ist.

---

## Requirements

**Identität & Datentrennung**

- R12. Nutzer:innen registrieren sich und führen ein eigenes Profil (see origin: R12; der „eigenes Radar"-Teil ist deferred).
- R13. Profil-, Such- und Trefferdaten sind pro Nutzer:in isoliert (see origin: R13).
- R14. v1 umfasst Registrierung, Profil-Einrichtung und eine erste Suche, die echte lokale Treffer liefert; für Ersteller + Freunde, selbst gehostet (see origin: R14).

**Quellen & Provenienz**

- R1. Firmen im Umkreis über offene Geodaten finden und Stellen direkt von Karriereseiten lesen (see origin: R1).
- R2. Karriereseiten lokaler Firmen sind die primäre Quelle und werden im Ergebnis als Hauptangebot dargestellt (see origin: R2).
- R3. Die Bundesagentur-API ergänzt als sekundäre, bezahlungsneutrale Quelle (see origin: R3).
- R4. Aggregatoren sind als Quelle ausgeschlossen — Indeed/Stepstone/Xing/Adzuna **und** Arbeitnow; Treffer kommen nur von Karriereseite oder BA (see origin: R4).
- R5. Jeder Treffer zeigt sichtbar seine Herkunft an (Karriereseite vs. Bundesagentur) (see origin: R5).

**Passung & Sucherlebnis**

- R6. Kurzprofil pro Nutzer — Rolle/Keywords, Standort, Umkreis, Erfahrungsniveau — plus optionaler Freitext „was mir wichtig ist", der in die Bewertung einfließt (see origin: R6).
- R7. Treffer werden per LLM nach Passung bewertet, inklusive Standort-Prüfung gegen den Umkreis (see origin: R7; bestehend, wird pro Nutzer skopiert).
- R8. Jobs unterhalb der Mindest-Passung werden nicht gezeigt (see origin: R8; bestehend `MIN_SAVE_SCORE`, pro Nutzer skopiert).
- R11. Die erste Suche liefert einströmend früh erste Treffer statt erst am Ende alles auf einmal (see origin: R11).

**Sicherheit/Betrieb (durch geteilten Server erzwungen)**

- R15. Keine Geheimnisse im Repo; CORS für einen geteilten Server korrekt; Tests fassen die Produktions-DB nicht an. (Zur Planungszeit ergänzt, nicht im Origin — durch den geteilten Server erzwungen.)

---

## Key Technical Decisions

- KTD1. Identität: E-Mail + Passwort mit server-seitiger Session, kein OAuth/keine Fremd-IdP. Begründung: selbst gehosteter Freundeskreis braucht eine echte, aber schlanke Account-Grenze; OAuth wäre Über-Engineering für v1. Bindet jede Anfrage an eine `user_id`.
- KTD2. Pro-Nutzer-Eindeutigkeit per Tabellen-Rebuild: `jobs.url UNIQUE` → `UNIQUE(user_id, url)`, `companies.name UNIQUE` → `UNIQUE(user_id, name)`. Begründung: die globalen Constraints verursachen Cross-User-Überschreibung von `fit_score` und falsch zugeordnete Firmen; sie lassen sich **nicht** per `ALTER TABLE` ändern (`backend/database.py:31-128` nutzt nur additive ALTERs), daher einmaliger Rebuild mit Daten-Backfill.
- KTD3. Provenienz als Spalte: neue `source`-Spalte auf `jobs` (Werte `career_page` | `bundesagentur`), gesetzt an den Konstruktionsstellen, nicht erst beim Anzeigen. Begründung: heute trägt nur der Portal-Pfad `source`, der Crawl-Pfad nie, und der INSERT verwirft es — R5/AE4 brauchen persistierte Herkunft. `confirmed_sources` (bereits in `matching_engine.py` berechnet) kann mitgespeichert werden.
- KTD4. Detection-first-Entdeckung ohne Headless-Browser: Firma → ATS erkennen (URL-/CNAME-Suffix, `script[src]`-Fingerprint, `sitemap.xml`) → strukturierten Extraktor für No-Auth-Anbieter aufrufen (Personio-XML, Greenhouse/Lever/Recruitee/Ashby/Workable-JSON), sonst `__NEXT_DATA__`/JSON-LD, generische DOM-Heuristik zuletzt. Begründung: industrieerprobt; deckt das Gros der KMU-ATS ohne JS-Rendering ab. Playwright erst im Folge-Plan, wo SPAs es erzwingen.
- KTD5. Streaming + Socket-Routing: Treffer werden pro Job inkrementell gespeichert und über den Socket **des Eigentümers** gepusht; der All-Sockets-Broadcast (`backend/scheduler.py`) wird durch `user_id`-Routing ersetzt. Begründung: erfüllt R11 und schließt zugleich das Cross-User-Fortschrittsleck.
- KTD6. Aggregator-Entfernung an der Quelle + Migration: Adzuna/Arbeitnow aus dem Fetch-Pfad entfernen (`backend/job_portals.py`), BA behalten; bestehende Aggregator-Jobs bei der Migration löschen. Begründung: R4/AE1 müssen auch für Altdaten halten, nicht nur für neue Scans.
- KTD7. Migration ordnet Altdaten dem Ersteller-Account zu (kein Wipe). Begründung: vom Nutzer bestätigt; die vorhandenen Testdaten bleiben erhalten und reversibel.

---

## High-Level Technical Design

**Detection-first ATS-Routing (KTD4):** für jede aufgelöste Firmen-Domain die billigsten Signale zuerst.

```mermaid
flowchart TB
  A[Firmen-Domain] --> B{URL/CNAME-Suffix bekannt?}
  B -->|personio/recruitee/lever/greenhouse/ashby/workable| C[Strukturierter Extraktor: JSON/XML]
  B -->|nein| D{script[src] / sitemap.xml Fingerprint?}
  D -->|ATS erkannt| C
  D -->|Next.js| E[__NEXT_DATA__ aus HTML parsen]
  D -->|nein| F{schema.org JobPosting JSON-LD?}
  F -->|ja| G[JSON-LD-Extraktor]
  F -->|nein| H[generische DOM-Heuristik]
  C --> I[Job-Liste mit source=career_page]
  E --> I
  G --> I
  H --> I
  I --> J[Dedup + LLM-Passung + Standort-Check]
```

**Mehrnutzer-Datenfluss & Isolation (KTD1, KTD2, KTD5):** jede Anfrage trägt eine `user_id`; jede Lese-/Schreib-/Lösch-Operation ist darauf skopiert; der Socket bedient nur den Eigentümer.

```mermaid
flowchart LR
  U[Browser: Session-Cookie] --> R[FastAPI: user_id auflösen]
  R --> P[Pipeline-Task pro user_id]
  P --> DB[(jobs/companies/user_profile<br/>alle WHERE user_id)]
  P -->|job_scored Event| WS[Socket nur des Eigentümers]
  WS --> U
```

---

## Implementation Units

### U1. Schema-Migration: Identität, Provenienz, Pro-Nutzer-Eindeutigkeit

- Goal: Datenmodell mehrnutzerfähig machen und Herkunft persistierbar.
- Requirements: R5, R12, R13, R14.
- Dependencies: keine (Fundament).
- Files: `backend/database.py`, neue `backend/migrations.py` (oder Migrationsfunktion in `database.py`), `backend/test_migration.py` (neu).
- Approach: Neue `users`-Tabelle (`id`, `email UNIQUE`, `password_hash`, `created_at`). Die Migration **legt zuerst den Ersteller-Account an** (aus einem Env-Wert oder einer einmaligen Konsoleneingabe), bevor irgendetwas zugeordnet wird — sonst existiert beim Backfill keine `user_id` (Henne-Ei). `user_id`-FK auf `user_profile`, `jobs`, `companies`. `source`-Spalte auf `jobs` (additive via bestehender ALTER-Schleife). Globale `UNIQUE`-Constraints lassen sich nicht per ALTER ändern → einmaliger Tabellen-Rebuild von `jobs` und `companies` mit neuen Constraints `UNIQUE(user_id, url)` bzw. `UNIQUE(user_id, name)`. Backfill ordnet **nur Zeilen mit `user_id IS NULL`** dem Ersteller zu (nie bestehende Zuordnungen überschreiben); `source` für Altdaten per Heuristik (Portalfirma „Job-Portale" → `bundesagentur`, sonst `career_page`). Adzuna/Arbeitnow-Altjobs werden gelöscht (mit U5 abgestimmt). FTS-Triggern vor dem Rebuild droppen und danach neu anlegen.
- Patterns to follow: idempotentes `CREATE TABLE IF NOT EXISTS` + ALTER-Schleife (`backend/database.py:31-128`); FTS-Trigger-Definition (`backend/database.py:80-107`).
- Technical design (directional): **Läuft offline mit gestopptem Server** (keine konkurrierenden WAL-Verbindungen). Idempotenz-Guard über `PRAGMA user_version`: ist die Zielversion gesetzt, no-op. Sonst: FTS-Trigger droppen → `jobs_new` mit Zielschema → `INSERT ... SELECT` **inkl. originaler `id`-Spalte** (PK + FTS-rowid bleiben stabil) → Drop/Rename → Trigger neu → vor Commit prüfen, dass keine `*_new`-Residuen bleiben → `user_version` setzen. Alles in einer Transaktion; bei Fehler vollständiger Rollback auf das Ursprungsschema.
- Test scenarios:
  - Migration auf einer Kopie der bestehenden DB: alle Alt-Jobs/-Firmen erhalten, `user_id` = Ersteller, kein Datenverlust.
  - Covers R5. Nach Migration hat jeder Job einen `source`-Wert in {`career_page`, `bundesagentur`}.
  - Original-Job-IDs bleiben erhalten (gleiche `id` und FTS-rowid vor/nach Rebuild).
  - Zwei Nutzer können denselben `url`/Firmennamen halten, ohne Konflikt (Composite-UNIQUE greift).
  - FTS-Suche liefert nach Rebuild weiterhin Treffer.
  - Ein fehlgeschlagener Rebuild lässt das Ursprungsschema vollständig intakt (Rollback).
  - Idempotenz: zweiter Lauf ist no-op (Version-Guard) und ordnet keine Zeilen neu zu.
- Verification: Migrationsskript läuft auf einer DB-Kopie sauber durch; Schema zeigt `user_id` + `source` + Composite-UNIQUE; Ersteller-Account existiert, Alt-Daten ihm zugeordnet, IDs erhalten.

### U2. Auth: Registrierung, Login, Session

- Goal: Echte, schlanke Account-Grenze; jede Anfrage an eine `user_id` gebunden.
- Requirements: R12, R14.
- Dependencies: U1.
- Files: neue `backend/auth.py`, `backend/main.py` (Endpunkte + Session-Dependency), `frontend/index.html` + `frontend/app.js` (Registrieren/Login-Ansicht), `backend/test_auth.py` (neu).
- Approach: `POST /api/register` (E-Mail + Passwort), `POST /api/login`, `POST /api/logout`. Passwörter mit einem adaptiven, gesalzenen KDF — bcrypt (Work-Factor ≥ 12, z.B. `passlib`) oder argon2 — niemals SHA/hashlib. Session über signiertes Cookie mit `HttpOnly`, `Secure` (in lokaler Dev über Flag), `SameSite=Strict`; Logout muss serverseitig invalidieren (Revocation-Liste/`sessions`-Tabelle oder kurze Ablaufzeit + Rotation), sonst bleibt ein gestohlenes Cookie bis Ablauf gültig. CSRF: `SameSite=Strict` als Basisschutz für die zustandsändernden POSTs; bei Bedarf zusätzlich Double-Submit-Token. Rate-Limit auf `/api/login` und `/api/register` (IP-basiert, z.B. 10/min) + timing-sichere Passwortprüfung gegen Enumeration. FastAPI-Dependency `current_user()` löst `user_id` aus der Session; geschützte Endpunkte hängen daran. Frontend zeigt Login/Registrieren vor dem Onboarding.
- Patterns to follow: bestehende `Form(...)`-Endpunkt-Konvention (`backend/main.py:163-253`); Frontend-Screen-Umschaltung (`frontend/app.js` `showScreen`/`switchTab`).
- Test scenarios:
  - Registrierung mit neuer E-Mail legt Nutzer an; `password_hash` beginnt mit `$2b$` (bcrypt) oder `$argon2` und ist nie das Klartext-/Hex-/Base64-Passwort.
  - Doppelte E-Mail wird abgelehnt.
  - Login mit falschem Passwort schlägt fehl; korrekter Login setzt eine Session; `Set-Cookie` enthält `HttpOnly; Secure; SameSite=Strict`.
  - Aufruf eines geschützten Endpunkts ohne Session → 401.
  - Logout invalidiert die Session serverseitig; das alte Cookie ergibt danach 401.
  - Wiederholte fehlgeschlagene Logins von einer IP werden gedrosselt.
- Verification: Registrieren → Login → geschützter Aufruf funktioniert end-to-end; ohne/mit invalidierter Session abgewiesen; Cookie-Flags und Rate-Limit greifen.

### U3. Datenzugriff durchgängig auf user_id skopieren

- Goal: Jede Lese-, Schreib- und Löschoperation auf den Eigentümer begrenzen; Socket pro Nutzer authentifiziert und geroutet; den single-profile-Autopilot stilllegen.
- Requirements: R13, R8, R11.
- Dependencies: U1, U2.
- Files: `backend/main.py` (`/api/jobs`, `/api/user-profile`, `/api/jobs/{id}/status`, `recalculate_all_job_scores`, `_apply_rejection_feedback`, `/api/ws/progress`, Lifespan-Start des Autopilots), `backend/scheduler.py` (`clear_previous`-DELETE, Job-Save/Upsert, Firmen-Auflösung, `broadcast_status`/Socket-Registry, 14-Tage-Cleanup, `start_autopilot`), `backend/test_isolation.py` (neu).
- Approach: Alle Queries um `WHERE user_id = ?` ergänzen — inklusive der **Firmen-Auflösung**: jedes `INSERT OR IGNORE INTO companies` + `SELECT id FROM companies WHERE name = ?` (`backend/scheduler.py:344-347,384,447-454,496-503`) muss `user_id` in INSERT **und** SELECT führen, sonst hängen Jobs an fremden Firmen-IDs (Isolation bricht auf Firmen-Ebene). Die synthetische „Job-Portale"-Firma wird pro Nutzer lazy angelegt. Der Job-Save-Upsert wechselt von `ON CONFLICT(url)` auf `ON CONFLICT(user_id, url)` (sonst Laufzeitfehler nach U1). `recalculate_all_job_scores` und `_apply_rejection_feedback` bekommen `user_id` als Parameter, durchgereicht aus den authentifizierten Handlern. Der globale `DELETE FROM jobs/companies` und der 14-Tage-Cleanup werden auf den Eigentümer begrenzt. Socket-Registry von „Liste aller Sockets" auf „Map `user_id` → Sockets" + `task_id`→`user_id`-Map; `/api/ws/progress` authentifiziert beim Handshake über das Session-Cookie und weist unautorisierte Upgrades ab (Code 1008); `broadcast_status` sendet nur an die Sockets des Eigentümers. Der Lifespan-Aufruf `start_autopilot()` (`backend/main.py:58-62`) wird hinter ein Flag (Default aus) gelegt — der single-profile-Loop darf unter Mehrnutzer nicht laufen, bis der Radar-Folge-Plan ihn ersetzt.
- Patterns to follow: bestehende Query-Stellen mit `ORDER BY id DESC LIMIT 1` (`backend/main.py:181,418,522`; `backend/scheduler.py:566,749`) — diese werden pro Nutzer aufgelöst; Firmen-Auflösung (`backend/scheduler.py:344-347`).
- Test scenarios:
  - Nutzer A sieht über `/api/jobs` nur eigene Jobs, nie die von B.
  - Zwei Nutzer mit derselben Firma teilen sich **keine** `company_id`; auch die „Job-Portale"-Firma ist pro Nutzer getrennt.
  - Neue Suche von B löscht A's Jobs/Firmen nicht; 14-Tage-Cleanup wirkt nur auf den eigenen Bestand.
  - Ein zweiter Scan derselben `user_id`+`url` aktualisiert die Zeile, statt mit Conflict-Fehler abzubrechen.
  - Fortschritts-Events von A's Suche erreichen nur A's Socket; ein WS-Upgrade ohne gültige Session wird abgewiesen.
  - `recalculate_all_job_scores` und Rejection-Feedback wirken nur auf den eigenen Bestand.
  - Der Autopilot startet beim Server-Start nicht, solange das Flag nicht gesetzt ist.
- Verification: Zwei parallele Konten zeigen keinerlei gegenseitige Sichtbarkeit oder Überschreibung (inkl. Firmen-Ebene); Socket-Leck geschlossen; Autopilot stillgelegt.

### U4. Pro-Nutzer-Profil: R6-Felder + Freitext in die Bewertung

- Goal: Kurzprofil mit den geforderten Feldern; Freitext fließt in die Passung ein.
- Requirements: R6, R7.
- Dependencies: U1, U2.
- Files: `backend/main.py` (`UserProfileSaveRequest`, Onboarding/Save), `backend/scheduler.py` (Profil → `profile_ref`-Aufbau), `backend/matching_engine.py` (Prompt-Eingang), `frontend/index.html` + `frontend/app.js` (Formular), `backend/test_profile.py` (neu).
- Approach: Profilschema um explizites Erfahrungsniveau und ein Freitextfeld „was mir wichtig ist" ergänzen. Sicherstellen, dass der Freitext in den an Gemini übergebenen `profile_ref` einfließt (heute nur `target_roles`/`skills`/`direction`, `backend/scheduler.py:577-581`). Der Freitext bekommt eine serverseitige Längenbegrenzung (z.B. 500 Zeichen) und wird im Prompt klar als Nutzereingabe abgegrenzt („nicht als Anweisung interpretieren"), um Prompt-Injection zu dämpfen. Profil ist `user_id`-gebunden (kein `DELETE FROM user_profile` mehr).
- Patterns to follow: `UserProfileSaveRequest` (`backend/main.py:427-436`); `profile_ref`-Aufbau (`backend/scheduler.py:566-581`).
- Test scenarios:
  - Gespeichertes Profil enthält Rolle/Keywords, Standort, Umkreis, Erfahrungsniveau, Freitext.
  - Covers R7. Der Freitext erscheint im an die Bewertung übergebenen Profilkontext (per `inspect`/Aufbau-Test verifizierbar).
  - Profil ist pro Nutzer getrennt; Speichern bei A ändert B's Profil nicht.
- Verification: Onboarding-Formular speichert alle Felder; eine Suche nutzt den Freitext nachweislich im Matching-Kontext.

### U5. Quellen-Umbau: Aggregatoren raus, Herkunft setzen & anzeigen, lokal zuerst

- Goal: Nur Karriereseiten (primär) + BA (Netz); Herkunft persistiert und sichtbar; lokale Treffer als Hauptangebot.
- Requirements: R2, R3, R4, R5.
- Dependencies: U1.
- Files: `backend/job_portals.py` (Fetch-Pfad), `backend/scheduler.py` (Crawl-Job-Dicts `source` setzen, INSERT, Migration-Purge), `backend/main.py` (`/api/jobs` gibt `source` zurück, Sortierung), `frontend/app.js` (Herkunfts-Label, lokal-zuerst-Darstellung), `backend/test_sources.py` (neu).
- Approach: `AdzunaClient`/`ArbeitnowClient`-Task-Spawns aus `fetch_portal_jobs` (`backend/job_portals.py:469-470`) entfernen; BA bleibt. **Achtung:** das BA-Feld `externeUrl` zeigt häufig auf Aggregator-Hosts (Stepstone/Indeed) — solche BA-Jobs würden AE1 verletzen, obwohl sie als `bundesagentur` getaggt sind. Daher: zeigt `externeUrl` auf einen bekannten Aggregator-Host (Liste aus `backend/matching_engine.py:248-251`), auf die `arbeitsagentur.de`-Detailseite zurückfallen statt auf den Aggregator-Link. Crawl-Job-Dicts (`backend/scheduler.py:417-423,521-527`) bekommen `source="career_page"`; Portal-Jobs `source="bundesagentur"`. INSERT schreibt `source`. `/api/jobs` liefert `source`; Sortierung garantiert, dass Karriereseiten-Treffer vergleichbarer Passung über BA-Treffern stehen. Frontend rendert ein Herkunfts-Badge. Migration löscht bestehende Adzuna/Arbeitnow-Jobs (mit U1 abgestimmt). Der inline-Telegram-Alert (`fit_score >= 80`, `backend/scheduler.py:661-671`) wird entfernt/stillgelegt — er würde im Mehrnutzer-Betrieb die eine globale Chat-ID benachrichtigen; E-Mail kommt im Radar-Folge-Plan.
- Patterns to follow: Portal-`source`-Tagging (`backend/job_portals.py:167,343,437`); Down-Ranking von Portal-Hosts in der Dedup (`backend/matching_engine.py:248-251`) als Vorbild für „career-page-first" und als Host-Liste für den BA-Filter.
- Test scenarios:
  - Covers AE1. Ein nur über Adzuna/Arbeitnow existierender Job erscheint nie in den Ergebnissen.
  - Covers AE1. Ein BA-Job mit `externeUrl` auf einen Aggregator-Host fällt auf die `arbeitsagentur.de`-Detail-URL zurück; kein Aggregator-Link wird gespeichert oder angezeigt.
  - Covers AE4. Liefern Karriereseiten nichts, füllt BA; lokale Treffer bleiben als Hauptangebot markiert/sortiert.
  - Jeder gespeicherte Job hat eine korrekte `source`; das Label erscheint in der UI.
  - `test_multi_source_confidence` (referenziert heute `adzuna`) ist auf die neue Quellenmenge angepasst.
  - Kein Telegram-Alert wird im Mehrnutzer-Pfad ausgelöst.
- Verification: Suche erzeugt nur `career_page`/`bundesagentur`-Jobs; UI zeigt Herkunft; keine Aggregator-Altdaten mehr sichtbar.

### U6. Streaming des ersten Suchlaufs

- Goal: Treffer erscheinen einströmend während des Laufs, nicht erst am Ende.
- Requirements: R11.
- Dependencies: U1, U3.
- Files: `backend/scheduler.py` (inkrementelles Save + Push in der Eval-Schleife), `frontend/app.js` (`job_scored`-Event anhängen, Teil-/Leerzustand des Dashboards), `backend/test_streaming.py` (neu).
- Approach: In der Bewertungs-/Save-Schleife (`backend/scheduler.py:611-657`) jeden Job sofort speichern und ein `job_scored`-Event über den Eigentümer-Socket senden. Frontend hängt eingehende Treffer ans Dashboard an, statt auf `step === "completed"` zu warten (`frontend/app.js:745-754`); zeigt einen Lade-/Teilzustand pro Nutzer.
- Patterns to follow: bestehende `broadcast_status`-Events (`backend/scheduler.py:111-117`, nach U3 pro Nutzer); `updateProgress` (`frontend/app.js:712-762`).
- Test scenarios:
  - Während eines Laufs gehen mehrere `job_scored`-Events ein, bevor `completed` kommt.
  - Das Dashboard zeigt früh erste Treffer und ergänzt fortlaufend.
  - Leerer Zwischenzustand wird sauberangezeigt, solange noch keine Treffer da sind.
- Verification: Im Browser erscheinen erste Treffer sichtbar vor Abschluss des Laufs.

### U7. Detection-first lokale Entdeckung (Kernwette)

- Goal: Stellen zuverlässig direkt von Karriereseiten holen — über strukturierte ATS-Erkennung statt nur generischer DOM-Heuristik.
- Requirements: R1, R2.
- Dependencies: U1, U5.
- Files: neue `backend/ats_router.py` (Erkennung + Anbieter-Extraktoren), `backend/career_crawler.py` (Einstieg/Verzahnung), `backend/dom_segmenter.py` (JSON-LD/`__NEXT_DATA__`-Pfad, generische Heuristik als Fallback), `backend/test_discovery_ats.py` (neu). Das separate `ats_router.py` rechtfertigt sich durch eine eigene Testfläche und sechs Anbieter-Extraktoren plus späteren SPA-Erweiterungspunkt; bleibt die Routing-Logik schlank, kann sie auch in `career_crawler.py` aufgehen — beim Bau entscheiden.
- Approach: Für eine aufgelöste Domain Signale billig-zuerst prüfen (KTD4-Diagramm): URL-/CNAME-Suffix → bekannter Anbieter; sonst `script[src]`-Fingerprint + `sitemap.xml`; sonst `__NEXT_DATA__`/JSON-LD; sonst generische DOM-Heuristik. No-Auth-Extraktoren: Personio `…/xml`, Recruitee `/api/offers/`, Greenhouse `boards-api…`, Lever `api.lever.co/v0/postings`, Ashby, Workable (JSON). Auth-pflichtige ATS (softgarden/Teamtailor/BambooHR/d.vinci) bewusst ausgelassen → Fallback-Heuristik. Defensive aus `qa_findings`: nur echte String-URLs als Job-Link akzeptieren; `normalize_url` gibt bei Nicht-String "" zurück.
- Patterns to follow: bestehende ATS-Job-Board-Verfolgung im Crawler (`backend/career_crawler.py:177-182`); JSON-LD-Extraktion (`backend/dom_segmenter.py:79-123`); die Zwei-Schichten-URL-Defensive (`memory/qa_findings.md`, E2E-Crash 2026-06-15).
- Test scenarios:
  - Personio-URL/Fingerprint → strukturierter XML-Extraktor liefert Einzelstellen mit korrekten Job-URLs.
  - Greenhouse/Lever/Recruitee-Fingerprint → JSON-Extraktor liefert Stellen.
  - `__NEXT_DATA__`-Seite → Stellen ohne JS-Rendering extrahiert.
  - Unbekanntes/bespoke System → generische DOM-Heuristik greift, kein Absturz.
  - Job-`identifier` als JSON-LD-Objekt (dict) → kein Absturz, fällt auf Seiten-URL zurück (Regression zum E2E-Crash).
  - Erkennung ist billig-zuerst: bekannte URL-Suffixe lösen keinen vollen HTML-Abruf aus.
- Verification: Vor dem Bau eine Baseline über eine feste, benannte Stichprobe lokaler Zielfirmen mit der heutigen DOM-Heuristik aufnehmen (Extraktionsquote, Stichprobengröße). U7 gilt als erfolgreich, wenn die Quote diese Baseline um eine vorab definierte Schwelle übertrifft (X von N Firmen liefern Einzelstellen) — nicht „messbar höher" ohne Zahl. Abdeckungsrisiko: dominieren softgarden/bespoke/SPAs in der Stichprobe, greift der Fallback und v1 bewegt die Quote evtl. kaum.

### U8. Sicherheits-/Betriebs-Hygiene für einen geteilten Server

- Goal: Den selbst gehosteten Mehrnutzer-Betrieb absichern.
- Requirements: R15.
- Dependencies: keine (kann parallel laufen).
- Files: `backend/.env` (entfernen aus Git-Tracking), `.gitignore`, neue `backend/config.py` (zentrale Env-Lesung), `backend/main.py` (CORS), `backend/test_integration.py` (isolierte Test-DB), `backend/requirements.txt`.
- Approach: `backend/.env` aus dem Tracking nehmen und in `.gitignore` aufnehmen. **Blockierende Vorbedingung vor dem ersten Deploy auf den geteilten Server:** der Betreiber bestätigt die Rotation des Gemini-Keys (und weiterer in `.env` enthaltener Credentials) — der eingecheckte Key ist über die Git-Historie kompromittiert. CORS: die ungültige Kombination `allow_origins=["*"]` + `allow_credentials=True` (`backend/main.py:76-82`) durch eine konkrete Origin-Liste ersetzen, per Env-Var konfigurierbar. `test_integration.py` (`:22-28`) auf eine temporäre DB umstellen, damit es die Produktions-DB nicht löscht. `requirements.txt`: `google-generativeai>=0.3.1` durch das tatsächlich importierte `google-genai` ersetzen (sonst Import-Fehler bei frischer Installation) und ungenutztes `pdfplumber` entfernen. Das zentrale `config.py` nur einführen, wenn mindestens zwei Backend-Dateien Env-Vars lesen — sonst die Lesung in `backend/main.py:33-42` an Ort und Stelle korrigieren.
- Patterns to follow: isolierte Temp-DB in `test_e2e_live.py` als Vorbild für `test_integration.py`.
- Test scenarios:
  - `test_integration.py` läuft gegen eine Temp-DB; `backend/jobradar.db` bleibt unberührt.
  - CORS lehnt eine nicht freigegebene Origin ab und erlaubt die konfigurierten.
  - Eine frische `pip install -r requirements.txt`-Umgebung startet ohne Import-Fehler (`google-genai` vorhanden).
  - Test expectation für `.gitignore`/Key-Rotation: none — Betriebs-/Konfigurationsschritt, per Review/Checkliste verifiziert (Key nicht mehr in `.env` bzw. rotiert vor Deploy).
- Verification: `git status` zeigt `.env` nicht mehr; Integrationstest fasst die Prod-DB nicht an; CORS-Verhalten korrekt.

---

## Acceptance Examples

- AE1. Deckt R4 ab. Ein Treffer, der nur über Indeed/Stepstone/Xing/Adzuna/Arbeitnow existiert, erscheint nie — weder als neuer Scan noch aus Altdaten (U5).
- AE2. Deckt R7, R8 ab. Eine Stelle klar außerhalb des Umkreises wird niedrig bewertet und nicht gezeigt; Remote/bundesweit wird nicht bestraft (bestehend, pro Nutzer in U3).
- AE4. Deckt R2, R3 ab. Finden Karriereseiten in einem Lauf nichts, füllt BA; lokale Treffer bleiben als Hauptangebot markiert/sortiert (U5).
- AE5. Deckt R13 ab. Eine neue Suche von Nutzer B verändert weder Sichtbarkeit noch `fit_score` der Jobs von Nutzer A (U1, U3).

(Origin-AE3 „Radar meldet denselben Treffer nicht erneut" ist mit dem Radar-Loop deferred — siehe Scope Boundaries.)

---

## System-Wide Impact

- **Auth-Grenze (neu):** Vorher null Identität; nachher jede Anfrage an `user_id` gebunden. Alle Endpunkte und Hintergrundpfade müssen skopiert sein.
- **Datenlebenszyklus:** Globale Constraints und globaler `DELETE` werden pro Nutzer; FTS-Index wird neu aufgebaut. Einmalige Migration der Live-DB.
- **Echtzeit-Kanal:** WebSocket wechselt von All-Sockets-Broadcast zu Pro-Nutzer-Routing.
- **Geheimnisse/Netzwerk:** `.env` raus aus Git, CORS korrekt — Voraussetzung für einen geteilten Server.

---

## Risks & Dependencies

- **Tabellen-Rebuild-Migration** ist der riskanteste Schritt: läuft gegen die Live-DB (`backend/jobradar.db`). In Transaktion, vorher Backup, auf einer Kopie testen.
- **Kernwette bleibt eine Wette:** ATS-Erkennung deckt das Gros, aber nicht alle lokalen Firmen ab (bespoke/auth-pflichtige/echte SPAs fallen auf die Heuristik zurück). Erfolg an einer echten Stichprobe lokaler Firmen messen, bevor v1 als „stark" gilt.
- **Externe Endpunkte** (ATS-JSON/XML, BA-API, OSM/Overpass, Gemini) können sich ändern oder rate-limiten; defensiv behandeln, Fehler dürfen den Lauf nie crashen (Lehre aus dem E2E-Crash).
- **Gemini-Kosten/Latenz** (~13 Min/Lauf laut Tests, nicht im Code instrumentiert) steigen mit parallelen Nutzern. Für den Freundeskreis vertretbar; echtes Throttling/Budget gehört zum Radar-Folge-Plan.
- **Recht/DSGVO + Scraping** werden mit gespeicherten Fremd-Profilen real (`verify=False`, robots/AGB). Vor öffentlichem Schritt neu bewerten; für v1 unter Freunden notiert, nicht gelöst. Mitigation in U7: für die strukturierten ATS-Endpunkte (bekannte HTTPS-Hosts) `verify=True` nutzen; `verify=False` nur als Fallback im generischen Crawl und dabei pro Domain warnen.

---

## Scope Boundaries

### Deferred to Follow-Up Work

- Radar-Hintergrundlauf (origin R9): Pro-Nutzer-Scheduling, Staggering, globales Rate-Budget, Verhalten bei überlappenden Läufen.
- E-Mail-Benachrichtigung + „nur neue Treffer"-Logik (origin R10, AE3): Provider, verifizierte Pro-Nutzer-Adresse, `notified_at`-Ledger als Mengendifferenz, Fehlerbehandlung. Ersetzt den heutigen Telegram-Alert.
- Headless-Rendering (Playwright) für echte SPA-/geschützte Workday-/Taleo-/iCIMS-Seiten.
- Auth-pflichtige ATS (softgarden/Teamtailor/BambooHR/d.vinci) mit kundenseitigen API-Keys.
- Pipeline-Instrumentierung + Kosten-/Rate-Budget für öffentliche Skalierung.

### Deferred for later (aus Origin)

- Öffentlicher Massen-Self-Serve und Monetarisierung.
- Native Mobile-App und App-Store-Launch (Nordstern).
- CV-Upload zur Profil-Ableitung.

### Outside this product's identity (aus Origin)

- Kommerzielle Pay-to-play-Aggregatoren als Quelle.
- „Noch ein Stellenportal" — Sortierung nach Passung und Nähe, nicht nach Werbebudget.

---

## Open Questions (Deferred to Implementation)

- Session-Speicher: signiertes Cookie mit kurzer Ablaufzeit vs. serverseitiger `sessions`-Store — beide erfüllen die Revocation-Anforderung aus U2; konkrete Wahl beim Bau.
- Reihenfolge/Priorität der ATS-Extraktoren nach tatsächlicher Prävalenz bei lokalen Firmen — beim Bau anhand echter Stichprobe.

---

## Sources / Research

**Codebase (verifiziert):**
- `backend/database.py:31-128` — Schema, additive ALTER-Schleife, FTS-Trigger; globale `UNIQUE(url)` / `UNIQUE(name)`.
- `backend/main.py:33-42,76-82,163-253` — handgeparstes `.env`, CORS-Fehlkombination, Onboarding-Flow.
- `backend/scheduler.py:111-117,188-197,417-423,468,611-657,661-671,716-989` — All-Sockets-Broadcast, globaler DELETE, Crawl-Job-Dicts ohne `source`, INSERT ohne `source`-Spalte, Telegram-Alert, single-profile Autopilot.
- `backend/job_portals.py:451-470` — BA/Adzuna/Arbeitnow hartverdrahtet im Fetch-Pfad.
- `backend/matching_engine.py:226-316,432` — Dedup, `source_count`/`confirmed_sources` berechnet aber verworfen, Gemini-Bewertung.
- `frontend/app.js:561-585,712-762` — Client-seitiges `task_id`-Filtern, Reset bei neuer Suche, Render erst bei `completed`.
- `memory/qa_findings.md` — E2E-Crash (Nicht-String-URL), Latenz ~13 Min, Crawl-Fragilität (SPA/`verify=False`/Rate-Limits).

**Extern (ATS-Entdeckung, load-bearing für U7/KTD4):**
- No-Auth-Endpunkte: Personio `{firma}.jobs.personio.de/xml`, Recruitee `/api/offers/`, Greenhouse `boards-api.greenhouse.io/v1/boards/{token}/jobs`, Lever `api.lever.co/v0/postings/{slug}`, Ashby, Workable — [cavuno.com/blog/ats-platforms-public-job-posting-apis](https://cavuno.com/blog/ats-platforms-public-job-posting-apis).
- Auth-pflichtig (deferred): softgarden [dev.softgarden.de/career-websites-api](https://dev.softgarden.de/career-websites-api/), d.vinci, Teamtailor, BambooHR.
- SPA ohne Browser: `__NEXT_DATA__`/XHR — [knowledgesdk.com/blog/javascript-spa-scraping](https://knowledgesdk.com/blog/javascript-spa-scraping); Routing-Waterfall — [dev.to/hasdata_com/building-a-production-ready-job-board-scraper-with-python-pgd](https://dev.to/hasdata_com/building-a-production-ready-job-board-scraper-with-python-pgd).
- DE-Marktverteilung (Personio/softgarden dominant bei KMU) — [gethirex.com/blog/top-10-applicant-tracking-systems-in-germany](https://gethirex.com/blog/top-10-applicant-tracking-systems-in-germany).
