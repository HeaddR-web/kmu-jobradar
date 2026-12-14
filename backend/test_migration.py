"""Tests für die Mehrnutzer-Schema-Migration (U1).

Läuft gegen eine isolierte Temp-DB — die echte ``backend/jobradar.db`` wird
nie angefasst. Ausführen:  ``python test_migration.py``
"""
import os
import sqlite3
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


def _seed_legacy(db_path: Path) -> None:
    """Baut das alte (single-user) Schema mit Beispieldaten auf."""
    database.init_db()  # altes Schema (globale UNIQUE-Constraints)
    conn = database.get_db_connection()
    cur = conn.cursor()
    # Echte lokale Firma + gecrawlter Karriereseiten-Job
    cur.execute("INSERT INTO companies (name, city) VALUES (?, ?)", ("ACME GmbH", "Düsseldorf"))
    acme_id = cur.lastrowid
    cur.execute(
        "INSERT INTO jobs (company_id, title, raw_text, url, fit_score) VALUES (?, ?, ?, ?, ?)",
        (acme_id, "Python Entwickler", "Wir suchen einen Python Entwickler.", "https://acme.de/jobs/1", 85),
    )
    # Synthetische Portal-Firma + Portal-Job (soll bei Migration verschwinden)
    cur.execute("INSERT INTO companies (name) VALUES (?)", ("Job-Portale",))
    portal_id = cur.lastrowid
    cur.execute(
        "INSERT INTO jobs (company_id, title, raw_text, url, fit_score) VALUES (?, ?, ?, ?, ?)",
        (portal_id, "Sachbearbeiter", "Ein Portal-Job.", "https://aggregator.example/2", 70),
    )
    # User-Profil (single-user)
    cur.execute("INSERT INTO user_profile (full_text, parsed_json) VALUES (?, ?)", ("Profil", "{}"))
    conn.commit()
    conn.close()


def run() -> None:
    import migrations

    tmpdir = tempfile.mkdtemp(prefix="jobradar_mig_")
    db_path = Path(tmpdir) / "test.db"
    database.DB_PATH = db_path  # alle DB-Zugriffe auf die Temp-DB umlenken
    os.environ["CREATOR_EMAIL"] = "creator@test.local"
    os.environ["CREATOR_PASSWORD"] = "s3cret-pw"

    _seed_legacy(db_path)
    # Original-Job-ID für den Karriere-Job merken
    conn = database.get_db_connection()
    orig_career_id = conn.execute(
        "SELECT id FROM jobs WHERE url = ?", ("https://acme.de/jobs/1",)
    ).fetchone()[0]
    conn.close()

    migrations.run_migrations()

    conn = database.get_db_connection()
    conn.row_factory = sqlite3.Row

    # Version gesetzt
    version = conn.execute("PRAGMA user_version").fetchone()[0]
    check("Schema-Version = 1", version == 1, f"version={version}")

    # Ersteller-Account angelegt + Passwort verifizierbar
    creator = conn.execute("SELECT id, email, password_hash FROM users").fetchone()
    check("Ersteller-Account existiert", creator is not None and creator["email"] == "creator@test.local")
    import auth
    check("Passwort-Hash verifiziert (scrypt)", creator is not None and auth.verify_password("s3cret-pw", creator["password_hash"]))
    check("Passwort-Hash ist kein Klartext", creator is not None and creator["password_hash"].startswith("scrypt$"))
    creator_id = creator["id"] if creator else None

    # Karriere-Job erhalten, getaggt, original-ID + user_id
    career = conn.execute("SELECT * FROM jobs WHERE url = ?", ("https://acme.de/jobs/1",)).fetchone()
    check("Karriere-Job erhalten", career is not None)
    check("Original-Job-ID erhalten", career is not None and career["id"] == orig_career_id, f"{career['id'] if career else None} != {orig_career_id}")
    check("Karriere-Job source=career_page", career is not None and career["source"] == "career_page")
    check("Karriere-Job user_id=Ersteller", career is not None and career["user_id"] == creator_id)

    # Portal-Job + Portal-Firma entfernt (AE1)
    portal_job = conn.execute("SELECT * FROM jobs WHERE url = ?", ("https://aggregator.example/2",)).fetchone()
    check("Portal-Job entfernt (AE1)", portal_job is None)
    portal_co = conn.execute("SELECT * FROM companies WHERE name = ?", ("Job-Portale",)).fetchone()
    check("Synthetische Portal-Firma entfernt", portal_co is None)

    # Echte Firma erhalten + user_id
    acme = conn.execute("SELECT * FROM companies WHERE name = ?", ("ACME GmbH",)).fetchone()
    check("Firma ACME erhalten + user_id", acme is not None and acme["user_id"] == creator_id)

    # user_profile bekam user_id
    prof = conn.execute("SELECT user_id FROM user_profile").fetchone()
    check("user_profile.user_id gesetzt", prof is not None and prof["user_id"] == creator_id)

    # FTS-Suche funktioniert nach Rebuild
    fts = conn.execute(
        "SELECT j.id FROM jobs_fts f JOIN jobs j ON j.id = f.rowid WHERE jobs_fts MATCH ?",
        ("Python",),
    ).fetchall()
    check("FTS-Suche liefert Treffer", len(fts) == 1)

    # Composite-UNIQUE: zweiter Nutzer darf gleiche URL/gleichen Firmennamen halten
    cur = conn.cursor()
    cur.execute("INSERT INTO users (email, password_hash) VALUES (?, ?)", ("b@test.local", auth.hash_password("pw2")))
    user2 = cur.lastrowid
    dup_ok = True
    try:
        cur.execute("INSERT INTO companies (user_id, name, city) VALUES (?, ?, ?)", (user2, "ACME GmbH", "Köln"))
        cur.execute(
            "INSERT INTO jobs (user_id, company_id, title, raw_text, url, source) VALUES (?, ?, ?, ?, ?, ?)",
            (user2, cur.lastrowid, "Python Entwickler", "Text", "https://acme.de/jobs/1", "career_page"),
        )
        conn.commit()
    except sqlite3.IntegrityError as e:
        dup_ok = False
        print(f"       IntegrityError: {e}")
    check("Composite-UNIQUE: 2. Nutzer, gleiche URL/Firma erlaubt", dup_ok)
    conn.close()

    # Idempotenz: zweiter Lauf ist no-op
    migrations.run_migrations()
    conn = database.get_db_connection()
    version2 = conn.execute("PRAGMA user_version").fetchone()[0]
    users_count = conn.execute("SELECT COUNT(*) FROM users").fetchone()[0]
    check("Idempotent: Version bleibt 1", version2 == 1)
    check("Idempotent: keine doppelten User", users_count == 2, f"users={users_count}")
    conn.close()

    # ------------------------------------------------------------------
    # sec-4/mig-2: Altdaten + CREATOR_PASSWORD UNGESETZT -> Migration bricht ab,
    #              rollt zurück, user_version bleibt 0 (kein Default-Account).
    # ------------------------------------------------------------------
    tmpdir2 = tempfile.mkdtemp(prefix="jobradar_mig_nopw_")
    db_path2 = Path(tmpdir2) / "test.db"
    database.DB_PATH = db_path2
    # CREATOR_PASSWORD bewusst entfernen (CREATOR_EMAIL egal)
    os.environ.pop("CREATOR_PASSWORD", None)
    os.environ.pop("CREATOR_EMAIL", None)
    _seed_legacy(db_path2)  # legt Altdaten an

    raised = False
    try:
        migrations.run_migrations()
    except Exception as e:
        raised = True
        print(f"       (erwarteter Abbruch) {type(e).__name__}: {str(e)[:80]}")
    check("sec-4/mig-2: Migration bricht ohne CREATOR_PASSWORD ab (raises)", raised)

    conn = database.get_db_connection()
    try:
        ver_nopw = conn.execute("PRAGMA user_version").fetchone()[0]
        # users-Tabelle darf zwar (durch BEGIN-Rollback) gar nicht existieren ODER leer sein
        try:
            user_cnt = conn.execute("SELECT COUNT(*) FROM users").fetchone()[0]
        except sqlite3.OperationalError:
            user_cnt = 0  # Tabelle durch Rollback nicht angelegt
        # jobs-Tabelle muss noch das ALTE Schema haben (kein user_id) -> nicht migriert
        cols = {r[1] for r in conn.execute("PRAGMA table_info(jobs)")}
    finally:
        conn.close()
    check("sec-4/mig-2: user_version bleibt 0 (nicht migriert, Rollback)", ver_nopw == 0, f"version={ver_nopw}")
    check("sec-4/mig-2: KEIN Ersteller-Account angelegt", user_cnt == 0, f"users={user_cnt}")
    check("sec-4/mig-2: jobs-Schema unverändert (kein user_id)", "user_id" not in cols)

    # Mit gesetztem CREATOR_PASSWORD läuft dieselbe DB dann durch (re-run möglich)
    os.environ["CREATOR_EMAIL"] = "creator@test.local"
    os.environ["CREATOR_PASSWORD"] = "s3cret-pw"
    migrations.run_migrations()
    conn = database.get_db_connection()
    try:
        ver_after = conn.execute("PRAGMA user_version").fetchone()[0]
    finally:
        conn.close()
    check("sec-4/mig-2: Re-Run mit CREATOR_PASSWORD migriert (version=1)", ver_after == 1, f"version={ver_after}")

    print(f"\n{PASS} passed, {FAIL} failed")
    raise SystemExit(1 if FAIL else 0)


if __name__ == "__main__":
    run()
