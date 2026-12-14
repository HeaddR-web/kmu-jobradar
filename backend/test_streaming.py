"""Tests für das einströmende erste Sucherlebnis (U6 / R11).

Deckt ab, was ohne den vollen Netz-/Gemini-Pipeline-Lauf testbar ist:
  * ``_persist_and_emit_job`` schreibt die Job-Zeile SOFORT (zur Emit-Zeit
    abfragbar, nicht erst am Laufende) und baut ein ``job_scored``-Payload mit
    den Anzeige-Feldern.
  * Das Payload wird über ``broadcast_status`` an den Eigentümer-Socket geroutet
    (per ``task_id``) — der Socket eines anderen Nutzers erhält es NIE (U3/KTD5).
  * Das gebündelte Commit (``JOB_SAVE_COMMIT_BATCH``) persistiert am Ende ALLE
    Jobs, auch wenn der letzte Teil-Batch < N ist.

Läuft gegen eine isolierte Temp-DB — die echte ``backend/jobradar.db`` wird nie
angefasst. Der Broadcaster wird über einen Fake-Socket abgefangen. Ausführen:
``python test_streaming.py``

Stil bewusst wie ``test_isolation.py`` / ``test_migration.py``: schlichte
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
    tmpdir = tempfile.mkdtemp(prefix="jobradar_stream_")
    db_path = Path(tmpdir) / "test.db"
    database.DB_PATH = db_path
    os.environ["CREATOR_EMAIL"] = "creator@test.local"
    os.environ["CREATOR_PASSWORD"] = "creator-pw-123"
    import migrations
    migrations.run_migrations()
    return db_path


def _make_user(email: str, password: str = "pw-123456") -> int:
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


class _FakeEval:
    """Minimal-Stub für die Gemini-Bewertung (kein echtes LLM/Netz)."""

    def __init__(self, title="Data Analyst", fit_score=82, source_count=1):
        self.title = title
        self.fit_score = fit_score
        self.pros = ["nahe", "passend"]
        self.cons = ["wenig Gehalt"]
        self.red_flags = []

    def dict(self):
        return {"title": self.title, "fit_score": self.fit_score}


class _FakeWS:
    """Fängt die über broadcast_status gesendeten Nachrichten ab."""

    def __init__(self):
        self.received = []

    async def send_json(self, msg):
        self.received.append(msg)


def main() -> None:
    _setup_temp_db()
    from scheduler import _persist_and_emit_job, JOB_SAVE_COMMIT_BATCH, TaskManager

    uid_a = _make_user("a@test.local")
    uid_b = _make_user("b@test.local")
    cid_a = _seed_company(uid_a, "Lokale GmbH")

    # ------------------------------------------------------------------
    # 1) _persist_and_emit_job: schreibt SOFORT + baut job_scored-Payload
    # ------------------------------------------------------------------
    job = {
        "company_id": cid_a,
        "company_name": "Lokale GmbH",
        "title": "Data Analyst (m/w/d)",
        "raw_text": "Wir suchen einen Data Analyst in Düsseldorf.",
        "url": "https://lokale-gmbh.de/jobs/data-analyst",
        "source": "career_page",
        "salary_min": 50000,
        "salary_max": 60000,
    }
    ev = _FakeEval(title="Data Analyst", fit_score=82)

    conn = database.get_db_connection()
    try:
        cur = conn.cursor()
        event = _persist_and_emit_job(cur, job, ev, uid_a)
        # WICHTIG: vor dem Commit über eine ZWEITE Verbindung prüfen, dass die
        # Zeile zur Emit-Zeit bereits in der Schreib-Connection sichtbar ist
        # (gleiche Connection sieht uncommittete Writes) — belegt inkrementelles
        # Speichern statt Sammeln bis Laufende.
        row_same_conn = cur.execute(
            "SELECT id, fit_score, source FROM jobs WHERE user_id = ? AND url = ?",
            (uid_a, job["url"]),
        ).fetchone()
        conn.commit()
    finally:
        conn.close()

    persisted_row_id = row_same_conn[0] if row_same_conn else None

    check("Payload ist ein job_scored-Event", event.get("type") == "job_scored")
    check("Payload trägt die Anzeige-Felder",
          event.get("job", {}).get("title") == "Data Analyst"
          and event["job"].get("fit_score") == 82
          and event["job"].get("company_name") == "Lokale GmbH"
          and event["job"].get("url") == job["url"]
          and event["job"].get("source") == "career_page",
          detail=str(event))
    # fe-3: Payload trägt die persistierte (nicht-null) Zeilen-ID
    check("fe-3: Payload trägt eine nicht-null id",
          event["job"].get("id") is not None, detail=str(event.get("job")))
    check("fe-3: Payload-id == persistierte Zeilen-ID",
          event["job"].get("id") == persisted_row_id,
          detail=f"payload_id={event['job'].get('id')} db_id={persisted_row_id}")
    check("Job ist zur Emit-Zeit gespeichert (vor Commit abfragbar)",
          row_same_conn is not None and row_same_conn[1] == 82,
          detail=str(row_same_conn))

    # Nach Commit auch über eine frische Verbindung sichtbar
    conn2 = database.get_db_connection()
    try:
        persisted = conn2.execute(
            "SELECT fit_score, source FROM jobs WHERE user_id = ? AND url = ?",
            (uid_a, job["url"]),
        ).fetchone()
    finally:
        conn2.close()
    check("Job ist nach Commit dauerhaft persistiert",
          persisted is not None and persisted[0] == 82 and persisted[1] == "career_page")

    # ------------------------------------------------------------------
    # 2) Routing: job_scored von A erreicht NUR A's Socket, nie B's
    # ------------------------------------------------------------------
    async def _routing_test():
        tm = TaskManager()
        ws_a = _FakeWS()
        ws_b = _FakeWS()
        await tm.register_websocket(ws_a, uid_a)
        await tm.register_websocket(ws_b, uid_b)
        tm.task_owner["task-a"] = uid_a
        # Genau das Event, das die Eval-Schleife sendet: task_id + Payload
        evt = dict(event)
        evt["task_id"] = "task-a"
        await tm.broadcast_status(evt)
        return ws_a.received, ws_b.received

    a_recv, b_recv = asyncio.run(_routing_test())
    check("job_scored erreicht den Eigentümer-Socket (A)",
          len(a_recv) == 1 and a_recv[0].get("type") == "job_scored", detail=str(a_recv))
    check("job_scored erreicht NICHT den fremden Socket (B)",
          len(b_recv) == 0, detail=str(b_recv))

    # ------------------------------------------------------------------
    # 3) Commit-Batching persistiert ALLE Jobs (auch letzter Teil-Batch < N)
    # ------------------------------------------------------------------
    total = JOB_SAVE_COMMIT_BATCH + 3  # erzwingt min. einen Voll-Batch + Restbatch
    cid_b = _seed_company(uid_b, "Batch-Co")

    conn3 = database.get_db_connection()
    try:
        cur3 = conn3.cursor()
        since_commit = 0
        for i in range(total):
            j = {
                "company_id": cid_b,
                "company_name": "Batch-Co",
                "title": f"Stelle {i}",
                "raw_text": f"Beschreibung {i}",
                "url": f"https://batch-co.de/job/{i}",
                "source": "bundesagentur",
            }
            _persist_and_emit_job(cur3, j, _FakeEval(title=f"Stelle {i}", fit_score=40 + i), uid_b)
            since_commit += 1
            # Gleiche Batching-Logik wie in der Eval-Schleife
            if since_commit >= JOB_SAVE_COMMIT_BATCH:
                conn3.commit()
                since_commit = 0
        conn3.commit()  # finaler Flush für den Restbatch
    finally:
        conn3.close()

    conn4 = database.get_db_connection()
    try:
        count_b = conn4.execute(
            "SELECT COUNT(*) FROM jobs WHERE user_id = ?", (uid_b,)
        ).fetchone()[0]
        # B's Jobs dürfen A's Bestand nicht enthalten (Isolation bleibt gewahrt)
        count_a = conn4.execute(
            "SELECT COUNT(*) FROM jobs WHERE user_id = ?", (uid_a,)
        ).fetchone()[0]
    finally:
        conn4.close()
    check("Commit-Batching persistiert ALLE Jobs bis Laufende",
          count_b == total, detail=f"count_b={count_b} erwartet={total}")
    check("A's Bestand bleibt vom B-Batch unberührt", count_a == 1, detail=f"count_a={count_a}")

    # ------------------------------------------------------------------
    # 4) Upsert: zweiter Emit derselben (user_id, url) aktualisiert statt dupliziert
    # ------------------------------------------------------------------
    conn5 = database.get_db_connection()
    try:
        cur5 = conn5.cursor()
        _persist_and_emit_job(cur5, job, _FakeEval(title="Data Analyst", fit_score=95), uid_a)
        conn5.commit()
        row = cur5.execute(
            "SELECT COUNT(*), MAX(fit_score) FROM jobs WHERE user_id = ? AND url = ?",
            (uid_a, job["url"]),
        ).fetchone()
    finally:
        conn5.close()
    check("Re-Emit derselben URL dupliziert nicht (Upsert)", row[0] == 1, detail=str(row))
    check("Re-Emit aktualisiert den fit_score", row[1] == 95, detail=str(row))

    print(f"\n{'='*50}\nPASS: {PASS}   FAIL: {FAIL}\n{'='*50}")
    raise SystemExit(1 if FAIL else 0)


if __name__ == "__main__":
    main()
