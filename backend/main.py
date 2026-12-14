# ==========================================================================
# SYSTEM IMPORTS & WARNING FILTERS (PEP 8 COMPLIANT)
# ==========================================================================
import asyncio
import json
import os
import shutil
import warnings
from pathlib import Path
from typing import List, Optional

warnings.filterwarnings("ignore")

# ==========================================================================
# THIRD-PARTY IMPORTS
# ==========================================================================
from fastapi import (
    FastAPI,
    UploadFile,
    File,
    Form,
    WebSocket,
    WebSocketDisconnect,
    HTTPException,
    Request,
    Response,
    Depends,
    Cookie,
)
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel
import uvicorn

# ==========================================================================
# LOCAL APPLICATION IMPORTS
# ==========================================================================
from contextlib import asynccontextmanager

# .env-Datei zentral in os.environ laden — MUSS vor dem database-Import laufen, damit
# ein konfigurierter DB-Pfad (JOBRADAR_DB_PATH) bereits beim Auflösen von database.DB_PATH
# greift. config.load_env() füllt nur os.environ; die verteilten os.environ.get(...)-
# Lesestellen in den übrigen Backend-Modulen bleiben gültig.
#
# SICHERHEITSHINWEIS (Betreiber-Aktion vor Deploy auf einen geteilten Server):
# Der in der Git-Historie eingecheckte GEMINI_API_KEY (und ggf. weitere Credentials in
# backend/.env) ist kompromittiert und MUSS vor dem ersten Deploy rotiert werden.
import config
if config.load_env():
    print("[Config] .env-Konfiguration erfolgreich geladen.")

from database import get_db, get_db_connection
from migrations import run_migrations
from cv_parser import CVParser
from scheduler import task_manager
from matching_engine import parse_locations, is_staffing_agency
from url_safety import is_safe_http_url
import auth


# Moderner Lifespan Context-Manager (ersetzt deprecated @app.on_event)
@asynccontextmanager
async def lifespan(app: FastAPI):
    """Führt Startup- und Shutdown-Logik sauber über den Lifecycle-Manager aus."""
    # --- STARTUP ---
    run_migrations()
    print("FastAPI Server startet, SQLite DB migriert/initialisiert.")
    try:
        from db_cleanup import cleanup_database
        cleanup_database()
    except Exception as e:
        print(f"[Startup Cleanup Error] {e}")

    # Autopilot ist single-profile und würde unter dem Mehrnutzer-Schema falsch
    # laufen (globaler Scan/DELETE). Bis zum Radar-Folge-Plan standardmäßig aus.
    if os.environ.get("AUTOPILOT_ENABLED", "").lower() in ("1", "true", "yes"):
        try:
            from scheduler import task_manager
            task_manager.start_autopilot()
        except Exception as e:
            print(f"[Startup Autopilot Error] {e}")
    else:
        print("[Startup] Autopilot deaktiviert (AUTOPILOT_ENABLED nicht gesetzt).")

    yield  # Server läuft

    # --- SHUTDOWN ---
    print("[Shutdown] Server wird heruntergefahren.")

app = FastAPI(title="JobRadar Deep-Research API", version="1.0", lifespan=lifespan)

# Mount das statische Frontend-Verzeichnis (wird direkt mitserviert)
FRONTEND_DIR = Path(__file__).parent.parent / "frontend"
app.mount("/static", StaticFiles(directory=str(FRONTEND_DIR)), name="static")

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
def read_root():
    """Serviert das Einstiegs-HTML für das Frontend."""
    return FileResponse(FRONTEND_DIR / "index.html")

# --- AUTH-ENDPUNKTE (U2) ---


def _client_ip(request: Request) -> str:
    """Best-effort Client-IP für das Rate-Limit.

    SICHERHEIT (sec-1): ``X-Forwarded-For`` ist client-kontrolliert. Würde der
    Header bedingungslos vertraut, könnte ein Angreifer ihn pro Request rotieren
    und so für jeden Versuch einen frischen Rate-Limit-Bucket erhalten — das
    Limit wäre wirkungslos. Die App läuft uvicorn direkt (kein vertrauenswürdiger
    Proxy davor), daher per Default ``request.client.host``. Nur wenn der Betreiber
    explizit ``TRUSTED_PROXY`` (truthy) setzt — d.h. tatsächlich ein Reverse-Proxy
    davorsteht, der den Header setzt — wird ``X-Forwarded-For`` ausgewertet, und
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
):
    """Legt einen neuen Nutzer an (E-Mail + Passwort). Lehnt Duplikate ab."""
    if not auth.check_rate_limit(_client_ip(request), "register"):
        raise HTTPException(status_code=429, detail="Zu viele Versuche. Bitte kurz warten.")

    # sec-2: Registrierungs-Gate. Auf "false" lehnt der Endpunkt ALLE neuen
    # Registrierungen ab — der Betreiber kann die Registrierung nach dem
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
            # sec-2 (akzeptierter Tradeoff): Das 409 verrät, dass die E-Mail bereits
            # existiert (User-Enumeration). Für diese private, selbst gehostete
            # Freundeskreis-Instanz ist das bewusst akzeptiert — die UX (klarer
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
):
    """Prüft Zugangsdaten (timing-sicher) und setzt bei Erfolg ein Session-Cookie."""
    if not auth.check_rate_limit(_client_ip(request), "login"):
        raise HTTPException(status_code=429, detail="Zu viele Versuche. Bitte kurz warten.")

    email = _normalize_email(email)
    # sec-1: Zusätzliche Per-Account-Drossel — Header-/IP-Rotation kann das Limit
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
    jr_session: Optional[str] = Cookie(default=None),
):
    """Invalidiert die aktuelle Session serverseitig und löscht das Cookie."""
    # Token direkt aus dem Cookie lesen (Depends würde sonst 401 erzwingen).
    if jr_session:
        auth.revoke_session(jr_session)
    auth.clear_session_cookie(response)
    return {"success": True}


@app.get("/api/me")
async def get_me(user_id: int = Depends(auth.current_user)):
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

# /api/upload-cv wurde entfernt, da der CV-Parser durch das manuelle Profil-Management ersetzt wurde.

@app.get("/api/clarify-profession")
async def clarify_profession(q: str):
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

    # Kein Gemini-Fallback mehr (Entscheidung 12.10.2026: nur freigegebene
    # öffentliche Texte an Gemini). Unbekannte Begriffe gelten als eindeutig.

    return {"is_ambiguous": False, "suggestions": []}

@app.post("/api/onboarding")
async def onboarding(
    city: str = Form(...),
    radius_km: int = Form(...),
    industry: str = Form(...),
    profession: str = Form(...),
    work_model: str = Form(...),
    skills: Optional[str] = Form(None),
    clear_previous: bool = Form(True),
    user_id: int = Depends(auth.current_user),
):
    """
    Speichert die Onboarding-Kriterien des Users und stößt
    die asynchrone Deep-Research Suche im Hintergrund an.
    """
    # 1. Onboarding-Profil in DB anlegen oder updaten (nur für diesen Nutzer, U3)
    with get_db() as conn:
        cursor = conn.cursor()

        cursor.execute(
            "SELECT id, parsed_json FROM user_profile WHERE user_id = ? ORDER BY id DESC LIMIT 1",
            (user_id,),
        )
        row = cursor.fetchone()
        
        # Sensibler Default-Ort für leere Eingaben
        city_anchor = city if (city and city.strip() != "") else "Düsseldorf"
        radius_val = radius_km if radius_km > 0 else 50
        
        parsed_skills = []
        if skills:
            try:
                parsed_skills = json.loads(skills)
            except Exception:
                parsed_skills = [s.strip() for s in skills.split(",") if s.strip()]
                
        if row:
            profile_id = row["id"]
            try:
                profile_data = json.loads(row["parsed_json"])
            except Exception:
                profile_data = {}
                
            profile_data["locations"] = parse_locations(city_anchor)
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
            derived_profile = CVParser.generate_derived_profile(direction, city_anchor, radius_val)
            
            profile_dict = derived_profile.dict()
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
        "radius_km": radius_km,
        "industry": industry,
        "profession": profession,
        "work_model": work_model,
        "clear_previous": clear_previous
    }

    # Task-ID generieren und Hintergrundsuche starten (an user_id gebunden, U3)
    task_id = task_manager.start_deep_research(criteria, user_id)
    
    return {
        "success": True,
        "task_id": task_id,
        "message": "Deep-Research Hintergrundlauf gestartet!"
    }

def _safe_job_links(job_dict: dict) -> dict:
    """t-122: unsichere Links (javascript:, data: ...) aus dem Altbestand leeren.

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
    from datetime import datetime, timezone
    try:
        dt = datetime.fromisoformat(created_at.replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        days = (datetime.now(timezone.utc) - dt).days
        if days <= 7:   return 1.0
        if days <= 30:  return 0.85
        if days <= 90:  return 0.6
        return 0.3
    except Exception:
        return 1.0


@app.get("/api/jobs")
def get_jobs(
    q: Optional[str] = None,
    min_score: int = 0,
    status: Optional[str] = None,
    limit: int = 100,
    offset: int = 0,
    user_id: int = Depends(auth.current_user),
):
    """
    Liefert die Jobs des angemeldeten Nutzers aus der Datenbank zurück (U3).
    Nutzt SQLite FTS5 für ultraschnelle, gewichtete Suchen bei Suchanfragen.
    """
    with get_db() as conn:
        cursor = conn.cursor()

        query_parts = []
        params = []

        # Abgelaufene Stellen standardmäßig ausblenden
        expiry_filter = "AND (j.expires_at IS NULL OR j.expires_at = '' OR j.expires_at > datetime('now'))"

        if q:
            sql = """
                SELECT j.*, c.name as company_name, c.city as company_city, c.domain as company_website,
                       c.street as company_street, c.postcode as company_postcode
                FROM jobs j
                LEFT JOIN companies c ON j.company_id = c.id
                WHERE j.user_id = ?
                AND j.id IN (SELECT rowid FROM jobs_fts WHERE jobs_fts MATCH ?)
                AND j.fit_score >= ?
            """ + expiry_filter
            params.append(user_id)
            params.append(f"{q}*")
            params.append(min_score)
        else:
            sql = """
                SELECT j.*, c.name as company_name, c.city as company_city, c.domain as company_website,
                       c.street as company_street, c.postcode as company_postcode
                FROM jobs j
                LEFT JOIN companies c ON j.company_id = c.id
                WHERE j.user_id = ?
                AND j.fit_score >= ?
            """ + expiry_filter
            params.append(user_id)
            params.append(min_score)

        if status:
            sql += " AND j.status = ?"
            params.append(status)

        # U5/AE4: Karriereseiten-Treffer sind das Hauptangebot und stehen bei
        # vergleichbarer Passung ÜBER BA-Treffern. „Vergleichbar" = gleiche
        # 10er-Score-Bande (z.B. 80–89): innerhalb der Bande zuerst career_page,
        # dann bundesagentur; quer über Banden bleibt die Passung führend.
        sql += (
            " ORDER BY (j.fit_score / 10) DESC,"
            " CASE WHEN j.source = 'career_page' THEN 0 ELSE 1 END,"
            " j.fit_score DESC, j.created_at DESC LIMIT ? OFFSET ?"
        )
        params += [limit, offset]
        
        try:
            cursor.execute(sql, params)
            rows = cursor.fetchall()
            
            jobs = []
            for row in rows:
                job_dict = _safe_job_links(dict(row))
                # JSON-Felder parsen
                try:
                    job_dict["parsed_json"] = json.loads(row["parsed_json"]) if row["parsed_json"] else {}
                except Exception:
                    job_dict["parsed_json"] = {}

                try:
                    job_dict["matching_reasons"] = json.loads(row["matching_reasons"]) if row["matching_reasons"] else {}
                except Exception:
                    job_dict["matching_reasons"] = {}

                # display_score = fit_score × Aktualität × Confidence-Boost
                ff = _freshness_factor(row["created_at"] or "")
                sc = row["source_count"] if "source_count" in row.keys() else 1
                confidence_boost = 1.0 + min((sc - 1) * 0.05, 0.15)  # +5% pro Extra-Quelle, max +15%
                job_dict["freshness_factor"] = round(ff, 2)
                job_dict["source_count"] = sc
                # U5/R5: Herkunft immer mitliefern (Default career_page für Altzeilen)
                src = job_dict.get("source")
                job_dict["source"] = src if src in ("career_page", "bundesagentur") else "career_page"
                # U4/R3: Vermittler-Flag (aus parsed_json) als Top-Level-Feld ausweisen und
                # im Ranking abwerten — NUR display_score (Sortierung), nie der gespeicherte
                # fit_score. So rankt Zeitarbeit unter direkten Arbeitgebern, ohne gelöscht
                # zu werden, und das Badge übersteht den Reload (Flag persistiert in parsed_json).
                is_staffing = is_staffing_agency(job_dict.get("company_name") or "", job_dict.get("raw_text") or "")
                job_dict["is_staffing"] = is_staffing
                staffing_penalty = 15 if is_staffing else 0
                job_dict["display_score"] = max(0, round((row["fit_score"] or 0) * ff * confidence_boost) - staffing_penalty)

                jobs.append(job_dict)
                
            return jobs
        except Exception as e:
            raise HTTPException(status_code=500, detail=f"Datenbankfehler: {str(e)}")

@app.put("/api/jobs/{job_id}/status")
async def update_job_status(
    job_id: int,
    status: str,
    user_id: int = Depends(auth.current_user),
):
    """
    Aktualisiert den Status eines Jobs (nur eigene Jobs, U3). Bei 'rejected' wird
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
            if cursor.rowcount == 0:
                raise HTTPException(status_code=404, detail="Job nicht gefunden.")
        except HTTPException:
            raise
        except Exception as e:
            raise HTTPException(status_code=500, detail=f"Fehler beim Update: {str(e)}")

    # Feedback-Loop: abgelehnte Jobs als Anti-Pattern nutzen (wie Indeed "Not Interested")
    if status == "rejected":
        asyncio.create_task(_apply_rejection_feedback(user_id))

    return {"success": True, "message": f"Jobstatus erfolgreich auf '{status}' aktualisiert."}


async def _apply_rejection_feedback(user_id: int):
    """
    Liest die abgelehnten Jobs DES NUTZERS als Anti-Pattern und gibt ähnlichen
    neuen Jobs desselben Nutzers einen Score-Abzug (U3-Isolation). Läuft
    asynchron im Hintergrund nach jeder Ablehnung.
    """
    from matching_engine import MatchingEngine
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
                    penalty = max(5, int(row["fit_score"] * 0.12))  # max 12% Abzug
                    new_score = max(0, (row["fit_score"] or 0) - penalty)
                    cursor.execute("UPDATE jobs SET fit_score = ? WHERE id = ?", (new_score, row["id"]))
                    updated += 1

            if updated:
                conn.commit()
                print(f"[Feedback] Anti-Pattern-Abzug für {updated} ähnliche Jobs.")
        except Exception as e:
            print(f"[Feedback Error] {e}")

@app.get("/api/user-profile")
def get_user_profile(user_id: int = Depends(auth.current_user)):
    """Gibt das aktuell gespeicherte Profil des Nutzers zurück (U3)."""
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

# List imported at top of file

# Serverseitige Obergrenze für den Freitext „was mir wichtig ist" (U4).
# Begrenzt die Promptlänge und dämpft Prompt-Injection (lange Instruktionsblöcke).
PRIORITIES_TEXT_MAX_LEN = 500


class UserProfileSaveRequest(BaseModel):
    name: Optional[str] = ""
    email: Optional[str] = ""
    skills: List[str] = []
    profession: Optional[str] = ""
    city: Optional[str] = ""
    radius_km: int = 25
    work_model: Optional[str] = "remote"
    languages: List[str] = ["Deutsch"]
    experience_summary: Optional[str] = ""
    # R6: explizites Erfahrungsniveau (z. B. "Junior", "Mid-Level", "Senior")
    experience_level: Optional[str] = ""
    # R6: optionaler Freitext „was mir wichtig ist" — fließt in die Bewertung ein (U4)
    priorities_text: Optional[str] = ""

async def recalculate_all_job_scores(user_profile: dict, user_id: int):
    """Berechnet die Fit-Scores NUR der Jobs des Nutzers neu (U3-Isolation)."""
    from matching_engine import MatchingEngine
    with get_db() as conn:
        cursor = conn.cursor()
        cursor.execute("SELECT id, raw_text, title FROM jobs WHERE user_id = ?", (user_id,))
        jobs = cursor.fetchall()
        for job in jobs:
            try:
                evaluation = await MatchingEngine.evaluate_fit_with_llm(job["raw_text"], user_profile)
            except Exception as e:
                print(f"[Recalculate] Job {job['id']} übersprungen: {e}")
                continue
            cursor.execute("""
                UPDATE jobs
                SET title = ?, fit_score = ?, matching_reasons = ?, parsed_json = ?
                WHERE id = ? AND user_id = ?
            """, (
                evaluation.title if evaluation.title else job["title"],
                evaluation.fit_score,
                json.dumps({"pros": evaluation.pros, "cons": evaluation.cons, "red_flags": evaluation.red_flags}, ensure_ascii=False),
                json.dumps(evaluation.dict(), ensure_ascii=False),
                job["id"],
                user_id,
            ))
        conn.commit()

@app.post("/api/user-profile")
async def save_user_profile(
    profile_req: UserProfileSaveRequest,
    user_id: int = Depends(auth.current_user),
):
    """
    Speichert das Benutzerprofil des Nutzers (U3) und stößt eine Echtzeit-
    Neuberechnung der eigenen Fit-Scores im Hintergrund an.
    """
    with get_db() as conn:
        cursor = conn.cursor()

        # Nur die eigenen Profile löschen (U3) — fremde Profile bleiben unberührt
        cursor.execute("DELETE FROM user_profile WHERE user_id = ?", (user_id,))

        # Serverseitige Längenbegrenzung des Freitexts (U4): hart abschneiden,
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

    # Echtzeit-Neuberechnung der EIGENEN Fit-Scores anstoßen (U3)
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
):
    """
    Nimmt eine neue Fokus-Jobrolle entgegen, aktualisiert das eigene Profil
    und berechnet die Fit-Scores der eigenen Stellen in Echtzeit neu (U3).
    """
    target_role = request.target_role.strip()
    if not target_role:
        raise HTTPException(status_code=400, detail="Die Fokus-Jobrolle darf nicht leer sein.")

    with get_db() as conn:
        cursor = conn.cursor()

        # 1. Update user_profile target_roles (nur eigenes Profil, U3)
        cursor.execute(
            "SELECT id, parsed_json FROM user_profile WHERE user_id = ? ORDER BY id DESC LIMIT 1",
            (user_id,),
        )
        row = cursor.fetchone()

        if row:
            profile_id = row["id"]
            try:
                profile_data = json.loads(row["parsed_json"])
            except Exception:
                profile_data = {}
            profile_data["target_roles"] = [target_role]
            cursor.execute("UPDATE user_profile SET parsed_json = ?, last_updated = CURRENT_TIMESTAMP WHERE id = ? AND user_id = ?", (json.dumps(profile_data, ensure_ascii=False), profile_id, user_id))
        else:
            # Erstelle ein neues abgeleitetes Profil
            from cv_parser import CVParser
            derived = CVParser.generate_derived_profile(target_role, "Düsseldorf", 25)
            cursor.execute("INSERT INTO user_profile (user_id, full_text, parsed_json) VALUES (?, ?, ?)", (user_id, f"Generiertes Profil für Fokus {target_role}", json.dumps(derived.dict(), ensure_ascii=False)))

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
_system_status_cache = {}

async def _run_system_health_check() -> dict:
    """
    Führt eine vollständige Prüfung aller kritischen Dienste durch und gibt
    ein detailliertes Status-Objekt zurück. Wird beim Startup und auf Anfrage ausgeführt.
    """
    import httpx
    status = {
        "gemini_api": {"ok": False, "mode": "regelbasiert", "message": ""},
        "overpass": {"ok": False, "message": ""},
        "telegram": {"ok": False, "message": ""},
        "overall_ok": False
    }

    # --- 1. BEWERTUNG: bewusst regelbasiert, kein Gemini (Entscheidung 12.10.2026) ---
    # Früher wurde hier der GEMINI_API_KEY mit einem echten Aufruf geprüft. Die
    # Bewertung läuft jetzt immer lokal, ein gesetzter Key wird ignoriert.
    status["gemini_api"] = {
        "ok": True,
        "mode": "regelbasiert",
        "message": "ℹ️ Bewertung läuft lokal und regelbasiert. Gemini ist bewusst abgeschaltet, es gehen keine Profildaten an Google."
    }
    print("[System-Check] ℹ️  Bewertung regelbasiert, Gemini bewusst abgeschaltet.")

    # --- 2. OVERPASS SERVER CHECK (erster verfügbarer Server) ---
    overpass_servers = [
        "https://overpass-api.de/api/interpreter",
        "https://overpass.kumi.systems/api/interpreter",
        "https://overpass.private.coffee/api/interpreter",
    ]
    overpass_ok = False
    overpass_ok_server = ""
    async with httpx.AsyncClient(timeout=6) as client:
        for server in overpass_servers:
            try:
                # Minimalst-Query zum Testen der Verbindung
                resp = await client.post(server, data={"data": "[out:json][timeout:5]; node(1); out;"})
                if resp.status_code < 500:
                    overpass_ok = True
                    overpass_ok_server = server
                    break
            except Exception:
                continue

    if overpass_ok:
        status["overpass"] = {
            "ok": True,
            "message": f"✅ OpenStreetMap Overpass-Server erreichbar ({overpass_ok_server.split('/')[2]}). Firmen-Discovery voll funktionsfähig."
        }
        print(f"[System-Check] ✅ Overpass Server erreichbar: {overpass_ok_server}")
    else:
        status["overpass"] = {
            "ok": False,
            "message": "⚠️ Alle Overpass-Server (OpenStreetMap) sind aktuell nicht erreichbar. Das Finden neuer Firmen ist eingeschränkt — es werden stattdessen gecachte Firmen aus der letzten Suche genutzt. Bitte Internetverbindung prüfen."
        }
        print("[System-Check] ⚠️  Alle Overpass-Server nicht erreichbar! Fallback auf DB-Cache aktiv.")

    # --- 3. TELEGRAM CHECK ---
    tg_token = os.environ.get("TELEGRAM_BOT_TOKEN", "").strip()
    tg_chat = os.environ.get("TELEGRAM_CHAT_ID", "").strip()
    if tg_token and tg_chat:
        status["telegram"] = {
            "ok": True,
            "message": "✅ Telegram-Bot konfiguriert. Push-Alerts bei Matches ≥ 80% aktiv."
        }
    else:
        status["telegram"] = {
            "ok": False,
            "message": "ℹ️ Telegram-Bot nicht konfiguriert (optional). Für Push-Benachrichtigungen TELEGRAM_BOT_TOKEN und TELEGRAM_CHAT_ID in backend/.env eintragen."
        }

    # Overall OK nur wenn mindestens Overpass oder DB-Cache vorhanden ist
    status["overall_ok"] = True  # App läuft immer, nur mit unterschiedlicher Qualität
    return status


@app.get("/api/system-status")
async def get_system_status(force_refresh: bool = False):
    """
    Gibt den aktuellen Systemstatus zurück: Bewertungsmodus, Overpass-Server, Telegram.
    Wird vom Frontend beim Start abgerufen um dem User sofort klare Hinweise zu geben.
    Ergebnis wird gecacht — force_refresh=true erzwingt eine neue Prüfung.
    """
    global _system_status_cache
    if not _system_status_cache or force_refresh:
        _system_status_cache = await _run_system_health_check()
    return _system_status_cache


# --- WEBSOCKET ENDPUNKT FÜR LIVE-UPDATES ---

@app.websocket("/api/ws/progress")
async def websocket_progress(websocket: WebSocket):
    """
    Hält eine dauerhafte WebSocket-Verbindung mit dem Frontend aufrecht,
    um Live-Logs und Fortschritte des Suchlaufs zu streamen.

    Authentifiziert beim Handshake über das Session-Cookie (U3, KTD5): das
    Upgrade wird nur akzeptiert, wenn ``jr_session`` zu einer gültigen Session
    auflöst. Unautorisierte Upgrades werden mit Code 1008 (Policy Violation)
    abgewiesen. Server-seitiges Routing pro ``user_id`` ist die neue
    Sicherheitsgrenze — nicht mehr das clientseitige task_id-Filtern.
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
        await task_manager.unregister_websocket(websocket, user_id)
    except Exception as e:
        print(f"[WebSocket Error] {e}")
        await task_manager.unregister_websocket(websocket, user_id)

if __name__ == "__main__":
    uvicorn.run("main:app", host="0.0.0.0", port=8000, reload=True)

