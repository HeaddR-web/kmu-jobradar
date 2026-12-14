import asyncio
import html
import logging
import os
import re
from datetime import datetime, timedelta, timezone
from typing import Dict, List, Union
from urllib.parse import quote, urlsplit, urlunsplit, parse_qsl, urlencode

import httpx

from matching_engine import is_aggregator_url, is_trusted_ats_url

logger = logging.getLogger(__name__)


# Tracking-/Klick-Parameter, die aus Bewerbungslinks entfernt werden, damit der
# Nutzer auf der kanonischen Bewerbungsseite landet statt auf einem Tracking-Link.
_TRACKING_PARAMS = {
    "utm_source", "utm_medium", "utm_campaign", "utm_term", "utm_content",
    "gclid", "fbclid", "mc_cid", "mc_eid", "igshid", "ref", "source", "src",
}


def _strip_tracking(url: str) -> str:
    """Entfernt Tracking-Query-Parameter (utm_*, gclid, fbclid, …) aus einer URL."""
    try:
        parts = urlsplit(url)
        if not parts.query:
            return url
        kept = [(k, v) for k, v in parse_qsl(parts.query, keep_blank_values=True)
                if k.lower() not in _TRACKING_PARAMS]
        return urlunsplit(parts._replace(query=urlencode(kept)))
    except Exception:
        return url


async def resolve_live_url(url: str, timeout: float = 4.0) -> str:
    """Prüft Erreichbarkeit und gibt die bereinigte FINALE URL zurück — oder "".

    Folgt Redirects und liefert die Ziel-URL (`resp.url`) ohne Tracking-Parameter,
    damit der Nutzer direkt auf der „letzten" Bewerbungsseite landet statt auf einem
    Redirector/Tracking-Link. Gibt "" zurück, wenn der Link tot/unerreichbar ist —
    lenient: nur 404/410/5xx/Verbindungsfehler gelten als tot (401/403/405/429 =
    lebt, im Browser erreichbar). Ersetzt das frühere ``url_is_alive`` (das nur einen
    bool lieferte). ``verify=False`` wie beim CareerCrawler (viele deutsche KMU-Seiten
    haben kaputte TLS-Zertifikate — vom Nutzer freigegebener Tradeoff)."""
    if not url or not isinstance(url, str) or not url.startswith(("http://", "https://")):
        return ""
    headers = {"User-Agent": "Mozilla/5.0 (compatible; JobRadar/1.0)"}
    try:
        async with httpx.AsyncClient(timeout=timeout, follow_redirects=True, verify=False) as client:
            try:
                resp = await client.head(url, headers=headers)
                if resp.status_code == 405:  # HEAD nicht erlaubt → GET versuchen
                    resp = await client.get(url, headers=headers)
            except Exception:
                resp = await client.get(url, headers=headers)
            if resp.status_code in (404, 410) or resp.status_code >= 500:
                return ""
            final = _strip_tracking(str(resp.url) or url)  # finale URL nach Redirects, bereinigt
            # Auch NACH Redirects kein Aggregator: manche Redirector (z.B. persy.jobs)
            # leiten auf xing/stepstone weiter — dann "" liefern, der Aufrufer bleibt
            # bei der bezahlungsneutralen BA-Detailseite (R4/AE1).
            if is_aggregator_url(final):
                return ""
            return final
    except Exception:
        return ""


def _calculate_expiry(published_date: str, days: int = 60) -> str:
    """Berechnet Ablaufdatum: published_date + days (Fallback: jetzt + days)."""
    try:
        if published_date:
            pub = datetime.fromisoformat(published_date.replace("Z", "+00:00"))
            if pub.tzinfo is None:
                pub = pub.replace(tzinfo=timezone.utc)
            return (pub + timedelta(days=days)).isoformat()
    except Exception:
        pass
    return (datetime.now(timezone.utc) + timedelta(days=days)).isoformat()


class BundesagenturClient:
    """
    Client für die offizielle REST-API der Bundesagentur für Arbeit.
    Kostenlos, kein API-Key erforderlich.
    Dokumentation: https://jobsuche.api.bund.dev/
    Hinweis: Der 'wo'-Parameter akzeptiert nur PLZ, keine Stadtnamen.
    """
    BASE_URL = "https://rest.arbeitsagentur.de/jobboerse/jobsuche-service/pc/v4/jobs"
    HEADERS = {
        "User-Agent": "JobRadar/1.0",
        "X-API-Key": "jobboerse-jobsuche",
    }

    # Deckel für die standort-first-Abfrage (U1/KTD3): nicht das ganze Inventar (~6000+)
    # holen, sondern den Kopf der Liste. Tunbar; Recall/Kosten-Tradeoff (siehe Plan-Risks).
    BA_LOCATION_MAX_RESULTS = 400

    # Stadtname (lowercase, umlaute substituiert) → zentrale PLZ
    CITY_TO_PLZ: dict = {
        "berlin": "10115", "hamburg": "20095", "muenchen": "80331", "munich": "80331",
        "koeln": "50667", "cologne": "50667", "frankfurt": "60311", "stuttgart": "70173",
        "duesseldorf": "40210", "dusseldorf": "40210", "leipzig": "04109",
        "dortmund": "44135", "essen": "45127", "bremen": "28195", "dresden": "01067",
        "hannover": "30159", "nuernberg": "90402", "nuremberg": "90402",
        "duisburg": "47051", "bochum": "44777", "wuppertal": "42103",
        "bielefeld": "33602", "bonn": "53111", "muenster": "48143",
        "karlsruhe": "76133", "mannheim": "68159", "augsburg": "86150",
        "wiesbaden": "65183", "gelsenkirchen": "45879", "braunschweig": "38100",
        "chemnitz": "09111", "kiel": "24103", "aachen": "52062", "halle": "06108",
        "magdeburg": "39104", "freiburg": "79098", "krefeld": "47798",
        "luebeck": "23552", "mainz": "55116", "erfurt": "99084",
        "rostock": "18055", "kassel": "34117", "saarbruecken": "66111",
        "heidelberg": "69115", "darmstadt": "64283", "regensburg": "93047",
        "ingolstadt": "85049", "paderborn": "33098", "offenbach": "63065",
        "neuss": "41460", "potsdam": "14467", "leverkusen": "51373",
        "oldenburg": "26122", "osnabrueck": "49074", "solingen": "42651",
        "wien": "1010", "vienna": "1010", "salzburg": "5020",
        "graz": "8010", "linz": "4020", "innsbruck": "6020",
        "zuerich": "8001", "zurich": "8001", "bern": "3011", "basel": "4051",
    }

    @classmethod
    def _city_to_plz(cls, city: str) -> str:
        """Konvertiert einen Stadtnamen in eine PLZ für die BA API."""
        import re
        normalized = city.lower().strip()
        normalized = re.sub(r'[äÄ]', 'ae', normalized)
        normalized = re.sub(r'[öÖ]', 'oe', normalized)
        normalized = re.sub(r'[üÜ]', 'ue', normalized)
        normalized = re.sub(r'ß', 'ss', normalized)
        # Exakter Treffer
        if normalized in cls.CITY_TO_PLZ:
            return cls.CITY_TO_PLZ[normalized]
        # Teilstring-Treffer (z.B. "Düsseldorf-Mitte" → "duesseldorf")
        for key, plz in cls.CITY_TO_PLZ.items():
            if key in normalized:
                return plz
        # Fallback: wenn es schon wie eine PLZ aussieht
        if normalized.isdigit():
            return normalized
        return ""

    @classmethod
    def _parse_stellenangebot(cls, s: Dict, fallback_city: str) -> Dict:
        """Wandelt einen BA-`stellenangebot`-Eintrag in das interne Job-Dict.
        Gemeinsam genutzt von keyword- (`search_jobs`) und standort-basierter
        (`search_jobs_by_location`) Abfrage, damit beide Pfade nicht auseinanderdriften.
        """
        ref_nr = s.get("refnr", "")
        titel = s.get("titel", "Stellenangebot")
        arbeitgeber = s.get("arbeitgeber", "Unbekannt")
        beruf = s.get("beruf", "")  # Normierter Berufsname der BA

        arbeitsort = s.get("arbeitsort", {})
        ort_parts = [
            arbeitsort.get("ort", ""),
            arbeitsort.get("plz", ""),
            arbeitsort.get("region", ""),
        ]
        ort = ", ".join(p for p in ort_parts if p) or fallback_city

        arbeitszeit = s.get("arbeitszeitModelle", [])
        arbeitszeit_str = ", ".join(arbeitszeit) if arbeitszeit else ""
        befristung = s.get("befristung", "")
        eintrittsdatum = s.get("eintrittsdatum", "")
        beschreibung = s.get("kurzbeschreibung") or s.get("stellenbeschreibung") or ""

        parts = [titel]
        if beruf and beruf.lower() not in titel.lower():
            parts.append(f"Berufsbezeichnung: {beruf}")
        parts += [f"Arbeitgeber: {arbeitgeber}", f"Ort: {ort}"]
        if arbeitszeit_str:
            parts.append(f"Arbeitszeit: {arbeitszeit_str}")
        if befristung:
            parts.append(f"Befristung: {befristung}")
        if eintrittsdatum:
            parts.append(f"Eintrittsdatum: {eintrittsdatum}")
        if beschreibung:
            parts.append(beschreibung)
        raw_text = "\n".join(parts)

        # externeUrl = direkte Stelle beim Arbeitgeber (Personio, Workday etc.).
        # ACHTUNG (R4/AE1): häufig zeigt externeUrl aber auf einen Aggregator
        # (Stepstone/Indeed/…). Solche Links dürfen NICHT gespeichert/gezeigt
        # werden — dann auf die arbeitsagentur.de-Detailseite zurückfallen.
        externe_url = s.get("externeUrl", "")
        # refnr url-enkodieren: manche refnrs enthalten Sonderzeichen (z.B. '/'),
        # die roh eingesetzt den Pfad zerlegen und 404 erzeugen würden.
        ba_url = f"https://www.arbeitsagentur.de/jobsuche/jobdetail/{quote(ref_nr, safe='')}" if ref_nr else ""
        # Link-Wahl (fail-safe gegen tote Links): externeUrl NUR direkt zeigen, wenn
        # es ein bekannter, direkter Arbeitgeber-/ATS-Host ist. Aggregatoren und
        # unbekannte/volatile Job-Portale (z.B. online-stellenmarkt.net, das 404t)
        # NICHT verlinken — stattdessen die stabile BA-Detailseite (löst zu 200 auf).
        if externe_url and is_trusted_ats_url(externe_url) and not is_aggregator_url(externe_url):
            url = externe_url            # vertrauenswürdiger Direkt-Link zum Arbeitgeber
        elif ba_url:
            url = ba_url                 # verlässliche arbeitsagentur.de-Detailseite
        else:
            url = externe_url            # letzter Ausweg (refnr-los): besser als gar nichts

        published_date = s.get("aktuelleVeroeffentlichungsdatum", "")

        return {
            "title": titel,
            "company_name": arbeitgeber,
            "job_city": arbeitsort.get("ort", ""),
            "job_plz":  arbeitsort.get("plz", ""),
            "raw_text": raw_text,
            "url": url,
            "externe_url": externe_url,
            "ba_url": ba_url,
            "source": "bundesagentur",
            "published_date": published_date,
            "expires_at": _calculate_expiry(published_date),
            "salary_min": None,
            "salary_max": None,
        }

    @classmethod
    async def search_jobs(cls, keyword: str, city: str, radius_km: int, max_results: int = 100) -> List[Dict]:
        jobs: List[Dict] = []
        page = 1  # BA API ist 1-basiert
        page_size = 50

        wo = cls._city_to_plz(city) or city  # PLZ bevorzugen, sonst Stadtname als Fallback

        async with httpx.AsyncClient(timeout=15) as client:
            while len(jobs) < max_results:
                params = {
                    "was": keyword,
                    "wo": wo,
                    "umkreis": radius_km,
                    "page": page,
                    "size": page_size,
                    "angebotsart": 1,       # Nur reguläre Arbeitsstellen
                    "veroeffentlichtseit": 90,  # Jobs der letzten 90 Tage (60 war in dünnen Märkten zu eng)
                    "zeitarbeit": "false",  # Keine Zeitarbeit/Leiharbeit
                }
                try:
                    resp = await client.get(cls.BASE_URL, params=params, headers=cls.HEADERS)
                    resp.raise_for_status()
                    data = resp.json()
                except Exception as e:
                    logger.warning("[Bundesagentur] Fehler bei Seite %d: %s", page, e)
                    break

                stellenangebote = data.get("stellenangebote") or []
                if not stellenangebote:
                    break

                for s in stellenangebote:
                    jobs.append(cls._parse_stellenangebot(s, city))

                max_ergebnisse = data.get("maxErgebnisse", 0)
                if page * page_size >= min(max_ergebnisse, max_results):
                    break
                page += 1

        logger.info("[Bundesagentur] %d Stellen gefunden für '%s' in '%s'", len(jobs), keyword, city)
        return jobs[:max_results]

    @classmethod
    async def search_jobs_by_location(cls, city: str, radius_km: int, max_results: int = None,
                                      berufsfeld: str = None) -> List[Dict]:
        """Standort-first (U1/KTD1+KTD5): holt das lokale BA-Inventar per Ort+Radius OHNE
        Berufs-Stichwort und OHNE `zeitarbeit`-Filter. Der Beruf wird nachgelagert zum
        Ranking-Signal (nicht Quellfilter); Vermittler werden in der Pipeline getaggt/
        abgewertet (U4), nicht serverseitig weggefiltert (sonst R3 gebrochen).

        `berufsfeld` (optional, aber empfohlen): grenzt serverseitig auf ein BA-Berufsfeld
        ein (z. B. „Informatik"). Ohne Begriff ist die Orts-Abfrage nach Aktualität sortiert
        (kein Sort-Param) und der `max_results`-Deckel würde Nischenrollen wegschneiden —
        deshalb fragt die Pipeline pro gemapptem Berufsfeld ab (siehe berufsfeld_map) und
        vereinigt, statt das volle Inventar zu deckeln.
        """
        if max_results is None:
            max_results = cls.BA_LOCATION_MAX_RESULTS
        jobs: List[Dict] = []
        page = 1
        page_size = 100  # größere Seiten -> weniger Round-Trips beim großen Inventar

        wo = cls._city_to_plz(city) or city

        async with httpx.AsyncClient(timeout=15) as client:
            while len(jobs) < max_results:
                params = {
                    "wo": wo,
                    "umkreis": radius_km,
                    "page": page,
                    "size": page_size,
                    "angebotsart": 1,           # reguläre Stellen (keine Ausbildung)
                    "veroeffentlichtseit": 90,
                    # KEIN "was" (Beruf -> Ranking), KEIN "zeitarbeit" (Vermittler -> U4-Tagging)
                }
                if berufsfeld:
                    params["berufsfeld"] = berufsfeld
                try:
                    resp = await client.get(cls.BASE_URL, params=params, headers=cls.HEADERS)
                    resp.raise_for_status()
                    data = resp.json()
                except Exception as e:
                    logger.warning("[Bundesagentur] Orts-Abfrage Fehler bei Seite %d: %s", page, e)
                    break

                stellenangebote = data.get("stellenangebote") or []
                if not stellenangebote:
                    break

                for s in stellenangebote:
                    jobs.append(cls._parse_stellenangebot(s, city))

                max_ergebnisse = data.get("maxErgebnisse", 0)
                if page * page_size >= min(max_ergebnisse, max_results):
                    break
                page += 1

        logger.info("[Bundesagentur] Orts-Abfrage: %d Stellen im Umkreis %dkm um '%s'", len(jobs), radius_km, city)
        return jobs[:max_results]


class AdzunaClient:
    """
    Client für die Adzuna Jobs API (DACH-Markt, /jobs/de/).
    Kostenloses Konto auf https://developer.adzuna.com/ erstellen.
    ADZUNA_APP_ID und ADZUNA_APP_KEY in backend/.env eintragen.
    """
    BASE_URL = "https://api.adzuna.com/v1/api/jobs/{country}/search/{page}"

    # Deutsch → Englisch Mapping für häufige DACH-Jobtitel
    DE_TO_EN: dict = {
        "assistenz": "assistant",
        "assistent": "assistant",
        "assistentin": "assistant",
        "entwickler": "developer",
        "softwareentwickler": "software developer",
        "software entwickler": "software developer",
        "webentwickler": "web developer",
        "frontend entwickler": "frontend developer",
        "backend entwickler": "backend developer",
        "fullstack entwickler": "fullstack developer",
        "ingenieur": "engineer",
        "buchhalter": "accountant",
        "buchhalterin": "accountant",
        "sachbearbeiter": "administrator",
        "sachbearbeiterin": "administrator",
        "projektleiter": "project manager",
        "projektleiterin": "project manager",
        "projektmanager": "project manager",
        "berater": "consultant",
        "beraterin": "consultant",
        "unternehmensberater": "management consultant",
        "vertrieb": "sales",
        "vertriebsmitarbeiter": "sales representative",
        "verkäufer": "sales representative",
        "einkäufer": "procurement specialist",
        "einkauf": "procurement",
        "personalreferent": "hr manager",
        "personalreferentin": "hr manager",
        "recruiter": "recruiter",
        "controller": "financial controller",
        "controlling": "financial controlling",
        "finanzbuchhalter": "financial accountant",
        "steuerberater": "tax consultant",
        "wirtschaftsprüfer": "auditor",
        "datenbankadministrator": "database administrator",
        "systemadministrator": "system administrator",
        "netzwerkadministrator": "network administrator",
        "it-administrator": "it administrator",
        "mechatroniker": "mechatronics engineer",
        "elektrotechniker": "electrical engineer",
        "maschinenbauingenieur": "mechanical engineer",
        "logistiker": "logistics specialist",
        "lagerleiter": "warehouse manager",
        "pflegefachkraft": "nurse",
        "erzieher": "educator",
        "lehrer": "teacher",
        "marketing manager": "marketing manager",
        "grafikdesigner": "graphic designer",
        "architektur": "architect",
        "arzt": "doctor",
        "ärztin": "doctor",
        "flugbegleiter": "flight attendant",
        "flugbegleiterin": "flight attendant",
        "steward": "flight attendant",
        "stewardess": "flight attendant",
        "cabin crew": "flight attendant",
    }

    @classmethod
    def _translate_keyword(cls, keyword: str) -> str:
        """Übersetzt deutschen Jobtitel ins Englische für bessere Adzuna-Treffer."""
        kw_lower = keyword.lower().strip()
        if kw_lower in cls.DE_TO_EN:
            return cls.DE_TO_EN[kw_lower]
        # Teilstring-Treffer: längste Keys zuerst prüfen damit
        # "maschinenbauingenieur" vor "ingenieur" trifft
        for de in sorted(cls.DE_TO_EN.keys(), key=len, reverse=True):
            if de in kw_lower:
                return cls.DE_TO_EN[de]
        return keyword

    @classmethod
    async def search_jobs(cls, keyword: str, city: str, radius_km: int, max_results: int = 100) -> List[Dict]:
        app_id = os.environ.get("ADZUNA_APP_ID", "").strip()
        app_key = os.environ.get("ADZUNA_APP_KEY", "").strip()

        if not app_id or not app_key:
            logger.info("[Adzuna] Kein ADZUNA_APP_ID/APP_KEY in .env — übersprungen.")
            return []

        # Bestimme Ländercode dynamisch anhand des Stadtnamens
        city_lower = city.lower().strip()
        country_code = "de"
        if any(c in city_lower for c in ["wien", "vienna", "salzburg", "graz", "linz", "innsbruck", "klagenfurt", "villach"]):
            country_code = "at"
        elif any(c in city_lower for c in ["zürich", "zuerich", "zurich", "bern", "basel", "genf", "geneva", "lausanne", "lugano"]):
            country_code = "ch"

        en_keyword = cls._translate_keyword(keyword)
        if en_keyword != keyword:
            logger.info("[Adzuna] Keyword übersetzt: '%s' → '%s'", keyword, en_keyword)
        keyword = en_keyword

        jobs: List[Dict] = []
        page = 1
        results_per_page = 50

        async with httpx.AsyncClient(timeout=15) as client:
            while len(jobs) < max_results:
                params = {
                    "app_id": app_id,
                    "app_key": app_key,
                    "what": keyword,
                    "where": city,
                    "distance": radius_km,
                    "results_per_page": results_per_page,
                    "content-type": "application/json",
                    "max_days_old": 60,        # Nur Jobs der letzten 60 Tage
                    "sort_by": "relevance",    # Relevanz-Ranking wie auf Adzuna selbst
                }
                url = cls.BASE_URL.format(country=country_code, page=page)
                try:
                    resp = await client.get(url, params=params)
                    resp.raise_for_status()
                    data = resp.json()
                except Exception as e:
                    logger.warning("[Adzuna] Fehler bei Seite %d: %s", page, e)
                    break

                results = data.get("results") or []
                if not results:
                    break

                for r in results:
                    titel = r.get("title", "Stellenangebot")
                    firma = r.get("company", {}).get("display_name", "Unbekannt")
                    ort = r.get("location", {}).get("display_name", city)
                    beschreibung = r.get("description", "")
                    job_url = r.get("redirect_url", "")
                    published_date = r.get("created", "")
                    sal_min = r.get("salary_min")
                    sal_max = r.get("salary_max")

                    # Gehaltsinfo in raw_text einbauen damit Gemini sie sieht
                    sal_text = ""
                    if sal_min and sal_max:
                        sal_text = f"\nGehalt: {int(sal_min):,} – {int(sal_max):,} € p.a.".replace(",", ".")
                    elif sal_min:
                        sal_text = f"\nGehalt: ab {int(sal_min):,} € p.a.".replace(",", ".")

                    raw_text = f"{titel}\nArbeitgeber: {firma}\nOrt: {ort}{sal_text}\n{beschreibung}".strip()
                    ort_city = r.get("location", {}).get("display_name", "").split(",")[0].strip()

                    jobs.append({
                        "title": titel,
                        "company_name": firma,
                        "job_city": ort_city,
                        "job_plz": "",
                        "raw_text": raw_text,
                        "url": job_url,
                        "source": "adzuna",
                        "published_date": published_date,
                        "expires_at": _calculate_expiry(published_date),
                        "salary_min": int(sal_min) if sal_min else None,
                        "salary_max": int(sal_max) if sal_max else None,
                    })

                if len(results) < results_per_page:
                    break
                page += 1

        logger.info("[Adzuna] %d Stellen gefunden für '%s' in '%s'", len(jobs), keyword, city)
        return jobs[:max_results]


class ArbeitnowClient:
    """
    Client für die kostenlose, keyless Arbeitnow Job-Board-API (deutscher Markt).
    Dokumentation: https://www.arbeitnow.com/api/job-board-api
    Hinweis: Die API bietet KEINE Server-seitige Suche — sie liefert die zuletzt
    veröffentlichten Stellen. Wir holen mehrere Seiten und filtern clientseitig nach
    Keyword (inkl. Synonymen) und Ort (oder Remote).
    """
    BASE_URL = "https://www.arbeitnow.com/api/job-board-api"
    MAX_PAGES = 5
    HEADERS = {"User-Agent": "JobRadar/1.0"}

    @staticmethod
    def _strip_html(raw: str) -> str:
        """Entfernt HTML-Tags und dekodiert Entities für sauberen raw_text."""
        text = re.sub(r"<[^>]+>", " ", raw or "")
        text = html.unescape(text)
        return re.sub(r"\s+", " ", text).strip()

    @classmethod
    async def search_jobs(cls, keywords: Union[str, List[str]], city: str, radius_km: int, max_results: int = 100) -> List[Dict]:
        if isinstance(keywords, str):
            keywords = [keywords]
        kw_lower = [k.lower().strip() for k in keywords if k and k.strip()]
        city_lower = city.lower().strip()

        jobs: List[Dict] = []
        async with httpx.AsyncClient(timeout=15) as client:
            for page in range(1, cls.MAX_PAGES + 1):
                try:
                    resp = await client.get(cls.BASE_URL, params={"page": page}, headers=cls.HEADERS)
                    resp.raise_for_status()
                    data = resp.json()
                except Exception as e:
                    logger.warning("[Arbeitnow] Fehler bei Seite %d: %s", page, e)
                    break

                page_jobs = data.get("data") or []
                if not page_jobs:
                    break

                for r in page_jobs:
                    titel = r.get("title", "Stellenangebot")
                    desc = cls._strip_html(r.get("description", ""))
                    ort = (r.get("location") or "").strip()
                    is_remote = str(r.get("remote", "")).lower() == "true"

                    # Keyword-Filter NUR gegen Titel + Tags (nicht die ganze Beschreibung).
                    # Sonst matchen generische Synonyme wie "entwicklung" auf "Weiter-
                    # entwicklung des Teams" in völlig fremden Stellen (z.B. HR).
                    tags = str(r.get("tags", ""))
                    haystack = f"{titel} {tags}".lower()
                    if kw_lower and not any(k in haystack for k in kw_lower):
                        continue
                    # Orts-Filter: Stadt im location-Feld ODER Remote-Stelle
                    if city_lower and city_lower not in ort.lower() and not is_remote:
                        continue

                    firma = r.get("company_name", "Unbekannt")
                    job_url = r.get("url", "")

                    published_date = ""
                    try:
                        ts = int(r.get("created_at", 0))
                        if ts:
                            published_date = datetime.fromtimestamp(ts, tz=timezone.utc).isoformat()
                    except Exception:
                        pass

                    remote_str = "\nArbeitsmodell: Remote" if is_remote else ""
                    raw_text = f"{titel}\nArbeitgeber: {firma}\nOrt: {ort or 'k.A.'}{remote_str}\n{desc}".strip()

                    jobs.append({
                        "title": titel,
                        "company_name": firma,
                        "job_city": ort.split(",")[0].strip(),
                        "job_plz": "",
                        "raw_text": raw_text,
                        "url": job_url,
                        "source": "arbeitnow",
                        "published_date": published_date,
                        "expires_at": _calculate_expiry(published_date),
                        "salary_min": None,
                        "salary_max": None,
                    })

                if len(jobs) >= max_results:
                    break

        logger.info("[Arbeitnow] %d passende Stellen gefunden für %s in '%s'", len(jobs), kw_lower, city)
        return jobs[:max_results]


async def fetch_portal_jobs(keywords: Union[str, List[str]], city: str, radius_km: int, max_per_portal: int = 100) -> List[Dict]:
    """
    Ruft alle konfigurierten Job-Portale parallel ab und gibt die kombinierten,
    URL-deduplizierten Ergebnisse zurück.

    `keywords` darf ein einzelner String oder eine Liste (Hauptbegriff + Synonyme) sein.
    U5/R4: Aggregatoren (Adzuna/Arbeitnow) sind als Quelle ausgeschlossen — es bleibt
    nur die Bundesagentur als bezahlungsneutrales Netz. BA wird pro Keyword abgefragt
    (mehr Coverage). Aggregator-Links in BA-``externeUrl`` werden im Client gefiltert.
    """
    if isinstance(keywords, str):
        keywords = [keywords]
    keywords = [k for k in keywords if k and k.strip()][:6] or [""]  # max 6 Begriffe (mehr Synonym-Coverage)
    # Pro Keyword weniger holen, damit die Gesamtmenge handhabbar bleibt
    per_kw = max(30, max_per_portal // len(keywords))

    # Nur noch Bundesagentur — AdzunaClient/ArbeitnowClient bleiben als ungenutzte
    # Klassen definiert, werden aber nicht mehr abgefragt (R4/AE1).
    tasks = []
    for kw in keywords:
        tasks.append(asyncio.create_task(BundesagenturClient.search_jobs(kw, city, radius_km, per_kw)))

    results = await asyncio.gather(*tasks, return_exceptions=True)

    combined: List[Dict] = []
    for res in results:
        if isinstance(res, Exception):
            logger.warning("[Portale] Eine Portal-Abfrage schlug fehl: %s", res)
            continue
        combined.extend(res)

    # URL-Dedup über alle Quellen/Keywords (die Haupt-Dedup mit Fuzzy folgt später)
    seen_urls = set()
    deduped: List[Dict] = []
    for j in combined:
        u = j.get("url", "")
        if u and u in seen_urls:
            continue
        if u:
            seen_urls.add(u)
        deduped.append(j)

    logger.info("[Portale] Gesamt %d Stellen (URL-dedupliziert) von allen Portalen geladen.", len(deduped))
    return deduped


async def fetch_local_inventory(berufsfelder: List[str], city: str, radius_km: int,
                                per_field: int = 150) -> List[Dict]:
    """Berufsfeld-first (U2): holt das lokale BA-Inventar pro gemapptem Berufsfeld
    (Orts-Abfrage ohne Stichwort/zeitarbeit) und vereinigt URL-dedupliziert. So bleibt
    der Kandidaten-Pool thematisch passend und klein genug fürs vollständige Ranking,
    statt das ganze Recency-sortierte Inventar zu deckeln (siehe Plan-Gate/KTD5).
    """
    if not berufsfelder:
        return []
    tasks = [
        asyncio.create_task(
            BundesagenturClient.search_jobs_by_location(city, radius_km, max_results=per_field, berufsfeld=bf)
        )
        for bf in berufsfelder
    ]
    results = await asyncio.gather(*tasks, return_exceptions=True)
    combined: List[Dict] = []
    for res in results:
        if isinstance(res, Exception):
            logger.warning("[LokalInventar] Eine Berufsfeld-Abfrage schlug fehl: %s", res)
            continue
        combined.extend(res)

    seen_urls = set()
    deduped: List[Dict] = []
    for j in combined:
        u = j.get("url", "")
        # Leere URL überspringen: würde sonst bei ON CONFLICT(user_id, '') andere
        # URL-lose Jobs überschreiben (rare: refnr-los + Aggregator-externeUrl verworfen).
        if not u or u in seen_urls:
            continue
        seen_urls.add(u)
        deduped.append(j)

    logger.info("[LokalInventar] %d Stellen (dedupe) aus %d Berufsfeldern um '%s'.",
                len(deduped), len(berufsfelder), city)
    return deduped


def extract_unique_companies(portal_jobs: List[Dict]) -> List[str]:
    """Extrahiert eindeutige Firmennamen aus Portal-Job-Ergebnissen für zusätzliches Crawling."""
    seen = set()
    names = []
    for job in portal_jobs:
        name = (job.get("company_name") or "").strip()
        if name and name.lower() not in seen and name.lower() not in ("unbekannt", "job-portale", ""):
            seen.add(name.lower())
            names.append(name)
    return names
