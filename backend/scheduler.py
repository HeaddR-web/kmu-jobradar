# ==========================================================================
# SYSTEM IMPORTS (PEP 8 COMPLIANT)
# ==========================================================================
import asyncio
import json
import re
import uuid
from typing import Dict, List, Set

# ==========================================================================
# THIRD-PARTY IMPORTS
# ==========================================================================
from fastapi import WebSocket

# ==========================================================================
# LOCAL APPLICATION IMPORTS
# ==========================================================================
from database import get_db_connection
from discovery_engine import DiscoveryEngine
from domain_resolver import DomainResolver
from career_crawler import CareerCrawler
from dom_segmenter import DOMSegmenter
from matching_engine import MatchingEngine, parse_locations
from job_portals import fetch_portal_jobs, fetch_local_inventory, extract_unique_companies, resolve_live_url
from berufsfeld_map import map_profession_to_berufsfelder
from matching_engine import JobThesaurus, is_staffing_agency, is_aggregator_url
from pipeline_validator import run_post_pipeline_validation
from url_safety import is_safe_http_url


# Mindest-Fit-Score zum Speichern. Gemini vergibt laut Rubrik <20 für branchenfremde
# Stellen und 0 für Nicht-Jobs (Impressum, AGB etc.) — die landen nicht im Dashboard.
MIN_SAVE_SCORE = 20

# Hartes Wall-Clock-Budget pro Firmen-Crawl (rel: Hänger-Schutz). Eine einzelne zähe
# Karriereseite kann sonst bis zu max_pages × REQUEST_TIMEOUT (≈30×8s=4min) dauern und
# blockiert via asyncio.gather den GESAMTEN Lauf. Mit wait_for wird eine Firma, die ihr
# Budget reißt, abgebrochen (liefert []) — der Rest läuft weiter. Da alle Firmen parallel
# unter der Semaphore crawlen, deckelt das die ganze Crawl-Phase grob auf dieses Budget.
COMPANY_CRAWL_BUDGET_S = 45

# Gesamt-Budget für die Job-Portal-Abfragen (Bundesagentur). Auch dieser gather war
# ungebremst — eine hängende Portal-API darf den Lauf nicht einfrieren.
PORTAL_FETCH_BUDGET_S = 60

# Obergrenze für die teure KI-Fit-Bewertung pro Lauf (U3/KTD2). Das Kandidaten-Set
# wird per Cosine vor-gerankt; nur die Top-N gehen in evaluate_fit_with_llm. Bei
# berufsfeld-engem Pool meist ein No-op (Pool <= Deckel); greift als Sicherheitsventil
# bei großem Pool. Tunbar.
PRERANK_TOP_N = 120

# Obergrenze für die best-effort-Karriereseiten-Anreicherung der BA-Arbeitgeber im
# SCHNELLEN On-Demand-Pfad (perf): das berufsfeld-first-Inventar liefert hunderte
# Arbeitgeber — alle ihre Karriereseiten synchron zu crawlen würde den Sofortlauf auf
# Minuten aufblähen. Tiefe Abdeckung über das ganze Set gehört in den Radar-Folge-Plan.
CAREER_ENRICH_MAX = 15

# Direktlink-Upgrade (Ziel: „direkt beim Job landen" ohne 404): vor dem Speichern wird
# für die zu speichernden BA-Jobs der externe Direktlink kurz geprüft; lebt er, ersetzt
# er die BA-Detailseite, sonst bleibt es fail-safe bei der stabilen BA-Seite. Nur die
# (kleine) SAVE-Menge wird geprüft, nebenläufig gedeckelt.
URL_VERIFY_CONCURRENCY = 12
URL_VERIFY_TIMEOUT_S = 4.0

# U4/KTD4: Zeitarbeit-Erkennung lebt in matching_engine.is_staffing_agency (read-time-
# fähig, von scheduler-Persistenz UND main.get_jobs genutzt → kein Schreibpfad verliert
# das Flag). Hier nur importiert (siehe oben).

# U5: Telegram-Alerts sind im Mehrnutzer-Betrieb stillgelegt (eine globale Chat-ID
# würde alle Nutzer benachrichtigen). Default AUS; Pro-Nutzer-Benachrichtigung folgt
# im Radar-Plan als E-Mail. telegram_bot.py bleibt im Repo, aber ungenutzt.
TELEGRAM_ALERTS_ENABLED = False

# Branchenfremde / Nicht-Arbeitgeber-Begriffe: Firmen deren Name eines dieser Wörter
# enthält werden vom Crawl ausgeschlossen (Restaurants, Hotels, Praxen, Vereine etc.).
BAD_COMPANY_KEYWORDS = [
    "fenster", "reit", "landtechnik", "schule", "kita", "kindergarten", "arzt",
    "praxis", "kanzlei", "steuer", "hotel", "restaurant", "cafe", "shop", "friseur",
    "salon", "autohaus", "kfz", "werkstatt", "pflege", "apotheke", "verein", "kirche",
    "pfarrei", "bestattung",
]


def _build_profession_keywords(profession: str) -> set:
    """Extrahiert Suchkeywords aus einem Berufsbezeichner via Thesaurus."""
    if not profession.strip():
        return set()
    stopwords = {"und", "oder", "für", "der", "die", "das", "mit", "von", "auf", "ein", "eine", "m/w/d", "gn", "w/m/d", "gmbh"}
    keywords: set = set()
    for syn in JobThesaurus.get_synonyms(profession):
        for w in re.split(r'\W+', syn):
            if w and len(w) > 2 and w not in stopwords:
                keywords.add(w.lower())
    return keywords


def _build_core_keywords(profession: str) -> set:
    """Extrahiert nur die Kernwörter des Suchbegriffs (ohne Thesaurus-Expansion).
    Diese müssen ALLE im Jobtext vorkommen — verhindert Fuzzy-Treffer."""
    if not profession.strip():
        return set()
    stopwords = {"und", "oder", "für", "der", "die", "das", "mit", "von", "auf", "ein", "eine", "m/w/d", "gn", "w/m/d"}
    return {w.lower() for w in re.split(r'\W+', profession) if w and len(w) > 2 and w.lower() not in stopwords}


def _build_portal_keywords(profession: str, max_total: int = 6) -> List[str]:
    """Baut für die Portal-Abfragen den Hauptbegriff + einige Synonyme.
    Anders als JobThesaurus.get_synonyms matcht dies auch Teilwörter in Komposita
    (z.B. 'Softwareentwickler' -> developer/programmierer), damit auch zusammengesetzte
    Berufe Synonym-Coverage bekommen. Mehr Begriffe = mehr Treffer aus BA/Adzuna."""
    base = profession.strip()
    if not base:
        return [base]
    term = base.lower()
    keywords = [base]
    seen = {term}

    candidates = set(JobThesaurus.get_synonyms(base))
    for group in JobThesaurus.SYNONYM_GROUPS:
        # Teilwort-Match nur mit Wörtern >=4 Zeichen (verhindert 'it'/'hr'-Fehltreffer)
        if any(len(w) >= 4 and w in term for w in group):
            candidates.update(group)

    # Synonyme mit 5–24 Zeichen zulassen: deckt auch mehrwortige Rollentitel ab
    # (z.B. "requirements engineer", "business intelligence"), die empirisch echte
    # BA-Treffer liefern, wo der Roh-Begriff 0 ergibt. Untergrenze 5 hält zu
    # generische Kürzel ('it'/'hr') draußen; längere zuerst = gezielter.
    for syn in sorted(candidates, key=lambda s: (-len(s), s)):
        if not (5 <= len(syn) <= 24) or syn in seen or syn in term:
            continue
        keywords.append(syn)
        seen.add(syn)
        if len(keywords) >= max_total:
            break
    return keywords


# U6/R11: Wie oft die WAL-Verbindung beim inkrementellen Streaming committet wird.
# Jeder gespeicherte Job emittiert SOFORT ein `job_scored`-Event (Treffer erscheinen
# früh im Dashboard), aber ein commit-pro-Job würde fsync + FTS-Trigger pathologisch
# vervielfachen. Daher: ein commit alle N Jobs (und ein finaler commit am Schleifenende).
# 10 ist ein bewusster Kompromiss — klein genug, dass ein Absturz wenig verliert,
# groß genug, dass der I/O-Overhead je gestreamtem Treffer vernachlässigbar bleibt.
JOB_SAVE_COMMIT_BATCH = 10


async def _resolve_direct_urls(jobs: List[Dict]) -> None:
    """Direktlink-Upgrade für BA-Jobs (Ziel: direkt beim Arbeitgeber landen).

    Für jeden Job, dessen aktueller Link die BA-Detailseite ist, aber ein externer
    Direktlink (kein Aggregator) vorliegt, wird dieser kurz geprüft. Lebt er, ersetzt
    er die BA-Seite (Upgrade auf Direktlink); ist er tot/unerreichbar, bleibt es bei
    der stabilen BA-Seite — so wird NIE ein 404 verlinkt. Nur die übergebene (kleine)
    SAVE-Menge wird geprüft; nebenläufig per Semaphore gedeckelt. Gecrawlte
    Karriereseiten-Jobs (ohne ba_url) bleiben unberührt.
    """
    targets = [
        j for j in jobs
        if (j.get("externe_url") and j.get("ba_url")
            and j.get("url") == j.get("ba_url")
            and not is_aggregator_url(j["externe_url"]))
    ]
    if not targets:
        return
    sem = asyncio.Semaphore(URL_VERIFY_CONCURRENCY)

    async def _upgrade(job: Dict) -> None:
        async with sem:
            final = await resolve_live_url(job["externe_url"], URL_VERIFY_TIMEOUT_S)
            if final:
                job["url"] = final  # bestätigt lebend → finale, bereinigte Bewerbungs-URL

    await asyncio.gather(*[_upgrade(j) for j in targets], return_exceptions=True)


def _persist_and_emit_job(cursor, job: Dict, evaluation, user_id: int) -> Dict:
    """Speichert EINEN bewerteten Job inkrementell (U6) und baut das Event-Payload.

    Schreibt die Zeile über denselben Cursor wie der aufrufende Lauf (das Commit
    übernimmt der Aufruf gebündelt, siehe ``JOB_SAVE_COMMIT_BATCH``). Gibt das
    ``job_scored``-Payload mit genau den Feldern zurück, die das Dashboard zum
    Anhängen einer Job-Karte braucht — der Aufrufer hängt nur ``task_id`` an und
    routet über ``broadcast_status`` an den Eigentümer-Socket.

    Wirft KEINE DB-Exceptions weiter: der Aufrufer behandelt Fehler (ein einzelner
    Speicherfehler darf den Streaming-Lauf nicht abbrechen).
    """
    # U4: Vermittler-Flag fürs Live-Stream-Badge. get_jobs leitet es zur Lesezeit erneut
    # aus company_name/raw_text ab (write-path-fest) — daher hier NICHT in parsed_json
    # persistiert (sonst würde recalculate_all_job_scores es überschreiben).
    is_staffing = is_staffing_agency(job.get("company_name") or "", job.get("raw_text") or "")

    # t-122: letzte Schranke vor der DB. Eine javascript:/data:-URL würde im
    # Dashboard per window.open ausgeführt. Der Aufrufer fängt den Fehler und loggt.
    if not is_safe_http_url(job.get("url")):
        raise ValueError(f"unsichere Job-URL verworfen: {str(job.get('url'))[:80]!r}")

    # Konflikt-Ziel ist (user_id, url) gemäß Composite-UNIQUE (U3) —
    # ein zweiter Scan desselben Nutzers + URL aktualisiert die Zeile.
    cursor.execute("""
        INSERT INTO jobs (user_id, company_id, title, raw_text, parsed_json, fit_score, matching_reasons, url, status, published_date, expires_at, salary_min, salary_max, source_count, source)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'new', ?, ?, ?, ?, ?, ?)
        ON CONFLICT(user_id, url) DO UPDATE SET
            title = excluded.title,
            fit_score = excluded.fit_score,
            matching_reasons = excluded.matching_reasons,
            parsed_json = excluded.parsed_json,
            published_date = excluded.published_date,
            expires_at = excluded.expires_at,
            salary_min = excluded.salary_min,
            salary_max = excluded.salary_max,
            source_count = MAX(source_count, excluded.source_count),
            source = excluded.source
    """, (
        user_id,
        job["company_id"],
        evaluation.title if evaluation.title else job["title"],
        job["raw_text"],
        json.dumps(evaluation.dict(), ensure_ascii=False),
        evaluation.fit_score,
        json.dumps({"pros": evaluation.pros, "cons": evaluation.cons, "red_flags": evaluation.red_flags}, ensure_ascii=False),
        job["url"],
        job.get("published_date") or "",
        job.get("expires_at") or "",
        job.get("salary_min"),
        job.get("salary_max"),
        job.get("source_count", 1),
        # U5/R5: Herkunft persistieren (career_page | bundesagentur)
        job.get("source") or "career_page",
    ))

    # Firmenname für die Karte nachschlagen (gleiche Connection/Nutzer).
    company_name = job.get("company_name") or ""
    if not company_name and job.get("company_id"):
        try:
            cursor.execute("SELECT name FROM companies WHERE id = ?", (job["company_id"],))
            crow = cursor.fetchone()
            if crow:
                company_name = crow[0]
        except Exception:
            pass

    # fe-3: Die persistierte Zeilen-ID nachschlagen und ins Payload aufnehmen.
    # Ohne sie hat das Frontend id:null und Pro-Zeilen-Aktionen (Status setzen,
    # Ablehnen etc.) treffen die falsche/keine Zeile. Eindeutig über
    # (user_id, url) gemäß Composite-UNIQUE (U3).
    persisted_id = None
    try:
        cursor.execute(
            "SELECT id FROM jobs WHERE user_id = ? AND url = ?",
            (user_id, job["url"]),
        )
        idrow = cursor.fetchone()
        if idrow:
            persisted_id = idrow[0]
    except Exception:
        pass

    # Display-Felder fürs Anhängen einer Job-Karte im Frontend (U6). Bewusst
    # leichtgewichtig — der `completed`-Handler lädt am Ende noch einmal voll
    # nach (Sortierung/Dedupe/Freshness).
    return {
        "type": "job_scored",
        "job": {
            "id": persisted_id,
            "url": job["url"],
            "title": evaluation.title if evaluation.title else job["title"],
            "company_name": company_name,
            "company_id": job.get("company_id"),
            "fit_score": evaluation.fit_score,
            "source": job.get("source") or "career_page",
            "is_staffing": is_staffing,
            "salary_min": job.get("salary_min"),
            "salary_max": job.get("salary_max"),
            "status": "new",
        },
    }


class TaskManager:
    def __init__(self):
        self.active_tasks: Dict[str, asyncio.Task] = {}
        # Mehrnutzer-Isolation (U3): Sockets pro user_id statt einer flachen Liste,
        # damit Fortschritts-Events nur den Eigentümer erreichen. task_id -> user_id
        # bildet einen laufenden Task auf seinen Eigentümer ab (für broadcast_status).
        self.user_websockets: Dict[int, Set[WebSocket]] = {}
        self.task_owner: Dict[str, int] = {}

    async def register_websocket(self, websocket: WebSocket, user_id: int):
        """Registriert eine neue, bereits authentifizierte WebSocket-Verbindung.

        Das ``accept()`` passiert im Endpunkt nach erfolgreicher Session-Prüfung;
        hier wird die Verbindung nur dem Eigentümer zugeordnet.
        """
        self.user_websockets.setdefault(user_id, set()).add(websocket)
        print(f"[WebSocket] Client verbunden (user={user_id}, "
              f"{len(self.user_websockets.get(user_id, []))} für diesen Nutzer)")

    async def unregister_websocket(self, websocket: WebSocket, user_id: int):
        """Entfernt eine geschlossene WebSocket-Verbindung des Nutzers."""
        sockets = self.user_websockets.get(user_id)
        if sockets and websocket in sockets:
            sockets.discard(websocket)
            if not sockets:
                del self.user_websockets[user_id]
            print(f"[WebSocket] Client getrennt (user={user_id})")

    async def broadcast_status(self, message: Dict):
        """Sendet Fortschrittsberichte NUR an die Sockets des Task-Eigentümers.

        Der Eigentümer wird über ``task_id`` aufgelöst — clientseitiges
        ``task_id``-Filtern ist nicht mehr die Sicherheitsgrenze (U3, KTD5).
        """
        task_id = message.get("task_id")
        owner = self.task_owner.get(task_id)
        if owner is None:
            return  # kein bekannter Eigentümer -> nichts senden (kein Leck)
        sockets = self.user_websockets.get(owner)
        if not sockets:
            return
        for ws in list(sockets):
            try:
                await ws.send_json(message)
            except Exception:
                sockets.discard(ws)

    def start_deep_research(self, criteria: Dict, user_id: int) -> str:
        """
        Startet die Tiefenrecherche in einem asynchronen Hintergrund-Task.
        Gibt eine einzigartige task_id zur Nachverfolgung zurück.
        Der Lauf ist an ``user_id`` gebunden (Daten-Isolation + Socket-Routing).
        """
        task_id = str(uuid.uuid4())
        self.task_owner[task_id] = user_id
        task = asyncio.create_task(self._run_research_pipeline(task_id, criteria, user_id))
        self.active_tasks[task_id] = task
        return task_id

    async def _run_research_pipeline(self, task_id: str, criteria: Dict, user_id: int):
        """
        Der komplette, mehrstufige Deep-Research-Algorithmus.
        """
        city = criteria.get("city")
        if not city or city.strip() == "" or city.lower() == "remote":
            city = "Düsseldorf"  # Default-Ort als geographischer Anker zur KMU-Suche
            
        radius_km = int(criteria.get("radius_km", 25))
        if radius_km <= 0:
            radius_km = 50  # Standard-Suchumkreis für Remote-Firmen
            
        industry = criteria.get("industry", "IT")
        if not industry or industry.strip() == "":
            industry = "IT"
            
        profession = criteria.get("profession", "")
        # "Sonstiges" bedeutet: branchenübergreifende Suche – keine Branchenvorgabe
        is_generic_search = industry.lower() in ["sonstiges", "other", "allgemein"]
        direction = profession if profession.strip() else ("" if is_generic_search else industry)
        
        cities = parse_locations(city)
        if not cities:
            cities = ["Düsseldorf"]
            
        try:
            # --- PHASE 1: Geokodierung + BA-API parallel starten ---
            await self.broadcast_status({
                "task_id": task_id, "step": "geocoding", "progress": 5,
                "message": f"Ermittle Koordinaten für '{', '.join(cities)}' und starte Job-Portal-Abfragen..."
            })

            keyword = profession if profession.strip() else direction
            # Berufsfeld-first (U2/KTD5): den Beruf auf BA-Berufsfelder mappen und das
            # lokale Inventar pro Feld holen (Beruf -> Ranking, nicht Quellfilter). Greift
            # kein Mapping (unbekannter Beruf), Fallback auf die Keyword-Synonym-Suche.
            berufsfelder = map_profession_to_berufsfelder(keyword)
            if berufsfelder:
                print(f"[Scheduler] Berufsfeld-first: {keyword!r} -> {berufsfelder}")
                portal_tasks = [
                    asyncio.create_task(fetch_local_inventory(berufsfelder, c, radius_km))
                    for c in cities
                ]
            else:
                portal_keywords = _build_portal_keywords(keyword)
                print(f"[Scheduler] Kein Berufsfeld-Mapping für {keyword!r}; Keyword-Synonym-Fallback: {portal_keywords}")
                portal_tasks = [
                    asyncio.create_task(fetch_portal_jobs(portal_keywords, c, radius_km, max_per_portal=100))
                    for c in cities
                ]

            lat_lons = []
            for c in cities:
                try:
                    lat_lons.append(await DiscoveryEngine.geocode_address(c))
                except Exception as e:
                    print(f"[Scheduler] Geokodierung für '{c}' fehlgeschlagen ({e}). Nutze Fallback für Düsseldorf...")
            if not lat_lons:
                lat_lons = [(51.2277, 6.7735)]

            await self.broadcast_status({
                "task_id": task_id, "step": "geocoding_complete", "progress": 10,
                "message": f"Koordinaten gefunden: {len(lat_lons)} Standorte erfasst."
            })

            # Alte Suchergebnisse nur leeren, wenn der Nutzer das wünscht (Default: ja).
            # Bei "behalten" werden die neuen Treffer zu den bestehenden hinzugefügt.
            clear_previous = bool(criteria.get("clear_previous", True))
            conn_reset = get_db_connection()
            try:
                cur_reset = conn_reset.cursor()
                if clear_previous:
                    # Nur den Bestand DIESES Nutzers leeren (U3) — fremde Daten bleiben.
                    cur_reset.execute("DELETE FROM jobs WHERE user_id = ?", (user_id,))
                    cur_reset.execute("DELETE FROM companies WHERE user_id = ?", (user_id,))
                    conn_reset.commit()
            finally:
                conn_reset.close()

            # --- PHASE 2: Firmen-Discovery ---
            await self.broadcast_status({
                "task_id": task_id, "step": "discovery", "progress": 15,
                "message": f"Suche nach {industry}-Unternehmen im Handelsregister & OSM für {len(cities)} Standorte..."
            })

            osm_industry = "Sonstiges" if is_generic_search else industry
            companies = []
            seen_company_names = set()
            for lat, lon in lat_lons:
                c_list = await DiscoveryEngine.search_osm_companies(lat, lon, radius_km, osm_industry)
                for comp in c_list:
                    norm_name = comp["name"].lower().strip()
                    if norm_name not in seen_company_names:
                        seen_company_names.add(norm_name)
                        companies.append(comp)

            # --- PHASE 0: DB-Cache-Strategie ---
            # Wenn Overpass ausfällt, werden gecachte Firmen aus dem letzten Lauf SOFORT weiterverwendet.
            # Die Suche bricht NIEMALS ab solange eine Datenbank mit Firmen vorhanden ist.
            if not companies:
                conn_cached = get_db_connection()
                cached_companies = conn_cached.cursor().execute(
                    "SELECT id, name, domain FROM companies WHERE user_id = ?", (user_id,)
                ).fetchall()
                conn_cached.close()
                if cached_companies:
                    await self.broadcast_status({
                        "task_id": task_id, "step": "discovery_complete", "progress": 25,
                        "message": f"⚡ Offline-Modus aktiv: Nutze {len(cached_companies)} gecachte Firmen aus letztem Scan (Overpass Server nicht erreichbar)..."
                    })
                    companies = [{"name": r["name"], "website": r["domain"], "street": "", "city": "", "postcode": "", "latitude": 0.0, "longitude": 0.0} for r in cached_companies]
                else:
                    await self.broadcast_status({
                        "task_id": task_id, "step": "info", "progress": 25,
                        "message": "OSM nicht erreichbar — überspringe Firmen-Crawl, nutze Job-Portale direkt..."
                    })
                    companies = []
            await self.broadcast_status({
                "task_id": task_id, "step": "discovery_complete", "progress": 25,
                "message": f"{len(companies)} Unternehmen im Wunschumkreis lokalisiert!"
            })

            # --- PHASE 3: Domain-Resolution & Jaro-Winkler-Verifikation ---
            await self.broadcast_status({
                "task_id": task_id, "step": "resolving", "progress": 30,
                "message": "Ermittle offizielle Web-Domains der Unternehmen..."
            })
            
            # Sortiere die Firmen nach Relevanz, damit passende Firmen zuerst gecrawlt werden
            def get_company_relevance(comp):
                score = 0
                name_lower = comp["name"].lower()
                
                # Bei "Sonstiges" / generischer Suche: Alle Firmen gleich behandeln (kein Boost)
                if is_generic_search and not profession.strip():
                    pass  # Kein Relevanz-Boost bei branchenübergreifender Suche
                else:
                    # Positive Keywords basierend auf Fachrichtung
                    dir_lower = direction.lower()
                    if "it" in dir_lower or "software" in dir_lower or "entwickl" in dir_lower:
                        it_keywords = ["it", "software", "system", "tech", "digital", "informatik", "computer", "solution", "consulting", "web", "cloud", "data", "code", "dev", "mobility", "automotive", "telecom"]
                        for kw in it_keywords:
                            if kw in name_lower:
                                score += 10
                    elif "beratung" in dir_lower or "consult" in dir_lower:
                        consult_keywords = ["consulting", "beratung", "partner", "concept", "management", "strategie", "institut"]
                        for kw in consult_keywords:
                            if kw in name_lower:
                                score += 10
                    elif "engineering" in dir_lower or "ingenieur" in dir_lower or "technik" in dir_lower:
                        eng_keywords = ["engineering", "ingenieur", "technik", "maschinenbau", "konstruktion", "automation", "industrial", "solutions"]
                        for kw in eng_keywords:
                            if kw in name_lower:
                                score += 10
                    elif "logistik" in dir_lower or "logistics" in dir_lower:
                        log_keywords = ["logistik", "logistics", "transport", "spedition", "supply", "lager", "distribution"]
                        for kw in log_keywords:
                            if kw in name_lower:
                                score += 10
                    elif "gesundheit" in dir_lower or "health" in dir_lower or "medizin" in dir_lower:
                        health_keywords = ["health", "medizin", "klinik", "pharma", "med", "care", "gesundheit"]
                        for kw in health_keywords:
                            if kw in name_lower:
                                score += 10
                            
                # Negative Keywords für völlig irrelevante Branchen (immer aktiv)
                for kw in BAD_COMPANY_KEYWORDS:
                    if kw in name_lower:
                        score -= 50

                return score

            # Branchenfremde / Nicht-Arbeitgeber-Einträge HART ausschließen statt nur
            # abzuwerten — sonst landen Restaurants, Hotels, Apotheken etc. trotzdem in den
            # 500 gecrawlten Firmen (langsam + liefert keine relevanten Jobs).
            city_name_set = {c.lower().strip() for c in cities}

            def is_excluded(comp) -> bool:
                name_lower = comp["name"].lower()
                # Reine Ortsnamen (Städte/Stadtteile) sind keine Arbeitgeber
                if name_lower in city_name_set:
                    return True
                return any(kw in name_lower for kw in BAD_COMPANY_KEYWORDS)

            before = len(companies)
            companies = [c for c in companies if not is_excluded(c)]
            excluded_count = before - len(companies)
            if excluded_count:
                print(f"[Scheduler] {excluded_count} branchenfremde/Nicht-Arbeitgeber-Einträge ausgeschlossen.")

            companies.sort(key=get_company_relevance, reverse=True)

            resolved_companies = []
            max_crawl_companies = companies[:500]
            
            # Asynchroner Worker für parallele Domain-Resolution
            async def resolve_comp_worker(comp, idx, sem):
                async with sem:
                    name = comp["name"]
                    await self.broadcast_status({
                        "task_id": task_id, "step": "resolving", 
                        "progress": int(30 + (idx / len(max_crawl_companies)) * 15),
                        "message": f"Verifiziere Domain für: {name}..."
                    })
                    
                    domain = comp.get("website")
                    if not domain:
                        domain = await DomainResolver.resolve_domain(name)
                    
                    if domain:
                        comp["website"] = domain
                        return comp
                    return None

            sem_res = asyncio.Semaphore(25) # gedrosselt: 60 ließ DuckDuckGo sofort blocken
            res_tasks = [resolve_comp_worker(comp, i, sem_res) for i, comp in enumerate(max_crawl_companies, 1)]
            resolved_results = await asyncio.gather(*res_tasks)
            
            resolved_companies = [c for c in resolved_results if c is not None]
            
            # Speichere verifizierte Firmen in DB — kurze Schreibphase, danach Connection freigeben
            conn_companies = get_db_connection()
            try:
                cur = conn_companies.cursor()
                for comp in resolved_companies:
                    try:
                        cur.execute("""
                            INSERT OR IGNORE INTO companies (user_id, name, domain, street, city, postcode, latitude, longitude)
                            VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                        """, (user_id, comp["name"], comp["website"], comp["street"], comp["city"], comp["postcode"], comp["latitude"], comp["longitude"]))
                    except Exception as e:
                        print(f"[Scheduler DB Error] {e}")
                conn_companies.commit()
            finally:
                conn_companies.close()
            
            await self.broadcast_status({
                "task_id": task_id, "step": "resolving_complete", "progress": 45,
                "message": f"{len(resolved_companies)} Webpräsenzen verifiziert und zum Crawlen freigegeben!"
            })

            # --- PHASE 4: Asynchroner BFS Crawler & DOM-Segmentierung ---
            await self.broadcast_status({
                "task_id": task_id, "step": "crawling", "progress": 50,
                "message": "Starte den asynchronen Breitensuche-Crawler auf den Karriereseiten (Parallel)..."
            })
            
            # Kernwörter (exakt) + Thesaurus-Synonyme (semantisch) für den Pre-Filter
            core_keywords       = _build_core_keywords(profession)
            profession_keywords = _build_profession_keywords(profession)  # Thesaurus-erweitert

            # Asynchroner Worker für paralleles Crawling & Segmentierung
            async def crawl_company_worker(comp, idx, sem):
                async with sem:
                    name = comp["name"]
                    url = comp["website"]
                    
                    await self.broadcast_status({
                        "task_id": task_id, "step": "crawling", 
                        "progress": int(50 + (idx / len(resolved_companies)) * 25),
                        "message": f"Crawle Karriereseiten von: {name}..."
                    })
                    
                    # Holen der Firmen-ID im worker-eigenen DB-Kontext (pro Nutzer, U3)
                    conn_worker = get_db_connection()
                    cursor_worker = conn_worker.cursor()
                    cursor_worker.execute(
                        "SELECT id FROM companies WHERE name = ? AND user_id = ?", (name, user_id)
                    )
                    row = cursor_worker.fetchone()
                    company_id = row[0] if row else None
                    conn_worker.close()
                    
                    if not company_id:
                        return []
                    
                    try:
                        # Detection-first (U7): ATS-Extraktor zuerst, sonst generischer Crawl.
                        # Liefert direkt [(job_text, job_url)] (gleiche Form wie segment_html).
                        # Hartes Budget: hängt diese Firma, wird sie abgebrochen statt den
                        # ganzen gather() zu blockieren (rel: Hänger-Schutz).
                        job_segments = await asyncio.wait_for(
                            CareerCrawler.discover_jobs(url, max_depth=2, max_pages=30),
                            timeout=COMPANY_CRAWL_BUDGET_S,
                        )

                        company_jobs = []
                        for job_text, job_specific_url in job_segments:
                            lines = [l.strip() for l in job_text.split("\n") if l.strip()]
                            title = lines[0] if (lines and len(lines[0]) > 3) else "Stellenausschreibung"

                            if core_keywords:
                                job_text_lower = job_text.lower()
                                job_text_compact = re.sub(r'[-\s]+', '', job_text_lower)
                                core_match = all(kw in job_text_lower or kw in job_text_compact for kw in core_keywords)
                                # Fallback: auch Thesaurus-Synonyme akzeptieren (mehr relevante Treffer)
                                syn_match = profession_keywords and any(
                                    kw in job_text_lower for kw in profession_keywords if len(kw) > 3
                                )
                                if not (core_match or syn_match):
                                    continue

                            # Defensive (qa_findings E2E-Crash): nur eine echte String-URL
                            # als Job-Link; Nicht-String -> Firmen-Startseite als Fallback.
                            safe_url = job_specific_url if isinstance(job_specific_url, str) and job_specific_url else url
                            company_jobs.append({
                                "company_id": company_id,
                                "company_name": name,
                                "title": title,
                                "raw_text": job_text,
                                "url": safe_url,
                                "source": "career_page",  # U5/R5: lokale Karriereseite
                            })
                        return company_jobs
                    except asyncio.TimeoutError:
                        print(f"[Crawler Worker] {name}: Crawl-Budget ({COMPANY_CRAWL_BUDGET_S}s) überschritten — übersprungen.")
                        return []
                    except Exception as e:
                        print(f"[Crawler Worker Error] Fehler bei {name}: {e}")
                        return []
            
            sem_crawl = asyncio.Semaphore(64) # Max 64 parallele Crawl-Tasks
            crawl_tasks = [crawl_company_worker(comp, i, sem_crawl) for i, comp in enumerate(resolved_companies, 1)]

            # Portal-Jobs parallel zum OSM-Crawl holen
            await self.broadcast_status({
                "task_id": task_id, "step": "crawling", "progress": 52,
                "message": "Warte auf Bundesagentur & Adzuna Ergebnisse..."
            })
            # Per-Firma-Budget (wait_for im Worker) deckelt die Crawl-Phase; return_exceptions
            # verhindert, dass ein einzelner unerwarteter Worker-Fehler den ganzen gather killt.
            crawl_results = await asyncio.gather(*crawl_tasks, return_exceptions=True)
            # Portal-Abfragen (Bundesagentur) mit Gesamt-Budget — sonst friert eine hängende
            # Portal-API den Lauf ein (rel: Hänger-Schutz).
            try:
                portal_jobs_list = await asyncio.wait_for(
                    asyncio.gather(*portal_tasks, return_exceptions=True),
                    timeout=PORTAL_FETCH_BUDGET_S,
                )
            except asyncio.TimeoutError:
                # rel: bereits fertige Stadt-Abfragen ERNTEN statt alles zu verwerfen —
                # ein einzelnes hängendes Feld/Stadt darf nicht das ganze Inventar nullen.
                portal_jobs_list = []
                for pt in portal_tasks:
                    if pt.done() and not pt.cancelled():
                        try:
                            res = pt.result()
                            if isinstance(res, list):
                                portal_jobs_list.append(res)
                        except Exception:
                            pass
                    elif not pt.done():
                        pt.cancel()
                print(f"[Scheduler] Portal-Budget ({PORTAL_FETCH_BUDGET_S}s) überschritten — "
                      f"{len(portal_jobs_list)} fertige Stadt-Abfragen behalten, Rest abgebrochen.")
            portal_jobs_raw = []
            for jobs in portal_jobs_list:
                if isinstance(jobs, list):  # Exceptions aus return_exceptions ignorieren
                    portal_jobs_raw.extend(jobs)

            # Portal-Jobs unter generischer Firma ablegen — pro Nutzer lazy angelegt (U3),
            # damit die synthetische „Job-Portale"-Firma nicht über Nutzer geteilt wird.
            conn_portal = get_db_connection()
            cursor_portal = conn_portal.cursor()
            cursor_portal.execute(
                "INSERT OR IGNORE INTO companies (user_id, name, domain, street, city, postcode, latitude, longitude) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                (user_id, "Job-Portale", "", "", cities[0], "", 0.0, 0.0)
            )
            conn_portal.commit()
            cursor_portal.execute(
                "SELECT id FROM companies WHERE name = 'Job-Portale' AND user_id = ?", (user_id,)
            )
            row_portal = cursor_portal.fetchone()
            portal_company_id = row_portal[0] if row_portal else None
            conn_portal.close()
            if portal_company_id is None:
                print("[Scheduler] Warnung: 'Job-Portale' Eintrag konnte nicht gelesen werden, überspringe Portal-Jobs.")
                portal_jobs_raw = []

            portal_jobs = [
                {
                    "company_id": portal_company_id,
                    "company_name": j.get("company_name", ""),  # echter Arbeitgebername für Dedup
                    "title": j["title"],
                    "raw_text": j["raw_text"],
                    "url": j["url"],
                    "job_city": j.get("job_city", ""),  # expliziter Arbeitsort für Standort-Check
                    "source": j.get("source", "bundesagentur"),  # U5: einzige Portal-Quelle
                    "published_date": j.get("published_date", ""),
                    "expires_at": j.get("expires_at", ""),
                    "salary_min": j.get("salary_min"),
                    "salary_max": j.get("salary_max"),
                }
                for j in portal_jobs_raw
            ]

            await self.broadcast_status({
                "task_id": task_id, "step": "crawling", "progress": 73,
                "message": f"{len(portal_jobs)} Stellen von Job-Portalen geladen. Crawle Karriereseiten der gefundenen Arbeitgeber..."
            })

            # Firmennamen aus Portal-Ergebnissen extrahieren und deren Karriereseiten zusätzlich crawlen
            already_crawled = {(c.get("website") or "").lower() for c in resolved_companies if c.get("website")}
            ba_company_names = extract_unique_companies(portal_jobs_raw)

            async def resolve_and_crawl_portal_company(name: str, sem: asyncio.Semaphore) -> list:
                async with sem:
                    domain = await DomainResolver.resolve_domain(name)
                    if not domain or domain.lower() in already_crawled:
                        return []
                    already_crawled.add(domain.lower())

                    # Firma in DB eintragen (pro Nutzer, U3)
                    conn_pc = get_db_connection()
                    cur_pc = conn_pc.cursor()
                    cur_pc.execute(
                        "INSERT OR IGNORE INTO companies (user_id, name, domain, street, city, postcode, latitude, longitude) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                        (user_id, name, domain, "", cities[0], "", 0.0, 0.0)
                    )
                    conn_pc.commit()
                    cur_pc.execute("SELECT id FROM companies WHERE name = ? AND user_id = ?", (name, user_id))
                    row_pc = cur_pc.fetchone()
                    comp_id = row_pc[0] if row_pc else None
                    conn_pc.close()
                    if not comp_id:
                        return []

                    try:
                        # Detection-first (U7): ATS-Extraktor zuerst, sonst generischer Crawl.
                        # Hartes Budget wie im Haupt-Crawl (rel: Hänger-Schutz).
                        job_segments = await asyncio.wait_for(
                            CareerCrawler.discover_jobs(domain, max_depth=2, max_pages=25),
                            timeout=COMPANY_CRAWL_BUDGET_S,
                        )
                        jobs_found = []
                        for job_text, job_url in job_segments:
                            if core_keywords:
                                jl = job_text.lower()
                                jc = re.sub(r'[-\s]+', '', jl)
                                if not (all(kw in jl or kw in jc for kw in core_keywords) or
                                        any(kw in jl for kw in profession_keywords if len(kw) > 3)):
                                    continue
                            lines = [l.strip() for l in job_text.split("\n") if l.strip()]
                            title = lines[0] if (lines and len(lines[0]) > 3) else "Stellenausschreibung"
                            # Defensive (qa_findings E2E-Crash): nur eine echte String-URL.
                            safe_url = job_url if isinstance(job_url, str) and job_url else domain
                            jobs_found.append({
                                "company_id": comp_id,
                                "company_name": name,
                                "title": title,
                                "raw_text": job_text,
                                "url": safe_url,
                                "source": "career_page",  # U5/R5: lokale Karriereseite
                            })
                        return jobs_found
                    except Exception:
                        return []

            sem_portal_crawl = asyncio.Semaphore(20)
            # perf (ce-debug): im schnellen Pfad nur eine kleine Stichprobe der BA-Arbeitgeber
            # anreichern (CAREER_ENRICH_MAX) + budgetiert mit Ernte — sonst deckelt das große
            # berufsfeld-Inventar den Sofortlauf. Tiefe Abdeckung = Radar-Folge-Plan.
            portal_crawl_tasks = [
                asyncio.create_task(resolve_and_crawl_portal_company(name, sem_portal_crawl))
                for name in ba_company_names[:CAREER_ENRICH_MAX]
            ]
            try:
                portal_crawl_results = await asyncio.wait_for(
                    asyncio.gather(*portal_crawl_tasks, return_exceptions=True),
                    timeout=PORTAL_FETCH_BUDGET_S,
                )
            except asyncio.TimeoutError:
                portal_crawl_results = []
                for pt in portal_crawl_tasks:
                    if pt.done() and not pt.cancelled():
                        try:
                            r = pt.result()
                            if isinstance(r, list):
                                portal_crawl_results.append(r)
                        except Exception:
                            pass
                    elif not pt.done():
                        pt.cancel()
                print(f"[Scheduler] Karriereseiten-Anreicherung: Budget ({PORTAL_FETCH_BUDGET_S}s) "
                      f"überschritten — {len(portal_crawl_results)} Teilergebnisse behalten.")

            all_scraped_jobs = []
            for jobs_list in crawl_results:
                if isinstance(jobs_list, list):  # return_exceptions: Ausreißer ignorieren
                    all_scraped_jobs.extend(jobs_list)
            for jobs_list in portal_crawl_results:
                if isinstance(jobs_list, list):
                    all_scraped_jobs.extend(jobs_list)
            all_scraped_jobs.extend(portal_jobs)

            # --- PHASE 5: Deduplizierung & KI-Matching ---
            await self.broadcast_status({
                "task_id": task_id, "step": "matching", "progress": 75,
                "message": "Filtere doppelte Stellenanzeigen heraus..."
            })
            
            # Mathematische Deduplizierung
            unique_jobs = MatchingEngine.deduplicate_jobs(all_scraped_jobs, threshold=0.75)
            # t-122: Jobs ohne sichere http(s)-URL vor der KI-Bewertung aussortieren
            # (normalize_url hat sie in der Dedup auf "" gesetzt). Spart den LLM-Aufruf.
            vorher = len(unique_jobs)
            unique_jobs = [j for j in unique_jobs if is_safe_http_url(j.get("url"))]
            if len(unique_jobs) < vorher:
                print(f"[Scheduler] {vorher - len(unique_jobs)} Jobs ohne sichere http(s)-URL verworfen.")
            
            await self.broadcast_status({
                "task_id": task_id, "step": "matching", "progress": 80,
                "message": f"Deduplizierung beendet: {len(unique_jobs)} einzigartige Stellen verbleiben. Starte KI-Matching..."
            })
            
            # --- PHASE 5: Matching — neue kurze Connection nur für diese Phase ---
            conn = get_db_connection()
            cursor = conn.cursor()

            # Lade User Profile für den Matching-Prozess (nur das des Eigentümers, U3)
            user_profile = {"skills": [], "target_roles": [direction], "locations": cities, "radius_km": radius_km}
            cursor.execute(
                "SELECT parsed_json FROM user_profile WHERE user_id = ? ORDER BY id DESC LIMIT 1",
                (user_id,),
            )
            prof_row = cursor.fetchone()
            if prof_row:
                try:
                    db_profile = json.loads(prof_row[0])
                    if isinstance(db_profile, dict):
                        user_profile.update(db_profile)
                except Exception:
                    pass

            # Referenz-Text aus Profil für schnellen TF-IDF Pre-Screen.
            # U4: der optionale Freitext „was mir wichtig ist" (priorities_text) fließt
            # mit ein, damit er den Pre-Screen mitprägt und über user_profile auch im
            # Gemini-Prompt landet (evaluate_fit_with_llm liest priorities_text dort aus).
            priorities_text = user_profile.get("priorities_text") or ""
            # U3/KTD2: Den Referenztext mit Thesaurus-Synonymen der Rollen anreichern.
            # calculate_cosine_similarity ist lexikalisch (2-Doc-TF-IDF) — ohne Synonyme
            # ranken Nischen-Nachbarrollen (z.B. „Business Analyst" vs. „Business
            # Intelligence") zu niedrig und würden vom Top-N-Deckel weggeschnitten.
            role_terms = list(user_profile.get("target_roles", [])) + ([direction] if direction else [])
            syn_terms = set()
            for rt in role_terms:
                if rt:
                    syn_terms |= JobThesaurus.get_synonyms(rt)
            profile_ref = " ".join(
                user_profile.get("target_roles", []) +
                user_profile.get("skills", []) +
                ([direction] if direction else []) +
                ([priorities_text] if priorities_text else []) +
                sorted(syn_terms)
            )

            # Paralleles Gemini-Matching: moderat gedrosselt (5) + Retry mit Backoff im
            # Matcher → weniger 503/overloaded, dadurch seltener der schwache Fallback.
            sem_gemini = asyncio.Semaphore(5)

            async def _eval_job(job):
                async with sem_gemini:
                    if profile_ref:
                        quick_sim = MatchingEngine.calculate_cosine_similarity(
                            f"{job['title']} {job['raw_text'][:400]}", profile_ref
                        )
                        if quick_sim < 0.04:
                            rb = MatchingEngine._rule_based_matching(job["raw_text"], user_profile)
                            if rb.fit_score < 25:
                                return job, None
                    try:
                        ev = await MatchingEngine.evaluate_fit_with_llm(
                            job["raw_text"], user_profile, job_city=job.get("job_city", "")
                        )
                        return job, ev
                    except Exception as e:
                        print(f"[Matching Error] {e}")
                        return job, None

            # U3/KTD2: Vor-Rank + Deckel. Bei berufsfeld-engem Pool meist No-op
            # (len <= PRERANK_TOP_N); greift als Sicherheitsventil bei großem Pool.
            # Der Rule-Based-Floor bleibt im _eval_job-Gate für alles Bewertete erhalten.
            prerank_total = len(unique_jobs)
            if len(unique_jobs) > PRERANK_TOP_N:
                # Deckel greift IMMER (Sicherheitsventil); mit profile_ref nach Cosine
                # vor-gerankt, sonst Insertion-Reihenfolge (so kann der Deckel nicht
                # durch ein leeres Profil umgangen werden -> unbegrenzte KI-Kosten).
                if profile_ref:
                    unique_jobs.sort(
                        key=lambda j: MatchingEngine.calculate_cosine_similarity(
                            f"{j['title']} {j['raw_text'][:400]}", profile_ref),
                        reverse=True,
                    )
                unique_jobs = unique_jobs[:PRERANK_TOP_N]
                print(f"[Scheduler] Vor-Rank: {prerank_total} Kandidaten -> Top-{PRERANK_TOP_N} für KI-Bewertung.")

            await self.broadcast_status({
                "task_id": task_id, "step": "matching", "progress": 80,
                "message": f"Paralleles KI-Matching für {len(unique_jobs)} Stellen..."
            })

            eval_results = await asyncio.gather(*[_eval_job(j) for j in unique_jobs])

            try:
                saved = 0
                skipped_low = 0
                # U6/R11: Treffer EINSTRÖMEND speichern & pushen, statt erst am Ende
                # alles auf einmal. Pro gespeichertem Job ein `job_scored`-Event über
                # den Eigentümer-Socket (broadcast_status routet via task_id, U3/KTD5).
                # Commit gebündelt (JOB_SAVE_COMMIT_BATCH), damit das Event sofort
                # rausgeht, der WAL-fsync + FTS-Trigger aber nicht pro Job thrashen.
                # Direktlink-Upgrade (Ziel: direkt beim Job landen, nie ein 404): für die
                # zu speichernden Jobs den externen Direktlink prüfen und – wenn er lebt –
                # die BA-Detailseite durch ihn ersetzen. Default bleibt fail-safe die BA-Seite.
                to_save = [jb for jb, ev in eval_results
                           if ev is not None and ev.fit_score >= MIN_SAVE_SCORE]
                if to_save:
                    await self.broadcast_status({
                        "task_id": task_id, "step": "matching",
                        "progress": 79, "message": "Prüfe Job-Links…"
                    })
                    await _resolve_direct_urls(to_save)

                since_commit = 0
                for i, (job, evaluation) in enumerate(eval_results, 1):
                    # Score < 20 = laut Gemini-Rubrik falsche Branche / kein echtes Stellenangebot.
                    # Diese gar nicht erst speichern, sonst verwässern sie das Dashboard.
                    if evaluation is None or evaluation.fit_score < MIN_SAVE_SCORE:
                        skipped_low += 1
                        continue

                    await self.broadcast_status({
                        "task_id": task_id, "step": "matching",
                        "progress": int(80 + (i / len(eval_results)) * 18),
                        "message": f"Speichere: {job['title'][:40]} ({evaluation.fit_score}%)"
                    })

                    try:
                        event = _persist_and_emit_job(cursor, job, evaluation, user_id)
                        saved += 1
                        since_commit += 1
                        # Gebündelter Commit: macht die bisher gestreamten Treffer für
                        # andere Verbindungen (z.B. das finale fetchJobs) sichtbar.
                        # rel-2: since_commit IMMER zurücksetzen (finally), auch wenn der
                        # commit transient scheitert (z.B. 'database is locked'). Sonst
                        # bliebe since_commit >= BATCH und JEDER folgende Job würde erneut
                        # einen commit auslösen -> Contention-Verstärkung. Die schon
                        # geschriebenen INSERTs werden vom finalen commit am Schleifenende
                        # ohnehin geflusht.
                        if since_commit >= JOB_SAVE_COMMIT_BATCH:
                            try:
                                conn.commit()
                            finally:
                                since_commit = 0
                        # Treffer SOFORT ans Dashboard des Eigentümers pushen (U6).
                        event["task_id"] = task_id
                        await self.broadcast_status(event)
                    except Exception as e:
                        print(f"[Scheduler DB Error - Jobs Save] {e}")

                    # U5: Inline-Telegram-Alert stillgelegt. Im Mehrnutzer-Betrieb würde
                    # er die EINE globale Chat-ID benachrichtigen (Leck über Nutzer
                    # hinweg). Die Pro-Nutzer-Benachrichtigung (E-Mail) ist dem
                    # Radar-Folge-Plan vorbehalten. telegram_bot.py bleibt ungenutzt.
                    if TELEGRAM_ALERTS_ENABLED and evaluation.fit_score >= 80:
                        try:
                            from telegram_bot import TelegramBotAgent
                            cursor.execute("SELECT name FROM companies WHERE id = ?", (job["company_id"],))
                            comp_row = cursor.fetchone()
                            comp_name = comp_row[0] if comp_row else "KMU Partner"
                            asyncio.create_task(TelegramBotAgent.send_job_alert(
                                job["title"], comp_name, evaluation.fit_score, evaluation.pros, job["url"]
                            ))
                        except Exception as tg_err:
                            print(f"[Telegram Trigger Error] {tg_err}")

                conn.commit()  # finaler Flush für den letzten Teil-Batch
                print(f"[Scheduler] {saved} Stellen gespeichert, {skipped_low} branchenfremde (<{MIN_SAVE_SCORE}%) verworfen.")
            finally:
                conn.close()

            # --- PHASE 6: Selbst-Validierung (nur eigener Bestand, U3) ---
            validation = run_post_pipeline_validation(user_id)
            if validation['warnings']:
                print(f"[Validator] {len(validation['warnings'])} Qualitätswarnungen:")
                for w in validation['warnings']:
                    print(f"  -> {w}")
                await self.broadcast_status({
                    "task_id": task_id, "step": "quality_warning", "progress": 100,
                    "message": "Qualitätswarnung: " + " | ".join(validation['warnings'])
                })

            # --- BEENDET ---
            # Trichter-Zahlen mitschicken, damit das Frontend einen bleibenden,
            # *diagnostischen* Report zeigen kann (wo fiel es auf 0?): Firmen ->
            # gefundene Stellen -> gespeichert/aussortiert -> im Dashboard.
            await self.broadcast_status({
                "task_id": task_id, "step": "completed", "progress": 100,
                "message": f"Deep-Research abgeschlossen! {validation['job_count']} Stellen im Dashboard.",
                "stats": {
                    "companies": len(locals().get("companies") or []),
                    "inventory": locals().get("prerank_total", 0),
                    "jobs_evaluated": len(locals().get("unique_jobs") or []),
                    "jobs_saved": locals().get("saved", 0),
                    "jobs_skipped_low": locals().get("skipped_low", 0),
                    "job_count": validation["job_count"],
                    "min_score": MIN_SAVE_SCORE,
                },
            })

        except Exception as e:
            print(f"[Scheduler Pipeline Error] {e}")
            await self.broadcast_status({
                "task_id": task_id, "step": "failed", "progress": 100,
                "message": f"Kritischer Systemfehler während des Suchlaufs: {str(e)}"
            })

        finally:
            # portal_tasks abbrechen falls sie noch laufen (z.B. bei Exception in Phase 3/4)
            for pt in locals().get('portal_tasks', []) or []:
                if not pt.done():
                    pt.cancel()
            if task_id in self.active_tasks:
                del self.active_tasks[task_id]
            # Eigentümer-Zuordnung erst NACH dem letzten broadcast_status (completed/failed
            # oben) entfernen, damit die Schlussnachricht noch den Eigentümer findet.
            self.task_owner.pop(task_id, None)

    def start_autopilot(self):
        """Startet den intelligenten Autopiloten im Hintergrund."""
        if not hasattr(self, 'autopilot_task') or self.autopilot_task is None or self.autopilot_task.done():
            self.autopilot_task = asyncio.create_task(self._run_autopilot_loop())
            print("[Autopilot] Intelligenter Autopilot-Task wurde gestartet.")

    async def _run_autopilot_loop(self):
        """Hintergrundschleife des Autopiloten (läuft alle 4 Stunden)."""
        # Beim ersten Start kurz warten (z.B. 10 Sekunden), damit der Server komplett hochfahren kann
        await asyncio.sleep(10)
        
        while True:
            portal_task = None  # immer vor dem try-Block initialisieren für finally-Zugriff
            try:
                print("\n" + "="*80)
                print("[Autopilot] Starte automatisierten Wartungs- und Suchzyklus...")
                print("="*80)
                
                # NOTE (U3): Der Autopilot bleibt bewusst single-profile und ist per
                # AUTOPILOT_ENABLED standardmäßig AUS — der echte Mehrnutzer-Radar ist
                # einem Folge-Plan vorbehalten. Damit ein versehentliches Aktivieren des
                # gated-off Loops nicht den GESAMTEN Bestand aller Nutzer löscht, wird die
                # 14-Tage-Bereinigung auf den Eigentümer des verwendeten Profils begrenzt.

                # 2. Auslesen des aktuellsten Benutzerprofils (inkl. Eigentümer-user_id)
                conn = get_db_connection()
                cursor = conn.cursor()
                cursor.execute("SELECT parsed_json, user_id FROM user_profile ORDER BY id DESC LIMIT 1")
                row = cursor.fetchone()

                if not row:
                    print("[Autopilot] Kein Benutzerprofil in DB gefunden. Warte auf nächsten Zyklus...")
                    conn.close()
                else:
                    autopilot_user_id = row["user_id"]

                    # 1. Bereinigung: alte Jobs löschen + abgelaufene auto-archivieren
                    #    — nur für den Eigentümer dieses Profils (U3-Isolation).
                    try:
                        cursor.execute(
                            "DELETE FROM jobs WHERE user_id = ? AND datetime(created_at) < datetime('now', '-14 days')",
                            (autopilot_user_id,),
                        )
                        deleted_jobs = cursor.rowcount
                        if deleted_jobs > 0:
                            print(f"[Autopilot] {deleted_jobs} Jobs (>14 Tage) gelöscht.")
                        # Abgelaufene Stellen auto-archivieren (expires_at überschritten)
                        cursor.execute("""
                            UPDATE jobs SET status = 'archive'
                            WHERE user_id = ? AND expires_at != '' AND expires_at < datetime('now')
                            AND status NOT IN ('archive', 'applied', 'interviewing')
                        """, (autopilot_user_id,))
                        archived = cursor.rowcount
                        conn.commit()
                        if archived > 0:
                            print(f"[Autopilot] {archived} abgelaufene Stellen auto-archiviert.")
                    except Exception as e_clean:
                        print(f"[Autopilot Cleanup Error] {e_clean}")

                    try:
                        user_profile = json.loads(row[0])
                    except Exception:
                        user_profile = {}
                        
                    conn.close()
                    
                    if user_profile:
                        # Suchkriterien aus Profil ableiten
                        locs = user_profile.get("locations") or ["Düsseldorf"]
                        cities = []
                        for l in locs:
                            cities.extend(parse_locations(l))
                        if not cities:
                            cities = ["Düsseldorf"]
                            
                        radius_km = int(user_profile.get("radius_km") or 25)
                        # profession aus target_roles ableiten falls nicht direkt gespeichert
                        profession = (
                            user_profile.get("profession")
                            or (user_profile.get("target_roles") or [""])[0]
                        )
                        industry = user_profile.get("industry", "")

                        if radius_km <= 0:
                            radius_km = 25

                        print(f"[Autopilot] Profil: '{profession}' in {', '.join(cities)} ({radius_km}km)")

                        # BA-API parallel starten
                        keyword = profession.strip() or industry.strip()
                        if not keyword:
                            print("[Autopilot] Kein Suchbegriff im Profil — überspringe Portal-Suche.")
                            portal_tasks = []
                        else:
                            portal_tasks = [
                                asyncio.create_task(
                                    fetch_portal_jobs(keyword, c, radius_km, max_per_portal=50)
                                )
                                for c in cities
                            ]

                        # Geokodierung
                        lat_lons = []
                        for c in cities:
                            try:
                                lat_lons.append(await DiscoveryEngine.geocode_address(c))
                            except Exception:
                                pass
                        if not lat_lons:
                            lat_lons = [(51.2277, 6.7735)]

                        # OSM-Firmen suchen
                        print(f"[Autopilot] Suche nach KMU-Firmen in OSM...")
                        osm_companies = []
                        seen_company_names = set()
                        for lat, lon in lat_lons:
                            c_list = await DiscoveryEngine.search_osm_companies(lat, lon, radius_km, industry or "Sonstiges")
                            for comp in c_list:
                                norm_name = comp["name"].lower().strip()
                                if norm_name not in seen_company_names:
                                    seen_company_names.add(norm_name)
                                    osm_companies.append(comp)
                        
                        # Neue Firmen in DB eintragen
                        conn_write = get_db_connection()
                        cursor_write = conn_write.cursor()
                        new_companies_added = 0
                        for comp in osm_companies:
                            try:
                                cursor_write.execute("""
                                    INSERT OR IGNORE INTO companies (user_id, name, domain, street, city, postcode, latitude, longitude)
                                    VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                                """, (autopilot_user_id, comp["name"], comp["website"], comp["street"], comp["city"], comp["postcode"], comp["latitude"], comp["longitude"]))
                                if cursor_write.rowcount > 0:
                                    new_companies_added += 1
                            except Exception as e_db:
                                print(f"[Autopilot DB Error - Company Add] {e_db}")
                        conn_write.commit()

                        if new_companies_added > 0:
                            print(f"[Autopilot] {new_companies_added} neue Firmen im Handelsregister / OSM lokalisiert!")

                        # Lade alle aktiven Firmen des Eigentümers aus der Datenbank (U3)
                        cursor_write.execute(
                            "SELECT id, name, domain FROM companies WHERE user_id = ?", (autopilot_user_id,)
                        )
                        db_companies = [dict(r) for r in cursor_write.fetchall()]
                        conn_write.close()
                        
                        # Wähle die relevantesten Firmen zum inkrementellen Crawlen aus
                        # Begrenze im Autopilot-Modus die Anzahl paralleler Crawls auf max 40 Firmen pro Zyklus,
                        # um die System-Performance im Hintergrund nicht zu blockieren.
                        crawl_queue = db_companies[:40]
                        print(f"[Autopilot] Starte inkrementellen Crawl für {len(crawl_queue)} ausgewählte Firmen...")

                        autopilot_profession_keywords = _build_profession_keywords(profession)
                        autopilot_core_keywords = _build_core_keywords(profession)

                        async def autopilot_crawl_worker(comp, sem):
                            async with sem:
                                company_id = comp["id"]
                                name = comp["name"]
                                url = comp["domain"]
                                if not url:
                                    url = await DomainResolver.resolve_domain(name)
                                if not url:
                                    return []
                                    
                                try:
                                    scraped = await CareerCrawler.crawl_site(url, max_depth=3, max_pages=30)
                                    profession_keywords = autopilot_profession_keywords
                                                    
                                    jobs_found = []
                                    for page_url, html in scraped.items():
                                        job_segments = DOMSegmenter.segment_html(html, page_url)
                                        for job_text, job_specific_url in job_segments:
                                            lines = [l.strip() for l in job_text.split("\n") if l.strip()]
                                            title = lines[0] if (lines and len(lines[0]) > 3) else "Stellenausschreibung"

                                            if autopilot_core_keywords:
                                                job_text_lower = job_text.lower()
                                                if not all(kw in job_text_lower for kw in autopilot_core_keywords):
                                                    continue

                                            jobs_found.append({
                                                "company_id": company_id,
                                                "title": title,
                                                "raw_text": job_text,
                                                "url": job_specific_url if job_specific_url else page_url,
                                                "source": "career_page",  # U5/R5
                                            })
                                    return jobs_found
                                except Exception:
                                    return []
                                    
                        sem_crawl = asyncio.Semaphore(15) # Schonenderer Semaphore für Hintergrund-Autopilot
                        crawl_tasks = [autopilot_crawl_worker(c, sem_crawl) for c in crawl_queue]
                        crawl_results = await asyncio.gather(*crawl_tasks)
                        
                        all_jobs = []
                        for j_list in crawl_results:
                            all_jobs.extend(j_list)

                        # BA-Portal-Jobs einsammeln
                        portal_jobs_raw = []
                        if portal_tasks:
                            portal_jobs_list = await asyncio.gather(*portal_tasks)
                            for jobs in portal_jobs_list:
                                portal_jobs_raw.extend(jobs)

                        if portal_jobs_raw:
                            conn_portal_ap = get_db_connection()
                            cur_portal_ap = conn_portal_ap.cursor()
                            cur_portal_ap.execute(
                                "INSERT OR IGNORE INTO companies (user_id, name, domain, street, city, postcode, latitude, longitude) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                                (autopilot_user_id, "Job-Portale", "", "", cities[0], "", 0.0, 0.0)
                            )
                            conn_portal_ap.commit()
                            cur_portal_ap.execute(
                                "SELECT id FROM companies WHERE name = 'Job-Portale' AND user_id = ?", (autopilot_user_id,)
                            )
                            row_p = cur_portal_ap.fetchone()
                            conn_portal_ap.close()
                            if row_p:
                                for j in portal_jobs_raw:
                                    all_jobs.append({"company_id": row_p[0], "title": j["title"], "raw_text": j["raw_text"], "url": j["url"], "source": j.get("source", "bundesagentur")})
                                print(f"[Autopilot] {len(portal_jobs_raw)} Jobs von Job-Portalen hinzugefügt.")

                        # Deduplizieren
                        unique_jobs = MatchingEngine.deduplicate_jobs(all_jobs, threshold=0.75)
                        print(f"[Autopilot] {len(unique_jobs)} einzigartige Stellen. Starte KI-Bewertung...")
                        
                        # Inkrementell in DB speichern mit Multi-Agenten-Prüfung
                        conn_save = get_db_connection()
                        cursor_save = conn_save.cursor()
                        new_jobs_added = 0
                        
                        for job in unique_jobs:
                            # t-122: unsichere URL (javascript:/data:) gar nicht erst bewerten.
                            if not is_safe_http_url(job.get("url")):
                                print(f"[Autopilot] unsichere Job-URL verworfen: {str(job.get('url'))[:80]!r}")
                                continue
                            # Prüfen ob URL bereits existiert (pro Nutzer, U3), um doppelte API-Kosten zu sparen!
                            cursor_save.execute(
                                "SELECT id FROM jobs WHERE url = ? AND user_id = ?", (job["url"], autopilot_user_id)
                            )
                            if cursor_save.fetchone():
                                continue # Existiert bereits und ist bewertet
                                
                            evaluation = await MatchingEngine.evaluate_fit_with_llm(
                        job["raw_text"], user_profile, job_city=job.get("job_city", "")
                    )

                            if evaluation.fit_score == 0:
                                continue

                            try:
                                cursor_save.execute("""
                                    INSERT INTO jobs (user_id, company_id, title, raw_text, parsed_json, fit_score, matching_reasons, url, status, source)
                                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'new', ?)
                                """, (
                                    autopilot_user_id,
                                    job["company_id"],
                                    evaluation.title if evaluation.title else job["title"],
                                    job["raw_text"],
                                    json.dumps(evaluation.dict(), ensure_ascii=False),
                                    evaluation.fit_score,
                                    json.dumps({"pros": evaluation.pros, "cons": evaluation.cons, "red_flags": evaluation.red_flags}, ensure_ascii=False),
                                    job["url"],
                                    job.get("source") or "career_page",
                                ))
                                new_jobs_added += 1
                                
                                # U5: Telegram-Alert auch im Autopilot-Pfad stillgelegt
                                # (single global chat id im Mehrnutzer-Betrieb).
                                if TELEGRAM_ALERTS_ENABLED and evaluation.fit_score >= 80:
                                    try:
                                        from telegram_bot import TelegramBotAgent
                                        cursor_save.execute("SELECT name FROM companies WHERE id = ?", (job["company_id"],))
                                        comp_row = cursor_save.fetchone()
                                        comp_name = comp_row[0] if comp_row else "KMU Partner"

                                        asyncio.create_task(TelegramBotAgent.send_job_alert(
                                            job["title"],
                                            comp_name,
                                            evaluation.fit_score,
                                            evaluation.pros,
                                            job["url"]
                                        ))
                                    except Exception:
                                        pass
                            except Exception as e_save:
                                print(f"[Autopilot DB Save Error] {e_save}")
                                
                        conn_save.commit()
                        conn_save.close()
                        print(f"[Autopilot] Zyklus beendet. {new_jobs_added} neue, hochpräzise bewertete Stellen hinzugefügt!")
                
                print("[Autopilot] Zyklus abgeschlossen. Nächster Scan in 4 Stunden.\n")
            except Exception as e_loop:
                print(f"[Autopilot Loop Error] {e_loop}")
            finally:
                if portal_task and not portal_task.done():
                    portal_task.cancel()

            # Schlafe für 4 Stunden (14400 Sekunden)
            await asyncio.sleep(14400)

# Singleton Task-Manager
task_manager = TaskManager()
