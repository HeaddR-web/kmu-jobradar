"""Tests für die Pro-Nutzer-Datenisolation (U3).

Deckt ab: Job-/Firmen-/Profil-Skopierung pro ``user_id``, der Composite-UNIQUE
``(user_id, url)``-Upsert, die WebSocket-Authentifizierung am Handshake, das
Per-Nutzer-Socket-Routing in ``broadcast_status`` sowie die Skopierung von
``recalculate_all_job_scores`` und ``_apply_rejection_feedback``.

Läuft gegen eine isolierte Temp-DB — die echte ``backend/jobradar.db`` wird
nie angefasst. Der volle Netz-/Gemini-Pipeline-Lauf wird NICHT ausgeführt;
geprüft wird auf DB- und Endpunkt-Ebene. Ausführen:  ``python test_isolation.py``

Stil bewusst wie ``test_auth.py`` / ``test_migration.py``: schlichte
``def``-Checks, [OK]/[FAIL], PASS/FAIL-Zähler, ``raise SystemExit``.
"""
import asyncio
import os
import tempfile
from pathlib import Path

import database

PASS = 0
FAIL = 0


def check(name: str, cond: bool, detail: str = "") -> None:
    global PASS, FAIL
    if cond:
        PASS += 1
        print(f"[OK]   {name}")
    else:
        FAIL += 1
        print(f"[FAIL] {name} {('- ' + detail) if detail else ''}")


def _setup_temp_db() -> Path:
    """Lenkt alle DB-Zugriffe auf eine frische Temp-DB und legt das Schema an."""
    tmpdir = tempfile.mkdtemp(prefix="jobradar_iso_")
    db_path = Path(tmpdir) / "test.db"
    database.DB_PATH = db_path
    # Kein Ersteller-Backfill nötig (frische DB ohne Altdaten).
    os.environ["CREATOR_EMAIL"] = "creator@test.local"
    os.environ["CREATOR_PASSWORD"] = "creator-pw-123"
    import migrations
    migrations.run_migrations()
    return db_path


def _make_user(email: str, password: str) -> int:
    import auth
    conn = database.get_db_connection()
    try:
        cur = conn.execute(
            "INSERT INTO users (email, password_hash) VALUES (?, ?)",
            (email, auth.hash_password(password)),
        )
        conn.commit()
        return cur.lastrowid
    finally:
        conn.close()


def _seed_company(user_id: int, name: str) -> int:
    conn = database.get_db_connection()
    try:
        cur = conn.execute(
            "INSERT INTO companies (user_id, name, domain) VALUES (?, ?, ?)",
            (user_id, name, ""),
        )
        conn.commit()
        return cur.lastrowid
    finally:
        conn.close()


def _seed_job(user_id: int, company_id: int, title: str, url: str,
              raw_text: str = "Stellentext", fit_score: int = 70,
              status: str = "new") -> int:
    conn = database.get_db_connection()
    try:
        cur = conn.execute(
            """INSERT INTO jobs (user_id, company_id, title, raw_text, fit_score, url, status, source)
               VALUES (?, ?, ?, ?, ?, ?, ?, 'career_page')""",
            (user_id, company_id, title, raw_text, fit_score, url, status),
        )
        conn.commit()
        return cur.lastrowid
    finally:
        conn.close()


def _seed_profile(user_id: int, parsed_json: str) -> None:
    conn = database.get_db_connection()
    try:
        conn.execute(
            "INSERT INTO user_profile (user_id, full_text, parsed_json) VALUES (?, ?, ?)",
            (user_id, "test", parsed_json),
        )
        conn.commit()
    finally:
        conn.close()


def _login(client, email, password):
    return client.post("/api/login", data={"email": email, "password": password})


def run() -> None:
    _setup_temp_db()

    import auth
    auth.reset_rate_limit()

    # ------------------------------------------------------------------
    # DB-Ebene: Composite-UNIQUE(user_id, url) & getrennte Firmen-IDs
    # ------------------------------------------------------------------

    # Zwei Nutzer mit GLEICHEM Firmennamen -> verschiedene company_id (UNIQUE(user_id,name))
    uid_a = _make_user("a@test.local", "alice-pw-123")
    uid_b = _make_user("b@test.local", "bob-pw-1234")

    cid_a = _seed_company(uid_a, "Acme GmbH")
    cid_b = _seed_company(uid_b, "Acme GmbH")
    check("Gleicher Firmenname -> getrennte company_id pro Nutzer",
          cid_a != cid_b, f"a={cid_a} b={cid_b}")

    # Gleiche URL für verschiedene Nutzer -> zwei getrennte Zeilen (kein Konflikt)
    job_a = _seed_job(uid_a, cid_a, "Job A", "https://acme.de/jobs/1")
    job_b = _seed_job(uid_b, cid_b, "Job B", "https://acme.de/jobs/1")
    check("Gleiche URL für verschiedene Nutzer -> getrennte Job-Zeilen",
          job_a != job_b, f"a={job_a} b={job_b}")

    # Zweiter Insert derselben (user_id, url) -> Upsert (UPDATE), kein Konflikt-Crash
    conn = database.get_db_connection()
    upsert_ok = True
    try:
        try:
            conn.execute(
                """INSERT INTO jobs (user_id, company_id, title, raw_text, fit_score, url, status, source)
                   VALUES (?, ?, ?, ?, ?, ?, 'new', 'career_page')
                   ON CONFLICT(user_id, url) DO UPDATE SET title = excluded.title, fit_score = excluded.fit_score""",
                (uid_a, cid_a, "Job A v2", "Stellentext", 91, "https://acme.de/jobs/1"),
            )
            conn.commit()
        except Exception as e:
            upsert_ok = False
            print(f"       Upsert-Fehler: {e}")
        row = conn.execute(
            "SELECT title, fit_score FROM jobs WHERE user_id = ? AND url = ?",
            (uid_a, "https://acme.de/jobs/1"),
        ).fetchone()
        count_a = conn.execute(
            "SELECT COUNT(*) FROM jobs WHERE user_id = ? AND url = ?",
            (uid_a, "https://acme.de/jobs/1"),
        ).fetchone()[0]
    finally:
        conn.close()
    check("Zweiter Insert (user_id, url) wirft nicht (Upsert)", upsert_ok)
    check("Upsert aktualisiert die bestehende Zeile (kein Duplikat)",
          count_a == 1 and row is not None and row["title"] == "Job A v2" and row["fit_score"] == 91,
          f"count={count_a} row={dict(row) if row else None}")

    # ------------------------------------------------------------------
    # Endpunkt-Ebene über TestClient mit zwei Sessions
    # ------------------------------------------------------------------
    try:
        from fastapi.testclient import TestClient
        import main
        have_client = True
    except Exception as e:  # pragma: no cover
        print(f"       (TestClient nicht verfügbar: {e}) — überspringe HTTP-Tests")
        have_client = False

    if have_client:
        # /api/jobs ohne Session -> 401
        anon = TestClient(main.app)
        r = anon.get("/api/jobs")
        check("/api/jobs ohne Session -> 401", r.status_code == 401, f"status={r.status_code}")

        # /api/user-profile ohne Session -> 401
        r = anon.get("/api/user-profile")
        check("/api/user-profile ohne Session -> 401", r.status_code == 401, f"status={r.status_code}")

        client_a = TestClient(main.app)
        client_b = TestClient(main.app)
        ra = _login(client_a, "a@test.local", "alice-pw-123")
        rb = _login(client_b, "b@test.local", "bob-pw-1234")
        check("Login A -> 200", ra.status_code == 200, f"status={ra.status_code}")
        check("Login B -> 200", rb.status_code == 200, f"status={rb.status_code}")

        # A sieht nur eigene Jobs (Job A v2), nie die von B (Job B)
        ja = client_a.get("/api/jobs", params={"min_score": 0})
        check("/api/jobs A -> 200", ja.status_code == 200, f"status={ja.status_code} body={ja.text[:120]}")
        a_titles = {j["title"] for j in ja.json()} if ja.status_code == 200 else set()
        check("A sieht eigenen Job", "Job A v2" in a_titles, str(a_titles))
        check("A sieht NICHT B's Job", "Job B" not in a_titles, str(a_titles))

        jb = client_b.get("/api/jobs", params={"min_score": 0})
        b_titles = {j["title"] for j in jb.json()} if jb.status_code == 200 else set()
        check("B sieht eigenen Job", "Job B" in b_titles, str(b_titles))
        check("B sieht NICHT A's Job", "Job A v2" not in b_titles, str(b_titles))

        # Status-Update über fremde Job-ID schlägt fehl (404) — A darf B's Job nicht ändern
        r = client_a.put(f"/api/jobs/{job_b}/status", params={"status": "archive"})
        check("A kann B's Job nicht statusen -> 404", r.status_code == 404, f"status={r.status_code}")
        # B's Job ist unverändert
        conn = database.get_db_connection()
        b_status = conn.execute("SELECT status FROM jobs WHERE id = ?", (job_b,)).fetchone()[0]
        conn.close()
        check("B's Job-Status unverändert nach A-Versuch", b_status == "new", b_status)

        # WebSocket ohne gültige Session -> abgewiesen (close 1008); mit Session -> verbindet
        ws_rejected = False
        try:
            with anon.websocket_connect("/api/ws/progress"):
                pass  # sollte nicht erreicht werden
        except Exception:
            ws_rejected = True
        check("WS ohne Session wird abgewiesen", ws_rejected)

        ws_ok = False
        try:
            with client_a.websocket_connect("/api/ws/progress"):
                ws_ok = True
        except Exception as e:
            print(f"       WS-mit-Session-Fehler: {e}")
        check("WS mit gültiger Session verbindet", ws_ok)

    # ------------------------------------------------------------------
    # broadcast_status: Routing nur an den Eigentümer-Socket
    # ------------------------------------------------------------------
    from scheduler import TaskManager

    class _FakeWS:
        def __init__(self):
            self.received = []

        async def send_json(self, msg):
            self.received.append(msg)

    async def _routing_test():
        tm = TaskManager()
        ws_a = _FakeWS()
        ws_b = _FakeWS()
        await tm.register_websocket(ws_a, uid_a)
        await tm.register_websocket(ws_b, uid_b)
        tm.task_owner["task-a"] = uid_a
        await tm.broadcast_status({"task_id": "task-a", "step": "matching", "message": "x"})
        # Unbekannter Task -> kein Versand (kein Leck)
        await tm.broadcast_status({"task_id": "unknown", "step": "x", "message": "y"})
        return len(ws_a.received), len(ws_b.received)

    a_got, b_got = asyncio.run(_routing_test())
    check("broadcast erreicht den Eigentümer-Socket", a_got == 1, f"a_got={a_got}")
    check("broadcast erreicht NICHT den fremden Socket", b_got == 0, f"b_got={b_got}")

    # ------------------------------------------------------------------
    # _apply_rejection_feedback skopiert: A's Ablehnung lässt B unberührt
    # ------------------------------------------------------------------
    # Gemeinsamer, sehr ähnlicher Text für rejected (A) und new (A & B)
    shared = ("Wir suchen einen Vertriebsmitarbeiter im Außendienst für den Verkauf "
              "von Versicherungen mit Reisetätigkeit und Provisionsmodell. " * 3)
    cid_a2 = _seed_company(uid_a, "Reject-Co A")
    cid_b2 = _seed_company(uid_b, "Reject-Co B")
    _seed_job(uid_a, cid_a2, "Abgelehnt A", "https://a.de/r1", raw_text=shared, fit_score=60, status="rejected")
    new_a = _seed_job(uid_a, cid_a2, "Neu A ähnlich", "https://a.de/n1", raw_text=shared, fit_score=80, status="new")
    new_b = _seed_job(uid_b, cid_b2, "Neu B ähnlich", "https://b.de/n1", raw_text=shared, fit_score=80, status="new")

    import main as main_mod
    asyncio.run(main_mod._apply_rejection_feedback(uid_a))

    conn = database.get_db_connection()
    try:
        score_new_a = conn.execute("SELECT fit_score FROM jobs WHERE id = ?", (new_a,)).fetchone()[0]
        score_new_b = conn.execute("SELECT fit_score FROM jobs WHERE id = ?", (new_b,)).fetchone()[0]
    finally:
        conn.close()
    check("Rejection-Feedback senkt A's ähnlichen Job", score_new_a < 80, f"score={score_new_a}")
    check("Rejection-Feedback lässt B's Job unberührt", score_new_b == 80, f"score={score_new_b}")

    # ------------------------------------------------------------------
    # recalculate_all_job_scores skopiert (ohne echtes Gemini): Monkeypatch
    # ------------------------------------------------------------------
    from matching_engine import MatchingEngine

    class _FakeEval:
        title = "Recalc"
        fit_score = 5
        pros = []
        cons = []
        red_flags = []

        def dict(self):
            return {"title": self.title, "fit_score": self.fit_score}

    async def _fake_llm(raw_text, profile, job_city=""):
        return _FakeEval()

    orig = MatchingEngine.evaluate_fit_with_llm
    MatchingEngine.evaluate_fit_with_llm = staticmethod(_fake_llm)
    try:
        asyncio.run(main_mod.recalculate_all_job_scores({"target_roles": ["x"]}, uid_a))
    finally:
        MatchingEngine.evaluate_fit_with_llm = orig

    conn = database.get_db_connection()
    try:
        # Alle Jobs von A bekamen den Fake-Score 5; B's Jobs bleiben unverändert (>=70/80).
        a_scores = [r[0] for r in conn.execute("SELECT fit_score FROM jobs WHERE user_id = ?", (uid_a,)).fetchall()]
        b_scores = [r[0] for r in conn.execute("SELECT fit_score FROM jobs WHERE user_id = ?", (uid_b,)).fetchall()]
    finally:
        conn.close()
    check("recalc setzt NUR A's Scores neu (alle == 5)", a_scores and all(s == 5 for s in a_scores), str(a_scores))
    check("recalc lässt B's Scores unberührt (keine == 5 erzwungen)",
          all(s != 5 for s in b_scores), str(b_scores))

    print(f"\n{PASS} passed, {FAIL} failed")
    raise SystemExit(1 if FAIL else 0)


if __name__ == "__main__":
    run()
