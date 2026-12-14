# Concepts

Shared domain vocabulary for this project — entities, named processes, and status concepts with project-specific meaning. Seeded with core domain vocabulary, then accretes as ce-compound and ce-compound-refresh process learnings; direct edits are fine. Glossary only, not a spec or catch-all.

## Sourcing & Suche

**Berufsfeld** — Ein Taxonomiefeld der Bundesagentur (KldB-basiert, 116 Werte wie „Informatik" oder „Rechnungswesen, Controlling und Revision"). Dient als serverseitiger Quellfilter: ein vom Nutzer eingegebener Beruf wird auf ein oder mehrere Berufsfelder gemappt, um das lokale Inventar thematisch einzugrenzen.

**Standort-first-Suche** — Das Sourcing-Modell: das lokale Job-Inventar per Ort + Radius (eingegrenzt per Berufsfeld) holen und nach Profil-Fit ranken, statt es vorab nach einem Roh-Stichwort zu filtern. Der eingegebene Beruf ist Ranking-Signal und Feld-Selektor, nicht literaler Quellfilter.

**Fit-Ranking (Vor-Rank + KI-Bewertung)** — Zweistufige Relevanzsortierung: ein günstiger lexikalischer Cosine-Vor-Rank über das ganze Kandidaten-Inventar, dann die teure KI-Fit-Bewertung nur der Top-N. Der gedeckelte Top-N-Schritt begrenzt Kosten/Laufzeit.

**Bundesagentur-Netz** — Die Bundesagentur für Arbeit als bezahlungsneutrale Hauptquelle für Stellen. Aggregatoren (Stepstone/Indeed/Xing/Adzuna/Arbeitnow) sind als Quelle bewusst ausgeschlossen. Ihre Stellen-Detailseite dient zugleich als verlässlicher kanonischer Fallback-Link (siehe Job-Link-Auflösung).

**Job-Link-Auflösung** — Wie der ausgelieferte Link eines Treffers bestimmt wird: per Default die stabile, kanonische Bundesagentur-Detailseite; der direktere Arbeitgeber-/ATS-Link wird nur ausgeliefert, wenn er vorab als erreichbar verifiziert und auf die finale, von Tracking-Parametern bereinigte URL aufgelöst wurde („Verify-then-upgrade"). Vertrauen in externe Hosts läuft über eine Allowlist bekannter ATS, nicht über eine Blocklist — Unbekanntes fällt auf den sicheren Default zurück; leitet ein Redirector auf einen Aggregator weiter, bleibt es ebenfalls beim Default. Ziel: direkt auf der „letzten" Bewerbungsseite landen, aber nie ein toter Link (404). Die Prüfung erfolgt zur Speicherzeit, späterer Link-Rot bleibt möglich.

**Karriereseiten-Crawl** — Der best-effort-Zweig, der Karriereseiten lokaler Firmen direkt crawlt, um „versteckte" Stellen zu finden, die nicht bei der Bundesagentur gelistet sind. (Vollständige Abdeckung bräuchte einen Headless-Browser für JS/SPA-Seiten — Folge-Plan.)

**Board-first-Entdeckung** — Das Entdeckungsmodell für KMU-ATS-Boards: die Boards im Umkreis direkt per Such-Index finden (z. B. `site:jobs.personio.de "<Ort>"`), statt erst eine Firmenliste zu bauen und dann die Seite jeder Firma auf ein ATS zu prüfen. Umgeht die schwache OSM→Domain-Resolve-Kette; Ergänzung zur OSM-/Bundesagentur-getriebenen Firmenentdeckung.

**Discovery-Tool (vs. Aggregator)** — Die Produkthaltung, die Bezahlungsneutralität *und* Rechtssicherheit zugleich wahrt: zur Originalquelle verlinken, Stellen aus firmeneigenen Feeds holen, keine Suchmaschinen-Ergebnismengen persistieren und keine server-seitige Aggregat-Kopie als Ersatz des Original-Boards aufbauen (Abgrenzung nach CJEU CV-Online v Melons). Eine Suchmaschine darf intern zur Entdeckung dienen, ihre Ergebnisse werden aber nicht ausgeliefert.

**Gestufter Extraktor** — Die Strategie, Stellen von Karriereseiten ohne erkennbaren ATS möglichst ohne JS-Rendering zu ziehen: zuerst schema.org-`JobPosting`-JSON-LD, dann `sitemap.xml`-Job-URLs, dann Haupttext-Extraktion; ein Headless-Browser kommt nur als letzter Ausweg für reine SPAs zum Einsatz.

**Personaldienstleister / Zeitarbeit** — Vermittler-Anzeigen, bei denen die Stelle beim Kunden liegt, nicht beim Inserenten. Werden erkannt, getaggt und im Ranking abgewertet — aber nie gelöscht (es sind echte Jobs).

**Radar** — Das (aufgeschobene) „einmal anlegen, dann melden"-Konzept: ein zeitgesteuerter Hintergrundlauf, der dieselbe Such-Engine nutzt und bei neuen passenden Treffern benachrichtigt.
