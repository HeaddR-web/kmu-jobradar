"""Merken die Tests, wenn jemand einen Schutz ausbaut?

Kopiert das Backend in einen Wegwerf-Ordner, baut dort je Lauf genau einen Fehler
ein und startet den zuständigen Test. Als gefangen zählt nur ein Lauf, in dem ein
Test ein falsches Ergebnis meldet ("[FAIL]"). Ein Absturz allein beweist nichts,
der Fehler könnte dann auch im Einbau selbst liegen.

Aufruf: python3 sabotage.py
"""
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

BACKEND = Path(__file__).resolve().parent
QUALITY, INTEGRATION, SOURCES = "test_quality.py --unit", "test_integration.py", "test_sources.py"
ATS, ISOLATION, AUTH = "test_discovery_ats.py", "test_isolation.py", "test_auth.py"

FEHLER = [
    # (Was kaputt gemacht wird, Datei, Original, Ersatz, zuständiger Test)
    # Netzschutz
    ("versteckte IPv4 in IPv6 gilt als öffentlich", "egress.py",
     "    if embedded is not None:", "    if False:", ATS),
    ("eine öffentliche IP genügt", "egress.py",
     "if not ips or any(not _ip_is_public(ip) for ip in ips):",
     "if not ips or all(not _ip_is_public(ip) for ip in ips):", ATS),
    ("direkt angegebene interne IP wird verbunden", "egress.py",
     "            if not _ip_is_public(host):\n                raise", "            if False:\n                raise", ATS),
    ("jedes Schema erlaubt", "egress.py",
     'if p.scheme.lower() not in ("http", "https"):', "if False:", ATS),
    ("Umleitung auf interne Adresse", "egress.py",
     "            if not is_safe_public_url(target):", "            if False:", ATS),
    ("riesige Antwort wird ganz geladen", "egress.py",
     "if len(body) > MAX_BODY_BYTES:", "if False:", ATS),
    ("softgarden-Dienst gilt als Firma", "ats_router.py",
     "(?!(?:www|app|api|static|dev)\\.)", "", ATS),
    ("Orte der softgarden-Liste fehlen", "ats_router.py",
     'row.select(".location-view-item")', "[]", ATS),
    # Nutzer und Anmeldung
    ("Status fremder Stellen änderbar", "main.py",
     '"UPDATE jobs SET status = ? WHERE id = ? AND user_id = ?",',
     '"UPDATE jobs SET status = ? WHERE id = ? AND ? > 0",', ISOLATION),
    ("Stellenliste zeigt fremde Stellen", "main.py",
     "WHERE j.user_id = ? AND j.fit_score >= ?", "WHERE ? > 0 AND j.fit_score >= ?", ISOLATION),
    ("Fortschritt ohne bekannten Besitzer geht an andere", "scheduler.py",
     '        owner = self.task_owner.get(task_id or "")\n',
     '        owner = next(iter(self.user_websockets), None)\n', ISOLATION),
    ("Sitzungstoken steht im Klartext in der Datenbank", "auth.py",
     "(_hash_token(token), user_id, expires_at.isoformat()),", "(token, user_id, expires_at.isoformat()),", AUTH),
    ("jedes Passwort stimmt", "auth.py",
     "return hmac.compare_digest(dk, expected)", "return True", AUTH),
    # Bestand der Stellen
    ("leerer Lauf löscht den Bestand", "scheduler.py",
     "            if not saved:\n", "            if False:\n", INTEGRATION),
    ("Fehler beim Speichern ohne Zurückrollen", "scheduler.py",
     "                conn.rollback()\n", "                pass\n", INTEGRATION),
    ("Ausfall des Portals löscht den Bestand", "scheduler.py",
     " and not self.portals_failed\n", "\n", INTEGRATION),
    ("Ausfall des Portals bleibt stumm", "scheduler.py",
     "elif self.portals_failed and count > saved:", "elif False:", INTEGRATION),
    ("alle Stellen unter einer Sammelfirma", "scheduler.py",
     'self.user_id, job["company_name"],', 'self.user_id, "Job-Portale",', INTEGRATION),
    ("Fehlertext geht an den Browser", "scheduler.py",
     '"Der Suchlauf ist an einem internen Fehler gescheitert. Einzelheiten stehen im Server-Protokoll."',
     'f"Der Suchlauf ist gescheitert: {e}"', INTEGRATION),
    ("späterer Fund überschreibt die Anschrift", "scheduler.py",
     "        if name in self.companies:\n            return\n", "", INTEGRATION),
    # Kaputte Antworten fremder Dienste
    ("leerer Eintrag beendet die Firmensuche", "discovery_engine.py",
     'element.get("tags") if isinstance(element, dict) else None', 'element.get("tags")', SOURCES),
    ("Datum im Jahr 9999 kostet die Abfrage", "job_portals.py",
     "except (ValueError, OverflowError):", "except ValueError:", SOURCES),
    ("Kennung am Dateianfang macht JSON unlesbar", "egress.py",
     "json.loads(self.content)", "json.loads(self.text)", ATS),
    # Suche
    ("Sonderzeichen erreichen die Abfragesprache", "main.py",
     """" ".join(f'"{w}"' for w in words)""", '" ".join(words)', INTEGRATION),
    ("nur Satzzeichen findet alles", "main.py",
     "if q and q.strip() and not fts_query:", "if False:", INTEGRATION),
    ("Suche nach C++ findet jedes Wort mit c", "main.py",
     '("*" if words[-1][-1].isalnum() else "")', '"*"', INTEGRATION),
    # Titel und Dubletten
    ("Klammern am Titelrand gehen verloren", "job_title.py",
     '.strip(" -*#•")\n    if', '.strip(" -*#•[]()")\n    if', QUALITY),
    ("Überschrift wird zum Titel", "job_title.py", " and not is_section_header(line)):", "):", QUALITY),
    ("Eckdatum wird zum Titel", "job_title.py", "and not _FACT_LINE.match(line) and", "and", QUALITY),
    ("fehlender Titel wird erfunden", "job_portals.py", "or beruf or NO_TITLE", 'or "Stellenangebot"', SOURCES),
    ("unbekannte Firmen gelten als gleich", "matching_engine.py",
     'if not title or cname == UNKNOWN_EMPLOYER or job.get("title") == NO_TITLE:', "if not title:", QUALITY),
]


def main() -> int:
    ueberlebt = 0
    with tempfile.TemporaryDirectory() as ablage:
        kopie = Path(ablage) / "backend"
        # Nur Quelltext und Oberfläche: Datenbank und .env bleiben, wo sie sind.
        kopie.mkdir()
        for quelle in BACKEND.glob("*.py"):
            shutil.copy(quelle, kopie)
        shutil.copytree(BACKEND.parent / "frontend", kopie.parent / "frontend")

        def testen(test: str) -> subprocess.CompletedProcess[str]:
            # -B: ohne Bytecode, sonst könnte ein Lauf den alten Stand einer Datei benutzen.
            return subprocess.run([sys.executable, "-B", *test.split()], cwd=kopie,
                                  capture_output=True, text=True, encoding="utf-8", timeout=180, check=False)

        for test in sorted({fehler[4] for fehler in FEHLER}):
            if testen(test).returncode != 0:
                print(f"ABBRUCH: {test} ist schon ohne Sabotage rot.")
                return 2
        for was, name, original, ersatz, test in FEHLER:
            datei = kopie / name
            heil = datei.read_text(encoding="utf-8")  # vereinheitlicht die Zeilenenden
            if heil.count(original) != 1:
                print(f"ABBRUCH: Stelle für {was!r} nicht genau einmal in {name} gefunden.")
                return 2
            datei.write_text(heil.replace(original, ersatz), encoding="utf-8")
            gefangen = "[FAIL]" in testen(test).stdout
            datei.write_text(heil, encoding="utf-8")
            ueberlebt += not gefangen
            print(f"  {'gefangen ' if gefangen else 'ÜBERLEBT '} {was}", flush=True)
    print(f"Sabotage: {len(FEHLER) - ueberlebt}/{len(FEHLER)} gefangen")
    return 1 if ueberlebt else 0


if __name__ == "__main__":
    sys.exit(main())
