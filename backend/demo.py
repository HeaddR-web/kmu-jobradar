#!/usr/bin/env python3
"""Demo-Modus: startet JobRadar mit erfundenen Firmen und Stellen.

Aufruf:  python3 demo.py            dann http://localhost:8010 öffnen

Legt eine eigene Datenbank unter data/demo.db an und baut sie bei jedem Start neu auf,
die normale Datenbank bleibt unberührt. Firmen, Orte und Anzeigen sind frei erfunden.
Die Passungswerte sind nicht vorgegeben, sondern kommen aus der echten Bewertung.
"""
import asyncio
import json
import os
from pathlib import Path

from fastapi import FastAPI

PORT = 8010
DEMO_DB = Path(__file__).resolve().parent.parent / "data" / "demo.db"
os.environ["JOBRADAR_DB_PATH"] = str(DEMO_DB)  # vor dem database-Import

# Nur für diese lokale Demo, kein echtes Konto
EMAIL, PASSWORT = "demo@example.com", "demo-lokal"

PROFIL = {
    "name": "Demo", "email": EMAIL,
    "skills": ["Python", "n8n", "SQL", "BPMN", "Automatisierung"],
    "profession": "IT Prozessautomatisierung", "target_roles": ["IT Prozessautomatisierung"],
    "locations": ["Musterhausen"], "radius_km": 25, "work_model": "hybrid",
    "languages": ["Deutsch"], "experience_summary": "", "experience_level": "Junior",
    "priorities_text": "", "industry": "",
}

# (Firma, Ort, Titel, Text, Quelle, Gehalt von, bis, Tage alt)
STELLEN = [
    ("Wendelin Haustechnik GmbH", "Musterhausen", "Mitarbeiter Prozessautomatisierung (m/w/d)",
     "Wir digitalisieren Angebote und Einsatzplanung. Du baust Workflows mit n8n und Python, "
     "modellierst Abläufe in BPMN und wertest Daten mit SQL aus. Automatisierung ist bei uns Chefsache. "
     "Software und IT im eigenen Haus, hybrides Arbeiten.", "career_page", 48000, 56000, 1),
    ("Falkenried Maschinenbau KG", "Beispielstadt", "IT-Spezialist Automatisierung (m/w/d)",
     "Du betreust Schnittstellen zwischen ERP und Fertigung, schreibst Skripte in Python, arbeitest mit "
     "SQL-Datenbanken und treibst die Automatisierung voran. IT-Team mit vier Leuten, Software aus eigener Hand.",
     "career_page", 52000, 62000, 2),
    ("Brauhaus Lindenau", "Lindenau", "Digitalisierung und Prozesse (m/w/d)",
     "Bestellungen, Touren und Rechnungen laufen noch per Zettel. Du nimmst Abläufe in BPMN auf und "
     "automatisierst sie mit n8n. IT-Grundwissen genügt, hybrid möglich.", "career_page", None, None, 3),
    ("Stadtwerke Musterhausen", "Musterhausen", "Business Analyst IT (m/w/d)",
     "Anforderungen aufnehmen, Prozesse in BPMN modellieren, Daten mit SQL prüfen. Enge Arbeit mit "
     "Software-Entwicklung und Fachbereichen.", "bundesagentur", 50000, 60000, 4),
    ("Nordhang Logistik GmbH", "Beispielstadt", "Junior Python Entwickler (m/w/d)",
     "Du entwickelst interne Software in Python und SQL für die Tourenplanung. IT-Abteilung mit Mentor.",
     "career_page", 45000, 52000, 6),
    ("Kontor Personal Zeitarbeit GmbH", "Musterhausen", "IT-Support Mitarbeiter (m/w/d)",
     "Für unseren Kunden suchen wir im Rahmen der Arbeitnehmerüberlassung Unterstützung im IT-Support. "
     "SQL-Kenntnisse von Vorteil.", "bundesagentur", None, None, 5),
    ("Möbelhaus Ahorn", "Lindenau", "Sachbearbeiter Auftragsabwicklung (m/w/d)",
     "Du erfasst Aufträge, stimmst Liefertermine ab und pflegst unsere Software.", "bundesagentur", 36000, 40000, 8),
]


async def aufbauen() -> FastAPI:

    import auth
    import main
    from database import get_db_connection
    from migrations import run_migrations

    run_migrations()
    conn = get_db_connection()
    uid = conn.execute("INSERT INTO users (email, password_hash) VALUES (?, ?)",
                       (EMAIL, auth.hash_password(PASSWORT))).lastrowid
    conn.execute("INSERT INTO user_profile (user_id, full_text, parsed_json) VALUES (?, ?, ?)",
                 (uid, "Demo-Profil", json.dumps(PROFIL, ensure_ascii=False)))
    for nr, (firma, ort, titel, text, quelle, von, bis, alt) in enumerate(STELLEN, 1):
        cid = conn.execute("INSERT INTO companies (user_id, name, city) VALUES (?, ?, ?)", (uid, firma, ort)).lastrowid
        conn.execute(
            "INSERT INTO jobs (user_id, company_id, title, raw_text, url, source, salary_min, salary_max, created_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, datetime('now', ?))",
            (uid, cid, titel, f"{titel}\n{text}\nArbeitsort: {ort}", f"https://example.com/stelle-{nr}",
             quelle, von, bis, f"-{alt} days"))
    conn.commit()
    conn.close()
    assert uid is not None  # nach einem INSERT immer gesetzt
    await main.recalculate_all_job_scores(PROFIL, uid)
    return main.app


if __name__ == "__main__":
    import uvicorn

    for rest in ("", "-wal", "-shm"):
        Path(f"{DEMO_DB}{rest}").unlink(missing_ok=True)
    app = asyncio.run(aufbauen())
    print(f"Demo läuft: http://localhost:{PORT}   Anmeldung: {EMAIL} / {PASSWORT}", flush=True)
    uvicorn.run(app, host="127.0.0.1", port=PORT, log_level="warning")
