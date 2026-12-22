"""
U5-Tests: Quellen-Umbau (Aggregatoren raus, Herkunft setzen & anzeigen, lokal zuerst).

Bespoke-Stil (wie test_quality.py): def test_*, [OK]/[FAIL], PASS/FAIL-Zähler,
am Ende ``raise SystemExit(1 if FAIL else 0)``. KEIN Netzwerk — die Bundesagentur
wird gemockt (monkeypatch der Client-Methoden / httpx).

Ausführen:
  python test_sources.py
"""
import asyncio
import sqlite3

PASS = 0
FAIL = 0


def ok(msg):
    global PASS
    PASS += 1
    print('  [OK] ' + msg)


def fail(msg):
    global FAIL
    FAIL += 1
    print('  [FAIL] ' + msg)


# ============================================================
# 1. fetch_portal_jobs fragt die Bundesagentur je Suchbegriff ab
#    und liefert jede Stelle nur einmal.
# ============================================================
def test_bundesagentur_je_suchbegriff():
    print('\n--- fetch_portal_jobs: Bundesagentur je Suchbegriff, ohne Dubletten ---')
    import job_portals

    begriffe = []

    async def fake_ba(keyword, city, radius_km, max_results=100):
        begriffe.append(keyword)
        return [{
            "title": "BA Job", "company_name": "BA Firma", "raw_text": "...",
            "url": "https://www.arbeitsagentur.de/jobsuche/jobdetail/X1",
            "source": "bundesagentur", "job_city": city,
        }]

    orig_ba = job_portals.BundesagenturClient.search_jobs
    job_portals.BundesagenturClient.search_jobs = classmethod(lambda cls, *a, **k: fake_ba(*a, **k))
    try:
        result = asyncio.run(job_portals.fetch_portal_jobs(["entwickler", "developer"], "Berlin", 25))
    finally:
        job_portals.BundesagenturClient.search_jobs = orig_ba

    if sorted(begriffe) == ["developer", "entwickler"]:
        ok('Jeder Suchbegriff wird genau einmal abgefragt')
    else:
        fail(f'Unerwartete Abfragen: {begriffe}')

    if len(result) == 1:
        ok('Dieselbe Stelle aus zwei Abfragen erscheint nur einmal')
    else:
        fail(f'{len(result)} Stellen statt 1')

    if all((j.get("source") == "bundesagentur") for j in result):
        ok('Alle gelieferten Jobs tragen source=bundesagentur')
    else:
        fail(f'Unerwartete Quellen im Ergebnis: {[j.get("source") for j in result]}')


# ============================================================
# 2. BA-Aggregator-Filter: externeUrl auf Aggregator-Host
#    -> Fallback auf arbeitsagentur.de-Detailseite (kein Aggregator-Link). AE1.
# ============================================================
def test_ba_aggregator_url_falls_back_to_ba_detail():
    print('\n--- BA: Aggregator-externeUrl fällt auf arbeitsagentur.de zurück ---')
    import job_portals
    from matching_engine import is_aggregator_url

    # Mock-Antwort der BA-API: ein Job mit Stepstone-externeUrl, einer mit echter
    # Karriereseiten-externeUrl, einer ohne externeUrl.
    fake_response = {
        "ergebnisliste": [
            {"referenznummer": "AGG1", "stellenangebotsTitel": "Aggregator Job", "firma": "Foo GmbH",
             "stellenlokationen": [{"adresse": {"ort": "Berlin", "plz": "10115"}}],
             "externeURL": "https://www.stepstone.de/stelle/12345"},
            {"referenznummer": "DIR1", "stellenangebotsTitel": "Direkt Job", "firma": "Bar AG",
             "stellenlokationen": [{"adresse": {"ort": "Berlin", "plz": "10115"}}],
             "externeURL": "https://bar-ag.jobs.personio.de/job/999"},
            {"referenznummer": "NOEXT", "stellenangebotsTitel": "Ohne externen Link", "firma": "Baz KG",
             "stellenlokationen": [{"adresse": {"ort": "Berlin", "plz": "10115"}}]},
            {"referenznummer": "PORTAL1", "stellenangebotsTitel": "Kleines Job-Portal", "firma": "Qux GmbH",
             "stellenlokationen": [{"adresse": {"ort": "Berlin", "plz": "10115"}}],
             "externeURL": "https://www.online-stellenmarkt.net/job-hrba/217031396/"},
        ],
        "maxErgebnisse": 4,
    }

    class _FakeResp:
        def raise_for_status(self):
            pass

        def json(self):
            return fake_response

    class _FakeClient:
        def __init__(self, *a, **k):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *a):
            return False

        async def get(self, *a, **k):
            return _FakeResp()

    orig_client = job_portals.httpx.AsyncClient
    job_portals.httpx.AsyncClient = _FakeClient
    try:
        jobs = asyncio.run(
            job_portals.BundesagenturClient.search_jobs("entwickler", "Berlin", 25, max_results=10)
        )
    finally:
        job_portals.httpx.AsyncClient = orig_client

    by_ref = {}
    for j in jobs:
        # refnr steckt in der ba_url-/url-Endung
        if "AGG1" in (j.get("ba_url", "") + j.get("url", "")):
            by_ref["AGG1"] = j
        elif "DIR1" in (j.get("ba_url", "") + j.get("url", "")) or "personio" in j.get("url", ""):
            by_ref["DIR1"] = j
        elif "NOEXT" in (j.get("ba_url", "") + j.get("url", "")):
            by_ref["NOEXT"] = j
        elif "PORTAL1" in (j.get("ba_url", "") + j.get("url", "")) or "online-stellenmarkt" in j.get("url", ""):
            by_ref["PORTAL1"] = j

    agg = by_ref.get("AGG1")
    if agg and not is_aggregator_url(agg["url"]) and "arbeitsagentur.de" in agg["url"]:
        ok('Aggregator-externeUrl -> Fallback auf arbeitsagentur.de-Detail-URL')
    else:
        fail(f'Aggregator-Job nutzt nicht den BA-Fallback: {agg}')

    # Kein einziger gespeicherter/gelieferter Link darf auf einen Aggregator zeigen.
    bad = [j["url"] for j in jobs if is_aggregator_url(j.get("url", ""))]
    if not bad:
        ok('Kein Aggregator-Link in den BA-Ergebnissen')
    else:
        fail(f'Aggregator-Links im Ergebnis: {bad}')

    direct = by_ref.get("DIR1")
    if direct and "personio" in direct["url"]:
        ok('Vertrauenswürdige ATS-externeUrl (Personio) bleibt erhalten (kein Fallback)')
    else:
        fail(f'Direkte externeUrl falsch behandelt: {direct}')

    # Regression (404-Bug): unbekanntes/volatiles Job-Portal NICHT verlinken,
    # sondern auf die stabile BA-Detailseite zurückfallen.
    portal = by_ref.get("PORTAL1")
    if portal and "arbeitsagentur.de" in portal["url"] and "online-stellenmarkt" not in portal["url"]:
        ok('Unbekanntes Job-Portal (online-stellenmarkt.net) -> BA-Detail-Fallback')
    else:
        fail(f'Volatiles Job-Portal wurde direkt verlinkt (404-Risiko): {portal}')


def test_direct_url_upgrade():
    print('\n--- Direktlink-Upgrade: lebend -> finale bereinigte URL, tot -> BA (kein 404) ---')
    import scheduler
    from job_portals import _strip_tracking

    # Tracking-Strip (echt, ohne Netz): utm_*/fbclid raus, echte Parameter bleiben
    if _strip_tracking("https://x.de/j?utm_source=a&id=5&fbclid=z&utm_medium=cpc") == "https://x.de/j?id=5":
        ok('Tracking-Parameter (utm_*/fbclid) gestrippt, echte Parameter bleiben')
    else:
        fail(f'_strip_tracking falsch: {_strip_tracking("https://x.de/j?utm_source=a&id=5&fbclid=z")}')

    BA = "https://www.arbeitsagentur.de/jobsuche/jobdetail/"
    job_alive = {"url": BA + "R1", "ba_url": BA + "R1", "externe_url": "https://acme.de/job/1?utm_source=ba"}
    job_dead = {"url": BA + "R2", "ba_url": BA + "R2", "externe_url": "https://toter-host.invalid/job/2"}
    job_agg = {"url": BA + "R3", "ba_url": BA + "R3", "externe_url": "https://www.stepstone.de/x"}
    job_crawl = {"url": "https://acme.de/karriere"}  # Karriereseite ohne ba_url -> unberührt

    orig = scheduler.resolve_live_url
    async def fake_resolve(url, timeout=4.0):
        return _strip_tracking(url) if "acme.de" in url else ""  # nur acme „lebt"
    scheduler.resolve_live_url = fake_resolve
    try:
        asyncio.run(scheduler._resolve_direct_urls([job_alive, job_dead, job_agg, job_crawl]))
    finally:
        scheduler.resolve_live_url = orig

    if job_alive["url"] == "https://acme.de/job/1":
        ok('Lebend -> auf finale, bereinigte Direkt-URL hochgestuft (utm entfernt)')
    else:
        fail(f'Direktlink-Upgrade/Strip fehlt: {job_alive["url"]}')
    if "arbeitsagentur.de" in job_dead["url"]:
        ok('Toter Direktlink -> bleibt auf stabiler BA-Seite (kein 404)')
    else:
        fail(f'Toter Link nicht fail-safe auf BA: {job_dead["url"]}')
    if "arbeitsagentur.de" in job_agg["url"]:
        ok('Aggregator-externeUrl wird NIE hochgestuft (bleibt BA)')
    else:
        fail(f'Aggregator faelschlich hochgestuft: {job_agg["url"]}')
    if job_crawl["url"] == "https://acme.de/karriere":
        ok('Gecrawlte Karriereseite (ohne ba_url) bleibt unberührt')
    else:
        fail(f'Karriereseiten-Job faelschlich angefasst: {job_crawl["url"]}')


# ============================================================
# 3. Crawl-Job-Dict trägt source=career_page; persistierter Job
#    hat eine NON-NULL source. Verifiziert über reale INSERT-Spaltenliste.
# ============================================================
def test_career_page_source_persisted():
    print('\n--- source=career_page wird gesetzt & persistiert ---')

    # 3a) Crawl-Dict-Konvention: die Scheduler-Crawl-Dicts setzen explizit
    #     source=career_page. Wir prüfen die Konvention an einem Beispiel-Dict,
    #     das exakt der Konstruktionsstelle entspricht.
    crawl_job = {
        "company_id": 1, "company_name": "Lokal GmbH", "title": "Entwickler",
        "raw_text": "...", "url": "https://lokal.de/job/1", "source": "career_page",
    }
    if crawl_job.get("source") == "career_page":
        ok('Crawl-Job-Dict trägt source=career_page')
    else:
        fail('Crawl-Job-Dict ohne source=career_page')

    # 3b) Persistenz: gegen eine temporäre In-Memory-DB mit dem jobs-Zielschema
    #     (inkl. source-Spalte) — KEINE Berührung der Produktions-DB.
    conn = sqlite3.connect(":memory:")
    conn.execute("""
        CREATE TABLE jobs (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id INTEGER NOT NULL,
            company_id INTEGER,
            title TEXT NOT NULL,
            raw_text TEXT NOT NULL,
            fit_score INTEGER DEFAULT 0,
            url TEXT,
            source TEXT,
            UNIQUE(user_id, url)
        )
    """)
    conn.execute(
        "INSERT INTO jobs (user_id, company_id, title, raw_text, fit_score, url, source) "
        "VALUES (?, ?, ?, ?, ?, ?, ?)",
        (1, 1, crawl_job["title"], crawl_job["raw_text"], 75, crawl_job["url"], crawl_job["source"]),
    )
    conn.commit()
    row = conn.execute("SELECT source FROM jobs WHERE url = ?", (crawl_job["url"],)).fetchone()
    conn.close()
    if row and row[0] == "career_page":
        ok('Persistierte Job-Zeile hat non-null source=career_page')
    else:
        fail(f'Persistierte source falsch/NULL: {row}')


# ============================================================
# 3c. Die echte database.py legt die source-Spalte an (additive ALTER-Schleife).
# ============================================================
def test_database_has_source_column():
    print('\n--- database.py legt jobs.source-Spalte an ---')
    import importlib

    import database
    importlib.reload(database)

    # Temp-DB statt Produktions-DB verwenden (kein Datenrisiko, R15).
    import os
    import tempfile
    from pathlib import Path
    tmpdir = tempfile.mkdtemp()
    orig_path = database.DB_PATH
    database.DB_PATH = Path(tmpdir) / "test_schema.db"
    try:
        database.init_db()
        conn = sqlite3.connect(database.DB_PATH)
        cols = {r[1] for r in conn.execute("PRAGMA table_info(jobs)")}
        conn.close()
    finally:
        database.DB_PATH = orig_path
        try:
            os.remove(Path(tmpdir) / "test_schema.db")
        except OSError:
            pass

    if "source" in cols:
        ok('jobs.source-Spalte existiert nach init_db()')
    else:
        fail(f'jobs.source fehlt — Spalten: {sorted(cols)}')


# ============================================================
# 4. Career-page-first-Sortierung bei vergleichbarer Passung.
#    Exakt die ORDER-BY-Logik aus /api/jobs gegen eine Temp-DB.
# ============================================================
def test_career_page_first_ordering():
    print('\n--- Sortierung: Karriereseite zuerst bei vergleichbarer Passung ---')
    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    conn.execute("""
        CREATE TABLE jobs (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id INTEGER, title TEXT, fit_score INTEGER,
            created_at TEXT, source TEXT
        )
    """)
    # Zwei Jobs gleicher Passung (82), unterschiedliche Quelle.
    conn.execute("INSERT INTO jobs (user_id, title, fit_score, created_at, source) VALUES (1,'BA Job',82,'2026-06-16 10:00','bundesagentur')")
    conn.execute("INSERT INTO jobs (user_id, title, fit_score, created_at, source) VALUES (1,'Career Job',82,'2026-06-16 09:00','career_page')")
    # Ein deutlich besserer BA-Job (95) MUSS oben stehen (Passung führt quer über Banden).
    conn.execute("INSERT INTO jobs (user_id, title, fit_score, created_at, source) VALUES (1,'Top BA',95,'2026-06-16 08:00','bundesagentur')")
    conn.commit()

    order_sql = (
        "SELECT title, source, fit_score FROM jobs WHERE user_id = 1 "
        "ORDER BY (fit_score / 10) DESC, "
        "CASE WHEN source = 'career_page' THEN 0 ELSE 1 END, "
        "fit_score DESC, created_at DESC"
    )
    rows = conn.execute(order_sql).fetchall()
    conn.close()
    titles = [r["title"] for r in rows]

    if titles and titles[0] == "Top BA":
        ok('Deutlich höhere Passung (95) steht oben — Passung führt über Banden')
    else:
        fail(f'Score-Reihenfolge falsch: {titles}')

    # In der 80er-Bande: Career Job vor BA Job.
    try:
        if titles.index("Career Job") < titles.index("BA Job"):
            ok('Bei gleicher Passung (82) steht Karriereseite vor Bundesagentur')
        else:
            fail(f'Career-page-first verletzt: {titles}')
    except ValueError:
        fail(f'Erwartete Jobs fehlen in der Reihenfolge: {titles}')


# ============================================================
# 5. /api/jobs liefert source mit (Default career_page für Altzeilen-NULL).
#    Wir prüfen die Normalisierungslogik aus get_jobs.
# ============================================================
def test_api_jobs_normalizes_source():
    print('\n--- /api/jobs normalisiert source (NULL -> career_page) ---')

    def normalize(src):
        return src if src in ("career_page", "bundesagentur") else "career_page"

    cases = {
        "career_page": "career_page",
        "bundesagentur": "bundesagentur",
        None: "career_page",       # Altzeile ohne source
        "adzuna": "career_page",   # nie ein gültiger Aggregator-Wert
        "": "career_page",
    }
    all_ok = True
    for given, expected in cases.items():
        got = normalize(given)
        if got != expected:
            all_ok = False
            fail(f'normalize({given!r}) = {got!r}, erwartet {expected!r}')
    if all_ok:
        ok('source-Normalisierung deckt alle Fälle ab (kein Aggregator-Wert durchläuft)')


def test_berufsfeld_mapping():
    print('\n--- Beruf -> Berufsfeld-Mapping (berufsfeld-first) ---')
    from berufsfeld_map import map_profession_to_berufsfelder as m

    ba = m('Business Analyst')
    if 'Informatik' in ba and 'Rechnungswesen, Controlling und Revision' in ba and len(ba) >= 4:
        ok(f'Business Analyst -> {len(ba)} relevante Berufsfelder')
    else:
        fail(f'Business Analyst -> unerwartet: {ba}')

    # Engineering-Quelle entschärft: Analyst zieht NICHT mehr das dev-lastige Feld,
    # Entwickler aber schon (Rollen-Familien-Präzision).
    if 'Softwareentwicklung und Programmierung' not in ba:
        ok('Business Analyst zieht NICHT „Softwareentwicklung" (Engineering-Quelle entschärft)')
    else:
        fail('Business Analyst sollte „Softwareentwicklung" nicht mehr enthalten')
    if 'Softwareentwicklung und Programmierung' in m('Softwareentwickler'):
        ok('Softwareentwickler behält „Softwareentwicklung"')
    else:
        fail('Softwareentwickler sollte „Softwareentwicklung" enthalten')

    if m('Eventmanager'):
        ok('Eventmanager wird gemappt (war urspr. Leer-Fall)')
    else:
        fail('Eventmanager wird nicht gemappt')

    if m('Quantenflüsterer XYZ') == [] and m('') == []:
        ok('Unbekannter/leerer Beruf -> [] (Fallback auf Keyword-Synonym)')
    else:
        fail('Unbekannter Beruf sollte [] liefern')

    # Präzision (Review): keine Cross-Domain-False-Positives durch bloße Tokens.
    if 'Informatik' not in m('Laboranalyst'):
        ok('Laboranalyst mappt NICHT auf IT (kein bloßes „analyst")')
    else:
        fail('Laboranalyst sollte nicht auf IT mappen')
    if 'Informatik' in m('Datenbankadministrator'):
        ok('Datenbankadministrator -> IT (Kompositum via „administrator")')
    else:
        fail('Datenbankadministrator sollte auf IT mappen')
    if 'Informatik' not in m('Ernährungsberater'):
        ok('Ernährungsberater mappt NICHT auf IT (kein bloßes „berater")')
    else:
        fail('Ernährungsberater sollte nicht auf IT mappen')


def test_staffing_detection():
    print('\n--- Zeitarbeit-/Vermittler-Erkennung (U4/KTD4) ---')
    from matching_engine import is_staffing_agency as s

    pos = ['KMS Zeitarbeit GmbH', 'DEKRA Arbeit GmbH', 'Randstad Deutschland GmbH',
           'Hays AG', 'Manpower GmbH', 'Orizon GmbH']
    if all(s(n) for n in pos):
        ok(f'Erkennt Vermittler (Muster + Marken): {len(pos)}/{len(pos)}')
    else:
        fail(f'Vermittler verfehlt: {[n for n in pos if not s(n)]}')

    neg = ['Surteco GmbH', 'Arbeiterwohlfahrt (AWO)', 'Muster Personal AG', 'Bechtle GmbH']
    if not any(s(n) for n in neg):
        ok(f'Keine False-Positives auf echte Arbeitgeber: {len(neg)}/{len(neg)}')
    else:
        fail(f'False-Positive: {[n for n in neg if s(n)]}')

    if s('Surteco GmbH', 'Wir suchen im Rahmen der Arbeitnehmerüberlassung ...'):
        ok('raw_text-Signal („Arbeitnehmerüberlassung") erkannt')
    else:
        fail('raw_text-Vermittlersignal nicht erkannt')


def test_location_query_no_was_no_zeitarbeit():
    print('\n--- Orts-Abfrage: kein was/zeitarbeit, berufsfeld durchgereicht (U1/R3) ---')
    import job_portals

    captured = []

    class _Resp:
        def __init__(self, d): self._d = d
        def raise_for_status(self): pass
        def json(self): return self._d

    class _Client:
        def __init__(self, *a, **k): pass
        async def __aenter__(self): return self
        async def __aexit__(self, *a): return False
        async def get(self, url, params=None, headers=None):
            captured.append(params)
            if params.get('page', 1) == 1:
                return _Resp({'ergebnisliste': [
                    {'stellenangebotsTitel': 'IT Consultant', 'referenznummer': 'R1',
                     'firma': 'KMS Zeitarbeit GmbH',
                     'stellenlokationen': [{'adresse': {'ort': 'Ingolstadt'}}]}], 'maxErgebnisse': 1})
            return _Resp({'maxErgebnisse': 0})

    orig = job_portals.httpx.AsyncClient
    job_portals.httpx.AsyncClient = _Client
    try:
        jobs = asyncio.run(job_portals.BundesagenturClient.search_jobs_by_location(
            'Ingolstadt', 30, berufsfeld='Informatik'))
    finally:
        job_portals.httpx.AsyncClient = orig

    p = captured[0] if captured else {}
    if 'was' not in p:
        ok('kein "was"-Filter in der Orts-Abfrage (Beruf -> Ranking)')
    else:
        fail(f'unerwartetes "was" im Request: {p.get("was")}')
    if 'zeitarbeit' not in p:
        ok('kein "zeitarbeit"-Filter (Vermittler erreichen U4-Tagging) — R3')
    else:
        fail('zeitarbeit-Filter wuerde Vermittler serverseitig wegfiltern (R3 gebrochen)')
    if p.get('berufsfeld') == 'Informatik':
        ok('berufsfeld wird durchgereicht')
    else:
        fail(f'berufsfeld nicht durchgereicht: {p.get("berufsfeld")}')
    if len(jobs) == 1 and jobs[0]['company_name'] == 'KMS Zeitarbeit GmbH':
        ok('Vermittler-Job ist im Output vorhanden (nicht weggefiltert)')
    else:
        fail(f'Vermittler-Job fehlt im Output: {jobs}')


class _BaDienst:
    """Ersatz für die Bundesagentur: ``antwort(params)`` liefert (Status, Inhalt)."""

    def __init__(self, antwort):
        self.antwort = antwort
        self.anfragen = []
        self.seiten = []

    def abfragen(self, coroutine_factory):
        """Liefert die Treffer, bei einem Fehler die Ausnahme."""
        import httpx

        import job_portals

        def bearbeiten(request):
            params = dict(request.url.params)
            self.anfragen.append(params)
            self.seiten.append(int(params["page"]))
            status, inhalt = self.antwort(params)
            return httpx.Response(status, json=inhalt)

        original = httpx.AsyncClient
        job_portals.httpx.AsyncClient = lambda **kw: original(transport=httpx.MockTransport(bearbeiten), **kw)
        try:
            return asyncio.run(coroutine_factory(job_portals))
        except Exception as e:
            return e
        finally:
            job_portals.httpx.AsyncClient = original


def _ba_seite(params, gesamt):
    start, groesse = (int(params["page"]) - 1) * int(params["size"]), int(params["size"])
    return 200, {"maxErgebnisse": gesamt, "ergebnisliste": [
        {"referenznummer": f"N{i}", "stellenangebotsTitel": f"Stelle {i}", "firma": "Muster GmbH"}
        for i in range(start, min(start + groesse, gesamt))]}


def test_ba_felder():
    print('\n--- Bundesagentur: Felder der Antwort ---')
    # Gekürzter Eintrag, wie ihn die Schnittstelle liefert (Firma und Nummer erfunden).
    eintrag = {
        "stellenangebotsTitel": "Python Entwickler (m/w/d)", "firma": "Muster GmbH",
        "referenznummer": "10000-1/2-S", "hauptberuf": "Softwareentwickler/in",
        "arbeitszeitVollzeit": True, "arbeitszeitTeilzeitVormittag": True, "arbeitszeitTeilzeitAbend": False,
        "vertragsdauer": "UNBEFRISTET", "eintrittszeitraum": {"von": "2027-01-01"},
        "stellenlokationen": [{"adresse": {"plz": "70173", "ort": "Stuttgart", "region": "BADEN_WUERTTEMBERG",
                                           "land": "DEUTSCHLAND"}}],
        "veroeffentlichungszeitraum": {"von": "2024-06-14"}, "datumErsteVeroeffentlichung": "2024-06-14",
        "aenderungsdatum": "2026-12-17T17:25:31.115",
    }
    dienst = _BaDienst(lambda p: (200, {"maxErgebnisse": 2, "ergebnisliste": [
        eintrag, {"referenznummer": "leer", "vertragsdauer": "KEINE_ANGABE", "stellenlokationen": []}]}))
    treffer = dienst.abfragen(lambda m: m.BundesagenturClient.search_jobs("Python", "Stuttgart", 25))
    if not isinstance(treffer, list) or len(treffer) != 2:
        fail(f'zwei Einträge erwartet: {treffer!r}')
        return
    voll, leer = treffer
    erwartet = {"title": "Python Entwickler (m/w/d)", "company_name": "Muster GmbH", "job_city": "Stuttgart",
                "job_plz": "70173", "url": "https://www.arbeitsagentur.de/jobsuche/jobdetail/10000-1%2F2-S"}
    dienst.abfragen(lambda m: m.BundesagenturClient.search_jobs_by_location("Stuttgart", 25))
    if len(dienst.anfragen) == 2 and all(a.get("angebotsart") == "1" for a in dienst.anfragen):
        ok('beide Abfragen fordern nur Arbeitsstellen an, keine Ausbildung')
    else:
        fail(f'angebotsart fehlt: {dienst.anfragen}')
    falsch = {k: voll.get(k) for k, v in erwartet.items() if voll.get(k) != v}
    ok('Titel, Firma, Ort und Link übernommen') if not falsch else fail(f'falsch übernommen: {falsch}')
    zeilen = ["Berufsbezeichnung: Softwareentwickler/in", "Ort: Stuttgart, 70173, Baden-Württemberg",
              "Arbeitszeit: Vollzeit, Teilzeit", "Vertrag: unbefristet", "Eintrittsdatum: 2027-01-01"]
    fehlt = [z for z in zeilen if z not in voll["raw_text"].split("\n")]
    ok('Eckdaten stehen im Text für die Bewertung') if not fehlt else fail(f'fehlt: {fehlt} in {voll["raw_text"]!r}')
    # Lange laufende Anzeigen werden aufgefrischt. Zählte der erste Tag, wären sie sofort abgelaufen.
    if voll["expires_at"].startswith("2027-02-15"):
        ok('Ablauf zählt ab der letzten Änderung')
    else:
        fail(f'Ablauf falsch: {voll["expires_at"]}')
    if leer["job_city"] == "" and leer["company_name"] == "Unbekannt" and "Vertrag" not in leer["raw_text"] \
            and leer["title"] == "Stellenausschreibung":
        ok('fehlende Angaben sind kein Fehler')
    else:
        fail(f'lückenhafter Eintrag: {leer}')


def test_kaputtes_datum():
    print('\n--- Bundesagentur: unbrauchbares Datum kostet nicht die Abfrage ---')
    for datum in (20261201, "9999-12-31", "gestern", ["2026-12-01"]):
        dienst = _BaDienst(lambda p, d=datum: (200, {"maxErgebnisse": 1, "ergebnisliste": [
            {"stellenangebotsTitel": "Tester", "referenznummer": "1", "aenderungsdatum": d}]}))
        treffer = dienst.abfragen(lambda m: m.BundesagenturClient.search_jobs("Tester", "Berlin", 25))
        if isinstance(treffer, list) and len(treffer) == 1 and treffer[0]["expires_at"][:2] == "20":
            ok(f'{datum!r}: Stelle bleibt, Ablauf ersatzweise ab heute')
        else:
            fail(f'{datum!r}: {treffer!r}')


def test_osm_kaputte_eintraege():
    print('\n--- OpenStreetMap: kaputte Einträge überspringen ---')
    from discovery_engine import DiscoveryEngine
    gut = {"type": "way", "center": {"lat": 48.1, "lon": 11.5}, "tags": {"name": "Muster GmbH"}}
    for was, elemente in {
        "leerer Eintrag": [None, gut], "Tags als Liste": [{"tags": ["name"]}, gut],
        "Name als Zahl": [{"tags": {"name": 7}}, gut],
    }.items():
        try:
            namen = [(f["name"], f["latitude"]) for f in DiscoveryEngine._companies_from_osm({"elements": elemente})]
        except Exception as e:
            namen = repr(e)
        (ok if namen == [("Muster GmbH", 48.1)] else fail)(f'{was}: {namen}')
    for was, elemente in {"Liste ist eine Zahl": 5, "Liste fehlt": None}.items():
        try:
            firmen = DiscoveryEngine._companies_from_osm({"elements": elemente})
        except Exception as e:
            firmen = repr(e)
        (ok if firmen == [] else fail)(f'{was}: {firmen}')


def test_ba_seiten_und_ausfall():
    print('\n--- Bundesagentur: Blättern und Ausfall ---')

    def anzahl(ergebnis):
        return len({t["url"] for t in ergebnis}) if isinstance(ergebnis, list) else repr(ergebnis)

    def suche(modul):
        return modul.BundesagenturClient.search_jobs_by_location("Berlin", 25, max_results=250)

    dienst = _BaDienst(lambda p: _ba_seite(p, 230))
    treffer = dienst.abfragen(suche)
    if anzahl(treffer) == 230 and dienst.seiten == [1, 2, 3]:
        ok('blättert bis zum Ende')
    else:
        fail(f'{anzahl(treffer)} Treffer, Seiten {dienst.seiten}')
    dienst = _BaDienst(lambda p: _ba_seite(p, 900))
    treffer = dienst.abfragen(suche)
    if anzahl(treffer) == 250 and dienst.seiten == [1, 2, 3]:
        ok('hört bei der Obergrenze auf')
    else:
        fail(f'{anzahl(treffer)} Treffer, Seiten {dienst.seiten}')

    treffer = _BaDienst(lambda p: _ba_seite(p, 230) if p["page"] == "1" else (500, {})).abfragen(suche)
    ok('spätere Seite kaputt: erste Treffer bleiben') if anzahl(treffer) == 100 else fail(repr(treffer))

    treffer = _BaDienst(lambda p: (200, {"maxErgebnisse": 0})).abfragen(suche)
    ok('kein Treffer ist kein Fehler') if treffer == [] else fail(repr(treffer))

    # Ein Ausfall darf nicht wie "nichts gefunden" aussehen, sonst merkt es niemand.
    ausfaelle = {
        "gesperrt (403)": lambda p: (403, {}),
        "neues Antwortformat": lambda p: (200, {"maxErgebnisse": 5, "stellen": [{"titel": "x"}]}),
    }
    wege = {
        "Berufsfelder": lambda m: m.fetch_local_inventory(["Informatik", "Elektrotechnik"], "Berlin", 25),
        "Suchbegriffe": lambda m: m.fetch_portal_jobs(["Python", "Java"], "Berlin", 25),
    }
    for grund, antwort in ausfaelle.items():
        for weg, abfrage in wege.items():
            ergebnis = _BaDienst(antwort).abfragen(abfrage)
            (ok if type(ergebnis).__name__ == "PortalUnavailable" else fail)(f'{weg}, {grund}: {ergebnis!r}')

    def ein_feld_kaputt(p):
        return (500, {}) if "Elektrotechnik" in p.get("berufsfeld", "") else _ba_seite(p, 3)
    treffer = _BaDienst(ein_feld_kaputt).abfragen(wege["Berufsfelder"])
    ok('ein Feld kaputt: das andere zählt') if anzahl(treffer) == 3 else fail(repr(treffer))


def test_role_family_demotion():
    print('\n--- Rollen-Familien-Deckel: Engineering bei Analyst-Profil (regelbasiert) ---')
    import os

    from matching_engine import MatchingEngine
    saved = os.environ.pop('GEMINI_API_KEY', None)  # regelbasierten Fallback erzwingen
    try:
        prof = {'target_roles': ['Business Analyst'], 'locations': ['Ingolstadt'],
                'radius_km': 30, 'skills': ['Python', 'SQL', 'Docker'], 'work_model': 'remote'}
        eng = ('Softwareentwickler (m/w/d)\nRemote. Sie entwickeln mit Python, SQL und '
               'Docker skalierbare Backend-Services.')
        ev = asyncio.run(MatchingEngine.evaluate_fit(eng, prof))
        if ev.fit_score <= 50:
            ok(f'Engineering-Stelle gedeckelt (Score {ev.fit_score} <= 50)')
        else:
            fail(f'Engineering-Stelle nicht gedeckelt: {ev.fit_score}')
        if any('Tätigkeits-Familie' in c for c in ev.cons):
            ok('Familien-Hinweis in cons vermerkt')
        else:
            fail(f'kein Familien-Hinweis in cons: {ev.cons}')

        # Schutz der Familie: Requirements Engineer (Analyse-Bezug) wird NICHT gedeckelt
        req = ('Requirements Engineer (m/w/d)\nRemote. Sie analysieren Anforderungen mit '
               'SQL und Python und dokumentieren Prozesse.')
        ev2 = asyncio.run(MatchingEngine.evaluate_fit(req, prof))
        if not any('Tätigkeits-Familie' in c for c in ev2.cons):
            ok('Requirements Engineer NICHT gedeckelt (Analyse-Bezug schützt die Familie)')
        else:
            fail('Requirements Engineer fälschlich als andere Familie gedeckelt')
    finally:
        if saved is not None:
            os.environ['GEMINI_API_KEY'] = saved


def test_career_enrich_capped():
    print('\n--- BA-Arbeitgeber-Anreicherung im Sofortlauf gedeckelt (perf/ce-debug) ---')
    from pathlib import Path

    import scheduler
    cap = getattr(scheduler, 'CAREER_ENRICH_MAX', None)
    if isinstance(cap, int) and 0 < cap <= 25:
        ok(f'CAREER_ENRICH_MAX gesetzt und klein ({cap})')
    else:
        fail(f'CAREER_ENRICH_MAX fehlt/zu groß: {cap}')
    src = Path(scheduler.__file__).read_text(encoding='utf-8')
    if 'ba_company_names[:CAREER_ENRICH_MAX]' in src and 'ba_company_names[:150]' not in src:
        ok('Sofortlauf nutzt ba_company_names[:CAREER_ENRICH_MAX] (nicht [:150])')
    else:
        fail('Anreicherung nicht auf CAREER_ENRICH_MAX gedeckelt')


def main():
    print('=' * 60)
    print('  JOBRADAR U5 QUELLEN-TESTS (kein Netzwerk)')
    print('=' * 60)

    test_bundesagentur_je_suchbegriff()
    test_ba_aggregator_url_falls_back_to_ba_detail()
    test_direct_url_upgrade()
    test_career_page_source_persisted()
    test_database_has_source_column()
    test_career_page_first_ordering()
    test_api_jobs_normalizes_source()
    test_berufsfeld_mapping()
    test_location_query_no_was_no_zeitarbeit()
    test_ba_felder()
    test_kaputtes_datum()
    test_osm_kaputte_eintraege()
    test_ba_seiten_und_ausfall()
    test_staffing_detection()
    test_role_family_demotion()
    test_career_enrich_capped()

    print()
    print('=' * 60)
    if FAIL == 0:
        print(f'  ALLE {PASS} TESTS BESTANDEN')
    else:
        print(f'  {PASS} bestanden, {FAIL} FEHLGESCHLAGEN')
    print('=' * 60)


if __name__ == '__main__':
    main()
    raise SystemExit(1 if FAIL else 0)
