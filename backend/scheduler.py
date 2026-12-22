"""Ablauf eines Suchlaufs: Firmen finden, Stellen sammeln, bewerten, speichern, melden."""
import asyncio
import json
import math
import re
import sqlite3
import uuid
from collections import Counter
from collections.abc import Awaitable, Callable, Coroutine, Iterable
from typing import Any, TypeGuard

from fastapi import WebSocket

from berufsfeld_map import map_profession_to_berufsfelder
from career_crawler import CareerCrawler
from database import get_db_connection
from discovery_engine import DiscoveryEngine
from domain_resolver import DomainResolver
from job_portals import extract_unique_companies, fetch_local_inventory, fetch_portal_jobs, resolve_live_url
from job_title import choose_title, title_from_text
from matching_engine import (
    UNKNOWN_EMPLOYER,
    JobFitEvaluation,
    JobThesaurus,
    MatchingEngine,
    is_aggregator_url,
    is_staffing_agency,
)
from pipeline_validator import run_post_pipeline_validation
from search_location import SearchLocation, SearchLocationError, locate_search_cities
from url_safety import is_safe_http_url

# Eine Stelle mit ihrer Bewertung. None heißt: unpassend oder Bewertung gescheitert.
Evaluated = tuple[dict, JobFitEvaluation | None]

# Mindest-Score zum Speichern. Branchenfremde Stellen liegen darunter, Seiten ohne
# Stelle (Impressum, AGB) bei 0. Beides landet nicht im Dashboard.
MIN_SAVE_SCORE = 20

# Hartes Wall-Clock-Budget pro Firmen-Crawl (rel: Hänger-Schutz). Eine einzelne zähe
# Karriereseite kann sonst bis zu max_pages × REQUEST_TIMEOUT (≈30×8s=4min) dauern und
# blockiert via asyncio.gather den GESAMTEN Lauf. Mit wait_for wird eine Firma, die ihr
# Budget reißt, abgebrochen (liefert []), der Rest läuft weiter. Da alle Firmen parallel
# unter der Semaphore crawlen, deckelt das die ganze Crawl-Phase grob auf dieses Budget.
COMPANY_CRAWL_BUDGET_S = 45

# Gesamt-Budget für die Job-Portal-Abfragen (Bundesagentur). Auch dieser gather war
# ungebremst, eine hängende Portal-API darf den Lauf nicht einfrieren.
PORTAL_FETCH_BUDGET_S = 60

# So viele Stellen werden je Lauf höchstens ausführlich bewertet. Bei mehr Kandidaten
# entscheidet vorher ein schneller Textvergleich, welche das sind.
PRERANK_TOP_N = 120

# Obergrenze für die best-effort-Karriereseiten-Anreicherung der BA-Arbeitgeber im
# SCHNELLEN On-Demand-Pfad (perf): das berufsfeld-first-Inventar liefert hunderte
# Arbeitgeber, alle ihre Karriereseiten synchron zu crawlen würde den Sofortlauf auf
# Minuten aufblähen. Tiefe Abdeckung über das ganze Set gehört in den Radar-Folge-Plan.
CAREER_ENRICH_MAX = 15

# Direktlink-Upgrade (Ziel: „direkt beim Job landen" ohne 404): vor dem Speichern wird
# für die zu speichernden BA-Jobs der externe Direktlink kurz geprüft; lebt er, ersetzt
# er die BA-Detailseite, sonst bleibt es fail-safe bei der stabilen BA-Seite. Nur die
# (kleine) SAVE-Menge wird geprüft, nebenläufig gedeckelt.
URL_VERIFY_CONCURRENCY = 12
URL_VERIFY_TIMEOUT_S = 4.0

# Umkreis, wenn keiner angegeben ist (0 oder weniger)
DEFAULT_RADIUS_KM = 50

# Höchstens so viele Firmen aus der Firmensuche werden aufgelöst und besucht
MAX_COMPANIES = 500

# Wie viele Aufgaben je Schritt gleichzeitig laufen
DOMAIN_CONCURRENCY = 25     # mehr führt bei der Domain-Suche schnell zu Sperren
CRAWL_CONCURRENCY = 64
EMPLOYER_CONCURRENCY = 20
MATCH_CONCURRENCY = 5       # gleichzeitige Bewertungen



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
    Diese müssen ALLE im Jobtext vorkommen, verhindert Fuzzy-Treffer."""
    if not profession.strip():
        return set()
    stopwords = {"und", "oder", "für", "der", "die", "das", "mit", "von", "auf", "ein", "eine", "m/w/d", "gn", "w/m/d"}
    return {w.lower() for w in re.split(r'\W+', profession) if w and len(w) > 2 and w.lower() not in stopwords}


def _build_portal_keywords(profession: str, max_total: int = 6) -> list[str]:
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


# Wie oft die WAL-Verbindung beim inkrementellen Streaming committet wird.
# Jeder gespeicherte Job emittiert SOFORT ein `job_scored`-Event (Treffer erscheinen
# früh im Dashboard), aber ein commit-pro-Job würde fsync + FTS-Trigger pathologisch
# vervielfachen. Daher: ein commit alle N Jobs (und ein finaler commit am Schleifenende).
# 10 ist ein bewusster Kompromiss, klein genug, dass ein Absturz wenig verliert,
# groß genug, dass der I/O-Overhead je gestreamtem Treffer vernachlässigbar bleibt.
JOB_SAVE_COMMIT_BATCH = 10


def _distance_km(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    """Luftlinie zwischen zwei Koordinaten (Haversine)."""
    p1, p2 = math.radians(lat1), math.radians(lat2)
    a = (math.sin((p2 - p1) / 2) ** 2
         + math.cos(p1) * math.cos(p2) * math.sin(math.radians(lon2 - lon1) / 2) ** 2)
    return 6371 * 2 * math.asin(math.sqrt(a))


def _load_reserve_companies(user_id: int, locations: list[SearchLocation], radius_km: int) -> list[dict]:
    """Gespeicherte Firmen des Nutzers, die zum aktuellen Suchort passen.

    Reserve für den Fall, dass OpenStreetMap nichts liefert. Firmen mit Koordinaten
    müssen im Umkreis liegen, bei Firmen ohne Koordinaten entscheidet der Ortsname.
    """
    conn = get_db_connection()
    try:
        rows = conn.execute(
            "SELECT name, domain, street, city, postcode, latitude, longitude FROM companies "
            "WHERE user_id = ? AND domain != ''", (user_id,)
        ).fetchall()
    finally:
        conn.close()

    city_names = {loc.name.lower() for loc in locations}

    def fits(row: sqlite3.Row) -> bool:
        if row["latitude"] and row["longitude"]:
            return any(_distance_km(row["latitude"], row["longitude"], loc.lat, loc.lon) <= radius_km
                       for loc in locations)
        return (row["city"] or "").lower() in city_names

    return [
        {"name": r["name"], "website": r["domain"], "street": r["street"], "city": r["city"],
         "postcode": r["postcode"], "latitude": r["latitude"], "longitude": r["longitude"]}
        for r in rows if fits(r)
    ]


async def _resolve_direct_urls(jobs: list[dict]) -> None:
    """Direktlink-Upgrade für BA-Jobs (Ziel: direkt beim Arbeitgeber landen).

    Für jeden Job, dessen aktueller Link die BA-Detailseite ist, aber ein externer
    Direktlink (kein Aggregator) vorliegt, wird dieser kurz geprüft. Lebt er, ersetzt
    er die BA-Seite (Upgrade auf Direktlink); ist er tot/unerreichbar, bleibt es bei
    der stabilen BA-Seite, so wird NIE ein 404 verlinkt. Nur die übergebene (kleine)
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

    async def _resolve(job: dict) -> str:
        async with sem:
            return await resolve_live_url(job["externe_url"], URL_VERIFY_TIMEOUT_S)

    resolved = await asyncio.gather(*[_resolve(j) for j in targets], return_exceptions=True)
    finals = [url if isinstance(url, str) else "" for url in resolved]
    # Die Adresse ist je Nutzer eindeutig in der Datenbank. Enden mehrere Stellen auf derselben
    # Seite (etwa der Stellenübersicht), würde eine die andere überschreiben.
    taken = Counter(finals) + Counter(j.get("url") for j in jobs)
    for job, final in zip(targets, finals, strict=True):
        if final and taken[final] == 1:
            job["url"] = final  # bestätigt lebend → finale, bereinigte Bewerbungs-URL


def _persist_and_emit_job(cursor: sqlite3.Cursor, job: dict, evaluation: JobFitEvaluation, user_id: int) -> dict:
    """Speichert EINEN bewerteten Job inkrementell und baut das Event-Payload.

    Schreibt die Zeile über denselben Cursor wie der aufrufende Lauf (das Commit
    übernimmt der Aufruf gebündelt, siehe ``JOB_SAVE_COMMIT_BATCH``). Gibt das
    ``job_scored``-Payload mit genau den Feldern zurück, die das Dashboard zum
    Anhängen einer Job-Karte braucht, der Aufrufer hängt nur ``task_id`` an und
    routet über ``broadcast_status`` an den Eigentümer-Socket.

    Wirft KEINE DB-Exceptions weiter: der Aufrufer behandelt Fehler (ein einzelner
    Speicherfehler darf den Streaming-Lauf nicht abbrechen).
    """
    # Vermittler-Flag fürs Live-Stream-Badge. get_jobs leitet es zur Lesezeit erneut
    # aus company_name/raw_text ab (write-path-fest), daher hier NICHT in parsed_json
    # persistiert (sonst würde recalculate_all_job_scores es überschreiben).
    is_staffing = is_staffing_agency(job.get("company_name") or "", job.get("raw_text") or "")

    # letzte Schranke vor der DB. Eine javascript:/data:-URL würde im
    # Dashboard per window.open ausgeführt. Der Aufrufer fängt den Fehler und loggt.
    if not is_safe_http_url(job.get("url")):
        raise ValueError(f"unsichere Job-URL verworfen: {str(job.get('url'))[:80]!r}")

    # Konflikt-Ziel ist (user_id, url) gemäß Composite-UNIQUE,
    # ein zweiter Scan desselben Nutzers + URL aktualisiert die Zeile.
    cursor.execute("""
        INSERT INTO jobs (user_id, company_id, title, raw_text, parsed_json, fit_score, matching_reasons, url, status, published_date, expires_at, salary_min, salary_max, source_count, source)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'new', ?, ?, ?, ?, ?, ?)
        ON CONFLICT(user_id, url) DO UPDATE SET
            company_id = excluded.company_id,
            title = excluded.title,
            raw_text = excluded.raw_text,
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
        json.dumps(evaluation.model_dump(), ensure_ascii=False),
        evaluation.fit_score,
        json.dumps({"pros": evaluation.pros, "cons": evaluation.cons, "red_flags": evaluation.red_flags}, ensure_ascii=False),
        job["url"],
        job.get("published_date") or "",
        job.get("expires_at") or "",
        job.get("salary_min"),
        job.get("salary_max"),
        job.get("source_count", 1),
        # Herkunft persistieren (career_page | bundesagentur)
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
        except sqlite3.Error as e:
            print(f"[Scheduler] Firmenname zu {job['company_id']} nicht lesbar: {e}")

    # Die persistierte Zeilen-ID nachschlagen und ins Payload aufnehmen.
    # Ohne sie hat das Frontend id:null und Pro-Zeilen-Aktionen (Status setzen,
    # Ablehnen etc.) treffen die falsche/keine Zeile. Eindeutig über
    # (user_id, url) gemäß Composite-UNIQUE.
    persisted_id = None
    try:
        cursor.execute(
            "SELECT id FROM jobs WHERE user_id = ? AND url = ?",
            (user_id, job["url"]),
        )
        idrow = cursor.fetchone()
        if idrow:
            persisted_id = idrow[0]
    except sqlite3.Error as e:
        print(f"[Scheduler] ID der gespeicherten Stelle nicht lesbar: {e}")

    # Display-Felder fürs Anhängen einer Job-Karte im Frontend. Bewusst
    # leichtgewichtig, der `completed`-Handler lädt am Ende noch einmal voll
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


# Stichwörter im Firmennamen, die zur gesuchten Richtung passen. Der erste Eintrag, dessen
# Auslöser in der Richtung vorkommt, entscheidet über die Reihenfolge beim Crawlen.
DIRECTION_KEYWORDS = [
    (("it", "software", "entwickl"),
     ("it", "software", "system", "tech", "digital", "informatik", "computer", "solution", "consulting",
      "web", "cloud", "data", "code", "dev", "mobility", "automotive", "telecom")),
    (("beratung", "consult"),
     ("consulting", "beratung", "partner", "concept", "management", "strategie", "institut")),
    (("engineering", "ingenieur", "technik"),
     ("engineering", "ingenieur", "technik", "maschinenbau", "konstruktion", "automation", "industrial",
      "solutions")),
    (("logistik", "logistics"),
     ("logistik", "logistics", "transport", "spedition", "supply", "lager", "distribution")),
    (("gesundheit", "health", "medizin"),
     ("health", "medizin", "klinik", "pharma", "med", "care", "gesundheit")),
]


def _company_relevance(company_name: str, direction: str) -> int:
    """Anzahl der Stichwörter im Firmennamen, die zur gesuchten Richtung passen."""
    direction, name = direction.lower(), company_name.lower()
    for triggers, keywords in DIRECTION_KEYWORDS:
        if any(t in direction for t in triggers):
            return sum(kw in name for kw in keywords)
    return 0


def _select_employers(companies: list[dict], cities: list[str], direction: str) -> list[dict]:
    """Wirft Ortsnamen und branchenfremde Einträge raus und sortiert den Rest nach Relevanz."""
    city_names = {c.lower().strip() for c in cities}

    def is_employer(company: dict) -> bool:
        name = company["name"].lower()
        return name not in city_names and not any(kw in name for kw in BAD_COMPANY_KEYWORDS)

    kept = [c for c in companies if is_employer(c)]
    if len(kept) < len(companies):
        print(f"[Scheduler] {len(companies) - len(kept)} branchenfremde/Nicht-Arbeitgeber-Einträge ausgeschlossen.")
    return sorted(kept, key=lambda c: _company_relevance(c["name"], direction), reverse=True)


def _store_company(cursor: sqlite3.Cursor, user_id: int, name: str, domain: str = "", street: str = "", city: str = "",
                   postcode: str = "", latitude: float = 0.0, longitude: float = 0.0) -> int:
    """Legt die Firma an oder ergänzt bei einer bekannten die noch leeren Angaben. Gibt die ID zurück."""
    cursor.execute("""
        INSERT INTO companies (user_id, name, domain, street, city, postcode, latitude, longitude)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?)
        ON CONFLICT(user_id, name) DO UPDATE SET
            domain = COALESCE(NULLIF(domain, ''), excluded.domain),
            street = COALESCE(NULLIF(street, ''), excluded.street),
            city = COALESCE(NULLIF(city, ''), excluded.city),
            postcode = COALESCE(NULLIF(postcode, ''), excluded.postcode),
            latitude = COALESCE(NULLIF(latitude, 0), excluded.latitude),
            longitude = COALESCE(NULLIF(longitude, 0), excluded.longitude)
    """, (user_id, name, domain, street, city, postcode, latitude, longitude))
    return cursor.execute("SELECT id FROM companies WHERE user_id = ? AND name = ?", (user_id, name)).fetchone()[0]


async def _gather_within_budget(tasks: list[asyncio.Task], budget_s: float | None, label: str) -> list[dict]:
    """Sammelt die Treffer aller Aufgaben ein, die innerhalb des Budgets fertig werden.

    Der Rest wird abgebrochen, eine gescheiterte Aufgabe wird protokolliert. So kann
    eine einzelne hängende Quelle weder den Lauf anhalten noch fertige Treffer kosten.
    ``budget_s=None`` wartet auf alle.
    """
    if not tasks:
        return []
    _, pending = await asyncio.wait(tasks, timeout=budget_s)
    if pending:
        print(f"[Scheduler] {label}: Budget ({budget_s}s) überschritten, "
              f"{len(pending)} von {len(tasks)} Abfragen abgebrochen.")
        for task in pending:
            task.cancel()
        await asyncio.gather(*pending, return_exceptions=True)

    results: list[dict] = []
    for task in tasks:
        if task in pending or task.cancelled():
            continue
        if task.exception():
            print(f"[Scheduler] {label}: Abfrage gescheitert: {task.exception()!r}")
        else:
            results.extend(task.result())
    return results


class ResearchRun:
    """Ein einzelner Suchlauf, vom Suchort bis zu den gespeicherten Stellen.

    ``run`` zeigt den Ablauf, jeder Schritt ist eine eigene Methode. Fortschritt geht
    über ``send`` an den Eigentümer des Laufs.
    """

    def __init__(self, task_id: str, criteria: dict, user_id: int, send: Callable[[dict], Awaitable[None]]):
        self.task_id = task_id
        self.criteria = criteria
        self.user_id = user_id
        self.send = send

        radius_km = int(criteria.get("radius_km", 25))
        self.radius_km = radius_km if radius_km > 0 else DEFAULT_RADIUS_KM
        self.industry = (criteria.get("industry") or "").strip() or "IT"
        self.profession = (criteria.get("profession") or "").strip()
        # "Sonstiges" heißt: branchenübergreifend suchen, ohne Vorgabe
        self.any_industry = self.industry.lower() in ("sonstiges", "other", "allgemein")
        self.direction = self.profession or ("" if self.any_industry else self.industry)

        self.core_keywords = _build_core_keywords(self.profession)
        self.profession_keywords = _build_profession_keywords(self.profession)

        self.locations: list[SearchLocation] = []
        self.cities: list[str] = []
        self.companies: dict[str, dict] = {}  # Firmen dieses Laufs, gespeichert werden sie erst in _save
        self.background_tasks: list[asyncio.Task] = []
        self.portals_failed = False

    async def run(self) -> None:
        await self._report("geocoding", 5, "Ermittle Koordinaten und starte Job-Portal-Abfragen...")
        missing = await self._locate()
        portal_tasks = self._start_portal_search()
        await self._report("geocoding_complete", 10,
                           f"Suche rund um {', '.join(self.cities)}."
                           + (f" Ort nicht gefunden: {', '.join(missing)}." if missing else ""))

        employers = _select_employers(await self._discover_companies(), self.cities, self.direction)
        companies = await self._resolve_domains(employers[:MAX_COMPANIES])
        for company in companies:
            self._remember_company(company["name"], company["website"], company)
        await self._report("resolving_complete", 45,
                           f"{len(companies)} Webpräsenzen verifiziert und zum Crawlen freigegeben!")

        jobs = await self._collect_jobs(companies, portal_tasks)
        unique_jobs = await self._deduplicate(jobs)

        profile = self._load_profile()
        reference = self._profile_reference(profile)
        candidates = self._prerank(unique_jobs, reference)
        evaluated = await self._evaluate(candidates, profile, reference)
        saved = await self._save(evaluated)

        await self._finish(saved, {
            "companies": len(employers),
            "inventory": len(unique_jobs),
            "jobs_evaluated": len(candidates),
            "jobs_saved": saved,
            "jobs_skipped_low": sum(not _is_worth_saving(ev) for _, ev in evaluated),
            "portals_failed": self.portals_failed,
        })

    def cancel_background_tasks(self) -> None:
        """Bricht Abfragen ab, die nach einem Fehler noch laufen würden."""
        for task in self.background_tasks:
            if not task.done():
                task.cancel()

    async def _report(self, step: str, progress: int, message: str, **extra: Any) -> None:
        await self.send({"task_id": self.task_id, "step": step, "progress": progress, "message": message, **extra})

    def _spawn(self, coroutines: Iterable[Coroutine]) -> list[asyncio.Task]:
        tasks = [asyncio.create_task(c) for c in coroutines]
        self.background_tasks.extend(tasks)
        return tasks

    # --- Suchort und Job-Portale -------------------------------------------------

    async def _locate(self) -> list[str]:
        """Setzt die Suchorte und gibt die nicht gefundenen Namen zurück."""
        # Der Endpunkt hat den Ort schon aufgelöst; direkte Aufrufer nicht.
        self.locations = self.criteria.get("locations") or []
        missing = self.criteria.get("missing_locations") or []
        if not self.locations:
            self.locations, missing = await locate_search_cities(self.criteria.get("city"))
        self.cities = [loc.name for loc in self.locations]
        return missing

    def _start_portal_search(self) -> list[asyncio.Task]:
        """Startet je Ort eine Portal-Abfrage, die neben der Firmensuche läuft.

        Lässt sich der Beruf einem Berufsfeld zuordnen, kommt das lokale Angebot des
        ganzen Felds (der Beruf sortiert dann, statt zu filtern). Sonst wird nach dem
        Begriff und seinen Synonymen gesucht.
        """
        fields = map_profession_to_berufsfelder(self.direction)
        if fields:
            print(f"[Scheduler] Berufsfeld-first: {self.direction!r} -> {fields}")
            return self._spawn(fetch_local_inventory(fields, city, self.radius_km) for city in self.cities)
        keywords = _build_portal_keywords(self.direction)
        print(f"[Scheduler] Kein Berufsfeld für {self.direction!r}, suche nach: {keywords}")
        return self._spawn(fetch_portal_jobs(keywords, city, self.radius_km, max_per_portal=100)
                           for city in self.cities)

    # --- Firmen finden -----------------------------------------------------------

    async def _discover_companies(self) -> list[dict]:
        await self._report("discovery", 15,
                           f"Suche nach {self.industry}-Unternehmen auf OpenStreetMap "
                           f"für {len(self.cities)} Standorte...")
        industry = "Sonstiges" if self.any_industry else self.industry
        by_name: dict[str, dict] = {}
        for loc in self.locations:
            for company in await DiscoveryEngine.search_osm_companies(loc.lat, loc.lon, self.radius_km, industry):
                by_name.setdefault(company["name"].lower().strip(), company)
        companies = list(by_name.values())

        if not companies:
            companies = _load_reserve_companies(self.user_id, self.locations, self.radius_km)
            if companies:
                await self._report("discovery_complete", 25,
                                   f"OpenStreetMap liefert gerade keine Firmen. Nutze {len(companies)} "
                                   "gespeicherte Firmen aus früheren Suchläufen...")
            else:
                await self._report("info", 25,
                                   "OpenStreetMap liefert keine Firmen, nutze die Job-Portale direkt...")
        await self._report("discovery_complete", 25, f"{len(companies)} Unternehmen im Wunschumkreis lokalisiert!")
        return companies

    async def _resolve_domains(self, companies: list[dict]) -> list[dict]:
        """Ergänzt fehlende Web-Adressen und behält nur Firmen, die eine haben."""
        await self._report("resolving", 30, "Ermittle offizielle Web-Domains der Unternehmen...")
        slots = asyncio.Semaphore(DOMAIN_CONCURRENCY)

        async def resolve(idx: int, company: dict) -> None:
            async with slots:
                await self._report("resolving", int(30 + idx / len(companies) * 15),
                                   f"Verifiziere Domain für: {company['name']}...")
                if not company.get("website"):
                    company["website"] = await DomainResolver.resolve_domain(company["name"])

        await asyncio.gather(*self._spawn(resolve(i, c) for i, c in enumerate(companies, 1)))
        return [c for c in companies if c["website"]]

    def _remember_company(self, name: str, domain: str, address: dict | None = None) -> None:
        """Merkt eine Firma für das Speichern vor. Ohne Adresse gilt der Suchort.

        Der erste Eintrag bleibt: Firmen aus OpenStreetMap kommen zuerst und haben
        eine Anschrift, der spätere Fund über die Portale kennt nur den Suchort.
        """
        if name in self.companies:
            return
        address = address or {"city": self.cities[0]}
        self.companies[name] = {
            "domain": domain,
            **{field: address.get(field) or "" for field in ("street", "city", "postcode")},
            **{field: address.get(field) or 0.0 for field in ("latitude", "longitude")},
        }

    # --- Stellen einsammeln ------------------------------------------------------

    async def _collect_jobs(self, companies: list[dict], portal_tasks: list[asyncio.Task]) -> list[dict]:
        """Stellen von den Karriereseiten, aus den Portalen und von deren Arbeitgebern."""
        await self._report("crawling", 50,
                           "Starte den asynchronen Breitensuche-Crawler auf den Karriereseiten (Parallel)...")
        await self._report("crawling", 52, "Warte auf Ergebnisse der Bundesagentur...")
        slots = asyncio.Semaphore(CRAWL_CONCURRENCY)

        async def crawl(idx: int, company: dict) -> list[dict]:
            async with slots:
                await self._report("crawling", int(50 + idx / len(companies) * 25),
                                   f"Crawle Karriereseiten von: {company['name']}...")
                return await self._crawl_career_page(company["name"], company["website"], max_pages=30)

        # Hier ohne Gesamtbudget: jede Firma hat ihr eigenes (COMPANY_CRAWL_BUDGET_S).
        crawled = await _gather_within_budget(
            self._spawn(crawl(i, c) for i, c in enumerate(companies, 1)), None, "Karriereseiten")

        portal_raw = await _gather_within_budget(portal_tasks, PORTAL_FETCH_BUDGET_S, "Job-Portale")
        self.portals_failed = all(t.cancelled() or t.exception() for t in portal_tasks)
        portal_jobs = self._to_portal_jobs(portal_raw)
        await self._report("crawling", 73,
                           ("Die Bundesagentur ist gerade nicht erreichbar. " if self.portals_failed
                            else f"{len(portal_jobs)} Stellen von Job-Portalen geladen. ") +
                           "Crawle Karriereseiten der gefundenen Arbeitgeber...")
        enriched = await self._crawl_portal_employers(portal_raw, companies)
        return crawled + enriched + portal_jobs

    @staticmethod
    def _to_portal_jobs(raw_jobs: list[dict]) -> list[dict]:
        """Portal-Stellen im selben Format wie die von den Karriereseiten."""
        return [
            {
                "company_name": (j.get("company_name") or "").strip() or UNKNOWN_EMPLOYER,
                "title": choose_title(j["title"], j["raw_text"]),
                "raw_text": j["raw_text"],
                "url": j["url"],
                "ba_url": j.get("ba_url", ""),
                "externe_url": j.get("externe_url", ""),
                "job_city": j.get("job_city", ""),
                "source": j.get("source", "bundesagentur"),
                "published_date": j.get("published_date", ""),
                "expires_at": j.get("expires_at", ""),
                "salary_min": j.get("salary_min"),
                "salary_max": j.get("salary_max"),
            }
            for j in raw_jobs
        ]

    async def _crawl_portal_employers(self, portal_raw: list[dict], companies: list[dict]) -> list[dict]:
        """Besucht zusätzlich die Karriereseiten einiger Arbeitgeber aus den Portalen."""
        visited = {c["website"].lower() for c in companies}
        ba_company_names = extract_unique_companies(portal_raw)
        slots = asyncio.Semaphore(EMPLOYER_CONCURRENCY)

        async def crawl(name: str) -> list[dict]:
            async with slots:
                domain = await DomainResolver.resolve_domain(name)
                if not domain or domain.lower() in visited:
                    return []
                visited.add(domain.lower())
                self._remember_company(name, domain)
                return await self._crawl_career_page(name, domain, max_pages=25)

        return await _gather_within_budget(
            self._spawn(crawl(name) for name in ba_company_names[:CAREER_ENRICH_MAX]),
            PORTAL_FETCH_BUDGET_S, "Karriereseiten der Portal-Arbeitgeber")

    async def _crawl_career_page(self, name: str, url: str, max_pages: int) -> list[dict]:
        """Passende Stellen einer Firma. Fehler und Zeitüberschreitung kosten nur diese Firma."""
        try:
            segments = await asyncio.wait_for(
                CareerCrawler.discover_jobs(url, max_depth=2, max_pages=max_pages),
                timeout=COMPANY_CRAWL_BUDGET_S)
            return [
                {
                    "company_name": name,
                    "title": title_from_text(text),
                    "raw_text": text,
                    # Fehlerhafte Seitendaten liefern statt der Adresse auch mal ein Objekt
                    "url": job_url if isinstance(job_url, str) and job_url else url,
                    "source": "career_page",
                }
                for text, job_url in segments if self._matches_profession(text)
            ]
        except TimeoutError:
            print(f"[Crawler] {name}: Budget ({COMPANY_CRAWL_BUDGET_S}s) überschritten, übersprungen.")
        except Exception as e:  # noqa: BLE001 (fremde Seite: jeder Fehler kostet nur diese Firma)
            print(f"[Crawler] Fehler bei {name}: {e}")
        return []

    def _matches_profession(self, text: str) -> bool:
        """Alle Kernwörter der Suche kommen vor, oder mindestens ein Synonym."""
        if not self.core_keywords:
            return True
        lower = text.lower()
        compact = re.sub(r'[-\s]+', '', lower)
        return (all(kw in lower or kw in compact for kw in self.core_keywords)
                or any(kw in lower for kw in self.profession_keywords if len(kw) > 3))

    # --- Bewerten und speichern --------------------------------------------------

    async def _deduplicate(self, jobs: list[dict]) -> list[dict]:
        await self._report("matching", 75, "Filtere doppelte Stellenanzeigen heraus...")
        unique = MatchingEngine.deduplicate_jobs(jobs, threshold=0.75)
        # Unsichere Adressen hat die Dubletten-Prüfung geleert. Raus damit, bevor sie bewertet werden.
        safe = [j for j in unique if is_safe_http_url(j.get("url"))]
        if len(safe) < len(unique):
            print(f"[Scheduler] {len(unique) - len(safe)} Jobs ohne sichere http(s)-URL verworfen.")
        await self._report("matching", 80,
                           f"Deduplizierung beendet: {len(safe)} einzigartige Stellen verbleiben. "
                           "Starte Bewertung...")
        return safe

    def _load_profile(self) -> dict:
        """Profil des Nutzers, ergänzt um die Angaben dieses Laufs, wo es Lücken hat."""
        profile = {"skills": [], "target_roles": [self.direction], "locations": self.cities,
                   "radius_km": self.radius_km}
        conn = get_db_connection()
        try:
            row = conn.execute("SELECT parsed_json FROM user_profile WHERE user_id = ? ORDER BY id DESC LIMIT 1",
                               (self.user_id,)).fetchone()
        finally:
            conn.close()
        if row:
            try:
                stored = json.loads(row[0])
                if isinstance(stored, dict):
                    profile.update(stored)
            except (TypeError, ValueError) as e:
                print(f"[Scheduler] Gespeichertes Profil nicht lesbar, nutze die Suchangaben: {e}")
        return profile

    def _profile_reference(self, profile: dict) -> str:
        """Vergleichstext für die schnelle Vorauswahl.

        Der Textvergleich kennt nur gleiche Wörter. Synonyme der Rollen kommen deshalb
        dazu, sonst fielen verwandte Berufe durch. Auch der Freitext „was mir wichtig
        ist“ (priorities_text) zählt mit.
        """
        roles = profile.get("target_roles", [])
        direction = [self.direction] if self.direction else []
        priorities_text = profile.get("priorities_text") or ""
        synonyms = set()
        for role in roles + direction:
            if role:
                synonyms |= JobThesaurus.get_synonyms(role)
        return " ".join(roles + profile.get("skills", []) + direction
                        + ([priorities_text] if priorities_text else []) + sorted(synonyms))

    def _prerank(self, jobs: list[dict], reference: str) -> list[dict]:
        """Begrenzt die Zahl der Bewertungen auf die ähnlichsten Stellen.

        Die Grenze gilt auch ohne Vergleichstext, sonst wäre die Laufzeit offen.
        """
        if len(jobs) <= PRERANK_TOP_N:
            return jobs
        if reference:
            jobs = sorted(jobs, key=lambda j: _similarity(j, reference), reverse=True)
        print(f"[Scheduler] Vor-Rank: {len(jobs)} Kandidaten -> Top-{PRERANK_TOP_N} für die Bewertung.")
        return jobs[:PRERANK_TOP_N]

    async def _evaluate(self, jobs: list[dict], profile: dict, reference: str) -> list[Evaluated]:
        """Bewertet jede Stelle. ``None`` statt einer Bewertung heißt: unpassend oder gescheitert."""
        await self._report("matching", 80, f"Bewerte {len(jobs)} Stellen...")
        slots = asyncio.Semaphore(MATCH_CONCURRENCY)

        async def evaluate(job: dict) -> Evaluated:
            async with slots:
                if (reference and _similarity(job, reference) < 0.04
                        and MatchingEngine._rule_based_matching(job["raw_text"], profile).fit_score < 25):
                    return job, None
                try:
                    return job, await MatchingEngine.evaluate_fit(
                        job["raw_text"], profile, job_city=job.get("job_city", ""))
                except Exception as e:  # noqa: BLE001 (eine kaputte Anzeige darf den Lauf nicht abbrechen)
                    print(f"[Matching Error] {e}")
                    return job, None

        return await asyncio.gather(*self._spawn(evaluate(j) for j in jobs))

    @property
    def replaces_previous(self) -> bool:
        """Ein Lauf ohne Bundesagentur ist unvollständig und ergänzt den Bestand nur."""
        return self.criteria.get("clear_previous", True) and not self.portals_failed

    async def _save(self, evaluated: list[Evaluated]) -> int:
        """Speichert passende Stellen und meldet jede sofort ans Dashboard. Gibt die Anzahl zurück.

        Der bisherige Bestand weicht erst, wenn dieser Lauf Ersatz hat: Löschen, Firmen und die
        ersten neuen Stellen stehen in einer Transaktion. Ohne eine einzige gespeicherte Stelle
        wird alles zurückgerollt, dann kommen nur die gefundenen Firmen als Reserve dazu.
        """
        to_save = [(job, ev) for job, ev in evaluated if _is_worth_saving(ev)]
        if to_save:
            await self._report("matching", 80, "Prüfe Job-Links…")
            await _resolve_direct_urls([job for job, _ in to_save])

        saved = since_commit = 0
        conn = get_db_connection()
        try:
            cursor = conn.cursor()
            if self.replaces_previous:
                cursor.execute("DELETE FROM jobs WHERE user_id = ?", (self.user_id,))
                cursor.execute("DELETE FROM companies WHERE user_id = ?", (self.user_id,))
            self._store_companies(cursor)
            for i, (job, evaluation) in enumerate(to_save, 1):
                await self._report("matching", int(80 + i / len(to_save) * 18),
                                   f"Speichere: {job['title'][:40]} ({evaluation.fit_score}%)")
                try:
                    evaluation.title = job["title"]  # die Quelle kennt den Titel besser als die Bewertung
                    job["company_id"] = _store_company(cursor, self.user_id, job["company_name"],
                                                       city=job.get("job_city") or self.cities[0])
                    event = _persist_and_emit_job(cursor, job, evaluation, self.user_id)
                    saved += 1
                    since_commit += 1
                    if since_commit >= JOB_SAVE_COMMIT_BATCH:
                        # Vor dem Commit zurücksetzen: scheitert er (Datenbank gesperrt), würde es
                        # sonst jede weitere Stelle erneut versuchen. Der letzte Commit holt alles nach.
                        since_commit = 0
                        conn.commit()
                    await self.send({**event, "task_id": self.task_id})
                except Exception as e:  # noqa: BLE001 (eine nicht speicherbare Stelle, die übrigen zählen weiter)
                    print(f"[Scheduler DB Error - Jobs Save] {e}")
            if not saved:
                conn.rollback()
                self._store_companies(cursor)
            conn.commit()
        finally:
            conn.close()
        print(f"[Scheduler] {saved} Stellen gespeichert, "
              f"{len(evaluated) - len(to_save)} unpassende (<{MIN_SAVE_SCORE}%) verworfen.")
        return saved

    def _store_companies(self, cursor: sqlite3.Cursor) -> None:
        for name, details in self.companies.items():
            _store_company(cursor, self.user_id, name, **details)

    async def _finish(self, saved: int, stats: dict) -> None:
        """Prüft den Bestand und schickt die Trichter-Zahlen für den Abschlussbericht."""
        validation = run_post_pipeline_validation(self.user_id)
        if validation["warnings"]:
            for warning in validation["warnings"]:
                print(f"[Validator] {warning}")
            await self._report("quality_warning", 100, "Qualitätswarnung: " + " | ".join(validation["warnings"]))
        count = validation["job_count"]
        message = f"Suche abgeschlossen: {count} Stellen im Dashboard."
        if not saved and count:
            message = f"Keine neuen passenden Stellen gefunden. Deine bisherigen Stellen ({count}) bleiben erhalten."
        elif self.portals_failed and count > saved:
            message = (f"Die Bundesagentur war nicht erreichbar. {saved} Stellen von Karriereseiten sind da, "
                       f"deine bisherigen bleiben erhalten.")
        await self._report("completed", 100, message,
                           stats={**stats, "job_count": validation["job_count"], "min_score": MIN_SAVE_SCORE})


def _similarity(job: dict, reference: str) -> float:
    return MatchingEngine.calculate_cosine_similarity(f"{job['title']} {job['raw_text'][:400]}", reference)


def _is_worth_saving(evaluation: JobFitEvaluation | None) -> TypeGuard[JobFitEvaluation]:
    return evaluation is not None and evaluation.fit_score >= MIN_SAVE_SCORE


class TaskManager:
    def __init__(self) -> None:
        self.active_tasks: dict[str, asyncio.Task] = {}
        # Mehrnutzer-Isolation: Sockets pro user_id statt einer flachen Liste,
        # damit Fortschritts-Events nur den Eigentümer erreichen. task_id -> user_id
        # bildet einen laufenden Task auf seinen Eigentümer ab (für broadcast_status).
        self.user_websockets: dict[int, set[WebSocket]] = {}
        self.task_owner: dict[str, int] = {}

    async def register_websocket(self, websocket: WebSocket, user_id: int) -> None:
        """Registriert eine neue, bereits authentifizierte WebSocket-Verbindung.

        Das ``accept()`` passiert im Endpunkt nach erfolgreicher Session-Prüfung;
        hier wird die Verbindung nur dem Eigentümer zugeordnet.
        """
        self.user_websockets.setdefault(user_id, set()).add(websocket)
        print(f"[WebSocket] Client verbunden (user={user_id}, "
              f"{len(self.user_websockets.get(user_id, []))} für diesen Nutzer)")

    async def unregister_websocket(self, websocket: WebSocket, user_id: int) -> None:
        """Entfernt eine geschlossene WebSocket-Verbindung des Nutzers."""
        sockets = self.user_websockets.get(user_id)
        if sockets and websocket in sockets:
            sockets.discard(websocket)
            if not sockets:
                del self.user_websockets[user_id]
            print(f"[WebSocket] Client getrennt (user={user_id})")

    async def broadcast_status(self, message: dict) -> None:
        """Sendet Fortschrittsberichte NUR an die Sockets des Task-Eigentümers.

        Der Eigentümer wird über ``task_id`` aufgelöst, clientseitiges
        ``task_id``-Filtern ist nicht mehr die Sicherheitsgrenze.
        """
        task_id = message.get("task_id")
        owner = self.task_owner.get(task_id or "")
        if owner is None:
            return  # kein bekannter Eigentümer -> nichts senden (kein Leck)
        sockets = self.user_websockets.get(owner)
        if not sockets:
            return
        for ws in list(sockets):
            try:
                await ws.send_json(message)
            except Exception:  # noqa: BLE001 (Verbindung ist weg, egal mit welchem Fehler)
                sockets.discard(ws)

    def start_deep_research(self, criteria: dict, user_id: int) -> str:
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

    async def _run_research_pipeline(self, task_id: str, criteria: dict, user_id: int) -> None:
        """Führt einen Suchlauf aus und meldet Fehler an den Eigentümer."""
        async def fail(message: str) -> None:
            await self.broadcast_status({"task_id": task_id, "step": "failed", "progress": 100, "message": message})

        run = None
        try:
            run = ResearchRun(task_id, criteria, user_id, self.broadcast_status)
            await run.run()
        except SearchLocationError as e:
            await fail(str(e))
        except Exception as e:  # noqa: BLE001 (letzte Instanz: das Dashboard wartet auf eine Meldung)
            print(f"[Scheduler Pipeline Error] {e!r}")
            await fail("Der Suchlauf ist an einem internen Fehler gescheitert. Einzelheiten stehen im Server-Protokoll.")
        finally:
            if run:
                run.cancel_background_tasks()
            self.active_tasks.pop(task_id, None)
            # Erst nach der letzten Meldung: sie braucht die Zuordnung zum Eigentümer.
            self.task_owner.pop(task_id, None)


task_manager = TaskManager()
