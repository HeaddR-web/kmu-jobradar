"""Idempotente Offline-Migration auf das Mehrnutzer-Schema.

Warum ein eigener Schritt: ``jobs.url UNIQUE`` und ``companies.name UNIQUE``
sind global und lassen sich nicht per ``ALTER TABLE`` ändern. Multi-User
verlangt zusammengesetzte Eindeutigkeit ``(user_id, url)`` bzw.
``(user_id, name)``, das erfordert einen einmaligen Tabellen-Rebuild.

Sicherheits-Eckpfeiler:
* Läuft **offline** (Server gestoppt, keine konkurrierenden WAL-Verbindungen).
* **Idempotent** über ``PRAGMA user_version``, ein zweiter Lauf ist no-op.
* Legt bei vorhandenen Altdaten zuerst den **Ersteller-Account** an und ordnet
  ihm nur Zeilen mit ``user_id IS NULL`` zu (überschreibt nie Zuordnungen).
* **Original-IDs bleiben erhalten** (PK + FTS-rowid stabil).
* FTS-Trigger werden vor dem Rebuild entfernt und danach neu angelegt.
* Bei Fehler vollständiger Rollback auf das Ursprungsschema.

Aggregator-Altdaten (Adzuna/Arbeitnow/BA unter der synthetischen Firma
„Job-Portale") werden gelöscht: die Quelle wurde früher nie persistiert, BA/Portal
sind in Altdaten nicht unterscheidbar, und Portal-Treffer werden beim nächsten
Lauf ohnehin neu geholt. So bleibt keine Aggregator-Spur. Gecrawlte
Karriereseiten-Jobs bleiben erhalten und werden ``source='career_page'`` getaggt.
"""
import logging
import os
import sqlite3

import auth
from database import get_db_connection, init_db

logger = logging.getLogger(__name__)

# Aktuelle Zielversion des Schemas. Erhöhen, wenn eine neue Migration dazukommt.
SCHEMA_VERSION = 1

PORTAL_COMPANY_NAME = "Job-Portale"

_FTS_TRIGGERS = ("after_job_insert", "after_job_delete", "after_job_update")


class MigrationConfigError(RuntimeError):
    """Abbruch: für die Zuordnung der Altdaten fehlt die Ersteller-Konfiguration."""


def _creator_credentials() -> tuple[str, str]:
    email = os.environ.get("CREATOR_EMAIL", "admin@localhost").strip().lower()
    password = os.environ.get("CREATOR_PASSWORD", "")
    return email, password


def _has_legacy_data(conn: sqlite3.Connection) -> bool:
    for table in ("user_profile", "jobs", "companies"):
        count = conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]
        if count > 0:
            return True
    return False


def _ensure_creator(conn: sqlite3.Connection) -> int:
    """Legt den Ersteller-Account an (falls nötig) und gibt seine id zurück.

    Wird nur bei vorhandenen Altdaten aufgerufen. Ist KEIN
    ``CREATOR_PASSWORD`` gesetzt, wird die Migration ABGEBROCHEN, statt still ein
    loginbares Default-Konto (admin@localhost / 'changeme') anzulegen, das alle
    migrierten Daten besäße. Der Aufrufer (``run_migrations``) rollt die
    Transaktion zurück; ``user_version`` bleibt 0, der Betreiber kann
    CREATOR_EMAIL/CREATOR_PASSWORD setzen und erneut migrieren.
    """
    email, password = _creator_credentials()
    if not password:
        raise MigrationConfigError(
            "Altdaten gefunden, aber CREATOR_PASSWORD ist nicht gesetzt. "
            "Die Migration ordnet alle vorhandenen Jobs/Firmen/Profile einem "
            "Ersteller-Account zu, dafür muss ein echtes Passwort gesetzt sein. "
            "Bitte CREATOR_EMAIL (optional, Default admin@localhost) und "
            "CREATOR_PASSWORD in der Umgebung/backend/.env setzen und die "
            "Migration erneut ausführen. Es wird KEIN Default-Passwort angelegt."
        )
    existing = conn.execute(
        "SELECT id FROM users WHERE email = ?", (email,)
    ).fetchone()
    if existing:
        return existing[0]
    cur = conn.execute(
        "INSERT INTO users (email, password_hash) VALUES (?, ?)",
        (email, auth.hash_password(password)),
    )
    assert cur.lastrowid is not None  # nach einem INSERT immer gesetzt
    return cur.lastrowid


def _recreate_fts_triggers(conn: sqlite3.Connection) -> None:
    conn.execute(
        """
        CREATE TRIGGER IF NOT EXISTS after_job_insert AFTER INSERT ON jobs BEGIN
            INSERT INTO jobs_fts(rowid, title, raw_text) VALUES (new.id, new.title, new.raw_text);
        END;
        """
    )
    conn.execute(
        """
        CREATE TRIGGER IF NOT EXISTS after_job_delete AFTER DELETE ON jobs BEGIN
            INSERT INTO jobs_fts(jobs_fts, rowid, title, raw_text) VALUES('delete', old.id, old.title, old.raw_text);
        END;
        """
    )
    conn.execute(
        """
        CREATE TRIGGER IF NOT EXISTS after_job_update AFTER UPDATE ON jobs BEGIN
            INSERT INTO jobs_fts(jobs_fts, rowid, title, raw_text) VALUES('delete', old.id, old.title, old.raw_text);
            INSERT INTO jobs_fts(rowid, title, raw_text) VALUES(new.id, new.title, new.raw_text);
        END;
        """
    )


def _migrate_to_v1(conn: sqlite3.Connection, creator_id: int | None) -> None:
    """Rebuild von companies/jobs auf Composite-UNIQUE + user_id/source."""
    assign = creator_id if creator_id is not None else 0

    # 1. companies neu (Composite-UNIQUE (user_id, name)); synthetische
    #    „Job-Portale"-Firma fällt weg (Portal-Jobs werden ohnehin entfernt).
    conn.execute(
        """
        CREATE TABLE companies_new (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id INTEGER NOT NULL,
            name TEXT NOT NULL,
            domain TEXT,
            street TEXT,
            city TEXT,
            postcode TEXT,
            latitude REAL,
            longitude REAL,
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            UNIQUE(user_id, name)
        )
        """
    )
    conn.execute(
        """
        INSERT INTO companies_new
            (id, user_id, name, domain, street, city, postcode, latitude, longitude, created_at)
        SELECT id, ?, name, domain, street, city, postcode, latitude, longitude, created_at
        FROM companies
        WHERE name != ?
        """,
        (assign, PORTAL_COMPANY_NAME),
    )

    # 2. jobs neu (Composite-UNIQUE (user_id, url) + source). Portal-Jobs
    #    (Firma „Job-Portale") werden verworfen; gecrawlte Jobs => career_page.
    conn.execute(
        """
        CREATE TABLE jobs_new (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id INTEGER NOT NULL,
            company_id INTEGER,
            title TEXT NOT NULL,
            raw_text TEXT NOT NULL,
            parsed_json TEXT,
            fit_score INTEGER DEFAULT 0,
            matching_reasons TEXT,
            status TEXT DEFAULT 'new',
            url TEXT,
            source TEXT,
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            published_date TEXT,
            salary_min INTEGER,
            salary_max INTEGER,
            source_count INTEGER DEFAULT 1,
            expires_at TEXT,
            UNIQUE(user_id, url),
            FOREIGN KEY (company_id) REFERENCES companies (id)
        )
        """
    )
    conn.execute(
        """
        INSERT INTO jobs_new
            (id, user_id, company_id, title, raw_text, parsed_json, fit_score,
             matching_reasons, status, url, source, created_at, published_date,
             salary_min, salary_max, source_count, expires_at)
        SELECT j.id, ?, j.company_id, j.title, j.raw_text, j.parsed_json, j.fit_score,
               j.matching_reasons, j.status, j.url, 'career_page', j.created_at,
               j.published_date, j.salary_min, j.salary_max, j.source_count, j.expires_at
        FROM jobs j
        LEFT JOIN companies c ON j.company_id = c.id
        WHERE c.name IS NULL OR c.name != ?
        """,
        (assign, PORTAL_COMPANY_NAME),
    )

    # 3. FTS-Trigger entfernen, alte Tabellen ersetzen, Trigger neu, FTS rebuild.
    for trig in _FTS_TRIGGERS:
        conn.execute(f"DROP TRIGGER IF EXISTS {trig}")
    conn.execute("DROP TABLE jobs")
    conn.execute("DROP TABLE companies")
    conn.execute("ALTER TABLE companies_new RENAME TO companies")
    conn.execute("ALTER TABLE jobs_new RENAME TO jobs")
    _recreate_fts_triggers(conn)
    conn.execute("INSERT INTO jobs_fts(jobs_fts) VALUES('rebuild')")

    # 4. user_profile bekommt user_id (kein UNIQUE-Constraint => ALTER reicht).
    cols = {row[1] for row in conn.execute("PRAGMA table_info(user_profile)")}
    if "user_id" not in cols:
        conn.execute("ALTER TABLE user_profile ADD COLUMN user_id INTEGER")
    conn.execute(
        "UPDATE user_profile SET user_id = ? WHERE user_id IS NULL",
        (assign,),
    )


def run_migrations() -> None:
    """Bringt die Datenbank idempotent auf das Mehrnutzer-Schema."""
    init_db()  # stellt Basistabellen + additive Spalten sicher (frische/Alt-DB)
    conn = get_db_connection()
    conn.isolation_level = None  # manuelle Transaktionskontrolle
    try:
        version = conn.execute("PRAGMA user_version").fetchone()[0]
        if version >= SCHEMA_VERSION:
            return  # bereits migriert, no-op

        conn.execute("BEGIN")
        # users-Tabelle immer anlegen.
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS users (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                email TEXT NOT NULL UNIQUE,
                password_hash TEXT NOT NULL,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            )
            """
        )
        # Ersteller nur anlegen, wenn Altdaten existieren, die zugeordnet werden.
        creator_id = _ensure_creator(conn) if _has_legacy_data(conn) else None
        _migrate_to_v1(conn, creator_id)
        conn.execute(f"PRAGMA user_version = {SCHEMA_VERSION}")
        conn.execute("COMMIT")
        logger.info("Migration auf Schema v%s abgeschlossen.", SCHEMA_VERSION)
    except Exception:
        conn.execute("ROLLBACK")
        logger.exception("Migration fehlgeschlagen, Rollback auf Ursprungsschema.")
        raise
    finally:
        conn.close()


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO)
    run_migrations()
