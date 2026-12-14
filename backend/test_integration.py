import asyncio
import os
import sys
import json
import tempfile
from pathlib import Path

# Pfad importierbar machen
sys.path.append(os.path.dirname(os.path.abspath(__file__)))

import database
# DB auf eine ISOLIERTE temporäre Datei umbiegen, BEVOR irgendeine Verbindung geöffnet wird.
# So fasst dieser Integrationstest die Produktions-DB (backend/jobradar.db) NIE an
# (Vorbild: test_e2e_live.py).
_tmp_db = tempfile.NamedTemporaryFile(suffix=".db", delete=False)
_tmp_db.close()
database.DB_PATH = Path(_tmp_db.name)

from database import get_db
from migrations import run_migrations
from scheduler import task_manager

async def run_end_to_end_integration_test():
    # Windows Terminal UTF-8 Encoding erzwingen
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding='utf-8')
        
    print("=== STARTE END-TO-END INTEGRATIONSTEST ===")
    
    # 1. Datenbank initialisieren
    print(f"[1/4] Bereite isolierte Testdatenbank vor: {database.DB_PATH}")
    # Die Temp-DB ist frisch (NamedTemporaryFile); die Produktions-DB bleibt unberührt.
    # run_migrations() baut das Mehrnutzer-Schema (users, user_id, source) auf.
    run_migrations()
    
    # Kriterien festlegen: Eine sehr fokussierte Suche im nahen Umkreis
    test_criteria = {
        "city": "Düsseldorf",
        "radius_km": 2,  # Sehr kleiner Radius für schnellen Test
        "industry": "IT",
        "profession": "Python",
        "work_model": "onsite"
    }
    
    test_cv_text = """
    Kandidat mit Fokus auf Webentwicklung.
    Skills: Python, JavaScript, HTML, CSS, SQL, Git.
    Wohnort: Düsseldorf.
    """
    
    # 2. Registriere einen Mock-Broadcaster im TaskManager, damit wir Logs auf der Konsole sehen
    # Wir überschreiben temporär die broadcast_status Methode des task_managers für den Test
    original_broadcast = task_manager.broadcast_status
    
    async def mock_broadcast(message):
        step = message.get("step", "")
        progress = message.get("progress", 0)
        msg = message.get("message", "")
        print(f"   [Pipeline Status] {progress}% | Step: {step} | Log: {msg}")
        
    task_manager.broadcast_status = mock_broadcast
    
    # 2b. Mock DiscoveryEngine.search_osm_companies to be resilient against Overpass API network failures
    from discovery_engine import DiscoveryEngine
    original_search_osm = DiscoveryEngine.search_osm_companies
    
    async def mock_search_osm(lat: float, lon: float, radius_km: int, direction: str) -> list:
        try:
            res = await original_search_osm(lat, lon, radius_km, direction)
            if res:
                return res
        except Exception:
            pass
        
        print("   [Offline-Mock] Overpass-Server nicht erreichbar oder unvollständig. Nutze ausfallsichere Testdaten...")
        return [
            {
                "name": "Müller IT-Systeme GmbH",
                "street": "Königsallee 12",
                "city": "Düsseldorf",
                "postcode": "40212",
                "website": "https://mueller-it.de",
                "latitude": 51.2277,
                "longitude": 6.7735
            },
            {
                "name": "Bechtle Holding AG Düsseldorf",
                "street": "Hansaallee 101",
                "city": "Düsseldorf",
                "postcode": "40549",
                "website": "https://bechtle.com",
                "latitude": 51.2285,
                "longitude": 6.7745
            },
            {
                "name": "Google Germany GmbH Düsseldorf",
                "street": "Kaistraße 18",
                "city": "Düsseldorf",
                "postcode": "40221",
                "website": "https://google.com",
                "latitude": 51.2185,
                "longitude": 6.7585
            }
        ]
    
    DiscoveryEngine.search_osm_companies = mock_search_osm
    
    # Mock crawler, portal jobs and domain resolver to make the test fully offline and fast
    import scheduler
    from career_crawler import CareerCrawler
    from urllib.parse import urljoin
    
    original_fetch_portal_jobs = scheduler.fetch_portal_jobs
    original_resolve_domain = scheduler.DomainResolver.resolve_domain
    original_crawl_site = CareerCrawler.crawl_site
    
    async def mock_fetch_portal_jobs(keyword, city, radius_km, max_per_portal=100):
        print("   [Offline-Mock-Portal] Simuliere Portal-Abfrage...")
        return [
            {
                "title": "Python Entwickler (m/w/d)",
                "company_name": "Müller IT-Systeme GmbH",
                "raw_text": "Aufgaben: Backend Services in Python entwickeln. Profil: Python, Django, SQL. Wir bieten: Remote, 30 Tage Urlaub.",
                "url": "https://mueller-it.de/jobs/python-dev",
                "published_date": "2026-06-08T12:00:00Z",
                "salary_min": 60000,
                "salary_max": 80000
            }
        ]
        
    async def mock_fetch_local_inventory(berufsfelder, city, radius_km, per_field=150):
        # U2: berufsfeld-first Primärpfad (Python mappt auf IT-Berufsfelder).
        print(f"   [Offline-Mock-LokalInventar] Simuliere {len(berufsfelder)} Berufsfeld-Abfragen...")
        return [
            {
                "title": "Python Entwickler (m/w/d)",
                "company_name": "Müller IT-Systeme GmbH",
                "raw_text": "Aufgaben: Backend Services in Python entwickeln. Profil: Python, Django, SQL. Wir bieten: Remote, 30 Tage Urlaub.",
                "url": "https://www.arbeitsagentur.de/jobsuche/jobdetail/BA-PY-1",
                "source": "bundesagentur",
                "job_city": city,
                "published_date": "2026-06-08T12:00:00Z",
                "salary_min": 60000, "salary_max": 80000,
            },
            {
                "title": "Softwareentwickler Python (m/w/d)",
                "company_name": "KMS Zeitarbeit GmbH",  # -> is_staffing erwartet
                "raw_text": "Für unseren Kunden suchen wir einen Python-Entwickler. Profil: Python, SQL.",
                "url": "https://www.arbeitsagentur.de/jobsuche/jobdetail/BA-PY-2",
                "source": "bundesagentur",
                "job_city": city,
                "published_date": "2026-06-10T12:00:00Z",
                "salary_min": None, "salary_max": None,
            },
        ]

    async def mock_resolve_domain(name: str) -> str:
        print(f"   [Offline-Mock-Domain] Simuliere Domainauflösung für {name}...")
        if "Müller" in name:
            return "https://mueller-it.de"
        return ""
        
    async def mock_crawl_site(start_url: str, max_depth: int = 5, max_pages: int = 80) -> dict:
        print(f"   [Offline-Mock-Crawler] Simuliere Crawl für {start_url}...")
        if "mueller-it.de" in start_url:
            return {
                start_url: """
                <html><body>
                <h1>Müller IT-Systeme GmbH</h1>
                <p>Wir bieten spannende Aufgaben und suchen Verstärkung.</p>
                <div class="job">
                    <h2>Python Entwickler (m/w/d)</h2>
                    <p>Deine Aufgaben: Entwicklung von Backend-Systemen mit Python und Django.</p>
                    <p>Dein Profil: Erfahrung mit Python, SQL und Git. Teamfähigkeit.</p>
                    <p>Wir bieten: Flexible Arbeitszeiten, Homeoffice-Möglichkeit, 30 Tage Urlaub.</p>
                    <a href="/jobs/python-dev">Details</a>
                </div>
                </body></html>
                """,
                urljoin(start_url, "/jobs/python-dev"): """
                <html><body>
                <h1>Python Entwickler (m/w/d) bei Müller IT-Systeme</h1>
                <p>Aufgaben: Backend Services entwickeln.</p>
                <p>Profil: Python, Django, SQL.</p>
                <p>Wir bieten: Remote, 30 Tage Urlaub.</p>
                </body></html>
                """
            }
        elif "bechtle.com" in start_url:
            return {
                start_url: """
                <html><body>
                <h1>Bechtle Holding AG</h1>
                <p>Jobs bei Bechtle.</p>
                <div class="job">
                    <h2>IT Systemadministrator (m/w/d)</h2>
                    <p>Aufgaben: Betreuung von IT-Systemen und Netzwerken.</p>
                    <p>Profil: Linux, Windows Server, Netzwerk-Kenntnisse.</p>
                    <p>Wir bieten: Weiterbildung, Jobrad, flexible Arbeitszeiten.</p>
                </div>
                </body></html>
                """
            }
        else:
            return {}
            
    async def mock_discover_jobs(start_url: str, max_depth: int = 2, max_pages: int = 30):
        # U7: Die Pipeline ruft discover_jobs (ATS-first) statt crawl_site+segment_html.
        # Liefert direkt [(job_text, job_url)] (gleiche Form wie segment_html).
        print(f"   [Offline-Mock-Discover] Simuliere ATS/Crawl-Discovery für {start_url}...")
        if "mueller-it.de" in start_url:
            return [(
                "Python Entwickler (m/w/d) bei Müller IT-Systeme. "
                "Aufgaben: Backend-Systeme mit Python und Django. "
                "Profil: Python, SQL, Git. Wir bieten: Homeoffice, 30 Tage Urlaub.",
                "https://mueller-it.de/jobs/python-dev",
            )]
        return []

    original_fetch_local_inventory = scheduler.fetch_local_inventory
    scheduler.fetch_portal_jobs = mock_fetch_portal_jobs
    scheduler.fetch_local_inventory = mock_fetch_local_inventory
    scheduler.DomainResolver.resolve_domain = mock_resolve_domain
    CareerCrawler.crawl_site = mock_crawl_site
    CareerCrawler.discover_jobs = mock_discover_jobs

    # 1b. Test-Nutzer + Mock-Profil (mit user_id) anlegen — die Pipeline lädt das Profil pro Nutzer.
    profile_dict = {
        "name": "Test Kandidat",
        "email": "test@example.com",
        "skills": ["Python", "JavaScript", "HTML", "CSS", "SQL", "Git"],
        "target_roles": ["Python"],
        "locations": ["Düsseldorf"],
        "radius_km": 2,
        "work_model": "onsite",
        "languages": ["Deutsch"],
        "experience_summary": "Kandidat mit Fokus auf Webentwicklung."
    }
    with get_db() as conn:
        cursor = conn.cursor()
        cursor.execute(
            "INSERT INTO users (email, password_hash) VALUES (?, ?)",
            ("integration@test.local", "scrypt$placeholder"),
        )
        test_user_id = cursor.lastrowid
        cursor.execute(
            "INSERT INTO user_profile (user_id, full_text, parsed_json) VALUES (?, ?, ?)",
            (test_user_id, test_cv_text, json.dumps(profile_dict, ensure_ascii=False)),
        )
        conn.commit()

    # 3. Pipeline ausführen
    print("[2/4] Starte die asynchrone Deep-Research Pipeline (das kann 1-2 Minuten dauern)...")
    test_task_id = "test-integration-task"
    
    try:
        # Führe die Pipeline direkt aus (pro Nutzer skopiert seit U3)
        await task_manager._run_research_pipeline(test_task_id, test_criteria, test_user_id)
        print("[3/4] Deep-Research Pipeline beendet. Starte DB-Verifikation...")
        
        # 4. Überprüfe die Ergebnisse in der Datenbank
        with get_db() as conn:
            cursor = conn.cursor()
            
            cursor.execute("SELECT COUNT(*) FROM companies")
            company_count = cursor.fetchone()[0]
            
            cursor.execute("SELECT COUNT(*) FROM jobs")
            job_count = cursor.fetchone()[0]
            
            print(f"\n[4/4] INTEGRATIONSTEST-ERGEBNISSE:")
            print(f"   - Gefundene & gespeicherte Firmen in DB: {company_count}")
            print(f"   - Gefundene & analysierte Jobs in DB: {job_count}")
            
            assert company_count > 0, "Es wurden keine Firmen gefunden! Ist das OSM/Overpass-Netzwerk erreichbar?"
            
            # Details ausgeben
            print("\n   --- Gescannte Firmen-Stichprobe (Top 3): ---")
            cursor.execute("SELECT name, domain, city FROM companies LIMIT 3")
            for row in cursor.fetchall():
                print(f"     * {row['name']} | Website: {row['domain']} | Ort: {row['city']}")
                
            print("\n   --- Analysierte Jobs-Stichprobe (Top 3): ---")
            cursor.execute("""
                SELECT j.title, c.name as comp_name, j.fit_score 
                FROM jobs j 
                JOIN companies c ON j.company_id = c.id 
                ORDER BY j.fit_score DESC LIMIT 3
            """)
            rows = cursor.fetchall()
            if not rows:
                print("     * (Keine echten Jobs direkt auf Karriereseiten extrahiert - das ist normal, wenn die lokalen KMUs gerade keine offenen Inserate auf ihren Seiten haben.)")
            for row in rows:
                print(f"     * {row['title']} bei {row['comp_name']} | Fit-Score: {row['fit_score']}%")
                
            print("\n==============================================")
            print("[OK] INTEGRATIONSTEST ERFOLGREICH ABGESCHLOSSEN!")
            print("==============================================")
        
    except AssertionError as e:
        print(f"\n[FAIL] INTEGRATIONS-ASSERTION FEHLGESCHLAGEN: {e}")
        sys.exit(1)
    except Exception as e:
        print(f"\n[FAIL] UNERWARTETER FEHLER BEIM INTEGRATIONSTEST: {e}")
        sys.exit(1)
    finally:
        # Wiederherstellen
        task_manager.broadcast_status = original_broadcast
        DiscoveryEngine.search_osm_companies = original_search_osm
        scheduler.fetch_portal_jobs = original_fetch_portal_jobs
        scheduler.fetch_local_inventory = original_fetch_local_inventory
        scheduler.DomainResolver.resolve_domain = original_resolve_domain
        CareerCrawler.crawl_site = original_crawl_site
        # Isolierte Temp-DB (inkl. WAL/SHM-Beidateien) aufräumen
        for suffix in ("", "-wal", "-shm"):
            try:
                os.remove(str(database.DB_PATH) + suffix)
            except OSError:
                pass

if __name__ == "__main__":
    asyncio.run(run_end_to_end_integration_test())
