"""Zentrale Konfiguration für JobRadar (U8 — Sicherheits-/Betriebs-Hygiene).

Hintergrund: Env-Vars werden heute in mehreren Backend-Dateien direkt aus
`os.environ` gelesen (auth.py, main.py, job_portals.py, matching_engine.py,
migrations.py, telegram_bot.py). Dieses Modul bündelt das Laden der `.env`-Datei
an einer Stelle und dokumentiert die erwarteten Variablen. Die bestehenden
verteilten `os.environ.get(...)`-Aufrufe bleiben gültig: `load_env()` füllt
`os.environ`, sodass sich an den Lesestellen nichts ändern muss.

WICHTIG (Geheimnis-Rotation vor Deploy auf einen geteilten Server):
Der in der Git-Historie eingecheckte GEMINI_API_KEY (und ggf. weitere Credentials
in backend/.env) gilt als kompromittiert. Vor dem ersten Deploy auf einen
geteilten/öffentlichen Server MUSS der Betreiber diese Keys rotieren — das ist
eine manuelle Betreiber-Aktion, die nicht automatisiert werden kann.
"""
import os
from pathlib import Path

# Pfad zur lokalen .env (liegt neben diesem Modul, NICHT im Git-Tracking — siehe .gitignore)
ENV_PATH = Path(__file__).parent / ".env"


def load_env() -> bool:
    """Lädt backend/.env in os.environ (idempotent, überschreibt bestehende Werte).

    Konvention: Eine Zeile pro `KEY=VALUE`, `#`-Kommentare und leere Zeilen werden
    ignoriert, optionale umschließende Quotes werden entfernt. Existiert keine .env,
    wird still nichts geladen (Werte kommen dann aus der echten Umgebung).
    """
    if not ENV_PATH.exists():
        return False
    with open(ENV_PATH, "r", encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if line and not line.startswith("#") and "=" in line:
                key, val = line.split("=", 1)
                os.environ[key.strip()] = val.strip().strip('"').strip("'")
    return True


# Erwartete Umgebungsvariablen (Dokumentation der Konvention):
#   GEMINI_API_KEY    — wird seit 12.10.2026 NICHT mehr gelesen (Gemini-Bewertung entfernt,
#                       Bewertung läuft nur noch regelbasiert). Kann aus der .env raus.
#   ALLOWED_ORIGINS   — komma-separierte CORS-Origin-Liste (main.py); Default: localhost-Dev
#   COOKIE_SECURE     — "1"/"true" setzt das Secure-Flag auf Session-Cookies (auth.py)
#   AUTOPILOT_ENABLED — "1"/"true" aktiviert den (single-profile) Autopilot beim Start (main.py)
#   CREATOR_EMAIL     — E-Mail des Ersteller-Accounts für die Migration (migrations.py)
#   CREATOR_PASSWORD  — Passwort des Ersteller-Accounts für die Migration (migrations.py)
#   REGISTRATION_OPEN — "false" lehnt ALLE neuen /api/register-Anfragen ab (main.py);
#                       Default "true" (offen). Nach Onboarding schließen, um die
#                       User-Enumeration über /api/register zu beenden (sec-2).
#   TRUSTED_PROXY     — "1"/"true" nur setzen, wenn ein vertrauenswürdiger Reverse-
#                       Proxy davorsteht: dann wird X-Forwarded-For (rechtester Wert)
#                       fürs Rate-Limit genutzt, sonst request.client.host (sec-1).
#   JOBRADAR_DB_PATH  — optionaler Pfad zur SQLite-DB (database.py). Default:
#                       backend/jobradar.db. Für einen sauberen, von Code/Website
#                       getrennten Datenort z.B. auf einen dedizierten data/-Ordner
#                       (oder einen Pfad außerhalb des Repos) setzen.


def allowed_origins() -> list:
    """Liefert die für CORS erlaubten Origins als Liste.

    Quelle: Env-Var ALLOWED_ORIGINS (komma-separiert). Default ist eine schlanke
    lokale Dev-Liste. Auf einem geteilten Server hier die echten Frontend-Origins
    setzen — `["*"]` ist mit `allow_credentials=True` ungültig und unsicher.
    """
    raw = os.environ.get(
        "ALLOWED_ORIGINS",
        "http://localhost:8000,http://127.0.0.1:8000",
    )
    return [o.strip() for o in raw.split(",") if o.strip()]
