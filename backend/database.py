import logging
import os
import sqlite3
from contextlib import contextmanager
from pathlib import Path
from typing import Generator

logger = logging.getLogger(__name__)

# DB-Pfad bewusst von Code/Website getrennt konfigurierbar: per ENV JOBRADAR_DB_PATH
# kann die Datei in einen dedizierten Datenordner (oder außerhalb des Repos) gelegt
# werden. Default bleibt die Datei neben dem Code, damit bestehende Daten gefunden
# werden. Die DB ist gitignored und wird NIE über die Website ausgeliefert (der
# Static-Mount zeigt ausschließlich auf frontend/). Hinweis: main.py ruft
# config.load_env() VOR dem database-Import auf, damit ein .env-Wert hier schon greift.
DB_PATH = Path(os.environ.get("JOBRADAR_DB_PATH") or (Path(__file__).parent / "jobradar.db")).expanduser()
# Zielverzeichnis sicherstellen (z.B. ein eigener data/-Ordner), bevor verbunden wird.
DB_PATH.parent.mkdir(parents=True, exist_ok=True)


def get_db_connection() -> sqlite3.Connection:
    """Erstellt eine Thread-sichere Verbindung zur lokalen SQLite-Datenbank."""
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    conn.execute('PRAGMA journal_mode=WAL')
    conn.execute('PRAGMA busy_timeout=5000')  # 5s Wartezeit bei parallelen Zugriffen (Autopilot + Frontend)
    return conn


@contextmanager
def get_db() -> Generator[sqlite3.Connection, None, None]:
    """Context-Manager, der eine DB-Verbindung liefert und automatisch schließt."""
    conn = get_db_connection()
    try:
        yield conn
    finally:
        conn.close()


def init_db() -> None:
    """Initialisiert das gesamte Datenbankschema inklusive FTS5-Volltextsuche und Triggern."""
    conn = get_db_connection()
    cursor = conn.cursor()
    
    # 1. Tabelle für Firmen (KMUs)
    cursor.execute("""
        CREATE TABLE IF NOT EXISTS companies (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            name TEXT NOT NULL UNIQUE,
            domain TEXT,
            street TEXT,
            city TEXT,
            postcode TEXT,
            latitude REAL,
            longitude REAL,
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        )
    """)
    
    # 2. Tabelle für Jobs (Stellenanzeigen)
    cursor.execute("""
        CREATE TABLE IF NOT EXISTS jobs (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            company_id INTEGER,
            title TEXT NOT NULL,
            raw_text TEXT NOT NULL,
            parsed_json TEXT,  -- Enthält LLM-strukturierte Details (Tech-Stack, Benefits, etc.)
            fit_score INTEGER DEFAULT 0,
            matching_reasons TEXT,  -- Vor- und Nachteile
            status TEXT DEFAULT 'new', -- new, applied, interviewing, rejected, archive
            url TEXT UNIQUE,
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            FOREIGN KEY (company_id) REFERENCES companies (id)
        )
    """)
    
    # 3. Tabelle für User Profile (extrahiertes CV-Profil)
    cursor.execute("""
        CREATE TABLE IF NOT EXISTS user_profile (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            full_text TEXT,
            parsed_json TEXT,  -- Strukturiertes JSON mit Skills, Location, etc.
            last_updated TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        )
    """)

    # 3b. Sessions für die server-seitige Login-Session mit echter Revocation (U2).
    # Es wird nur der Hash des opaken Tokens gespeichert (das Klartext-Token lebt
    # ausschließlich im HttpOnly-Cookie). Logout setzt revoked_at -> ein
    # gestohlenes Cookie ist danach sofort ungültig (nicht erst bei Ablauf).
    cursor.execute("""
        CREATE TABLE IF NOT EXISTS sessions (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            token_hash TEXT NOT NULL UNIQUE,
            user_id INTEGER NOT NULL,
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            revoked_at TIMESTAMP,
            expires_at TIMESTAMP NOT NULL,
            FOREIGN KEY (user_id) REFERENCES users (id)
        )
    """)
    cursor.execute(
        "CREATE INDEX IF NOT EXISTS idx_sessions_token_hash ON sessions(token_hash)"
    )
    
    # 4. FTS5 Virtuelle Tabelle für ultraschnelle, relevante Volltextsuche
    # FTS5 erlaubt es uns, Suchen wie MATCH 'React AND (Senior OR Lead)' performant durchzuführen.
    cursor.execute("""
        CREATE VIRTUAL TABLE IF NOT EXISTS jobs_fts USING fts5(
            title,
            raw_text,
            content='jobs',
            content_rowid='id'
        )
    """)
    
    # 5. Trigger für die automatische Synchronisierung von Einfügen, Updates und Löschen
    cursor.execute("""
        CREATE TRIGGER IF NOT EXISTS after_job_insert AFTER INSERT ON jobs BEGIN
            INSERT INTO jobs_fts(rowid, title, raw_text) VALUES (new.id, new.title, new.raw_text);
        END;
    """)
    
    cursor.execute("""
        CREATE TRIGGER IF NOT EXISTS after_job_delete AFTER DELETE ON jobs BEGIN
            INSERT INTO jobs_fts(jobs_fts, rowid, title, raw_text) VALUES('delete', old.id, old.title, old.raw_text);
        END;
    """)
    
    cursor.execute("""
        CREATE TRIGGER IF NOT EXISTS after_job_update AFTER UPDATE ON jobs BEGIN
            INSERT INTO jobs_fts(jobs_fts, rowid, title, raw_text) VALUES('delete', old.id, old.title, old.raw_text);
            INSERT INTO jobs_fts(rowid, title, raw_text) VALUES(new.id, new.title, new.raw_text);
        END;
    """)
    
    # Neue Spalten hinzufügen falls sie noch nicht existieren (für bestehende DBs)
    for col_sql in [
        "ALTER TABLE jobs ADD COLUMN published_date TEXT",
        "ALTER TABLE jobs ADD COLUMN salary_min INTEGER",
        "ALTER TABLE jobs ADD COLUMN salary_max INTEGER",
        "ALTER TABLE jobs ADD COLUMN source_count INTEGER DEFAULT 1",
        "ALTER TABLE jobs ADD COLUMN expires_at TEXT",
        # Herkunft (U5/R5): career_page | bundesagentur. Auf frischen/Alt-DBs additiv,
        # der Mehrnutzer-Rebuild (migrations.py) legt die Spalte ebenfalls an.
        "ALTER TABLE jobs ADD COLUMN source TEXT",
    ]:
        try:
            cursor.execute(col_sql)
        except Exception:
            pass  # Spalte existiert bereits

    # FTS-Index nur aufbauen wenn Jobs vorhanden (verhindert unnötigen Scan beim ersten Start).
    # mig-3: Auf einer noch nicht migrierten Alt-DB (user_version == 0) den Rebuild
    # ÜBERSPRINGEN — run_migrations() ruft init_db() zuerst auf und baut den FTS-Index
    # am Migrationsende ohnehin neu auf. Ein Rebuild hier über die volle Alttabelle wäre
    # doppelte Arbeit. Für bereits migrierte DBs (version >= 1) bleibt der Rebuild aktiv.
    # user_version wird direkt gelesen (kein Import aus migrations.py -> kein Zyklus).
    user_version = cursor.execute("PRAGMA user_version").fetchone()[0]
    job_count = cursor.execute("SELECT COUNT(*) FROM jobs").fetchone()[0]
    if job_count > 0 and user_version >= 1:
        cursor.execute("INSERT INTO jobs_fts(jobs_fts) VALUES('rebuild')")

    conn.commit()
    conn.close()

if __name__ == "__main__":
    init_db()
    logger.info("Datenbank erfolgreich initialisiert!")
