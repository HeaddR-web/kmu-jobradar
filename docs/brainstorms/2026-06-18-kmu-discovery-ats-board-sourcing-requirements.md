---
date: 2026-06-18
topic: kmu-discovery-ats-board-sourcing
origin: docs/brainstorms/2026-06-17-comprehensive-radius-job-coverage-requirements.md
---

# Lokale KMU erreichen: Firmen-Entdeckung + ATS-Board-Sourcing (bezahlungsneutral)

## Summary

Eine Discovery-first-Pipeline, die unbekannte lokale KMU über drei freie Signale findet — Bundesagentur-Arbeitgeber, OSM-Betriebe und per Suchmaschine entdeckte ATS-Boards — und ihre Stellen aus den firmeneigenen, strukturierten ATS-Feeds zieht. Das Tool bleibt ein **reines Discovery-Tool** (verlinkt zur Quelle, hält keine Aggregator-Kopie) und damit bezahlungsneutral.

**Aktiver Baustein (Stand 2026-06-25):** der ATS-Feed-Ausbau (R5, R11–R12) — die No-Auth-Extraktor-Abdeckung über die heutigen 6 Provider hinaus erweitern. R2 (Board-Entdeckung), R3 (OSM-Ausbau) und R7 (Board-Cache) bleiben die breitere Roadmap, hier nicht im Scope.

## Problem Frame

Das Produktversprechen ist „Jobs bei Firmen in deiner Nähe, die du nicht kennst" — also lokale KMU, die nur auf der eigenen Karriereseite/ihrem ATS posten, nicht bei der Bundesagentur. Heute sourct die Pipeline fast nur aus dem Bundesagentur-Netz (skewt zu größeren Arbeitgebern + Personaldienstleistern) und findet Firmen ausschließlich über OSM mit `office`-Tags — eine dünne Liste. Damit verfehlt das Tool genau die Firmen, die seinen USP ausmachen.

Das Problem hat zwei Hälften: **Entdeckung** (welche lokalen Firmen gibt es, und wie komme ich an ihre Seite?) und **Extraktion** (Jobs von dieser Seite holen). Die Recherche (zwei Workflows, 2026-06-18, je 20 Agenten mit adversarialer Gegenprüfung) zeigt: Die Extraktion ist pro ATS weitgehend gelöst und der „lange Schwanz" kleiner als befürchtet; **die Entdeckung ist der bindende Engpass** — und ein günstiger „Firma+Website"-Verzeichnis-Dienst existiert für einen Solo-Host praktisch nicht. Die tragfähige Entdeckung kommt deshalb aus freien Signalen, nicht aus einer gekauften Firmendatenbank.

## Implementierungsstand (Stand 2026-06-25)

- **Erledigt:** R1 (Link-Verifikation: `resolve_live_url` in `backend/job_portals.py` prüft Erreichbarkeit, folgt Redirects, entfernt Tracking-Parameter — genutzt in `backend/scheduler.py`); R6 teilweise (JSON-LD + `__NEXT_DATA__` in `backend/dom_segmenter.py`, Sitemap-Hint in `backend/ats_router.py`); R10 (Ansprechpartner-Daten werden nicht gespeichert — keine entsprechenden Spalten in `backend/database.py`).
- **Offen:** R2 (keine Such-Index-/Brave-Integration), R3 (OSM weiterhin `office`-only), R5 (nur 6 Provider verdrahtet), R7 (kein Board-Cache), R9 (kein robots.txt-Handling / kein Domain-Rate-Limit), R6-Rest (kein `trafilatura`, kein Headless).
- **Bestand der Extraktoren:** `_EXTRACTORS` führt genau 6 No-Auth-Provider (Personio, Greenhouse, Lever, Recruitee, Ashby, Workable; `backend/ats_router.py`). `OUT_OF_SCOPE_PROVIDERS = ("softgarden", "teamtailor", "bamboohr", "dvinci")` markiert diese aktuell als auth-pflichtig (`backend/ats_router.py`); SmartRecruiters fehlt komplett.

## Key Decisions

- **ATS-Keil zuerst, Board-first.** Strukturierte ATS-Feeds direkt abgreifen und die Boards im Umkreis direkt entdecken (an der schwachen OSM→Domain-Resolve-Kette vorbei), statt zuerst eine Firmenliste perfekt zu machen.
- **Entdeckung über freie Signale, nicht über bezahlte Verzeichnisse.** Bezahlte „Firma+Website"-APIs sind für einen Solo-Host entweder zu teuer (Northdata 500 €/Mon), gesperrt (Google Places Caching-Verbot) oder wackelig (HERE). Der tragfähige Stack ist Bundesagentur-Job-Signal + OSM-Ausbau + suchmaschinengestützte ATS-Board-Entdeckung.
- **Reines Discovery-Tool, kein Aggregator.** Zur Originalquelle verlinken, aus firmeneigenen Feeds holen, keine Such-API-Ergebnisse persistieren, keine server-seitige Aggregat-Kopie aufbauen. Das ist zugleich die Bezahlungsneutralitäts- und die Rechtslinie (CJEU CV-Online v Melons).
- **Brave Search API als Such-Index.** Bing Web Search ist tot (Aug 2025), Google CSE für Neukunden zu (EOL 2027). Brave hat einen eigenen Index (kein Google-ToS-Risiko), `site:`-Support und ~1.000 Queries/Monat effektiv gratis.
- **Cache + Live-Refresh** für den Board-Index — billige, schnelle Suchen, Aktualität per Nachladen; legt zugleich das Fundament für den aufgeschobenen Hintergrund-Radar.
- **Gestufter Extraktor statt Headless-zuerst.** JSON-LD (`extruct`) → Sitemap → `trafilatura` → echtes Rendering (`Zendriver`) nur für SPAs ohne API/JSON-LD/Sitemap.
- **Extraktionsaufwand an Feed-Verlässlichkeit koppeln.** Ein dedizierter Provider-Extraktor lohnt nur bei sauberem, bestätigtem Feed (SmartRecruiters). Unsichere Provider nicht mit schwerem Custom-Code überbauen — minimale Slug-/Host-Erkennung und sonst der gestufte Extraktor (R6). Hält die Wartungsfläche klein, die bei ATS-Änderungen bricht.

## Requirements

**Firmen-Entdeckung**
- R1. Die Bundesagentur-Treffer werden als Firmen-Signal genutzt: Arbeitgebername + Ort werden extrahiert und die Firmenwebsite aufgelöst (über `arbeitgeberdarstellungUrl`/`externeUrl`, sonst per Namensauflösung) — so werden Firmen entdeckt, die nachweislich einstellen.
- R2. ATS-Boards im Umkreis werden direkt per Such-Index entdeckt (z. B. `site:jobs.personio.de "<Ort>"`, `recruitee.com`-Hosts), ohne dass die Firma vorher in einer Firmenliste stehen muss.
- R3. OSM wird als freier Finder ausgebaut: über `office` hinaus auch `shop`, `craft`, ausgewählte `amenity`-Werte, `healthcare` und `man_made=works` — das vervielfacht die lokalen Betriebe; OSM liefert Name + Standort, die Website wird separat aufgelöst.
- R4. „Direkt verwertbar zuerst": Quellen, die Firma + Website sofort liefern bzw. direkt zu einem crawlbaren Board führen, werden priorisiert; reine Abdeckungsquellen ohne Website (amtliche Register, Kammer-Verzeichnisse) sind nachrangig.

**ATS-Feed-Extraktion**
- R5. Die No-Auth-ATS-Abdeckung wird über die heutigen 6 Provider (Personio, Recruitee, Workable, Greenhouse, Lever, Ashby) hinaus erweitert: **SmartRecruiters** bekommt einen dedizierten Extraktor über die öffentliche Postings-Route (no-auth bestätigt), **Softgarden** wird über den öffentlichen Widget-Slug erschlossen. Damit wird die heutige `OUT_OF_SCOPE_PROVIDERS`-Markierung für Softgarden bewusst aufgehoben. Auth-pflichtige ATS ohne öffentlichen Feed (d.vinci, Concludis, rexx, GuideCom, Join, Workwise) bleiben ausgeschlossen.
- R6. Für Seiten ohne erkennbaren ATS extrahiert ein gestufter Extraktor: zuerst schema.org-`JobPosting`-JSON-LD, dann `sitemap.xml`-basierte Job-URL-Entdeckung, dann Haupttext per `trafilatura`; echtes JS-Rendering nur als letzter Ausweg für reine SPAs.
- R11. Der Extraktionsaufwand richtet sich nach der Feed-Verlässlichkeit: dedizierter Provider-Extraktor nur bei sauberem, bestätigtem Feed (SmartRecruiters); unsichere Provider (Softgarden und ggf. Teamtailor/BambooHR) werden mit minimaler Slug-/Host-Erkennung angebunden und nutzen sonst den gestuften Extraktor (R6).
- R12. Ein erkannter, aber nicht erreichbarer Provider (öffentlicher Feed leer oder doch auth-pflichtig) fällt sauber auf den gestuften Extraktor (R6) zurück und führt nie in eine Sackgasse.

**Index & Aktualität**
- R7. Entdeckte Boards/Firmen werden in einem lokalen Index zwischengespeichert; eine Suche trifft den Cache, lädt aber bei Cache-Miss oder veralteten Einträgen live nach (Hybrid: Cache + Live-Refresh).

**Bezahlungsneutralität & Recht**
- R8. Das Produkt verhält sich als reines Discovery-Tool: es verlinkt zur Originalquelle, holt Stellen aus firmeneigenen Feeds, persistiert keine Suchmaschinen-Ergebnismengen und stellt keine server-seitige Aggregat-Kopie als Ersatz des Original-Boards bereit.
- R9. Beim Abruf werden robots.txt respektiert, ein transparenter eigener User-Agent gesetzt und die Frequenz auf ~1–2 Requests/Sekunde/Domain begrenzt.
- R10. Ansprechpartner-Daten (Namen, persönliche E-Mails) aus Stellenanzeigen werden minimiert — vorzugsweise gar nicht gespeichert (DSGVO Art. 6 Abs. 1 lit. f).

## Success Criteria

- Für einen echten Testort (z. B. Frankfurt, Ingolstadt) erscheinen Direkt-Arbeitgeber-KMU-Jobs, die sowohl die Bundesagentur als auch der heutige OSM-`office`-Crawl verfehlen.
- Für eine Testfirma auf SmartRecruiters bzw. Softgarden werden Stellen ohne Auth aus dem öffentlichen Feed gezogen; ein erkannter, aber nicht erreichbarer Provider degradiert sichtbar zum gestuften Extraktor statt nichts zu liefern.
- Der Betrieb bleibt bei Solo-Hosting praktisch kostenlos (Brave-Gratis-Credits, OSM, Bundesagentur).
- Ein hoch gerankter Treffer zeigt nie auf einen toten Link (bestehendes Verify-then-upgrade bleibt gültig).

## Scope Boundaries

**Aufgeschoben (Folge-Plan)**
- Teamtailor und BambooHR — werden auf einen tatsächlichen No-Auth-Pfad geprüft; bestätigt sich keiner, bleiben sie Folge-Plan statt den R5-Build zu blockieren.
- Headless-Rendering (`Zendriver`) für den SPA-Schwanz — nur wenn JSON-LD + Sitemap + SSR-Extraktion scheitern.
- Bezahlte Firmendaten-APIs als optionale Anreicherung (Implisense Free-Tier zuerst prüfen, Northdata nur falls je Budget da ist).
- Hintergrund-Radar (zeitgesteuerter Lauf + Benachrichtigung) — der Cache aus R7 legt das Fundament.

**Außerhalb der Produkt-Identität**
- Aggregatoren als Quelle (Stepstone/Indeed/Xing/Adzuna/Arbeitnow).
- Die Suchmaschine als sichtbare Ergebnisquelle — sie dient ausschließlich der internen Entdeckung, ihre Ergebnisse werden nicht ausgeliefert oder als Datenbank gespeichert.

## Dependencies / Assumptions

Verifikationsstatus aus der Recherche (confirmed / uncertain / refuted = adversariale Gegenprüfung):
- **Brave Search API**: `site:`-Support + ~1.000 Queries/Mon gratis — *confirmed*. Ob die *entdeckte Board-URL* dauerhaft gespeichert werden darf (vs. die Such-*ergebnismenge*, die nicht gecacht werden darf), ist in der ToS nicht explizit geregelt — *uncertain*; die Discovery-Haltung (URL als Faktum behandeln, Ergebnismenge nicht persistieren) hält die sichere Seite.
- **Personio** XML-Feed öffentlich, no-auth — *confirmed*. **SmartRecruiters** `/v1/companies/{id}/postings` no-auth für öffentliche Postings — *confirmed* (laut OpenAPI-Spec; Live-Curl dennoch ratsam).
- **Softgarden**: REST-API braucht eine `clientId` (gated); der Firmen-**Slug** ist aber im öffentlichen Widget-Embed sichtbar → das öffentliche Career-Portal ist über den Slug erreichbar — *uncertain*, Live-Check nötig. Code markiert Softgarden aktuell als auth-pflichtig (`OUT_OF_SCOPE_PROVIDERS`) — R5 hebt das auf.
- **crt.sh-Enumeration** für Personio/Recruitee: **nicht möglich** — beide nutzen Wildcard-Zertifikate — *confirmed*. Board-Entdeckung läuft daher über den Such-Index, nicht über CT-Logs.
- **OSM**: Präsenz lokaler Betriebe in Städten gut (ländlich bis ~42 %), aber Website-Tag dünn — liefert Name+Ort, nicht die Website.
- **Ausgeschlossen/wackelig**: Google Places (Website nur Enterprise + Caching-Verbot, *confirmed*); HERE (Feldname falsch, Pricing veraltet, *uncertain*); Foursquare (nur 500 Calls/Mon ab Juni 2026, *confirmed*); OffeneRegister (keine Website + seit 2019 eingefroren, *refuted* dass es aktuell sei); IHK-Firmen-DBs Bayern/Berlin eingestellt 2025 (*confirmed*/uncertain).

## Outstanding Questions

**Resolve Before Planning**
- Keine blockierenden offenen Punkte — die Richtung ist bestätigt.

**Deferred to Planning (Live-Checks gegen Echtdaten)**
- Antwortet SmartRecruiters `/v1/companies/{id}/postings` live ohne `X-SmartToken`? (curl.)
- Ist der Softgarden-Slug zuverlässig aus dem öffentlichen Widget-HTML extrahierbar? (View-Source/curl auf eine bekannte Softgarden-Karriereseite.)
- Haben Teamtailor und BambooHR einen no-auth-Pfad für beliebige Firmen? (curl auf öffentliche Career-Endpunkte, z. B. BambooHR `/careers/list`.) Wenn nein → Folge-Plan (siehe Scope Boundaries).
- Wie oft ist `arbeitgeberdarstellungUrl` bei lokalen KMU-Anzeigen der Bundesagentur tatsächlich gefüllt? (Stichprobe — sonst Fallback auf `externeUrl` + Namensauflösung.)
- Liefert der Implisense-Free-Tier ein nutzbares Website-Feld? (Test-Abruf.)
- Brave-ToS für das Persistieren entdeckter Board-URLs final klären (Support-Anfrage), falls die Discovery-Haltung nicht ausreicht.

## Sources / Research

- **Zwei Recherche-Workflows (2026-06-18, je 20 Agenten, adversariale Gegenprüfung).** Schlüsselquellen: Brave Search API Docs + ToS; Personio XML-Support-Doku; SmartRecruiters OpenAPI; Cavuno ATS-API-Survey; crt.sh (Wildcard-Befund); Web Data Commons (JobPosting-Verbreitung); Google Places Policies; OffeneRegister/OpenSanctions; IHK Berlin/Bayern; CJEU C-762/19 (CV-Online v Melons); EDPB Opinion 28/2024.
- **Code-Anker (verifiziert 2026-06-25):** `backend/ats_router.py` — `_EXTRACTORS` (6 No-Auth-Provider), `OUT_OF_SCOPE_PROVIDERS` (softgarden/teamtailor/bamboohr/dvinci), `fetch_sitemap_hint` (Sitemap-Stufe); `backend/dom_segmenter.py` — JSON-LD- + `__NEXT_DATA__`-Extraktion; `backend/job_portals.py` — `resolve_live_url` (Verify-then-upgrade, ausgeliefert); `backend/discovery_engine.py` (`search_osm_companies`, OSM-`office`-Grenze); `backend/scheduler.py` (`_run_research_pipeline`, OSM→Domain-Resolve→Crawl).
- **Verwandt:** `docs/brainstorms/2026-06-17-comprehensive-radius-job-coverage-requirements.md` (Origin: standort-first BA-Ranking, das genau diesen Folge-Plan aufgeschoben hat); `docs/brainstorms/2026-06-16-local-company-job-radar-requirements.md` (Produkt-Pivot).
