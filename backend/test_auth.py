"""Tests für die Auth-Schicht (U2): Registrierung, Login, Session, Logout, Rate-Limit.

Läuft gegen eine isolierte Temp-DB — die echte ``backend/jobradar.db`` wird
nie angefasst. Ausführen:  ``python test_auth.py``

Stil bewusst wie ``test_migration.py``: schlichte ``def``-Checks, [OK]/[FAIL],
PASS/FAIL-Zähler, ``raise SystemExit``.
"""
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
    tmpdir = tempfile.mkdtemp(prefix="jobradar_auth_")
    db_path = Path(tmpdir) / "test.db"
    database.DB_PATH = db_path
    os.environ["CREATOR_EMAIL"] = "creator@test.local"
    os.environ["CREATOR_PASSWORD"] = "creator-pw-123"
    # Mehrnutzer-Schema (legt users + via init_db die sessions-Tabelle an).
    import migrations
    migrations.run_migrations()
    return db_path


def run() -> None:
    _setup_temp_db()

    import auth
    auth.reset_rate_limit()

    # --- 1. Direkte Funktionstests (Hashing/Session) ---------------------
    h = auth.hash_password("supersecret1")
    check("password_hash beginnt mit scrypt$", h.startswith("scrypt$"), h[:12])
    check("password_hash ist nicht das Klartext-Passwort", "supersecret1" not in h)
    check("verify_password korrekt", auth.verify_password("supersecret1", h))
    check("verify_password falsch", not auth.verify_password("falsch", h))

    # --- 2. End-to-End über die HTTP-API ---------------------------------
    try:
        from fastapi.testclient import TestClient

        import main
        have_client = True
    except Exception as e:  # pragma: no cover - Fallback wenn TestClient fehlt
        print(f"       (TestClient nicht verfügbar: {e}) — überspringe HTTP-Tests")
        have_client = False

    if have_client:
        with TestClient(main.app) as client:
            # --- Oberfläche: nach einem Update darf keine alte Fassung im Browser hängen ---
            for pfad in ("/", "/static/app.js", "/static/style.css"):
                r = client.get(pfad)
                check(f"{pfad}: Browser fragt bei jedem Laden nach (no-cache)",
                      r.status_code == 200 and r.headers.get("cache-control") == "no-cache",
                      f"status={r.status_code} cache-control={r.headers.get('cache-control')}")
            r = client.get("/static/app.js", headers={"If-None-Match": client.get("/static/app.js").headers["etag"]})
            check("/static/app.js: unverändert -> 304 ohne neuen Download, weiter no-cache",
                  r.status_code == 304 and r.headers.get("cache-control") == "no-cache",
                  f"status={r.status_code} cache-control={r.headers.get('cache-control')}")

            # Registrierung legt Nutzer an
            r = client.post("/api/register", data={"email": "alice@test.local", "password": "alice-pw-123"})
            check("Registrierung -> 200", r.status_code == 200, f"status={r.status_code} body={r.text[:120]}")

            # password_hash in der DB: scrypt$ und nie Klartext
            conn = database.get_db_connection()
            urow = conn.execute("SELECT id, password_hash FROM users WHERE email = ?", ("alice@test.local",)).fetchone()
            conn.close()
            check("Nutzer in DB angelegt", urow is not None)
            ph = urow["password_hash"] if urow else ""
            check("DB-Hash beginnt mit scrypt$", ph.startswith("scrypt$"))
            check("DB-Hash ist kein Klartext-Passwort", "alice-pw-123" not in ph)

            # Doppelte E-Mail abgelehnt
            r = client.post("/api/register", data={"email": "alice@test.local", "password": "alice-pw-123"})
            check("Doppelte E-Mail -> 409", r.status_code == 409, f"status={r.status_code}")

            # Geschützter Endpunkt ohne Session -> 401
            fresh = TestClient(main.app)
            r = fresh.get("/api/me")
            check("/api/me ohne Session -> 401", r.status_code == 401, f"status={r.status_code}")

            # Login mit falschem Passwort -> 401
            r = client.post("/api/login", data={"email": "alice@test.local", "password": "falsch"})
            check("Login falsches Passwort -> 401", r.status_code == 401, f"status={r.status_code}")

            # Login korrekt -> Session-Cookie gesetzt (HttpOnly, SameSite=Strict)
            r = client.post("/api/login", data={"email": "alice@test.local", "password": "alice-pw-123"})
            check("Login korrekt -> 200", r.status_code == 200, f"status={r.status_code}")
            set_cookie = r.headers.get("set-cookie", "")
            check("Set-Cookie enthält jr_session", "jr_session=" in set_cookie, set_cookie[:80])
            check("Set-Cookie HttpOnly", "httponly" in set_cookie.lower())
            check("Set-Cookie SameSite=Strict", "samesite=strict" in set_cookie.lower())
            # COOKIE_SECURE default aus -> kein Secure-Flag in Dev
            check("Set-Cookie ohne Secure (Dev-Default)", "secure" not in set_cookie.lower())

            # Cookie-Token für späteren Direkt-Test merken
            session_token = client.cookies.get("jr_session")
            check("Session-Cookie clientseitig vorhanden", bool(session_token))

            # Mit Session -> /api/me liefert den Nutzer
            r = client.get("/api/me")
            check("/api/me mit Session -> 200", r.status_code == 200, f"status={r.status_code}")
            check("/api/me liefert richtige E-Mail", r.status_code == 200 and r.json().get("email") == "alice@test.local")

            # Session in DB auflösbar
            check("resolve_session -> user_id", auth.resolve_session(session_token) is not None)

            # Logout invalidiert serverseitig
            r = client.post("/api/logout")
            check("Logout -> 200", r.status_code == 200, f"status={r.status_code}")
            # Altes Token ergibt nun 401 (server-seitige Revocation)
            check("Token nach Logout serverseitig ungültig", auth.resolve_session(session_token) is None)
            r2 = fresh  # neuer Client mit dem alten Cookie simulieren
            r2.cookies.set("jr_session", session_token or "x")
            resp = r2.get("/api/me")
            check("Altes Cookie nach Logout -> 401", resp.status_code == 401, f"status={resp.status_code}")

            # --- Rate-Limit: wiederholte fehlgeschlagene Logins gedrosselt ---
            auth.reset_rate_limit()
            limited = False
            saw_401 = False
            for _ in range(15):
                rr = client.post("/api/login", data={"email": "bob@test.local", "password": "x"})
                if rr.status_code == 401:
                    saw_401 = True
                if rr.status_code == 429:
                    limited = True
                    break
            check("Erste Fehlversuche -> 401 (nicht sofort gedrosselt)", saw_401)
            check("Wiederholte Fehl-Logins werden gedrosselt -> 429", limited)

            # --- sec-1: X-Forwarded-For darf ohne TRUSTED_PROXY KEINE frischen
            #            Buckets verschaffen (Limit greift weiter über client.host) ---
            os.environ.pop("TRUSTED_PROXY", None)
            auth.reset_rate_limit()
            xff_limited = False
            for i in range(20):
                rr = client.post(
                    "/api/login",
                    data={"email": "carol@test.local", "password": "x"},
                    # Bei jedem Request eine andere gefälschte IP — ein Angreifer
                    # würde so versuchen, das IP-Rate-Limit zu umgehen.
                    headers={"X-Forwarded-For": f"203.0.113.{i}"},
                )
                if rr.status_code == 429:
                    xff_limited = True
                    break
            check("sec-1: rotierender X-Forwarded-For umgeht das Limit NICHT (-> 429)", xff_limited)

            # --- sec-1: Per-E-Mail-Drossel blockt wiederholte Fehl-Logins für
            #            eine E-Mail auch über wechselnde IPs hinweg ---
            os.environ.pop("TRUSTED_PROXY", None)
            auth.reset_rate_limit()
            email_throttle = auth.check_email_rate_limit("victim@test.local")
            tries = 1 if email_throttle else 0
            blocked_by_email = False
            for _ in range(30):
                if not auth.check_email_rate_limit("victim@test.local"):
                    blocked_by_email = True
                    break
                tries += 1
            check("sec-1: Per-E-Mail-Drossel blockt wiederholte Fehl-Logins (eine E-Mail, viele IPs)",
                  blocked_by_email, detail=f"tries={tries}")
            # Andere E-Mail bleibt unberührt (eigener Bucket)
            check("sec-1: andere E-Mail hat eigenen Bucket (nicht mitgedrosselt)",
                  auth.check_email_rate_limit("other-victim@test.local"))

            # --- sec-2: REGISTRATION_OPEN=false lehnt /api/register ab ---
            auth.reset_rate_limit()
            os.environ["REGISTRATION_OPEN"] = "false"
            try:
                r = client.post(
                    "/api/register",
                    data={"email": "newfriend@test.local", "password": "newfriend-pw-1"},
                )
                check("sec-2: REGISTRATION_OPEN=false lehnt Registrierung ab (-> 403)",
                      r.status_code == 403, f"status={r.status_code}")
            finally:
                os.environ.pop("REGISTRATION_OPEN", None)
            # Mit offener Registrierung (Default) geht es wieder
            auth.reset_rate_limit()
            r = client.post(
                "/api/register",
                data={"email": "newfriend2@test.local", "password": "newfriend-pw-2"},
            )
            check("sec-2: bei offener Registrierung wieder 200", r.status_code == 200, f"status={r.status_code}")

    print(f"\n{PASS} passed, {FAIL} failed")
    raise SystemExit(1 if FAIL else 0)


if __name__ == "__main__":
    run()
