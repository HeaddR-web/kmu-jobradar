"""HTTP- und WebSocket-Schnittstelle von JobRadar."""
import asyncio
import json
import os
import sqlite3
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import httpx
import uvicorn
from fastapi import (
    Cookie,
    Depends,
    FastAPI,
    Form,
    HTTPException,
    Request,
    Response,
    WebSocket,
    WebSocketDisconnect,
)
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel

import config

# Muss vor dem Import von database laufen: dort wird JOBRADAR_DB_PATH beim Laden gelesen.
if config.load_env():
    print("[Config] .env-Konfiguration erfolgreich geladen.")

import auth
from cv_parser import CVParser
from database import get_db, get_db_connection
from db_cleanup import cleanup_database
from discovery_engine import DiscoveryEngine
from job_title import choose_title
from matching_engine import MatchingEngine, is_staffing_agency, parse_locations
from migrations import run_migrations
from scheduler import task_manager
from search_location import SearchLocationError, locate_search_cities
from url_safety import is_safe_http_url

# asyncio hält Aufgaben nur schwach: ohne diese Referenz kann eine mitten im Lauf verschwinden.
_background_tasks: set[asyncio.Task[None]] = set()


def _json_object(text: str | None) -> dict[str, Any]:
    """Liest ein JSON-Objekt aus der Datenbank. Leer oder unlesbar ergibt {}."""
    try:
        value = json.loads(text or "{}")
    except ValueError:
        return {}
    return value if isinstance(value, dict) else {}


def _database_error(action: str, error: sqlite3.Error) -> HTTPException:
    """Einzelheiten gehören ins Protokoll, nicht in die Antwort an den Browser."""
    print(f"[Datenbank] {action} fehlgeschlagen: {error}")
    return HTTPException(status_code=500, detail=f"{action} fehlgeschlagen. Bitte später noch einmal versuchen.")


@asynccontextmanager
async def lifespan(_: FastAPI) -> AsyncIterator[None]:
    """Bringt die Datenbank vor der ersten Anfrage auf den aktuellen Stand."""
    run_migrations()
    print("FastAPI Server startet, SQLite DB migriert/initialisiert.")
    try:
        cleanup_database()
    except Exception as e:  # noqa: BLE001 (Aufräumen ist entbehrlich, der Server startet trotzdem)
        print(f"[Startup Cleanup Error] {e}")

    yield

    print("[Shutdown] Server wird heruntergefahren.")

app = FastAPI(title="JobRadar API", version="1.0", lifespan=lifespan)

# Mount das statische Frontend-Verzeichnis (wird direkt mitserviert)
FRONTEND_DIR = Path(__file__).parent.parent / "frontend"
# Der Browser soll bei jedem Laden nachfragen, sonst läuft nach einem Update die alte app.js weiter.
# Unveränderte Dateien beantwortet der Server mit 304, geladen wird also nur Neues.
NO_CACHE = {"Cache-Control": "no-cache"}

class FrontendFiles(StaticFiles):
    def file_response(self, *args: Any, **kwargs: Any) -> Response:
        response = super().file_response(*args, **kwargs)
        response.headers.update(NO_CACHE)
        return response

app.mount("/static", FrontendFiles(directory=str(FRONTEND_DIR)), name="static")

# CORS: Für einen geteilten Mehrnutzer-Server ist `allow_origins=["*"]` zusammen mit
# `allow_credentials=True` ungültig (der Browser ignoriert die Credentials) und unsicher.
# Stattdessen eine konkrete Origin-Liste aus der Env-Var ALLOWED_ORIGINS (komma-separiert);
# Default ist eine schlanke lokale Dev-Liste. Siehe config.allowed_origins().
app.add_middleware(
    CORSMiddleware,
    allow_origins=config.allowed_origins(),
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

@app.get("/")
def read_root() -> FileResponse:
    """Serviert das Einstiegs-HTML für das Frontend."""
    return FileResponse(FRONTEND_DIR / "index.html", headers=NO_CACHE)

# --- AUTH-ENDPUNKTE ---


def _client_ip(request: Request) -> str:
    """Best-effort Client-IP für das Rate-Limit.

    SICHERHEIT: ``X-Forwarded-For`` ist client-kontrolliert. Würde der
    Header bedingungslos vertraut, könnte ein Angreifer ihn pro Request rotieren
    und so für jeden Versuch einen frischen Rate-Limit-Bucket erhalten, das
    Limit wäre wirkungslos. Die App läuft uvicorn direkt (kein vertrauenswürdiger
    Proxy davor), daher per Default ``request.client.host``. Nur wenn der Betreiber
    explizit ``TRUSTED_PROXY`` (truthy) setzt, d.h. tatsächlich ein Reverse-Proxy
    davorsteht, der den Header setzt, wird ``X-Forwarded-For`` ausgewertet, und
    dann der RECHTESTE Wert (der vom vertrauenswürdigen Proxy angehängte, also der
    nächste Hop), nicht der linkeste (angreiferkontrollierte).
    """
    trusted = os.environ.get("TRUSTED_PROXY", "").lower() in ("1", "true", "yes")
    if trusted:
        fwd = request.headers.get("x-forwarded-for")
        if fwd:
            parts = [p.strip() for p in fwd.split(",") if p.strip()]
            if parts:
                return parts[-1]
    return request.client.host if request.client else "unknown"


def _normalize_email(email: str) -> str:
    return (email or "").strip().lower()


@app.post("/api/register")
async def register(
    request: Request,
    email: str = Form(...),
    password: str = Form(...),
) -> dict[str, Any]:
    """Legt einen neuen Nutzer an (E-Mail + Passwort). Lehnt Duplikate ab."""
    if not auth.check_rate_limit(_client_ip(request), "register"):
        raise HTTPException(status_code=429, detail="Zu viele Versuche. Bitte kurz warten.")

    # Registrierungs-Gate. Auf "false" lehnt der Endpunkt ALLE neuen
    # Registrierungen ab, der Betreiber kann die Registrierung nach dem
    # Onboarding des Freundeskreises schließen und damit das Enumeration-Orakel
    # (siehe 409-Hinweis unten) endgültig beschränken. Default "true" (offen).
    if os.environ.get("REGISTRATION_OPEN", "true").lower() not in ("1", "true", "yes"):
        raise HTTPException(status_code=403, detail="Registrierung ist geschlossen.")

    email = _normalize_email(email)
    if not email or "@" not in email:
        raise HTTPException(status_code=400, detail="Ungültige E-Mail-Adresse.")
    if not password or len(password) < 8:
        raise HTTPException(status_code=400, detail="Passwort muss mindestens 8 Zeichen haben.")

    password_hash = auth.hash_password(password)
    conn = get_db_connection()
    try:
        existing = conn.execute(
            "SELECT id FROM users WHERE email = ?", (email,)
        ).fetchone()
        if existing:
            # Bewusst in Kauf genommen: Das 409 verrät, dass die E-Mail bereits
            # existiert (User-Enumeration). Für diese private, selbst gehostete
            # Freundeskreis-Instanz ist das bewusst akzeptiert, die UX (klarer
            # "bereits registriert"-Hinweis) wiegt schwerer. Das Orakel ist
            # zweifach beschränkt: durch das (nun wirksame) Rate-Limit pro IP/E-Mail
            # und durch das REGISTRATION_OPEN-Gate (Registrierung nach Onboarding
            # schließen -> keine neuen Probes mehr möglich).
            raise HTTPException(status_code=409, detail="E-Mail bereits registriert.")
        cur = conn.execute(
            "INSERT INTO users (email, password_hash) VALUES (?, ?)",
            (email, password_hash),
        )
        conn.commit()
        user_id = cur.lastrowid
    finally:
        conn.close()

    return {"success": True, "user": {"id": user_id, "email": email}}


@app.post("/api/login")
async def login(
    request: Request,
    response: Response,
    email: str = Form(...),
    password: str = Form(...),
) -> dict[str, Any]:
    """Prüft Zugangsdaten (timing-sicher) und setzt bei Erfolg ein Session-Cookie."""
    if not auth.check_rate_limit(_client_ip(request), "login"):
        raise HTTPException(status_code=429, detail="Zu viele Versuche. Bitte kurz warten.")

    email = _normalize_email(email)
    # Zusätzliche Per-Account-Drossel, Header-/IP-Rotation kann das Limit
    # auf einem einzelnen Konto so nicht vollständig umgehen.
    if not auth.check_email_rate_limit(email):
        raise HTTPException(status_code=429, detail="Zu viele Versuche. Bitte kurz warten.")

    conn = get_db_connection()
    try:
        row = conn.execute(
            "SELECT id, password_hash FROM users WHERE email = ?", (email,)
        ).fetchone()
    finally:
        conn.close()

    # verify_password ist via hmac.compare_digest timing-sicher; bei unbekannter
    # E-Mail wird gegen einen Dummy-Hash geprüft, um Enumeration zu dämpfen.
    stored_hash = row["password_hash"] if row else auth.DUMMY_PASSWORD_HASH
    if not auth.verify_password(password, stored_hash) or row is None:
        raise HTTPException(status_code=401, detail="E-Mail oder Passwort falsch.")

    token = auth.create_session(row["id"])
    auth.set_session_cookie(response, token)
    return {"success": True, "user": {"id": row["id"], "email": email}}


@app.post("/api/logout")
async def logout(
    response: Response,
    jr_session: str | None = Cookie(default=None),
) -> dict[str, Any]:
    """Invalidiert die aktuelle Session serverseitig und löscht das Cookie."""
    # Token direkt aus dem Cookie lesen (Depends würde sonst 401 erzwingen).
    if jr_session:
        auth.revoke_session(jr_session)
    auth.clear_session_cookie(response)
    return {"success": True}


@app.get("/api/me")
async def get_me(user_id: int = Depends(auth.current_user)) -> dict[str, Any]:
    """Gibt den aktuell eingeloggten Nutzer zurück (oder 401 ohne Session)."""
    conn = get_db_connection()
    try:
        row = conn.execute(
            "SELECT id, email, created_at FROM users WHERE id = ?", (user_id,)
        ).fetchone()
    finally:
        conn.close()
    if row is None:
        raise HTTPException(status_code=401, detail="Nutzer nicht gefunden.")
    return {"id": row["id"], "email": row["email"], "created_at": row["created_at"]}


# --- ENDPUNKTE ---

@app.get("/api/clarify-profession")
async def clarify_profession(q: str) -> dict[str, Any]:
    """
    Nimmt den eingegebenen Beruf und prüft über lokale Mappings,
    ob dieser mehrdeutig ist. Liefert Vorschläge zur Präzisierung.
    """
    q_clean = q.strip().lower()
    if not q_clean or len(q_clean) < 3:
        return {"is_ambiguous": False, "suggestions": []}

    # Lokales Mapping für bekannte mehrdeutige Begriffe
    local_ambiguities = {
        "steward": [
            {
                "role": "Flugbegleiter (Cabin Crew)",
                "description": "Kabinenpersonal im Flugzeug (Stewardess / Steward / Flight Attendant)",
                "synonyms": ["flugbegleiter", "flugbegleiterin", "cabin crew", "flight attendant", "stewardess"]
            },
            {
                "role": "Kitchen Steward (Spüler)",
                "description": "Logistik- und Servicekraft in Hotel- und Restaurantküchen (Spüler / Küchenhilfe)",
                "synonyms": ["spüler", "küchenhilfe", "abwasch"]
            },
            {
                "role": "Schiffssteward (Kabinenservice)",
                "description": "Kabinenservice und Gästebetreuung auf Kreuzfahrt- und Passagierschiffen",
                "synonyms": ["schiffssteward", "servicekraft schiff"]
            }
        ]
    }

    # Überprüfen auf lokale bekannte Übereinstimmungen.
    # is_family=False: die Steward-Varianten sind WIRKLICH verschiedene Domänen
    # (Flugbegleiter vs. Spüler vs. Schiffsservice) → echte Wahl nötig, nicht zusammen suchbar.
    for key, suggestions in local_ambiguities.items():
        if key in q_clean:
            return {"is_ambiguous": True, "is_family": False, "suggestions": suggestions}

    # Unbekannte Begriffe gelten als eindeutig.
    return {"is_ambiguous": False, "suggestions": []}


def _parse_skills(text: str | None) -> list[str]:
    """Nimmt eine JSON-Liste oder eine Aufzählung mit Kommas."""
    if not text:
        return []
    try:
        value = json.loads(text)
    except ValueError:
        value = None
    if isinstance(value, list):
        return [str(skill) for skill in value]
    return [skill.strip() for skill in text.split(",") if skill.strip()]


@app.post("/api/onboarding")
async def onboarding(
    city: str = Form(""),
    radius_km: int = Form(...),
    industry: str = Form(...),
    profession: str = Form(...),
    work_model: str = Form(...),
    skills: str | None = Form(None),
    clear_previous: bool = Form(True),
    user_id: int = Depends(auth.current_user),
) -> dict[str, Any]:
    """
    Speichert die Onboarding-Kriterien des Users und stößt
    die asynchrone Suche im Hintergrund an.
    """
    # Erst den Ort prüfen: ohne brauchbaren Ort bleibt das Profil unverändert und kein Lauf startet.
    try:
        locations, missing_locations = await locate_search_cities(city)
    except SearchLocationError as e:
        raise HTTPException(status_code=400, detail=str(e)) from e
    city_names = [loc.name for loc in locations]

    # 1. Onboarding-Profil in DB anlegen oder updaten (nur für diesen Nutzer)
    with get_db() as conn:
        cursor = conn.cursor()

        cursor.execute(
            "SELECT id, parsed_json FROM user_profile WHERE user_id = ? ORDER BY id DESC LIMIT 1",
            (user_id,),
        )
        row = cursor.fetchone()

        radius_val = radius_km if radius_km > 0 else 50

        parsed_skills = _parse_skills(skills)

        if row:
            profile_id = row["id"]
            profile_data = _json_object(row["parsed_json"])

            profile_data["locations"] = city_names
            profile_data["radius_km"] = radius_val
            profile_data["industry"] = industry
            profile_data["profession"] = profession
            profile_data["skills"] = parsed_skills
            profile_data["work_model"] = work_model

            target_role = profession if profession.strip() else industry
            profile_data["target_roles"] = [target_role]

            cursor.execute("""
                UPDATE user_profile
                SET parsed_json = ?, last_updated = CURRENT_TIMESTAMP
                WHERE id = ?
            """, (json.dumps(profile_data, ensure_ascii=False), profile_id))
        else:
            # Neues abgeleitetes Profil erstellen
            direction = profession if profession.strip() else industry
            derived_profile = CVParser.generate_derived_profile(direction, ", ".join(city_names), radius_val)

            profile_dict = derived_profile.model_dump()
            profile_dict["name"] = "Kandidat"
            profile_dict["email"] = ""
            profile_dict["industry"] = industry
            profile_dict["profession"] = profession
            profile_dict["skills"] = parsed_skills
            profile_dict["work_model"] = work_model

            cursor.execute("""
                INSERT INTO user_profile (user_id, full_text, parsed_json)
                VALUES (?, ?, ?)
            """, (user_id, f"Generiertes Profil für Fachrichtung {direction}.", json.dumps(profile_dict, ensure_ascii=False)))

        conn.commit()

    criteria = {
        "city": city,
        "locations": locations,
        "missing_locations": missing_locations,
        "radius_km": radius_km,
        "industry": industry,
        "profession": profession,
        "work_model": work_model,
        "clear_previous": clear_previous
    }

    # Task-ID generieren und Hintergrundsuche starten (an user_id gebunden)
    task_id = task_manager.start_deep_research(criteria, user_id)

    return {
        "success": True,
        "task_id": task_id,
        "message": "Suchlauf gestartet."
    }

def _safe_job_links(job_dict: dict) -> dict:
    """Unsichere Links (javascript:, data: ...) aus dem Altbestand leeren.

    Neue Zeilen prüft schon der Schreibpfad, aber Jobs und Firmen-Websites aus
    älteren Läufen stehen ungeprüft in der DB und gingen sonst ans Frontend.
    """
    for key in ("url", "company_website"):
        val = job_dict.get(key)
        if val and not is_safe_http_url(val):
            job_dict[key] = ""
    return job_dict


def _freshness_factor(created_at: str) -> float:
    """Aktualitätsfaktor wie StepStone/LinkedIn: neue Jobs ranken höher."""
    try:
        dt = datetime.fromisoformat(created_at.replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=UTC)
        days = (datetime.now(UTC) - dt).days
    except ValueError:
        return 1.0
    if days <= 7:
        return 1.0
    if days <= 30:
        return 0.85
    if days <= 90:
        return 0.6
    return 0.3


def _fts_query(text: str) -> str:
    """Macht aus der Eingabe eine FTS5-Abfrage: alle Wörter, das letzte als Wortanfang.

    Ohne Anführungszeichen liest FTS5 Eingaben wie "C++" oder "Koch (m/w/d)" als
    eigene Abfragesprache und bricht mit einem Syntaxfehler ab. Endet die Eingabe
    auf ein Sonderzeichen, gilt das Wort als fertig getippt: "C++" soll nicht jedes
    Wort finden, das mit c beginnt.
    """
    words = [w for w in text.replace('"', " ").split() if any(ch.isalnum() for ch in w)]
    if not words:
        return ""
    return " ".join(f'"{w}"' for w in words) + ("*" if words[-1][-1].isalnum() else "")


def _job_for_dashboard(row: sqlite3.Row) -> dict[str, Any]:
    """Ergänzt eine Zeile um Anzeige-Score, Herkunft und Vermittler-Hinweis.

    Der gespeicherte fit_score bleibt unverändert. Abgewertet wird nur
    display_score, nach dem das Dashboard sortiert.
    """
    job = _safe_job_links(dict(row))
    job["parsed_json"] = _json_object(row["parsed_json"])
    job["matching_reasons"] = _json_object(row["matching_reasons"])

    freshness = _freshness_factor(row["created_at"] or "")
    sources = row["source_count"] or 1
    confidence = 1.0 + min((sources - 1) * 0.05, 0.15)  # +5 % je weitere Quelle, höchstens +15 %
    is_staffing = is_staffing_agency(job.get("company_name") or "", job.get("raw_text") or "")
    penalty = STAFFING_PENALTY if is_staffing else 0

    job["freshness_factor"] = round(freshness, 2)
    job["source_count"] = sources
    if job.get("source") not in ("career_page", "bundesagentur"):
        job["source"] = "career_page"  # Zeilen aus der Zeit vor der Spalte
    job["is_staffing"] = is_staffing
    job["display_score"] = max(0, round((row["fit_score"] or 0) * freshness * confidence) - penalty)
    return job


# Abzug für Zeitarbeit und Personalvermittlung in der Sortierung.
STAFFING_PENALTY = 15

_JOB_LIST_SQL = """
    SELECT j.*, c.name AS company_name, c.city AS company_city, c.domain AS company_website,
           c.street AS company_street, c.postcode AS company_postcode
    FROM jobs j
    LEFT JOIN companies c ON j.company_id = c.id
    WHERE j.user_id = ? AND j.fit_score >= ?
      AND (j.expires_at IS NULL OR j.expires_at = '' OR j.expires_at > datetime('now'))
"""
# Bei vergleichbarer Passung (gleiche Zehnergruppe) stehen Karriereseiten vor der
# Bundesagentur, darüber hinaus entscheidet die Passung.
_JOB_LIST_ORDER = """
    ORDER BY (j.fit_score / 10) DESC,
             CASE WHEN j.source = 'career_page' THEN 0 ELSE 1 END,
             j.fit_score DESC, j.created_at DESC
    LIMIT ? OFFSET ?
"""


@app.get("/api/jobs")
def get_jobs(
    q: str | None = None,
    min_score: int = 0,
    status: str | None = None,
    limit: int = 100,
    offset: int = 0,
    user_id: int = Depends(auth.current_user),
) -> list[dict[str, Any]]:
    """
    Liefert die Jobs des angemeldeten Nutzers aus der Datenbank zurück.
    Ein Suchtext läuft über die FTS5-Volltextsuche von SQLite.
    """
    fts_query = _fts_query(q or "")
    if q and q.strip() and not fts_query:
        return []  # nur Satzzeichen, dazu kann es keinen Treffer geben

    sql = _JOB_LIST_SQL
    params: list[Any] = [user_id, min_score]
    if fts_query:
        sql += " AND j.id IN (SELECT rowid FROM jobs_fts WHERE jobs_fts MATCH ?)"
        params.append(fts_query)
    if status:
        sql += " AND j.status = ?"
        params.append(status)
    params += [limit, offset]

    with get_db() as conn:
        try:
            rows = conn.execute(sql + _JOB_LIST_ORDER, params).fetchall()
        except sqlite3.Error as e:
            raise _database_error("Laden der Stellen", e) from e
    return [_job_for_dashboard(row) for row in rows]


@app.put("/api/jobs/{job_id}/status")
async def update_job_status(
    job_id: int,
    status: str,
    user_id: int = Depends(auth.current_user),
) -> dict[str, Any]:
    """
    Aktualisiert den Status eines Jobs (nur eigene Jobs). Bei 'rejected' wird
    der Feedback-Loop ausgelöst: ähnliche Jobs erhalten einen Score-Abzug.
    """
    valid_statuses = ["new", "applied", "interviewing", "rejected", "archive"]
    if status not in valid_statuses:
        raise HTTPException(status_code=400, detail="Ungültiger Status-Wert.")

    with get_db() as conn:
        cursor = conn.cursor()
        try:
            cursor.execute(
                "UPDATE jobs SET status = ? WHERE id = ? AND user_id = ?",
                (status, job_id, user_id),
            )
            conn.commit()
        except sqlite3.Error as e:
            raise _database_error("Ändern des Status", e) from e
    if cursor.rowcount == 0:
        raise HTTPException(status_code=404, detail="Job nicht gefunden.")

    # Feedback-Loop: abgelehnte Jobs als Anti-Pattern nutzen (wie Indeed "Not Interested")
    if status == "rejected":
        task = asyncio.create_task(_apply_rejection_feedback(user_id))
        _background_tasks.add(task)
        task.add_done_callback(_background_tasks.discard)

    return {"success": True, "message": f"Jobstatus erfolgreich auf '{status}' aktualisiert."}


async def _apply_rejection_feedback(user_id: int) -> None:
    """
    Liest die abgelehnten Jobs DES NUTZERS als Anti-Pattern und gibt ähnlichen
    neuen Jobs desselben Nutzers einen Score-Abzug. Läuft
    asynchron im Hintergrund nach jeder Ablehnung.
    """
    with get_db() as conn:
        try:
            cursor = conn.cursor()
            cursor.execute(
                "SELECT raw_text FROM jobs WHERE status = 'rejected' AND user_id = ? LIMIT 50",
                (user_id,),
            )
            rejected_texts = [r[0] for r in cursor.fetchall() if r[0]]
            if not rejected_texts:
                return

            anti_pattern = " ".join(rejected_texts)

            cursor.execute(
                "SELECT id, raw_text, fit_score FROM jobs WHERE status = 'new' AND user_id = ?",
                (user_id,),
            )
            updated = 0
            for row in cursor.fetchall():
                sim = MatchingEngine.calculate_cosine_similarity(row["raw_text"] or "", anti_pattern)
                if sim > 0.55:  # Klar ähnlich zu abgelehntem Muster
                    score = row["fit_score"] or 0
                    new_score = max(0, score - max(5, int(score * 0.12)))  # 12 %, mindestens 5 Punkte
                    cursor.execute("UPDATE jobs SET fit_score = ? WHERE id = ?", (new_score, row["id"]))
                    updated += 1

            if updated:
                conn.commit()
                print(f"[Feedback] Anti-Pattern-Abzug für {updated} ähnliche Jobs.")
        except sqlite3.Error as e:
            print(f"[Feedback Error] {e}")

@app.get("/api/user-profile")
def get_user_profile(user_id: int = Depends(auth.current_user)) -> dict[str, Any]:
    """Gibt das aktuell gespeicherte Profil des Nutzers zurück."""
    with get_db() as conn:
        cursor = conn.cursor()
        cursor.execute(
            "SELECT parsed_json FROM user_profile WHERE user_id = ? ORDER BY id DESC LIMIT 1",
            (user_id,),
        )
        row = cursor.fetchone()

    if not row:
        return {"profile": None}
    return {"profile": json.loads(row[0])}

# Obergrenze für den Freitext „was mir wichtig ist".
PRIORITIES_TEXT_MAX_LEN = 500


class UserProfileSaveRequest(BaseModel):
    name: str | None = ""
    email: str | None = ""
    skills: list[str] = []
    profession: str | None = ""
    city: str | None = ""
    radius_km: int = 25
    work_model: str | None = "remote"
    languages: list[str] = ["Deutsch"]
    experience_summary: str | None = ""
    # Erfahrungsniveau (z. B. "Junior", "Mid-Level", "Senior")
    experience_level: str | None = ""
    # Freiwilliger Freitext „was mir wichtig ist", fließt in die Bewertung ein
    priorities_text: str | None = ""

async def recalculate_all_job_scores(user_profile: dict, user_id: int) -> None:
    """Berechnet die Fit-Scores NUR der Jobs des Nutzers neu."""
    with get_db() as conn:
        cursor = conn.cursor()
        cursor.execute("SELECT id, raw_text, title FROM jobs WHERE user_id = ?", (user_id,))
        jobs = cursor.fetchall()
        for job in jobs:
            try:
                evaluation = await MatchingEngine.evaluate_fit(job["raw_text"], user_profile)
                evaluation.title = choose_title(job["title"], job["raw_text"])
            except Exception as e:  # noqa: BLE001 (eine kaputte Stelle darf die übrigen nicht aufhalten)
                print(f"[Recalculate] Job {job['id']} übersprungen: {e}")
                continue
            cursor.execute("""
                UPDATE jobs
                SET title = ?, fit_score = ?, matching_reasons = ?, parsed_json = ?
                WHERE id = ? AND user_id = ?
            """, (
                evaluation.title,
                evaluation.fit_score,
                json.dumps({"pros": evaluation.pros, "cons": evaluation.cons, "red_flags": evaluation.red_flags}, ensure_ascii=False),
                json.dumps(evaluation.model_dump(), ensure_ascii=False),
                job["id"],
                user_id,
            ))
        conn.commit()

@app.post("/api/user-profile")
async def save_user_profile(
    profile_req: UserProfileSaveRequest,
    user_id: int = Depends(auth.current_user),
) -> dict[str, Any]:
    """
    Speichert das Benutzerprofil des Nutzers und stößt eine Echtzeit-
    Neuberechnung der eigenen Fit-Scores im Hintergrund an.
    """
    with get_db() as conn:
        cursor = conn.cursor()

        # Nur die eigenen Profile löschen, fremde Profile bleiben unberührt
        cursor.execute("DELETE FROM user_profile WHERE user_id = ?", (user_id,))

        # Serverseitige Längenbegrenzung des Freitexts: hart abschneiden,
        # damit kein langer Block in Profil und Bewertung landet.
        priorities_text = (profile_req.priorities_text or "").strip()[:PRIORITIES_TEXT_MAX_LEN]

        profile_dict = {
            "name": profile_req.name,
            "email": profile_req.email,
            "skills": profile_req.skills,
            "target_roles": [profile_req.profession] if profile_req.profession else [],
            "locations": parse_locations(profile_req.city) if profile_req.city else [],
            "radius_km": profile_req.radius_km,
            "work_model": profile_req.work_model,
            "languages": profile_req.languages,
            "experience_summary": profile_req.experience_summary,
            "experience_level": (profile_req.experience_level or "").strip(),
            "priorities_text": priorities_text,
            "industry": "",
            "profession": profile_req.profession
        }

        cursor.execute("""
            INSERT INTO user_profile (user_id, full_text, parsed_json)
            VALUES (?, ?, ?)
        """, (user_id, f"Manuell gepflegtes Profil von {profile_req.name}", json.dumps(profile_dict, ensure_ascii=False)))

        conn.commit()

    # Echtzeit-Neuberechnung der EIGENEN Fit-Scores anstoßen
    await recalculate_all_job_scores(profile_dict, user_id)

    return {
        "success": True,
        "message": "Benutzerprofil erfolgreich aktualisiert und Fit-Scores neu berechnet!",
        "profile": profile_dict
    }

class RecalculateFitRequest(BaseModel):
    target_role: str

@app.post("/api/jobs/recalculate-fit")
async def recalculate_fit(
    request: RecalculateFitRequest,
    user_id: int = Depends(auth.current_user),
) -> dict[str, Any]:
    """
    Nimmt eine neue Fokus-Jobrolle entgegen, aktualisiert das eigene Profil
    und berechnet die Fit-Scores der eigenen Stellen in Echtzeit neu.
    """
    target_role = request.target_role.strip()
    if not target_role:
        raise HTTPException(status_code=400, detail="Die Fokus-Jobrolle darf nicht leer sein.")

    with get_db() as conn:
        cursor = conn.cursor()

        # 1. Update user_profile target_roles (nur eigenes Profil)
        cursor.execute(
            "SELECT id, parsed_json FROM user_profile WHERE user_id = ? ORDER BY id DESC LIMIT 1",
            (user_id,),
        )
        row = cursor.fetchone()

        if row:
            profile_id = row["id"]
            profile_data = _json_object(row["parsed_json"])
            profile_data["target_roles"] = [target_role]
            cursor.execute("UPDATE user_profile SET parsed_json = ?, last_updated = CURRENT_TIMESTAMP WHERE id = ? AND user_id = ?", (json.dumps(profile_data, ensure_ascii=False), profile_id, user_id))
        else:
            # Erstelle ein neues abgeleitetes Profil
            derived = CVParser.generate_derived_profile(target_role, "", 25)
            cursor.execute("INSERT INTO user_profile (user_id, full_text, parsed_json) VALUES (?, ?, ?)", (user_id, f"Generiertes Profil für Fokus {target_role}", json.dumps(derived.model_dump(), ensure_ascii=False)))

        # Holen des aktualisierten Profils
        cursor.execute(
            "SELECT parsed_json FROM user_profile WHERE user_id = ? ORDER BY id DESC LIMIT 1",
            (user_id,),
        )
        updated_profile_row = cursor.fetchone()
        user_profile = json.loads(updated_profile_row[0]) if updated_profile_row else {}

        conn.commit()

    await recalculate_all_job_scores(user_profile, user_id)
    return {"success": True, "message": f"Fit-Scores erfolgreich auf '{target_role}' angepasst!"}

# --- SYSTEM-STATUS & HEALTH-CHECK ENDPUNKTE ---

# Globaler Status-Cache (wird beim Startup und bei jedem /api/system-status Call aktualisiert)
_system_status_cache: dict[str, dict[str, Any]] = {}

async def _run_system_health_check() -> dict[str, dict[str, Any]]:
    """Prüft, ob einer der OpenStreetMap-Server für die Firmensuche antwortet."""
    status: dict[str, dict[str, Any]] = {
        "matching": {
            "ok": True,
            "mode": "regelbasiert",
            "message": "ℹ️ Die Bewertung läuft lokal nach festen Regeln. Profildaten verlassen den Rechner nicht.",
        },
    }
    async with httpx.AsyncClient(timeout=6) as client:
        for server in DiscoveryEngine.OVERPASS_SERVERS:
            try:
                # Kleinste gültige Abfrage, es geht nur um die Verbindung.
                response = await client.post(server, data={"data": "[out:json][timeout:5]; node(1); out;"})
            except httpx.HTTPError as e:
                print(f"[System-Check] {server} nicht erreichbar: {e}")
                continue
            if response.status_code < 500:
                host = httpx.URL(server).host
                status["overpass"] = {
                    "ok": True,
                    "message": f"✅ OpenStreetMap-Server erreichbar ({host}). Die Firmensuche ist voll verfügbar.",
                }
                return status

    status["overpass"] = {
        "ok": False,
        "message": "⚠️ Alle OpenStreetMap-Server sind gerade nicht erreichbar. Neue Firmen lassen sich "
                   "nur eingeschränkt finden, stattdessen springen passende Firmen aus früheren Suchen ein. "
                   "Bitte prüfe deine Internetverbindung.",
    }
    return status


@app.get("/api/system-status")
async def get_system_status(force_refresh: bool = False) -> dict[str, Any]:
    """
    Gibt den aktuellen Systemstatus zurück: Bewertungsmodus, Overpass-Server.
    Wird vom Frontend beim Start abgerufen um dem User sofort klare Hinweise zu geben.
    Ergebnis wird gecacht, force_refresh=true erzwingt eine neue Prüfung.
    """
    global _system_status_cache
    if not _system_status_cache or force_refresh:
        _system_status_cache = await _run_system_health_check()
    return _system_status_cache


# --- WEBSOCKET ENDPUNKT FÜR LIVE-UPDATES ---

@app.websocket("/api/ws/progress")
async def websocket_progress(websocket: WebSocket) -> None:
    """
    Hält eine dauerhafte WebSocket-Verbindung mit dem Frontend aufrecht,
    um Live-Logs und Fortschritte des Suchlaufs zu streamen.

    Authentifiziert beim Handshake über das Session-Cookie: das
    Upgrade wird nur akzeptiert, wenn ``jr_session`` zu einer gültigen Session
    auflöst. Unautorisierte Upgrades werden mit Code 1008 (Policy Violation)
    abgewiesen. Server-seitiges Routing pro ``user_id`` ist die neue
    Sicherheitsgrenze, nicht mehr das clientseitige task_id-Filtern.
    """
    token = websocket.cookies.get(auth.SESSION_COOKIE_NAME)
    user_id = auth.resolve_session(token)
    if user_id is None:
        await websocket.close(code=1008)
        return

    await websocket.accept()
    await task_manager.register_websocket(websocket, user_id)
    try:
        while True:
            # Verbindung aufrechterhalten und auf eventuelle Client-Nachrichten warten (Ping/Pong)
            await websocket.receive_text()
    except WebSocketDisconnect:
        pass  # Fenster geschlossen, der normale Ausgang
    finally:
        await task_manager.unregister_websocket(websocket, user_id)


if __name__ == "__main__":
    uvicorn.run(app, host="127.0.0.1", port=8000)
