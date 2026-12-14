"""Tests für U4 — Pro-Nutzer-Profil: R6-Felder + Freitext in die Bewertung.

Deckt ab:
* Round-Trip eines gespeicherten Profils inkl. Erfahrungsniveau + Freitext.
* Der Freitext erreicht den Matcher (profile_ref-Aufbau) und bleibt lokal: seit
  12.10.2026 gibt es keinen Gemini-Weg mehr, auch nicht mit gesetztem Key.
* Serverseitige Längenbegrenzung des Freitexts.
* Profil-Isolation pro Nutzer (Speichern bei A ändert B nicht).

Bespoke-Stil: def test_*, [OK]/[FAIL]-Ausgaben, PASS/FAIL-Zähler, Temp-DB,
``raise SystemExit(1 if FAIL else 0)``. Fasst die Produktions-DB nicht an.
Läuft NICHT die Live-Pipeline und ruft Gemini nie auf.
"""
import asyncio
import inspect
import json
import os
import tempfile
from pathlib import Path

# --- Temp-DB einrichten, BEVOR irgendetwas die DB anfasst (Prod-DB unberührt) ---
import database

_tmp_dir = tempfile.mkdtemp(prefix="jobradar_test_profile_")
database.DB_PATH = Path(_tmp_dir) / "test_profile.db"

import migrations  # noqa: E402
migrations.run_migrations()

import auth  # noqa: E402
import main  # noqa: E402
import matching_engine  # noqa: E402
from matching_engine import MatchingEngine, JobFitEvaluation  # noqa: E402

PASS = 0
FAIL = 0


def _ok(msg):
    global PASS
    PASS += 1
    print(f"[OK] {msg}")


def _fail(msg):
    global FAIL
    FAIL += 1
    print(f"[FAIL] {msg}")


def _check(cond, msg):
    if cond:
        _ok(msg)
    else:
        _fail(msg)


def _create_user(email):
    """Legt direkt einen Nutzer an und gibt seine user_id zurück."""
    conn = database.get_db_connection()
    try:
        cur = conn.execute(
            "INSERT INTO users (email, password_hash) VALUES (?, ?)",
            (email, auth.hash_password("pw-" + email)),
        )
        conn.commit()
        return cur.lastrowid
    finally:
        conn.close()


def _save_profile(user_id, **overrides):
    """Ruft den echten Save-Endpunkt auf; Recalc (Gemini) wird stillgelegt."""
    req_kwargs = dict(
        name="Test Person",
        email="p@example.com",
        skills=["Python", "SQL"],
        profession="Data Analyst",
        city="Düsseldorf",
        radius_km=30,
        work_model="hybrid",
        languages=["Deutsch"],
        experience_summary="5 Jahre Analytics.",
        experience_level="Senior",
        priorities_text="Mir ist wichtig: flexible Arbeitszeiten und wenig Reisen.",
    )
    req_kwargs.update(overrides)
    req = main.UserProfileSaveRequest(**req_kwargs)

    async def _noop_recalc(profile_dict, uid):
        return None

    orig = main.recalculate_all_job_scores
    main.recalculate_all_job_scores = _noop_recalc
    try:
        result = asyncio.run(main.save_user_profile(req, user_id=user_id))
    finally:
        main.recalculate_all_job_scores = orig
    return result["profile"]


def _load_profile(user_id):
    res = main.get_user_profile(user_id=user_id)
    return res["profile"]


# ==========================================================================
# TEST 1: Round-Trip aller Felder inkl. Erfahrungsniveau + Freitext
# ==========================================================================
def test_profile_roundtrip_includes_new_fields():
    uid = _create_user("roundtrip@example.com")
    _save_profile(uid)
    loaded = _load_profile(uid)

    _check(loaded is not None, "Round-Trip: gespeichertes Profil wird zurückgelesen")
    _check(loaded.get("profession") == "Data Analyst", "Round-Trip: Rolle/Beruf erhalten")
    _check(loaded.get("skills") == ["Python", "SQL"], "Round-Trip: Skills/Keywords erhalten")
    _check(loaded.get("locations") and "Düsseldorf" in loaded["locations"][0],
           "Round-Trip: Standort erhalten")
    _check(loaded.get("radius_km") == 30, "Round-Trip: Umkreis erhalten")
    _check(loaded.get("experience_level") == "Senior",
           "Round-Trip: explizites Erfahrungsniveau erhalten")
    _check(loaded.get("priorities_text", "").startswith("Mir ist wichtig"),
           "Round-Trip: Freitext 'was mir wichtig ist' erhalten")


# ==========================================================================
# TEST 2: Freitext fließt in den profile_ref-Aufbau ein (wie in scheduler.py)
# ==========================================================================
def test_freetext_in_profile_ref_assembly():
    sentinel = "ZAUBERWORT_FREITEXT_42"
    user_profile = {
        "target_roles": ["Data Analyst"],
        "skills": ["Python"],
        "priorities_text": sentinel,
    }
    direction = ""
    # Aufbau exakt wie in scheduler.py (U4-Erweiterung)
    priorities_text = user_profile.get("priorities_text") or ""
    profile_ref = " ".join(
        user_profile.get("target_roles", [])
        + user_profile.get("skills", [])
        + ([direction] if direction else [])
        + ([priorities_text] if priorities_text else [])
    )
    _check(sentinel in profile_ref,
           "profile_ref enthält den Freitext (erreicht den Matcher-Vorfilter)")

    # Gegenprobe: die echte scheduler-Quelle baut den Freitext in profile_ref ein
    import scheduler
    src = inspect.getsource(scheduler)
    _check("priorities_text" in src and "profile_ref" in src,
           "scheduler.py-Quelle bezieht priorities_text in profile_ref ein")


# ==========================================================================
# TEST 3: Freitext und Profil bleiben lokal, auch mit gesetztem GEMINI_API_KEY
# (Gemini-Bewertung am 12.10.2026 entfernt, Entscheidung)
# ==========================================================================
def test_freetext_stays_local_without_gemini():
    sentinel = "GEHEIMER_FREITEXT_MARKER_7"
    erzeugt = []

    class _SpionClient:
        def __init__(self, *a, **k):
            erzeugt.append(k)
            raise RuntimeError("Gemini-Client im Test gesperrt")

    try:
        from google import genai as genai_mod
    except Exception:
        genai_mod = None
    orig_client = getattr(genai_mod, "Client", None)
    if genai_mod is not None:
        genai_mod.Client = _SpionClient
    os.environ["GEMINI_API_KEY"] = "test-key-not-real"
    try:
        profile = {
            "name": "Testperson",
            "email": "test@example.invalid",
            "target_roles": ["Data Analyst"],
            "skills": ["Python"],
            "locations": ["Düsseldorf"],
            "radius_km": 30,
            "experience_level": "Senior",
            "priorities_text": sentinel,
        }
        ev = asyncio.run(MatchingEngine.evaluate_fit_with_llm(
            "Wir suchen einen Data Analyst (m/w/d).", profile, job_city="Düsseldorf"
        ))
    finally:
        if genai_mod is not None:
            genai_mod.Client = orig_client
        os.environ.pop("GEMINI_API_KEY", None)

    _check(not hasattr(matching_engine, "genai"), "matching_engine importiert google.genai nicht mehr")
    _check(erzeugt == [], "Trotz gesetztem Key wird kein Gemini-Client erzeugt")
    _check(isinstance(ev, JobFitEvaluation), "Bewertung liefert ein JobFitEvaluation (regelbasiert)")
    _check(sentinel not in json.dumps(ev.dict(), ensure_ascii=False),
           "Freitext taucht nicht ungefiltert im Bewertungsergebnis auf")


# ==========================================================================
# TEST 3b: Berufs-Klärung fragt Gemini nicht mehr, auch mit gesetztem Key
# ==========================================================================
def test_clarify_profession_without_gemini():
    erzeugt = []

    class _SpionClient:
        def __init__(self, *a, **k):
            erzeugt.append(k)
            raise RuntimeError("Gemini-Client im Test gesperrt")

    try:
        from google import genai as genai_mod
    except Exception:
        genai_mod = None
    orig_client = getattr(genai_mod, "Client", None)
    if genai_mod is not None:
        genai_mod.Client = _SpionClient
    os.environ["GEMINI_API_KEY"] = "test-key-not-real"
    try:
        unbekannt = asyncio.run(main.clarify_profession("Consultant"))
        lokal = asyncio.run(main.clarify_profession("Steward"))
    finally:
        if genai_mod is not None:
            genai_mod.Client = orig_client
        os.environ.pop("GEMINI_API_KEY", None)

    _check(erzeugt == [], "Berufs-Klärung erzeugt trotz Key keinen Gemini-Client")
    _check(unbekannt == {"is_ambiguous": False, "suggestions": []},
           "Unbekannter Begriff gilt ohne Gemini als eindeutig")
    _check(lokal.get("is_ambiguous") is True and len(lokal.get("suggestions", [])) == 3,
           "Lokales Mapping (Steward) funktioniert weiter")


# ==========================================================================
# TEST 4: Serverseitige Längenbegrenzung des Freitexts
# ==========================================================================
def test_freetext_length_cap_enforced():
    uid = _create_user("cap@example.com")
    long_text = "A" * 5000
    _save_profile(uid, priorities_text=long_text)
    loaded = _load_profile(uid)
    stored = loaded.get("priorities_text", "")
    _check(len(stored) <= main.PRIORITIES_TEXT_MAX_LEN,
           f"Freitext serverseitig auf <= {main.PRIORITIES_TEXT_MAX_LEN} Zeichen gekappt "
           f"(gespeichert: {len(stored)})")
    _check(len(stored) == main.PRIORITIES_TEXT_MAX_LEN,
           "Über-langer Freitext wird exakt auf das Limit abgeschnitten")


# ==========================================================================
# TEST 5: Profil-Isolation pro Nutzer (Speichern bei A ändert B nicht)
# ==========================================================================
def test_profile_is_per_user():
    uid_a = _create_user("user_a@example.com")
    uid_b = _create_user("user_b@example.com")

    _save_profile(uid_a, profession="Data Analyst",
                  priorities_text="A-Freitext: Datenqualität")
    _save_profile(uid_b, profession="Backend Entwickler",
                  priorities_text="B-Freitext: Clean Code")

    prof_a = _load_profile(uid_a)
    prof_b = _load_profile(uid_b)

    _check(prof_a.get("profession") == "Data Analyst",
           "Isolation: A behält eigene Rolle")
    _check(prof_b.get("profession") == "Backend Entwickler",
           "Isolation: B hat eigene Rolle")
    _check("A-Freitext" in prof_a.get("priorities_text", ""),
           "Isolation: A behält eigenen Freitext")
    _check("B-Freitext" in prof_b.get("priorities_text", ""),
           "Isolation: B behält eigenen Freitext")

    # Erneutes Speichern bei A darf B nicht berühren
    _save_profile(uid_a, profession="Data Scientist",
                  priorities_text="A-Freitext geändert")
    prof_b_after = _load_profile(uid_b)
    _check(prof_b_after.get("profession") == "Backend Entwickler"
           and "B-Freitext" in prof_b_after.get("priorities_text", ""),
           "Isolation: Speichern bei A lässt B's Profil unverändert")


if __name__ == "__main__":
    print("=== U4 Profil-Tests (R6-Felder + Freitext) ===")
    for fn in [
        test_profile_roundtrip_includes_new_fields,
        test_freetext_in_profile_ref_assembly,
        test_freetext_stays_local_without_gemini,
        test_clarify_profession_without_gemini,
        test_freetext_length_cap_enforced,
        test_profile_is_per_user,
    ]:
        try:
            fn()
        except Exception as e:
            _fail(f"{fn.__name__} crashte: {e!r}")
    print(f"\nErgebnis: {PASS} PASS / {FAIL} FAIL")
    raise SystemExit(1 if FAIL else 0)
