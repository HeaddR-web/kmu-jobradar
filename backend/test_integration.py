"""Integrationstest für den kompletten Suchlauf, vollständig offline.

Fährt die echte Pipeline (``TaskManager._run_research_pipeline``) gegen eine
isolierte Temp-DB. Alles, was ins Netz ginge, ist ersetzt: Ortssuche, Firmensuche
(OSM), Domain-Auflösung, Job-Portale, Karriereseiten und die Link-Prüfung.

Geprüft wird das Ergebnis, nicht nur der Durchlauf: welche Stellen und Firmen in
der Datenbank stehen, welche Meldungen in welcher Reihenfolge rausgehen und was
bei einem unbrauchbaren Suchort oder ausgefallenen Diensten passiert.

Ausführen:  ``python test_integration.py``
"""
import asyncio
import json
import os
import sys
import tempfile
import time
from pathlib import Path

import httpx

import database

# Isolierte Temp-DB, BEVOR irgendeine Verbindung geöffnet wird. Die echte
# backend/jobradar.db wird nie angefasst.
database.DB_PATH = Path(tempfile.mkdtemp(prefix="jobradar_integration_")) / "test.db"
os.environ["CREATOR_EMAIL"] = "creator@test.local"
os.environ["CREATOR_PASSWORD"] = "creator-pw-123"

import main
import scheduler
from career_crawler import CareerCrawler
from discovery_engine import DiscoveryEngine, GeocodingUnavailable, UnknownPlaceError
from migrations import run_migrations
from scheduler import task_manager

PASS = 0
FAIL = 0

ECHTE_ORTSABFRAGE = DiscoveryEngine.geocode_address  # Netz.anschliessen() ersetzt sie
ORTE = {
    "düsseldorf": (51.2277, 6.7735),
    "köln": (50.9375, 6.9603),
    "münchen": (48.1371, 11.5754),
    # Nominatim findet auch zu "Remote" irgendeinen Ort. Die Suche darf dort nie ankommen.
    "remote": (42.0, -124.0),
}


def check(name: str, cond: bool, detail: str = "") -> None:
    global PASS, FAIL
    if cond:
        PASS += 1
        print(f"[OK]   {name}")
    else:
        FAIL += 1
        print(f"[FAIL] {name} {('- ' + detail) if detail else ''}")


def _firma(name, website, lat=51.2277, lon=6.7735, city="Düsseldorf"):
    return {"name": name, "street": "Teststr. 1", "city": city, "postcode": "40212",
            "website": website, "latitude": lat, "longitude": lon}


def _stelle(title, firma, text, nr, city):
    seite = f"https://www.arbeitsagentur.de/jobsuche/jobdetail/{nr}"
    return {"title": title, "company_name": firma, "raw_text": text, "url": seite, "ba_url": seite,
            "source": "bundesagentur", "job_city": city, "published_date": "2026-06-08T12:00:00Z",
            "salary_min": 60000, "salary_max": 80000}


class Netz:
    """Ersatz für alles außerhalb des Rechners. Merkt sich, was angefragt wurde."""

    def __init__(self):
        self.ortsdienst_fehler = None
        self.osm = [_firma("Müller IT-Systeme GmbH", "https://mueller-it.de"),
                    _firma("Hotel Rheinblick", "https://hotel-rheinblick.de")]
        self.osm_fehler = None
        self.osm_koordinaten = []
        self.portal_orte = []
        self.besuchte_seiten = []
        self.gesuchte_domains = []
        self.gepruefte_links = []
        self.haengender_ort = None
        self.kaputte_seite = None
        self.haengende_seite = None

    async def geocode(self, city):
        if self.ortsdienst_fehler:
            raise self.ortsdienst_fehler
        treffer = ORTE.get(city.lower().strip())
        if not treffer:
            raise UnknownPlaceError(f"Ort '{city}' konnte geografisch nicht ermittelt werden.")
        return treffer

    async def search_osm(self, lat, lon, radius_km, direction):
        self.osm_koordinaten.append((lat, lon))
        if self.osm_fehler:
            raise self.osm_fehler
        return [dict(f) for f in self.osm]

    async def local_inventory(self, berufsfelder, city, radius_km, per_field=150):
        self.portal_orte.append(city)
        if city == self.haengender_ort:
            await asyncio.sleep(60)
        return [
            _stelle("Python Entwickler (m/w/d)", "Nordwind Software GmbH",
                    "Python Entwickler (m/w/d)\nAufgaben: Backend Services in Python. Profil: Python, SQL.",
                    f"BA-1-{city}", city),
            _stelle("Softwareentwickler Python (m/w/d)", "KMS Zeitarbeit GmbH",
                    "Softwareentwickler Python (m/w/d)\nFür unseren Kunden suchen wir Verstärkung. "
                    "Profil: Python, SQL, Git, HTML, CSS, JavaScript.",
                    f"BA-2-{city}", city),
        ]

    async def portal_jobs(self, keywords, city, radius_km, max_per_portal=100):
        return await self.local_inventory([], city, radius_km)

    async def resolve_domain(self, name):
        self.gesuchte_domains.append(name)
        return "https://nordwind.example" if "Nordwind" in name else ""

    async def discover_jobs(self, start_url, max_depth=2, max_pages=30):
        self.besuchte_seiten.append(start_url)
        if self.kaputte_seite and self.kaputte_seite in start_url:
            raise RuntimeError("Seite kaputt")
        if self.haengende_seite and self.haengende_seite in start_url:
            await asyncio.sleep(60)
        if "mueller-it.de" in start_url:
            return [("Python Entwickler Backend (m/w/d)\nMüller IT-Systeme entwickelt Fachanwendungen. "
                     "Aufgaben: Django-Dienste betreuen. Profil: Python, SQL, Git.",
                     "https://mueller-it.de/jobs/python-dev"),
                    ("Koch (m/w/d)\nKantine, Frühschicht, Speisen zubereiten.",
                     "https://mueller-it.de/jobs/koch")]
        if "nordwind.example" in start_url:
            return [("Datenbankentwickler Python (m/w/d)\nNordwind baut Auswertungen für Windparks. "
                     "Profil: Python, SQL und Statistik.", "https://nordwind.example/jobs/daten")]
        return []

    async def live_url(self, url, timeout=4.0):
        self.gepruefte_links.append(url)
        return "" if "tot" in url else url

    def anschliessen(self):
        DiscoveryEngine.geocode_address = self.geocode
        DiscoveryEngine.search_osm_companies = self.search_osm
        CareerCrawler.discover_jobs = self.discover_jobs
        scheduler.DomainResolver.resolve_domain = self.resolve_domain
        scheduler.fetch_local_inventory = self.local_inventory
        scheduler.fetch_portal_jobs = self.portal_jobs
        scheduler.resolve_live_url = self.live_url
        return self


def _sql(statement, params=()):
    conn = database.get_db_connection()
    try:
        rows = conn.execute(statement, params).fetchall()
        conn.commit()
        return rows
    finally:
        conn.close()


def _nutzer(email):
    _sql("INSERT INTO users (email, password_hash) VALUES (?, ?)", (email, "scrypt$platzhalter"))
    user_id = _sql("SELECT id FROM users WHERE email = ?", (email,))[0][0]
    profil = {"name": "Test", "skills": ["Python", "SQL", "Git"], "target_roles": ["Python"],
              "locations": ["Düsseldorf"], "radius_km": 25, "work_model": "onsite"}
    _sql("INSERT INTO user_profile (user_id, full_text, parsed_json) VALUES (?, ?, ?)",
         (user_id, "Test", json.dumps(profil, ensure_ascii=False)))
    return user_id


def _altbestand(user_id, firma="Altfirma Software GmbH", domain="https://altfirma.example",
                lat=51.23, lon=6.78, city="Düsseldorf"):
    _sql("INSERT INTO companies (user_id, name, domain, street, city, postcode, latitude, longitude) "
         "VALUES (?, ?, ?, '', ?, '', ?, ?)", (user_id, firma, domain, city, lat, lon))
    cid = _sql("SELECT id FROM companies WHERE user_id = ? AND name = ?", (user_id, firma))[0][0]
    _sql("INSERT INTO jobs (user_id, company_id, title, raw_text, parsed_json, fit_score, url, status) "
         "VALUES (?, ?, 'Alte Stelle', 'Text', '{}', 50, ?, 'new')", (user_id, cid, domain + "/alt"))


def _firmen(user_id):
    return {r[0] for r in _sql("SELECT name FROM companies WHERE user_id = ?", (user_id,))}


def _stellen(user_id):
    return {r[0] for r in _sql("SELECT title FROM jobs WHERE user_id = ?", (user_id,))}


async def _suchlauf(user_id, task_id="lauf", **abweichend):
    """Startet einen Suchlauf und gibt alle Meldungen zurück, die rausgegangen sind."""
    criteria = {"city": "Düsseldorf", "radius_km": 25, "industry": "IT",
                "profession": "Python", "work_model": "onsite", **abweichend}
    meldungen = []

    class Socket:
        async def send_json(self, message):
            meldungen.append(message)

    task_manager.user_websockets[user_id] = {Socket()}
    task_manager.task_owner[task_id] = user_id
    await task_manager._run_research_pipeline(task_id, criteria, user_id)
    task_manager.user_websockets.pop(user_id, None)
    return meldungen


def _schritte(meldungen):
    """Folge der Schritte ohne direkte Wiederholungen."""
    folge = []
    for m in meldungen:
        if m.get("step") and (not folge or folge[-1] != m["step"]):
            folge.append(m["step"])
    return folge


async def test_normalfall():
    print("\n--- Normaler Suchlauf ---")
    netz = Netz().anschliessen()
    user_id, fremd = _nutzer("normal@test.local"), _nutzer("fremd@test.local")
    _altbestand(user_id)
    _altbestand(fremd)

    meldungen = await _suchlauf(user_id)
    folge = [s for s in _schritte(meldungen) if s != "quality_warning"]
    check("Schritte in der richtigen Reihenfolge",
          folge == ["geocoding", "geocoding_complete", "discovery", "discovery_complete", "resolving",
                    "resolving_complete", "crawling", "matching", "completed"], str(folge))
    check("alle Meldungen tragen die task_id", all(m.get("task_id") == "lauf" for m in meldungen))

    erwartet = {"Python Entwickler (m/w/d)", "Softwareentwickler Python (m/w/d)",
                "Python Entwickler Backend (m/w/d)", "Datenbankentwickler Python (m/w/d)"}
    check("genau die vier passenden Stellen gespeichert", _stellen(user_id) == erwartet, str(_stellen(user_id)))
    check("Firmen gespeichert, Hotel und Altbestand nicht dabei",
          _firmen(user_id) == {"Müller IT-Systeme GmbH", "Nordwind Software GmbH", "KMS Zeitarbeit GmbH"},
          str(_firmen(user_id)))
    check("Hotel wurde nicht besucht", not any("hotel" in u for u in netz.besuchte_seiten))
    check("fremder Bestand unberührt", _stellen(fremd) == {"Alte Stelle"})

    treffer = {m["job"]["title"]: m["job"] for m in meldungen if m.get("type") == "job_scored"}
    check("je gespeicherter Stelle eine Live-Meldung", set(treffer) == erwartet, str(set(treffer)))
    check("Zeitarbeit erkannt", [t for t, j in treffer.items() if j["is_staffing"]]
          == ["Softwareentwickler Python (m/w/d)"])
    herkunft = {t: j["source"] for t, j in treffer.items()}
    check("Herkunft stimmt", herkunft.get("Python Entwickler Backend (m/w/d)") == "career_page"
          and herkunft.get("Python Entwickler (m/w/d)") == "bundesagentur", str(herkunft))

    stats = meldungen[-1].get("stats") or {}
    check("Abschlusszahlen stimmen", stats == {
        "companies": 1, "inventory": 4, "jobs_evaluated": 4, "jobs_saved": 4,
        "jobs_skipped_low": 0, "portals_failed": False,
        "job_count": 4, "min_score": 20}, str(stats))
    check("Lauf ist aufgeräumt", "lauf" not in task_manager.task_owner)


async def test_behalten():
    print("\n--- Bisherige Treffer behalten ---")
    Netz().anschliessen()
    user_id = _nutzer("behalten@test.local")
    _altbestand(user_id)
    await _suchlauf(user_id, clear_previous=False)
    check("alte und neue Stellen vorhanden", "Alte Stelle" in _stellen(user_id) and len(_stellen(user_id)) == 5,
          str(_stellen(user_id)))


async def test_ohne_treffer():
    print("\n--- Lauf ohne neue Treffer: Bestand bleibt ---")

    async def keine_stellen(*args, **kwargs):
        return []

    async def portal_aus(*args, **kwargs):
        raise RuntimeError("Portal aus")

    mindestwert = scheduler.MIN_SAVE_SCORE
    for name, portal in (("leer", keine_stellen), ("portal-aus", portal_aus), ("unpassend", None)):
        netz = Netz().anschliessen()
        CareerCrawler.discover_jobs = keine_stellen
        scheduler.fetch_local_inventory = portal or netz.local_inventory
        scheduler.MIN_SAVE_SCORE = mindestwert if portal else 101  # keine Stelle passt gut genug
        user_id = _nutzer(f"ohne-{name}@test.local")
        _altbestand(user_id)
        meldungen = await _suchlauf(user_id)
        scheduler.MIN_SAVE_SCORE = mindestwert
        check(f"{name}: Lauf endet erfolgreich", meldungen[-1].get("step") == "completed")
        check(f"{name}: alte Stelle samt Firma bleibt", _stellen(user_id) == {"Alte Stelle"}
              and "Altfirma Software GmbH" in _firmen(user_id), f"{_stellen(user_id)} {_firmen(user_id)}")
        check(f"{name}: Abschluss sagt, dass der Bestand bleibt",
              "bisherigen" in meldungen[-1].get("message", ""), meldungen[-1].get("message", ""))


async def test_portal_aus_mit_treffern():
    print("\n--- Portal ausgefallen, Karriereseite liefert: nichts wird gelöscht ---")
    Netz().anschliessen()

    async def portal_aus(*args, **kwargs):
        raise RuntimeError("Portal aus")

    scheduler.fetch_local_inventory = portal_aus
    user_id = _nutzer("portal-aus-treffer@test.local")
    _altbestand(user_id)
    meldungen = await _suchlauf(user_id)
    stellen = _stellen(user_id)
    check("alte Stelle bleibt, neue kommen dazu", "Alte Stelle" in stellen and len(stellen) > 1, str(stellen))
    check("Abschluss nennt den Ausfall und den Bestand", "nicht erreichbar" in meldungen[-1].get("message", "")
          and "bisherigen" in meldungen[-1].get("message", ""), meldungen[-1].get("message", ""))


async def test_speichern_scheitert():
    print("\n--- Speichern scheitert ---")
    original = scheduler._persist_and_emit_job
    aufrufe = []

    def immer_kaputt(*args, **kwargs):
        raise RuntimeError("Testfehler beim Speichern")

    def erster_kaputt(*args, **kwargs):
        aufrufe.append(1)
        if len(aufrufe) == 1:
            raise RuntimeError("Testfehler beim Speichern")
        return original(*args, **kwargs)

    try:
        Netz().anschliessen()
        user_id = _nutzer("speichern-alle@test.local")
        _altbestand(user_id)
        scheduler._persist_and_emit_job = immer_kaputt
        meldungen = await _suchlauf(user_id)
        check("keine Stelle gespeichert: Bestand bleibt", _stellen(user_id) == {"Alte Stelle"}
              and "Altfirma Software GmbH" in _firmen(user_id), f"{_stellen(user_id)} {_firmen(user_id)}")
        check("Abschluss zählt null gespeicherte", (meldungen[-1].get("stats") or {}).get("jobs_saved") == 0)

        user_id = _nutzer("speichern-eine@test.local")
        _altbestand(user_id)
        scheduler._persist_and_emit_job = erster_kaputt
        await _suchlauf(user_id)
        check("eine Stelle scheitert: die übrigen drei ersetzen den Bestand",
              len(_stellen(user_id)) == 3 and "Alte Stelle" not in _stellen(user_id), str(_stellen(user_id)))
    finally:
        scheduler._persist_and_emit_job = original


async def test_arbeitgeber():
    print("\n--- Echter Arbeitgeber statt Sammeleintrag ---")
    netz = Netz().anschliessen()
    original = netz.local_inventory

    async def mit_unbekannt(*args, **kwargs):
        ohne_firma = _stelle("Python Tester (m/w/d)", "Unbekannt", "Python Tester (m/w/d)\nProfil: Python, SQL, Git.",
                             "BA-3", "Neuss")
        return [*await original(*args, **kwargs), ohne_firma]

    scheduler.fetch_local_inventory = mit_unbekannt
    user_id = _nutzer("arbeitgeber@test.local")
    await _suchlauf(user_id)
    liste = {j["title"]: j for j in main.get_jobs(user_id=user_id)}
    zeitarbeit = liste.get("Softwareentwickler Python (m/w/d)", {})
    check("Liste zeigt nach dem Neuladen den Arbeitgeber", zeitarbeit.get("company_name") == "KMS Zeitarbeit GmbH",
          str(zeitarbeit.get("company_name")))
    check("Zeitarbeit bleibt nach dem Neuladen erkannt", zeitarbeit.get("is_staffing") is True)
    ohne = liste.get("Python Tester (m/w/d)", {})
    check("fehlender Arbeitgeber ist als unbekannt sichtbar, Ort stimmt",
          (ohne.get("company_name"), ohne.get("company_city")) == ("Unbekannt", "Neuss"),
          f"{ohne.get('company_name')} {ohne.get('company_city')}")

    _altbestand(user_id, "Job-Portale", "", 0.0, 0.0, "Düsseldorf")
    sammel = _sql("SELECT id FROM companies WHERE user_id = ? AND name = 'Job-Portale'", (user_id,))[0][0]
    _sql("UPDATE jobs SET company_id = ? WHERE user_id = ? AND title LIKE 'Softwareentwickler%'", (sammel, user_id))
    await _suchlauf(user_id, clear_previous=False)
    liste = {j["title"]: j for j in main.get_jobs(user_id=user_id)}
    check("Altzeile am Sammeleintrag bekommt den echten Arbeitgeber",
          liste["Softwareentwickler Python (m/w/d)"]["company_name"] == "KMS Zeitarbeit GmbH",
          liste["Softwareentwickler Python (m/w/d)"]["company_name"])


async def test_titel():
    print("\n--- Titel kommt aus der Quelle ---")
    netz = Netz().anschliessen()
    titel = ("(Senior) Backend Entwickler (Python) (m/w/d)", "Referent Python Auswertung", "Fachinformatik Python")

    async def portal(*args, **kwargs):
        return [_stelle(titel[0], "Alpha GmbH", f"{titel[0]}\nPython, SQL, Git.", "BA-1", "Düsseldorf"),
                _stelle(titel[1], "Beta GmbH", f"{titel[1]}\nBerufsbezeichnung: Softwareentwickler/in\nPython, SQL, Git.",
                        "BA-2", "Düsseldorf"),
                # Der Text nennt den Titel nicht, hier zählt allein die Quelle
                _stelle(titel[2], "Gamma GmbH", "Verstärkung gesucht\nPython, SQL, Git.", "BA-3", "Düsseldorf")]

    async def seiten(start_url, max_depth=2, max_pages=30):
        if "mueller-it.de" not in start_url:
            return []
        return [("Dein Profil\nPython, SQL und Git bringst du mit.", "https://mueller-it.de/jobs/ohne-titel")]

    scheduler.fetch_local_inventory = portal
    netz.discover_jobs = CareerCrawler.discover_jobs = seiten
    user_id = _nutzer("titel@test.local")
    meldungen = await _suchlauf(user_id)
    erwartet = {*titel, "Stellenausschreibung"}
    check("Titel vollständig, keine Überschrift, kein Eckdatum", _stellen(user_id) == erwartet, str(_stellen(user_id)))
    live = {m["job"]["title"] for m in meldungen if m.get("type") == "job_scored"}
    check("Live-Meldung trägt dieselben Titel", live == erwartet, str(live))

    # Ein Bestand aus der alten Fassung heilt beim Speichern des Profils.
    _sql("UPDATE jobs SET title = 'Senior) Backend Entwickler (Python) (m/w/d' WHERE user_id = ? AND url LIKE '%BA-1'",
         (user_id,))
    _sql("UPDATE jobs SET title = 'Berufsbezeichnung: Softwareentwickler/in' WHERE user_id = ? AND url LIKE '%BA-2'",
         (user_id,))
    await main.recalculate_all_job_scores({"skills": ["Python"], "target_roles": ["Python"]}, user_id)
    check("Neuberechnung repariert alte Titel", _stellen(user_id) == erwartet, str(_stellen(user_id)))


async def _unbrauchbarer_ort(name, city, stichwort, ortsdienst_fehler=None):
    netz = Netz().anschliessen()
    netz.ortsdienst_fehler = ortsdienst_fehler
    user_id = _nutzer(f"ort-{name}@test.local")
    _altbestand(user_id)
    meldungen = await _suchlauf(user_id, city=city)
    letzte = meldungen[-1] if meldungen else {}
    check(f"{name}: Lauf endet mit einer Fehlermeldung", letzte.get("step") == "failed", str(letzte.get("step")))
    check(f"{name}: Meldung nennt den Grund", stichwort in letzte.get("message", ""), letzte.get("message", ""))
    check(f"{name}: kein 'Systemfehler' in der Meldung", "Systemfehler" not in letzte.get("message", ""))
    check(f"{name}: Bestand unverändert", _stellen(user_id) == {"Alte Stelle"}
          and _firmen(user_id) == {"Altfirma Software GmbH"}, f"{_stellen(user_id)} {_firmen(user_id)}")
    check(f"{name}: keine Portal- oder Firmensuche", not netz.portal_orte and not netz.osm_koordinaten)


async def test_unbrauchbarer_ort():
    print("\n--- Unbrauchbarer Suchort ---")
    await _unbrauchbarer_ort("leer", "", "Bitte gib einen Ort")
    await _unbrauchbarer_ort("leerzeichen", "   ", "Bitte gib einen Ort")
    await _unbrauchbarer_ort("fehlt", None, "Bitte gib einen Ort")
    await _unbrauchbarer_ort("remote", "Remote", "Bitte gib einen Ort")
    await _unbrauchbarer_ort("nur-zeichen", " , ; ", "Bitte gib einen Ort")
    await _unbrauchbarer_ort("unbekannt", "Xyzhausen", "Xyzhausen")
    await _unbrauchbarer_ort("bindestrich", "-", "Bitte gib einen Ort")
    await _unbrauchbarer_ort("dienst-aus", "Köln", "nicht erreichbar",
                             ortsdienst_fehler=GeocodingUnavailable("kein Netz"))


async def test_ortsdienst_antworten():
    """Die echte Ortsabfrage gegen nachgestellte Antworten des Dienstes."""
    print("\n--- Antworten des Ortsdienstes ---")
    def ohne_netz(request):
        raise httpx.ConnectError("kein Netz", request=request)

    faelle = [
        ("kein Netz", ohne_netz, GeocodingUnavailable),
        ("Fehler 503", lambda _: httpx.Response(503), GeocodingUnavailable),
        ("HTML statt JSON", lambda _: httpx.Response(200, text="<html>"), GeocodingUnavailable),
        ("Treffer ohne Koordinate", lambda _: httpx.Response(200, json=[{"name": "x"}]), GeocodingUnavailable),
        ("Koordinate ist keine Zahl", lambda _: httpx.Response(200, json=[{"lat": "x", "lon": "y"}]), GeocodingUnavailable),
        ("Fehlerobjekt statt Liste", lambda _: httpx.Response(200, json={"error": "zu viele"}), GeocodingUnavailable),
        ("kein Treffer", lambda _: httpx.Response(200, json=[]), UnknownPlaceError),
        ("Treffer", lambda _: httpx.Response(200, json=[{"lat": "48.7", "lon": "11.4"}]), (48.7, 11.4)),
    ]
    echter_client = httpx.AsyncClient
    for name, antwort, erwartet in faelle:
        httpx.AsyncClient = lambda antwort=antwort, **_: echter_client(transport=httpx.MockTransport(antwort))
        try:
            ergebnis = await ECHTE_ORTSABFRAGE("Xyzhausen")
        except Exception as e:
            ergebnis = type(e)
        finally:
            httpx.AsyncClient = echter_client
        check(f"Ortsdienst: {name}", ergebnis == erwartet, str(ergebnis))


async def test_teilweise_bekannt():
    print("\n--- Ein Ort bekannt, einer nicht ---")
    netz = Netz().anschliessen()
    user_id = _nutzer("teilweise@test.local")
    meldungen = await _suchlauf(user_id, city="Köln, Xyzhausen, Remote")
    check("Lauf endet erfolgreich", meldungen[-1].get("step") == "completed", str(meldungen[-1].get("step")))
    check("Portale nur für den gefundenen Ort", netz.portal_orte == ["Köln"], str(netz.portal_orte))
    check("Firmensuche nur am gefundenen Ort", netz.osm_koordinaten == [ORTE["köln"]], str(netz.osm_koordinaten))
    check("nicht gefundener Ort wird genannt",
          any("Xyzhausen" in m.get("message", "") and "nicht gefunden" in m.get("message", "") for m in meldungen))


async def test_firmen_reserve():
    print("\n--- Firmensuche liefert nichts: gespeicherte Firmen als Reserve ---")
    netz = Netz().anschliessen()
    netz.osm = []
    user_id = _nutzer("reserve@test.local")
    _altbestand(user_id, "Nah Software GmbH", "https://nah.example")
    _altbestand(user_id, "Fern Software GmbH", "https://fern.example", *ORTE["münchen"], city="München")
    _altbestand(user_id, "Ohne Koordinaten GmbH", "https://ohne.example", 0.0, 0.0, "Düsseldorf")
    _altbestand(user_id, "Fern ohne Koordinaten GmbH", "https://fernohne.example", 0.0, 0.0, "München")
    _altbestand(user_id, "Job-Portale", "", 0.0, 0.0, "Düsseldorf")
    meldungen = await _suchlauf(user_id)
    check("Lauf endet erfolgreich", meldungen[-1].get("step") == "completed")
    check("passende gespeicherte Firmen werden besucht",
          {"https://nah.example", "https://ohne.example"} <= set(netz.besuchte_seiten), str(netz.besuchte_seiten))
    check("Firmen aus anderen Orten nicht", not any("fern" in u for u in netz.besuchte_seiten))
    check("Reserve bleibt für den nächsten Lauf gespeichert",
          {"Nah Software GmbH", "Ohne Koordinaten GmbH"} <= _firmen(user_id), str(_firmen(user_id)))
    check("Sammeleintrag 'Job-Portale' gilt nicht als Firma", "Job-Portale" not in netz.gesuchte_domains)
    check("alte Stellen trotzdem ersetzt", "Alte Stelle" not in _stellen(user_id))

    netz = Netz().anschliessen()
    netz.osm = []
    await _suchlauf(user_id)
    check("Reserve trägt auch den zweiten Ausfall", "https://nah.example" in netz.besuchte_seiten)

    netz = Netz().anschliessen()
    await _suchlauf(user_id)
    check("Reserve wird nicht benutzt, wenn die Firmensuche liefert",
          "https://nah.example" not in netz.besuchte_seiten, str(netz.besuchte_seiten))


async def test_abbruch():
    print("\n--- Abbruch mitten im Lauf ---")
    netz = Netz().anschliessen()
    netz.osm_fehler = RuntimeError("Testabbruch")
    user_id = _nutzer("abbruch@test.local")
    _altbestand(user_id)
    meldungen = await _suchlauf(user_id)
    meldung = meldungen[-1].get("message", "")
    check("Abbruch wird gemeldet", meldungen[-1].get("step") == "failed" and "gescheitert" in meldung, meldung)
    check("Der Fehlertext selbst bleibt im Server-Protokoll", "Testabbruch" not in meldung, meldung)
    check("Bestand bleibt, solange nichts Neues da ist", _stellen(user_id) == {"Alte Stelle"})
    check("Lauf ist aufgeräumt", "lauf" not in task_manager.task_owner)


async def test_direktlink():
    print("\n--- Direktlink zum Arbeitgeber ---")
    netz = Netz().anschliessen()
    original = netz.local_inventory

    async def mit_direktlinks(*args, **kwargs):
        stellen = await original(*args, **kwargs)
        stellen[0]["externe_url"] = "https://nordwind.example/bewerben/7"
        stellen[1]["externe_url"] = "https://tot.example/weg"
        return stellen

    scheduler.fetch_local_inventory = mit_direktlinks
    user_id = _nutzer("direktlink@test.local")
    await _suchlauf(user_id)
    links = dict(_sql("SELECT title, url FROM jobs WHERE user_id = ?", (user_id,)))
    check("lebender Direktlink ersetzt die Seite der Arbeitsagentur",
          links.get("Python Entwickler (m/w/d)") == "https://nordwind.example/bewerben/7", str(links))
    check("toter Direktlink: Seite der Arbeitsagentur bleibt",
          "arbeitsagentur.de" in links.get("Softwareentwickler Python (m/w/d)", ""), str(links))
    check("nur die beiden Direktlinks geprüft", len(netz.gepruefte_links) == 2, str(netz.gepruefte_links))

    # Beide Direktlinks enden auf derselben Seite, etwa der Stellenübersicht des Arbeitgebers.
    # Die Adresse ist der Schlüssel in der Datenbank, eine Stelle würde die andere überschreiben.
    async def auf_uebersicht(url, timeout=4.0):
        return "https://nordwind.example/jobs"

    netz = Netz().anschliessen()
    scheduler.fetch_local_inventory, scheduler.resolve_live_url = mit_direktlinks, auf_uebersicht
    user_id = _nutzer("sammelseite@test.local")
    await _suchlauf(user_id)
    links = dict(_sql("SELECT title, url FROM jobs WHERE user_id = ?", (user_id,)))
    check("gemeinsame Zielseite: beide Stellen bleiben mit eigenem Link",
          all("arbeitsagentur.de" in links.get(t, "") for t in
              ("Python Entwickler (m/w/d)", "Softwareentwickler Python (m/w/d)")), str(links))

    # Die Zielseite gehört schon einer Stelle von der Karriereseite.
    async def auf_vorhandene(url, timeout=4.0):
        return "https://mueller-it.de/jobs/python-dev" if "nordwind" in url else ""

    netz = Netz().anschliessen()
    scheduler.fetch_local_inventory, scheduler.resolve_live_url = mit_direktlinks, auf_vorhandene
    user_id = _nutzer("belegt@test.local")
    await _suchlauf(user_id)
    links = dict(_sql("SELECT title, url FROM jobs WHERE user_id = ?", (user_id,)))
    check("belegte Zielseite: vorhandene Stelle wird nicht überschrieben",
          links.get("Python Entwickler Backend (m/w/d)") == "https://mueller-it.de/jobs/python-dev"
          and "arbeitsagentur.de" in links.get("Python Entwickler (m/w/d)", ""), str(links))


async def test_firmendaten_bleiben():
    print("\n--- Fund über das Portal überschreibt keine vollständige Firma ---")
    netz = Netz().anschliessen()
    # Dieselbe Firma aus OpenStreetMap, mit Anschrift und anders geschriebener Adresse.
    netz.osm = [{**_firma("Nordwind Software GmbH", "https://www.nordwind.example/", 51.3, 6.8, "Ratingen"),
                 "street": "Hafenweg 4"}]
    user_id = _nutzer("firmendaten@test.local")
    await _suchlauf(user_id)
    zeile = _sql("SELECT street, city, latitude FROM companies WHERE user_id = ? AND name = 'Nordwind Software GmbH'",
                 (user_id,))
    check("Straße, Ort und Koordinaten bleiben", [tuple(z) for z in zeile] == [("Hafenweg 4", "Ratingen", 51.3)],
          str([tuple(z) for z in zeile]))
    check("Karriereseite wurde über beide Adressen besucht", netz.besuchte_seiten == [
        "https://www.nordwind.example/", "https://nordwind.example"], str(netz.besuchte_seiten))


async def test_stoerungen():
    print("\n--- Einzelne Quellen hängen oder sind kaputt ---")
    netz = Netz().anschliessen()
    netz.haengender_ort = "Köln"
    netz.kaputte_seite = "mueller-it.de"
    user_id = _nutzer("stoerung@test.local")
    portal_budget, firmen_budget = scheduler.PORTAL_FETCH_BUDGET_S, scheduler.COMPANY_CRAWL_BUDGET_S
    scheduler.PORTAL_FETCH_BUDGET_S = 0.3
    scheduler.COMPANY_CRAWL_BUDGET_S = 0.1
    try:
        start = time.monotonic()
        meldungen = await _suchlauf(user_id, city="Düsseldorf, Köln")
        check("hängendes Portal hält den Lauf nicht auf", time.monotonic() - start < 5,
              f"{time.monotonic() - start:.1f} s")
        check("Lauf endet trotz Störungen erfolgreich", meldungen[-1].get("step") == "completed",
              str(meldungen[-1]))
        check("ein Ort fertig: kein Ausfall gemeldet",
              (meldungen[-1].get("stats") or {}).get("portals_failed") is False, str(meldungen[-1]))
        check("fertige Quellen bleiben erhalten", _stellen(user_id) == {
            "Python Entwickler (m/w/d)", "Softwareentwickler Python (m/w/d)",
            "Datenbankentwickler Python (m/w/d)"}, str(_stellen(user_id)))
        check("keine Aufgabe läuft weiter", len(asyncio.all_tasks()) == 1, str(len(asyncio.all_tasks())))

        netz = Netz().anschliessen()
        netz.haengender_ort = "Düsseldorf"
        meldungen = await _suchlauf(user_id)
        check("Ausfall der Job-Portale steht im Abschlussbericht",
              (meldungen[-1].get("stats") or {}).get("portals_failed") is True, str(meldungen[-1]))
        check("Ausfall der Job-Portale wird im Verlauf gemeldet",
              any("nicht erreichbar" in m.get("message", "") for m in meldungen))

        netz = Netz().anschliessen()
        netz.haengende_seite = "mueller-it.de"
        start = time.monotonic()
        meldungen = await _suchlauf(user_id)
        check("hängende Karriereseite hält den Lauf nicht auf", time.monotonic() - start < 5,
              f"{time.monotonic() - start:.1f} s")
        check("hängende Karriereseite wird übersprungen", meldungen[-1].get("step") == "completed"
              and "Python Entwickler Backend (m/w/d)" not in _stellen(user_id)
              and "Python Entwickler (m/w/d)" in _stellen(user_id), str(_stellen(user_id)))
    finally:
        scheduler.PORTAL_FETCH_BUDGET_S, scheduler.COMPANY_CRAWL_BUDGET_S = portal_budget, firmen_budget


async def test_auswahl():
    print("\n--- Obergrenze für die Bewertung ---")
    Netz().anschliessen()
    user_id = _nutzer("auswahl@test.local")
    grenze = scheduler.PRERANK_TOP_N
    scheduler.PRERANK_TOP_N = 2
    try:
        meldungen = await _suchlauf(user_id)
    finally:
        scheduler.PRERANK_TOP_N = grenze
    stats = meldungen[-1].get("stats") or {}
    check("vier gefunden, zwei bewertet", (stats.get("inventory"), stats.get("jobs_evaluated")) == (4, 2), str(stats))
    check("höchstens zwei gespeichert", len(_stellen(user_id)) == 2, str(_stellen(user_id)))


async def test_endpunkt():
    print("\n--- /api/onboarding ---")
    import auth
    Netz().anschliessen()
    user_id = _nutzer("endpunkt@test.local")
    gestartet = []
    original = task_manager.start_deep_research
    task_manager.start_deep_research = lambda criteria, uid: gestartet.append(criteria) or "task-1"
    main.app.dependency_overrides[auth.current_user] = lambda: user_id

    def profil():
        return _sql("SELECT parsed_json FROM user_profile WHERE user_id = ?", (user_id,))[0][0]

    formular = {"radius_km": 25, "industry": "IT", "profession": "Java", "work_model": "remote"}
    try:
        transport = httpx.ASGITransport(app=main.app)
        async with httpx.AsyncClient(transport=transport, base_url="http://localhost") as client:
            vorher = profil()
            for ort in ("Remote", "Xyzhausen", "  ", ""):
                antwort = await client.post("/api/onboarding", data={**formular, "city": ort})
                check(f"Ort {ort!r}: Antwort 400 mit Meldung",
                      antwort.status_code == 400 and bool(antwort.json().get("detail")),
                      f"{antwort.status_code} {antwort.text[:120]}")
            check("Profil unverändert, kein Lauf gestartet", profil() == vorher and not gestartet)

            antwort = await client.post("/api/onboarding", data={**formular, "city": "Köln, Xyzhausen"})
            check("brauchbarer Ort startet den Lauf", antwort.status_code == 200 and len(gestartet) == 1,
                  f"{antwort.status_code} {antwort.text[:120]}")
            check("Profil übernimmt nur den gefundenen Ort", json.loads(profil()).get("locations") == ["Köln"],
                  str(json.loads(profil()).get("locations")))
    finally:
        task_manager.start_deep_research = original
        main.app.dependency_overrides.clear()


async def test_suche():
    """Suchtext mit Sonderzeichen: FTS5 hat eine eigene Abfragesprache, an der er nicht scheitern darf."""
    print("\n[Suche im Dashboard]")
    user_id = _nutzer("suche@test.example")
    fremd = _nutzer("suche-fremd@test.example")
    for nutzer, titel in ((user_id, "C++ Entwicklung"), (user_id, "Koch (m/w/d)"),
                          (user_id, "Leitung Buchhaltung"), (user_id, "Chefkoch"), (fremd, "Koch im Hotel")):
        _sql("INSERT INTO companies (user_id, name, domain, street, city, postcode) VALUES (?, ?, ?, '', '', '')",
             (nutzer, titel, f"https://{nutzer}.example/{len(titel)}"))
        cid = _sql("SELECT MAX(id) FROM companies")[0][0]
        _sql("INSERT INTO jobs (user_id, company_id, title, raw_text, parsed_json, fit_score, url, status) "
             "VALUES (?, ?, ?, 'Text', '{}', 50, ?, 'new')",
             (nutzer, cid, titel, f"https://{nutzer}.example/{len(titel)}/stelle"))

    alle = ["C++ Entwicklung", "Chefkoch", "Koch (m/w/d)", "Leitung Buchhaltung"]
    faelle = [
        ("C++", ["C++ Entwicklung"]),
        ("C", ["C++ Entwicklung", "Chefkoch"]),
        ("Koch (m/w/d)", ["Koch (m/w/d)"]),
        ("Buchh", ["Leitung Buchhaltung"]),
        ("Leitung Buchh", ["Leitung Buchhaltung"]),
        ("Leit Buchhaltung", []),
        ('"Koch', ["Koch (m/w/d)"]),
        ("Koch OR Leitung", []),
        ("(/)", []),
        ("   ", alle),
        (None, alle),
    ]
    for suchtext, erwartet in faelle:
        try:
            gefunden = sorted(j["title"] for j in main.get_jobs(q=suchtext, user_id=user_id))
        except Exception as e:
            gefunden = f"{type(e).__name__}: {e}"
        check(f"Suche nach {suchtext!r}", gefunden == erwartet, str(gefunden))


async def main_test():
    run_migrations()
    for test in (test_normalfall, test_behalten, test_ohne_treffer, test_portal_aus_mit_treffern, test_speichern_scheitert, test_arbeitgeber,
                 test_titel, test_unbrauchbarer_ort, test_ortsdienst_antworten, test_teilweise_bekannt,
                 test_firmen_reserve, test_abbruch, test_direktlink, test_stoerungen,
                 test_firmendaten_bleiben,
                 test_auswahl, test_endpunkt, test_suche):
        await test()
    print(f"\n{PASS} bestanden, {FAIL} fehlgeschlagen")


if __name__ == "__main__":
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    asyncio.run(main_test())
    raise SystemExit(1 if FAIL else 0)
