"""Tests für t-122: keine javascript:/data:-URLs aus fremden Quellen ins Dashboard.

Deckt alle Schichten ab, durch die eine gecrawlte URL läuft:
  * ``url_safety`` selbst (nur http/https mit Host, relative Pfade gegen die Seite)
  * ``DOMSegmenter``: JSON-LD ``url`` und __NEXT_DATA__ ``applyUrl`` fallen auf die
    Seiten-URL zurück, statt ``javascript:`` durchzureichen
  * ``MatchingEngine.normalize_url`` macht aus ``javascript:x`` kein ``javascript://x``
  * ``_persist_and_emit_job`` speichert keine unsichere URL (Temp-DB)
  * ``main._safe_job_links`` leert unsichere url/company_website im Lesepfad (Altbestand)
  * ``resolve_live_url`` ruft nur öffentliche Adressen ab, auch nach Umleitungen

Läuft gegen eine isolierte Temp-DB, die echte ``backend/jobradar.db`` wird nie
angefasst. Ausführen: ``python test_url_safety.py``
"""
import asyncio
import json
import os
import tempfile
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

import database

PASS = 0
FAIL = 0

BOESE = [
    "javascript:alert(document.cookie)",
    "javascript://%0aalert(1)",
    " JaVaScRiPt:alert(1)",
    "java\tscript:alert(1)",
    "data:text/html;base64,PHNjcmlwdD5hbGVydCgxKTwvc2NyaXB0Pg==",
    "vbscript:msgbox(1)",
    "https:alert(1)",
    "//",
]
SEITE = "https://firma.example/karriere"


def check(name: str, cond: bool, detail: str = "") -> None:
    global PASS, FAIL
    if cond:
        PASS += 1
        print(f"[OK]   {name}")
    else:
        FAIL += 1
        print(f"[FAIL] {name} {('- ' + detail) if detail else ''}")


def test_url_safety() -> None:
    from url_safety import is_safe_http_url, safe_http_url
    for u in BOESE:
        r = safe_http_url(u, SEITE)
        # "//" löst urljoin zur Seite selbst auf, das ist sicher und erlaubt.
        check(f"url_safety lehnt ab: {u!r}", r in ("", SEITE), detail=r)
    check("url_safety lässt https durch", safe_http_url("https://a.example/jobs/1") == "https://a.example/jobs/1")
    check("url_safety lässt http durch", is_safe_http_url("http://a.example/x"))
    check("url_safety löst /pfad gegen die Seite auf",
          safe_http_url("/jobs/7", SEITE) == "https://firma.example/jobs/7", detail=safe_http_url("/jobs/7", SEITE))
    check("url_safety löst //host gegen das Seiten-Schema auf",
          safe_http_url("//cdn.example/j", SEITE) == "https://cdn.example/j")
    check("url_safety: Nicht-String ergibt leer", safe_http_url({"@type": "PropertyValue"}, SEITE) == "")
    # Gegenleser-Funde 13.10.: relative Refs auflösen, Leerzeichen kodieren, Host verlangen
    for rel, erwartet in [("jobs/7", "https://firma.example/jobs/7"), ("senior-dev", "https://firma.example/senior-dev"),
                          ("?id=5", "https://firma.example/karriere?id=5"), ("./job/8", "https://firma.example/job/8")]:
        r = safe_http_url(rel, SEITE)
        check(f"url_safety löst {rel!r} gegen die Seite auf", r == erwartet, detail=r)
    r = safe_http_url("https://firma.example/stelle Koch (m/w/d)")
    check("url_safety kodiert Leerzeichen statt zu verwerfen", r == "https://firma.example/stelle%20Koch%20(m/w/d)", detail=r)
    for kaputt in ["https://:80", "https://@", "https://x.example:99999/"]:
        check(f"url_safety verlangt Host und gültigen Port: {kaputt!r}", not is_safe_http_url(kaputt))
    check("url_safety ohne Seiten-URL lässt Relatives leer", safe_http_url("jobs/7") == "")


def _json_ld_html(url) -> str:
    item = {
        "@context": "https://schema.org", "@type": "JobPosting",
        "title": "Data Analyst (m/w/d)",
        "description": "Wir suchen eine Person für Datenanalyse mit SQL und Python im Team.",
        "hiringOrganization": {"name": "Firma"},
        "url": url,
    }
    return f'<html><head><script type="application/ld+json">{json.dumps(item)}</script></head><body></body></html>'


def _next_data_html(url) -> str:
    data = {"props": {"pageProps": {"jobs": [{
        "title": "Data Analyst (m/w/d)",
        "description": "Datenanalyse mit SQL und Python, unbefristet, hybrid.",
        "applyUrl": url,
    }]}}}
    return f'<html><body><script id="__NEXT_DATA__" type="application/json">{json.dumps(data)}</script></body></html>'


def test_segmenter() -> None:
    from dom_segmenter import DOMSegmenter
    for u in BOESE:
        ld = DOMSegmenter._extract_json_ld_jobs(_json_ld_html(u), SEITE)
        check(f"JSON-LD ersetzt {u!r} durch die Seiten-URL",
              bool(ld) and all(url == SEITE for _, url in ld), detail=str([x[1] for x in ld]))
        nd = DOMSegmenter._extract_next_data_jobs(_next_data_html(u), SEITE)
        check(f"NEXT_DATA ersetzt {u!r} durch die Seiten-URL",
              bool(nd) and all(url == SEITE for _, url in nd), detail=str([x[1] for x in nd]))
    ld = DOMSegmenter._extract_json_ld_jobs(_json_ld_html("/jobs/42"), SEITE)
    check("JSON-LD löst relativen Job-Link auf", ld and ld[0][1] == "https://firma.example/jobs/42",
          detail=str([x[1] for x in ld]))
    nd = DOMSegmenter._extract_next_data_jobs(_next_data_html("https://jobs.example/9"), SEITE)
    check("NEXT_DATA behält sicheren Job-Link", nd and nd[0][1] == "https://jobs.example/9",
          detail=str([x[1] for x in nd]))
    html = f'<html><body><div><a href=" JaVaScRiPt:alert(1)/jobs/12345">Job</a></div></body></html>'
    from bs4 import BeautifulSoup
    href = DOMSegmenter._extract_job_url(BeautifulSoup(html, "html.parser").div, SEITE)
    check("DOM-Link mit großgeschriebenem javascript: fliegt raus", href == "", detail=href)


def test_segmenter_dedup() -> None:
    """Drei Jobs einer Seite mit slug-Links dürfen nicht zu einem zusammenfallen."""
    from dom_segmenter import DOMSegmenter
    from matching_engine import MatchingEngine
    data = {"props": {"pageProps": {"jobs": [
        {"title": f"Stelle {i} (m/w/d)", "description": f"Ganz andere Aufgabe Nummer {i} mit eigenem Text {i*7}.", "slug": f"stelle-{i}"}
        for i in range(3)]}}}
    html = f'<html><body><script id="__NEXT_DATA__" type="application/json">{json.dumps(data)}</script></body></html>'
    blocks = DOMSegmenter._extract_next_data_jobs(html, SEITE)
    urls = {u for _, u in blocks}
    check("NEXT_DATA slug-Links bleiben verschieden", len(urls) == 3, detail=str(sorted(urls)))
    jobs = [{"url": u, "title": t.splitlines()[0], "raw_text": t, "company_id": 1} for t, u in blocks]
    check("Dedup behält alle drei", len(MatchingEngine.deduplicate_jobs(jobs)) == 3)


def test_ats_safe_url() -> None:
    from ats_router import _safe_url
    check("ATS: javascript: fällt auf Board-URL zurück",
          _safe_url("javascript:alert(1)", "https://boards.example/firma") == "https://boards.example/firma")
    check("ATS: sichere URL bleibt", _safe_url("https://boards.example/firma/1", "https://boards.example/firma")
          == "https://boards.example/firma/1")
    check("ATS: nur unsichere ergibt leer", _safe_url("data:x", "javascript:y") == "")


def test_normalize_url() -> None:
    from matching_engine import MatchingEngine
    for u in BOESE:
        n = MatchingEngine.normalize_url(u)
        check(f"normalize_url macht {u!r} nicht ausführbar", n == "", detail=n)
    n = MatchingEngine.normalize_url("https://A.example/jobs/1/?utm_source=x&id=3")
    check("normalize_url normalisiert sichere URL weiter", n == "https://a.example/jobs/1?id=3", detail=n)


class _FakeEval:
    def __init__(self, title="Data Analyst", fit_score=80):
        self.title = title
        self.fit_score = fit_score
        self.pros, self.cons, self.red_flags = [], [], []

    def dict(self):
        return {"title": self.title, "fit_score": self.fit_score}


def test_persist() -> None:
    tmpdir = tempfile.mkdtemp(prefix="jobradar_urlsafety_")
    database.DB_PATH = Path(tmpdir) / "test.db"
    os.environ["CREATOR_EMAIL"] = "creator@test.local"
    os.environ["CREATOR_PASSWORD"] = "creator-pw-123"
    import migrations
    migrations.run_migrations()
    import auth
    from scheduler import _persist_and_emit_job

    conn = database.get_db_connection()
    try:
        cur = conn.cursor()
        uid = cur.execute("INSERT INTO users (email, password_hash) VALUES (?, ?)",
                          ("xss@test.local", auth.hash_password("pw-123456"))).lastrowid
        cid = cur.execute("INSERT INTO companies (user_id, name) VALUES (?, ?)", (uid, "Firma")).lastrowid
        conn.commit()
        abgelehnt = 0
        for u in BOESE:
            job = {"company_id": cid, "title": "T", "raw_text": "x", "url": u}
            try:
                _persist_and_emit_job(cur, job, _FakeEval(), uid)
            except ValueError:
                abgelehnt += 1
        conn.commit()
        check("Persist lehnt jede unsichere URL mit ValueError ab", abgelehnt == len(BOESE),
              detail=f"{abgelehnt}/{len(BOESE)}")
        n = cur.execute("SELECT COUNT(*) FROM jobs WHERE user_id = ?", (uid,)).fetchone()[0]
        check("Keine unsichere URL in der DB", n == 0, detail=f"{n} Zeilen")
        ev = _persist_and_emit_job(cur, {"company_id": cid, "title": "T", "raw_text": "x",
                                         "url": "https://firma.example/jobs/1"}, _FakeEval(), uid)
        conn.commit()
        check("Sichere URL wird weiter gespeichert", ev["job"]["url"] == "https://firma.example/jobs/1")
    finally:
        conn.close()


def test_db_cleanup() -> None:
    """Startup-Cleanup darf Zeilen mit unsicherer oder Leerzeichen-URL nicht still löschen."""
    import db_cleanup
    import auth
    conn = database.get_db_connection()
    try:
        cur = conn.cursor()
        uid = cur.execute("INSERT INTO users (email, password_hash) VALUES (?, ?)",
                          ("cleanup@test.local", auth.hash_password("pw-123456"))).lastrowid
        cid = cur.execute("INSERT INTO companies (user_id, name) VALUES (?, ?)", (uid, "Cleanup GmbH")).lastrowid
        werte = ["javascript:alert(1)", "data:text/html;base64,eA==",
                 "https://firma.example/stelle Koch (m/w/d)", "https://firma.example/stelle Kellner (m/w/d)"]
        texte = ["Lagerist Vollzeit Gabelstapler", "Buchhaltung DATEV Teilzeit",
                 "Koch Küche Restaurant Schicht", "Kellner Service Gastronomie Abend"]
        for i, (u, t) in enumerate(zip(werte, texte)):
            cur.execute("INSERT INTO jobs (user_id, company_id, title, raw_text, url, status) VALUES (?, ?, ?, ?, ?, 'new')",
                        (uid, cid, t.split()[0] + f" {i}", t, u))
        conn.commit()
    finally:
        conn.close()
    db_cleanup.cleanup_database()
    conn = database.get_db_connection()
    try:
        rows = conn.execute("SELECT url FROM jobs WHERE user_id = ? ORDER BY id", (uid,)).fetchall()
    finally:
        conn.close()
    urls = [r[0] for r in rows]
    check("Cleanup löscht keine der vier Zeilen", len(urls) == 4, detail=str(urls))
    check("Cleanup setzt keine URL auf leer", "" not in urls, detail=str(urls))
    check("Cleanup kodiert Leerzeichen-URL", "https://firma.example/stelle%20Koch%20(m/w/d)" in urls, detail=str(urls))


def test_lesepfad() -> None:
    import main
    job = {"url": "javascript:alert(1)", "company_website": "javascript:alert(2)"}
    main._safe_job_links(job)
    check("Lesepfad leert unsichere Job-URL", job["url"] == "", detail=job["url"])
    check("Lesepfad leert unsichere Firmen-Website", job["company_website"] == "", detail=job["company_website"])
    job = {"url": "https://a.example/1", "company_website": "https://firma.example"}
    main._safe_job_links(job)
    check("Lesepfad lässt sichere Links stehen",
          job == {"url": "https://a.example/1", "company_website": "https://firma.example"}, detail=str(job))
    job = {"url": "https://a.example/1", "company_website": None}
    main._safe_job_links(job)
    check("Lesepfad verträgt fehlende Firmen-Website", job["company_website"] is None, detail=str(job))


def test_direktlink_nur_oeffentlich() -> None:
    """Die Prüfung der Direktlinks ruft fremde Adressen ab. Sie darf keinen
    internen Dienst erreichen, weder direkt noch über eine Umleitung."""
    import ats_router
    from job_portals import resolve_live_url

    treffer = []

    class Dienst(BaseHTTPRequestHandler):
        def do_GET(self):
            treffer.append(self.path)
            if self.path == "/umleitung":
                self.send_response(302)
                self.send_header("Location", f"http://localhost:{port}/intern")
            else:
                self.send_response(200)
            self.send_header("Content-Length", "0")
            self.end_headers()

        do_HEAD = do_GET

        def log_message(self, *args):
            pass

    server = HTTPServer(("127.0.0.1", 0), Dienst)
    port = server.server_port
    threading.Thread(target=server.serve_forever, daemon=True).start()
    echt_public, echt_ips = ats_router._ip_is_public, ats_router._resolve_host_ips
    try:
        r = asyncio.run(resolve_live_url(f"http://127.0.0.1:{port}/intern"))
        check("Direktlink auf internen Dienst wird verworfen", r == "", detail=r)
        check("Interner Dienst bekommt keine Anfrage", treffer == [], detail=str(treffer))

        # Ab hier gilt 127.0.0.1 als öffentlich, "localhost" zeigt auf eine private IP.
        ats_router._ip_is_public = lambda ip: ip == "127.0.0.1" or echt_public(ip)
        ats_router._resolve_host_ips = lambda host: ["10.0.0.5"]
        r = asyncio.run(resolve_live_url(f"http://127.0.0.1:{port}/stelle?utm_source=x&id=5"))
        check("Öffentlicher Direktlink geht durch, ohne Tracking",
              r == f"http://127.0.0.1:{port}/stelle?id=5", detail=r)
        treffer.clear()
        r = asyncio.run(resolve_live_url(f"http://127.0.0.1:{port}/umleitung"))
        check("Umleitung auf internen Dienst wird verworfen", r == "", detail=r)
        check("Umleitung wurde wirklich ausgeliefert", "/umleitung" in treffer, detail=str(treffer))
        check("Ziel der Umleitung bekommt keine Anfrage", "/intern" not in treffer, detail=str(treffer))
    finally:
        ats_router._ip_is_public, ats_router._resolve_host_ips = echt_public, echt_ips
        server.shutdown()
        server.server_close()


def main_() -> None:
    for t in (test_url_safety, test_segmenter, test_segmenter_dedup, test_ats_safe_url, test_normalize_url,
              test_persist, test_db_cleanup, test_lesepfad, test_direktlink_nur_oeffentlich):
        try:
            t()
        except Exception as e:  # ein Absturz zählt als Fehlschlag, nicht als Abbruch
            check(f"{t.__name__} ohne Absturz", False, detail=f"{type(e).__name__}: {e}")
    print(f"\n{'='*50}\nPASS: {PASS}   FAIL: {FAIL}\n{'='*50}")
    raise SystemExit(1 if FAIL else 0)


if __name__ == "__main__":
    main_()
