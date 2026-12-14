"""Passwort-Hashing und -Verifikation.

Nutzt ``hashlib.scrypt`` aus der Standardbibliothek — ein adaptiver, gesalzener
KDF (RFC 7914). Bewusst keine externe Abhängigkeit: passlib/bcrypt sind unter
Python 3.14 fragil; scrypt ist stdlib und erfüllt die Sicherheitsanforderung
(gesalzen, speicher-hart, kein simples SHA).

Dieses Modul liefert die Hash-Primitive (seit U1) und die komplette
Auth-Schicht aus U2: Registrierung, Login, server-seitige Sessions mit echter
Revocation, das ``current_user``-Dependency und ein einfaches IP-Rate-Limit.

Session-Modell (U2, KTD1): Beim Login wird ein opakes Zufallstoken
(``secrets.token_urlsafe``) erzeugt. In der DB liegt nur sein SHA-256-Hash
(Tabelle ``sessions``); das Klartext-Token lebt ausschließlich im HttpOnly-Cookie.
``current_user`` löst Cookie -> Session -> ``user_id`` auf und weist widerrufene
oder abgelaufene Sessions ab. Logout setzt ``revoked_at`` -> sofortige Invalidierung.

Hash-Format:  ``scrypt$<n>$<r>$<p>$<salt_hex>$<hash_hex>``
"""
import hashlib
import hmac
import os
import secrets
import time
from datetime import datetime, timedelta, timezone

from fastapi import Cookie, HTTPException, Response

from database import get_db_connection

# scrypt-Parameter (RFC 7914). N muss eine Zweierpotenz sein.
_SCRYPT_N = 2 ** 14  # 16384 — interaktiver Default, ~16 MB Speicher
_SCRYPT_R = 8
_SCRYPT_P = 1
_SALT_BYTES = 16
_DKLEN = 32
# Großzügiges Speicherlimit, damit OpenSSL die obigen Parameter sicher akzeptiert.
_MAXMEM = 64 * 1024 * 1024


def hash_password(password: str) -> str:
    """Erzeugt einen gesalzenen scrypt-Hash für ein Passwort."""
    if not isinstance(password, str) or not password:
        raise ValueError("password must be a non-empty string")
    salt = os.urandom(_SALT_BYTES)
    dk = hashlib.scrypt(
        password.encode("utf-8"),
        salt=salt,
        n=_SCRYPT_N,
        r=_SCRYPT_R,
        p=_SCRYPT_P,
        dklen=_DKLEN,
        maxmem=_MAXMEM,
    )
    return f"scrypt${_SCRYPT_N}${_SCRYPT_R}${_SCRYPT_P}${salt.hex()}${dk.hex()}"


def verify_password(password: str, stored: str) -> bool:
    """Prüft ein Passwort timing-sicher gegen einen gespeicherten scrypt-Hash."""
    if not isinstance(password, str) or not isinstance(stored, str):
        return False
    try:
        scheme, n_s, r_s, p_s, salt_hex, hash_hex = stored.split("$")
        if scheme != "scrypt":
            return False
        n, r, p = int(n_s), int(r_s), int(p_s)
        salt = bytes.fromhex(salt_hex)
        expected = bytes.fromhex(hash_hex)
    except (ValueError, AttributeError):
        return False
    dk = hashlib.scrypt(
        password.encode("utf-8"),
        salt=salt,
        n=n,
        r=r,
        p=p,
        dklen=len(expected),
        maxmem=_MAXMEM,
    )
    return hmac.compare_digest(dk, expected)


# ==========================================================================
# SESSIONS (U2): opakes Token im HttpOnly-Cookie, Hash + Revocation in der DB
# ==========================================================================

SESSION_COOKIE_NAME = "jr_session"
_SESSION_TTL = timedelta(days=7)  # Ablauf; Logout invalidiert sofort via revoked_at

# Gültiger Dummy-Hash für Logins mit unbekannter E-Mail: so läuft die teure
# scrypt-Berechnung trotzdem (gleiche Latenz) -> dämpft User-Enumeration.
DUMMY_PASSWORD_HASH = hash_password("jobradar-dummy-password-do-not-use")


def _hash_token(token: str) -> str:
    """SHA-256 des opaken Session-Tokens (nur der Hash wird gespeichert)."""
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def create_session(user_id: int) -> str:
    """Legt eine neue Session an und gibt das opake Klartext-Token zurück.

    Nur der Hash landet in der DB; das zurückgegebene Token gehört ins Cookie.
    """
    token = secrets.token_urlsafe(32)
    expires_at = datetime.now(timezone.utc) + _SESSION_TTL
    conn = get_db_connection()
    try:
        conn.execute(
            "INSERT INTO sessions (token_hash, user_id, expires_at) VALUES (?, ?, ?)",
            (_hash_token(token), user_id, expires_at.isoformat()),
        )
        conn.commit()
    finally:
        conn.close()
    return token


def revoke_session(token: str) -> None:
    """Invalidiert die Session zum gegebenen Token serverseitig (Logout)."""
    if not token:
        return
    conn = get_db_connection()
    try:
        conn.execute(
            "UPDATE sessions SET revoked_at = ? WHERE token_hash = ? AND revoked_at IS NULL",
            (datetime.now(timezone.utc).isoformat(), _hash_token(token)),
        )
        conn.commit()
    finally:
        conn.close()


def resolve_session(token: str | None) -> int | None:
    """Löst ein Token zur ``user_id`` auf oder gibt ``None`` zurück.

    Weist widerrufene (``revoked_at``) und abgelaufene (``expires_at``) Sessions ab.
    """
    if not token:
        return None
    conn = get_db_connection()
    try:
        row = conn.execute(
            "SELECT user_id, revoked_at, expires_at FROM sessions WHERE token_hash = ?",
            (_hash_token(token),),
        ).fetchone()
    finally:
        conn.close()
    if row is None:
        return None
    revoked_at = row["revoked_at"] if hasattr(row, "keys") else row[1]
    expires_at = row["expires_at"] if hasattr(row, "keys") else row[2]
    user_id = row["user_id"] if hasattr(row, "keys") else row[0]
    if revoked_at is not None:
        return None
    try:
        exp = datetime.fromisoformat(expires_at)
        if exp.tzinfo is None:
            exp = exp.replace(tzinfo=timezone.utc)
        if exp <= datetime.now(timezone.utc):
            return None
    except (ValueError, TypeError):
        return None
    return user_id


def set_session_cookie(response: Response, token: str) -> None:
    """Setzt das Session-Cookie mit HttpOnly / SameSite=Strict / optional Secure.

    ``Secure`` wird über ``COOKIE_SECURE`` gesteuert (Default aus, damit localhost
    ohne HTTPS funktioniert). ``SameSite=Strict`` ist der CSRF-Basisschutz.
    """
    secure = os.environ.get("COOKIE_SECURE", "").lower() in ("1", "true", "yes")
    response.set_cookie(
        key=SESSION_COOKIE_NAME,
        value=token,
        httponly=True,
        samesite="strict",
        secure=secure,
        max_age=int(_SESSION_TTL.total_seconds()),
        path="/",
    )


def clear_session_cookie(response: Response) -> None:
    """Entfernt das Session-Cookie clientseitig (Logout)."""
    response.delete_cookie(key=SESSION_COOKIE_NAME, path="/")


# ==========================================================================
# RATE-LIMITING (U2): einfacher in-memory IP-Zähler, keine neue Abhängigkeit
# ==========================================================================

_RATE_LIMIT_MAX = 10           # Versuche pro Fenster
_RATE_LIMIT_WINDOW = 60.0      # Fenster in Sekunden
# Map: (ip, bucket) -> Liste von Zeitstempeln innerhalb des Fensters.
_rate_state: dict[tuple[str, str], list[float]] = {}


def check_rate_limit(ip: str, bucket: str) -> bool:
    """True, wenn der Versuch erlaubt ist; False, wenn das IP-Limit erreicht ist.

    Bewusst prozess-lokal und ohne externe Abhängigkeit — ausreichend für den
    selbst gehosteten Freundeskreis. Jeder erlaubte Aufruf zählt mit.
    """
    now = time.monotonic()
    key = (ip or "unknown", bucket)
    hits = [t for t in _rate_state.get(key, []) if now - t < _RATE_LIMIT_WINDOW]
    if len(hits) >= _RATE_LIMIT_MAX:
        _rate_state[key] = hits
        return False
    hits.append(now)
    _rate_state[key] = hits
    return True


def check_email_rate_limit(email: str) -> bool:
    """Per-Account-Drossel für Logins (sec-1).

    Zusätzlich zum IP-Bucket wird der normalisierte E-Mail-Wert gedrosselt. So
    kann eine Header-/IP-Rotation (mehrere Quell-IPs) das Limit auf EINEM Konto
    nicht vollständig umgehen — wiederholte Fehlversuche gegen dieselbe E-Mail
    laufen über IPs hinweg in denselben Bucket ``login:email:<email>``.

    Bewusst dieselbe prozess-lokale Zähllogik wie ``check_rate_limit`` — der
    Bucket-Schlüssel selbst trägt die E-Mail, daher genügt ein fester IP-Platzhalter.
    """
    norm = (email or "").strip().lower()
    return check_rate_limit("login:email", f"email:{norm}")


def reset_rate_limit() -> None:
    """Setzt den Rate-Limit-Zustand zurück (für Tests)."""
    _rate_state.clear()


# ==========================================================================
# FASTAPI-DEPENDENCY (U2): liefert die user_id oder wirft 401
# ==========================================================================

def current_user(jr_session: str | None = Cookie(default=None)) -> int:
    """FastAPI-Dependency: gibt die ``user_id`` der aktiven Session zurück.

    Geschützte Endpunkte hängen daran. Ohne gültige (nicht widerrufene,
    nicht abgelaufene) Session -> HTTP 401.
    """
    user_id = resolve_session(jr_session)
    if user_id is None:
        raise HTTPException(status_code=401, detail="Nicht authentifiziert.")
    return user_id
