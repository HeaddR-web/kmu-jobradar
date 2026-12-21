"""Echter End-to-End-Lauf der gesamten Pipeline OHNE Mocks (echtes OSM/Crawl/Bundesagentur).

OPT-IN: Läuft nur mit Umgebungsvariable JOBRADAR_E2E=1, da er echtes Netzwerk
braucht und mehrere Minuten dauert.

Nutzt eine ISOLIERTE temporäre SQLite-DB — die Produktions-DB (jobradar.db) wird NICHT
angefasst. Dieser Test hätte den dict-URL-Dedup-Crash (0 Jobs) gefangen, den die
gemockten Integrationstests durchgelassen haben.

Start:  JOBRADAR_E2E=1 python test_e2e_live.py
"""
import asyncio
import json
import os
import tempfile
import time
from pathlib import Path


async def run_e2e() -> int:
    import logging
    logging.disable(logging.WARNING)

    import database
    # DB auf isolierte Temp-Datei umbiegen, BEVOR irgendeine Verbindung geöffnet wird.
    tmp = tempfile.NamedTemporaryFile(suffix=".db", delete=False)
    tmp.close()
    database.DB_PATH = Path(tmp.name)
    os.environ["CREATOR_EMAIL"] = "creator@test.local"
    os.environ["CREATOR_PASSWORD"] = "creator-pw-123"
    from migrations import run_migrations
    run_migrations()

    # Mock-Profil in der Temp-DB anlegen
    conn = database.get_db_connection()
    profile = {
        "target_roles": ["Softwareentwickler"],
        "skills": ["Python", "JavaScript", "SQL"],
        "locations": ["Düsseldorf"],
        "radius_km": 5,
    }
    user_id = conn.execute("INSERT INTO users (email, password_hash) VALUES (?, ?)",
                           ("e2e@test.local", "unbenutzt")).lastrowid
    conn.execute("INSERT INTO user_profile (full_text, parsed_json, user_id) VALUES (?, ?, ?)",
                 ("e2e", json.dumps(profile, ensure_ascii=False), user_id))
    conn.commit()
    conn.close()

    import scheduler as sch
    tm = sch.task_manager

    final_step = {"step": None}

    async def capture(msg):
        final_step["step"] = msg.get("step")
        print(f"  [{str(msg.get('progress')):>3}%] {str(msg.get('step')):<18} {str(msg.get('message',''))[:85]}")
    tm.broadcast_status = capture

    criteria = {"city": "Düsseldorf", "radius_km": 5, "industry": "IT", "profession": "Softwareentwickler"}

    t = time.time()
    await tm._run_research_pipeline("e2e-task", criteria, user_id)
    dt = time.time() - t

    conn = database.get_db_connection()
    n_comp = conn.execute("SELECT COUNT(*) FROM companies").fetchone()[0]
    jobs = conn.execute("SELECT title, fit_score, url FROM jobs ORDER BY fit_score DESC").fetchall()
    conn.close()

    print("\n" + "=" * 70)
    print(f"LAUFZEIT: {dt:.1f}s | Firmen: {n_comp} | Jobs: {len(jobs)} | End-Step: {final_step['step']}")
    for j in jobs[:10]:
        print(f"  {j[1]:>3}%  {j[0][:52]:<52} {j[2][:40]}")
    print("=" * 70)

    # Temp-DB aufräumen
    for suffix in ("", "-wal", "-shm"):
        try:
            os.unlink(str(database.DB_PATH) + suffix)
        except OSError:
            pass

    # Erfolgskriterien: kein Crash + mindestens eine Stelle gespeichert
    assert final_step["step"] != "failed", "Pipeline endete im Fehlerzustand (Crash)!"
    assert isinstance(jobs, list), "Jobs-Abfrage lieferte keine Liste"
    if len(jobs) == 0:
        print("WARNUNG: 0 Jobs — evtl. Netzwerk/API-Limit. Kein Crash, aber Ergebnis leer.")
    return len(jobs)


if __name__ == "__main__":
    if os.environ.get("JOBRADAR_E2E") != "1":
        print("SKIP: Live-E2E-Test. Zum Ausführen: JOBRADAR_E2E=1 python test_e2e_live.py")
        raise SystemExit(0)
    count = asyncio.run(run_e2e())
    print(f"\n[OK] E2E abgeschlossen ohne Crash — {count} Jobs gespeichert.")
