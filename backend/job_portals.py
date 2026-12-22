import asyncio
import logging
import re
from collections.abc import Coroutine
from datetime import UTC, datetime, timedelta
from urllib.parse import parse_qsl, quote, urlencode, urlsplit, urlunsplit

import httpx

from egress import make_guarded_client
from job_title import NO_TITLE
from matching_engine import UNKNOWN_EMPLOYER, is_aggregator_url, is_trusted_ats_url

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
    except ValueError:
        return url


async def resolve_live_url(url: str, timeout: float = 4.0) -> str:
    """Prüft Erreichbarkeit und gibt die bereinigte FINALE URL zurück, oder "".

    Folgt Redirects und liefert die Ziel-URL (`resp.url`) ohne Tracking-Parameter,
    damit der Nutzer direkt auf der „letzten" Bewerbungsseite landet statt auf einem
    Redirector/Tracking-Link. Gibt "" zurück, wenn der Link tot/unerreichbar ist,
    lenient: nur 404/410/5xx/Verbindungsfehler gelten als tot (401/403/405/429 =
    lebt, im Browser erreichbar). Ersetzt das frühere ``url_is_alive`` (das nur einen
    bool lieferte). ``verify=False`` wie beim CareerCrawler (viele deutsche KMU-Seiten
    haben kaputte TLS-Zertifikate, vom Nutzer freigegebener Tradeoff). Der Client
    verbindet nur auf öffentliche Adressen, auch nach Umleitungen."""
    if not url or not isinstance(url, str) or not url.startswith(("http://", "https://")):
        return ""
    headers = {"User-Agent": "Mozilla/5.0 (compatible; JobRadar/1.0)"}
    try:
        async with make_guarded_client(verify=False, timeout=timeout) as client:
            try:
                resp = await client.head(url, headers=headers)
                if resp.status_code == 405:  # HEAD nicht erlaubt → GET versuchen
                    resp = await client.get(url, headers=headers)
            except httpx.HTTPError:  # manche Server brechen bei HEAD ab
                resp = await client.get(url, headers=headers)
            if resp.status_code in (404, 410) or resp.status_code >= 500:
                return ""
            final = _strip_tracking(str(resp.url) or url)  # finale URL nach Redirects, bereinigt
            # Auch NACH Redirects kein Aggregator: manche Redirector (z.B. persy.jobs)
            # leiten auf xing/stepstone weiter, dann "" liefern, der Aufrufer bleibt
            # bei der bezahlungsneutralen BA-Detailseite.
            if is_aggregator_url(final):
                return ""
            return final
    except (httpx.HTTPError, httpx.InvalidURL, ValueError):
        return ""


def _calculate_expiry(published_date: str, days: int = 60) -> str:
    """Berechnet Ablaufdatum: published_date + days (Fallback: jetzt + days)."""
    try:
        if published_date:
            pub = datetime.fromisoformat(published_date.replace("Z", "+00:00"))
            if pub.tzinfo is None:
                pub = pub.replace(tzinfo=UTC)
            return (pub + timedelta(days=days)).isoformat()
    except (ValueError, OverflowError):  # OverflowError: Jahr 9999
        logger.debug("Unlesbares Veröffentlichungsdatum: %r", published_date)
    return (datetime.now(UTC) + timedelta(days=days)).isoformat()


class PortalUnavailable(Exception):
    """Das Job-Portal antwortet nicht oder in einem unbekannten Format."""


class BundesagenturClient:
    """
    Client für die offizielle REST-API der Bundesagentur für Arbeit.
    Kostenlos, kein API-Key erforderlich.
    Dokumentation: https://jobsuche.api.bund.dev/
    Hinweis: Der 'wo'-Parameter akzeptiert nur PLZ, keine Stadtnamen.
    """
    BASE_URL = "https://rest.arbeitsagentur.de/jobboerse/jobsuche-service/pc/v6/jobs"
    HEADERS = {
        "User-Agent": "JobRadar/1.0",
        "X-API-Key": "jobboerse-jobsuche",
    }

    # Deckel für die standort-first-Abfrage: nicht das ganze Inventar (~6000+)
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
    def _parse_stellenangebot(cls, s: dict, fallback_city: str) -> dict:
        """Wandelt einen Eintrag der ``ergebnisliste`` in das interne Job-Dict."""
        ref_nr = s.get("referenznummer") or ""
        arbeitgeber = s.get("firma") or UNKNOWN_EMPLOYER
        beruf = s.get("hauptberuf") or ""  # Normierter Berufsname der BA
        titel = s.get("stellenangebotsTitel") or beruf or NO_TITLE

        adresse = ((s.get("stellenlokationen") or [{}])[0].get("adresse")) or {}
        # "BADEN_WUERTTEMBERG" -> "Baden-Württemberg"
        region = (adresse.get("region") or "").replace("_", "-").title().replace("ue", "ü")
        ort = ", ".join(p for p in (adresse.get("ort"), adresse.get("plz"), region) if p) or fallback_city

        arbeitszeit = ["Vollzeit"] if s.get("arbeitszeitVollzeit") else []
        if any(wert for feld, wert in s.items() if feld.startswith("arbeitszeitTeilzeit")):
            arbeitszeit.append("Teilzeit")
        vertrag = s.get("vertragsdauer")
        eintritt = (s.get("eintrittszeitraum") or {}).get("von")

        parts = [titel]
        if beruf and beruf.lower() not in titel.lower():
            parts.append(f"Berufsbezeichnung: {beruf}")
        parts += [f"Arbeitgeber: {arbeitgeber}", f"Ort: {ort}"]
        if arbeitszeit:
            parts.append(f"Arbeitszeit: {', '.join(arbeitszeit)}")
        if vertrag in ("BEFRISTET", "UNBEFRISTET"):
            parts.append(f"Vertrag: {vertrag.lower()}")
        if eintritt:
            parts.append(f"Eintrittsdatum: {eintritt}")
        raw_text = "\n".join(parts)

        # externeURL = Stelle beim Arbeitgeber (Personio, Workday etc.), häufig aber auch
        # ein Aggregator (Stepstone/Indeed/…). Solche Links dürfen NICHT gespeichert/gezeigt
        # werden, dann auf die arbeitsagentur.de-Detailseite zurückfallen.
        externe_url = s.get("externeURL") or ""
        # Nummer url-enkodieren: manche enthalten Sonderzeichen (z.B. '/'),
        # die roh eingesetzt den Pfad zerlegen und 404 erzeugen würden.
        ba_url = f"https://www.arbeitsagentur.de/jobsuche/jobdetail/{quote(ref_nr, safe='')}" if ref_nr else ""
        # Link-Wahl (fail-safe gegen tote Links): externeURL NUR direkt zeigen, wenn
        # es ein bekannter, direkter Arbeitgeber-/ATS-Host ist. Aggregatoren und
        # unbekannte/volatile Job-Portale (z.B. online-stellenmarkt.net, das 404t)
        # NICHT verlinken, stattdessen die stabile BA-Detailseite (löst zu 200 auf).
        if externe_url and is_trusted_ats_url(externe_url) and not is_aggregator_url(externe_url):
            url = externe_url            # vertrauenswürdiger Direkt-Link zum Arbeitgeber
        elif ba_url:
            url = ba_url                 # verlässliche arbeitsagentur.de-Detailseite
        else:
            url = externe_url            # letzter Ausweg (ohne Referenznummer): besser als gar nichts

        # Letzte Änderung statt erstem Tag: Daueranzeigen laufen oft Monate und wären
        # sonst beim Speichern schon abgelaufen.
        published_date = s.get("aenderungsdatum") or s.get("datumErsteVeroeffentlichung")
        if not isinstance(published_date, str):
            published_date = ""

        return {
            "title": titel,
            "company_name": arbeitgeber,
            "job_city": adresse.get("ort") or "",
            "job_plz":  adresse.get("plz") or "",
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
    async def _fetch(cls, params: dict, city: str, radius_km: int, page_size: int, max_results: int) -> list[dict]:
        """Blättert durch die Trefferliste, höchstens bis ``max_results``.

        Scheitert schon die erste Seite, ist das ein Ausfall (``PortalUnavailable``) und
        kein leeres Ergebnis. Bei späteren Seiten bleiben die bisherigen Treffer.
        """
        jobs: list[dict] = []
        page = 1  # BA API ist 1-basiert
        params = {
            "wo": cls._city_to_plz(city) or city,  # PLZ bevorzugen, sonst Stadtname als Fallback
            "umkreis": radius_km,
            "size": page_size,
            "angebotsart": 1,           # Nur reguläre Arbeitsstellen (keine Ausbildung)
            "veroeffentlichtseit": 90,  # Jobs der letzten 90 Tage (60 war in dünnen Märkten zu eng)
            **params,
        }
        async with httpx.AsyncClient(timeout=15) as client:
            while len(jobs) < max_results:
                try:
                    resp = await client.get(cls.BASE_URL, params={**params, "page": page}, headers=cls.HEADERS)
                    resp.raise_for_status()
                    data = resp.json()
                    entries = data.get("ergebnisliste") or []
                    total = data.get("maxErgebnisse") or 0
                    if total and not entries:
                        raise ValueError(f"{total} Treffer gemeldet, aber keine geliefert")
                    jobs.extend(cls._parse_stellenangebot(s, city) for s in entries)
                except Exception as e:
                    if page == 1:
                        raise PortalUnavailable(f"Bundesagentur: {e}") from e
                    logger.warning("[Bundesagentur] Fehler bei Seite %d: %s", page, e)
                    break
                if page * page_size >= total:
                    break
                page += 1
        return jobs[:max_results]

    @classmethod
    async def search_jobs(cls, keyword: str, city: str, radius_km: int, max_results: int = 100) -> list[dict]:
        """Sucht nach einem Stichwort, ohne Zeitarbeit."""
        jobs = await cls._fetch({"was": keyword, "zeitarbeit": "false"}, city, radius_km, 50, max_results)
        logger.info("[Bundesagentur] %d Stellen gefunden für '%s' in '%s'", len(jobs), keyword, city)
        return jobs

    @classmethod
    async def search_jobs_by_location(cls, city: str, radius_km: int, max_results: int | None = None,
                                      berufsfeld: str | None = None) -> list[dict]:
        """Standort-first: holt das lokale BA-Inventar per Ort+Radius OHNE
        Berufs-Stichwort und OHNE `zeitarbeit`-Filter. Der Beruf wird nachgelagert zum
        Ranking-Signal (nicht Quellfilter); Vermittler werden in der Pipeline getaggt/
        abgewertet, nicht serverseitig weggefiltert.

        `berufsfeld` (optional, aber empfohlen): grenzt serverseitig auf ein BA-Berufsfeld
        ein (z. B. „Informatik"). Ohne Begriff ist die Orts-Abfrage nach Aktualität sortiert
        (kein Sort-Param) und der `max_results`-Deckel würde Nischenrollen wegschneiden,
        deshalb fragt die Pipeline pro gemapptem Berufsfeld ab (siehe berufsfeld_map) und
        vereinigt, statt das volle Inventar zu deckeln.
        """
        if max_results is None:
            max_results = cls.BA_LOCATION_MAX_RESULTS
        params = {"berufsfeld": berufsfeld} if berufsfeld else {}
        # Große Seiten: weniger Anfragen beim großen Inventar
        jobs = await cls._fetch(params, city, radius_km, 100, max_results)
        logger.info("[Bundesagentur] Orts-Abfrage: %d Stellen im Umkreis %dkm um '%s'", len(jobs), radius_km, city)
        return jobs


async def _merge_queries(queries: list[Coroutine]) -> list[dict]:
    """Führt die Abfragen parallel aus und vereinigt ihre Treffer.

    Einzelne Ausfälle werden protokolliert. Fallen alle aus, wird der erste weitergereicht.
    """
    results = await asyncio.gather(*queries, return_exceptions=True)
    failures = [r for r in results if isinstance(r, Exception)]
    if failures and len(failures) == len(results):
        raise failures[0]
    for failure in failures:
        logger.warning("[Portale] Eine Abfrage schlug fehl: %s", failure)
    return [job for r in results if isinstance(r, list) for job in r]


async def fetch_portal_jobs(keywords: str | list[str], city: str, radius_km: int, max_per_portal: int = 100) -> list[dict]:
    """
    Fragt die Bundesagentur für jeden Suchbegriff parallel ab und gibt die
    kombinierten, URL-deduplizierten Ergebnisse zurück.

    `keywords` darf ein einzelner String oder eine Liste (Hauptbegriff + Synonyme) sein.
    Job-Aggregatoren sind als Quelle bewusst ausgeschlossen, Aggregator-Links in
    BA-``externeURL`` werden im Client gefiltert.
    """
    if isinstance(keywords, str):
        keywords = [keywords]
    keywords = [k for k in keywords if k and k.strip()][:6] or [""]  # max 6 Begriffe (mehr Synonym-Coverage)
    # Pro Keyword weniger holen, damit die Gesamtmenge handhabbar bleibt
    per_kw = max(30, max_per_portal // len(keywords))

    combined = await _merge_queries(
        [BundesagenturClient.search_jobs(kw, city, radius_km, per_kw) for kw in keywords])

    # URL-Dedup über alle Quellen/Keywords (die Haupt-Dedup mit Fuzzy folgt später)
    seen_urls = set()
    deduped: list[dict] = []
    for j in combined:
        u = j.get("url", "")
        if u and u in seen_urls:
            continue
        if u:
            seen_urls.add(u)
        deduped.append(j)

    logger.info("[Portale] Gesamt %d Stellen (URL-dedupliziert) von allen Portalen geladen.", len(deduped))
    return deduped


async def fetch_local_inventory(berufsfelder: list[str], city: str, radius_km: int,
                                per_field: int = 150) -> list[dict]:
    """Berufsfeld-first: holt das lokale BA-Inventar pro gemapptem Berufsfeld
    (Orts-Abfrage ohne Stichwort/zeitarbeit) und vereinigt URL-dedupliziert. So bleibt
    der Kandidaten-Pool thematisch passend und klein genug fürs vollständige Ranking,
    statt das ganze Recency-sortierte Inventar zu deckeln.
    """
    if not berufsfelder:
        return []
    combined = await _merge_queries([
        BundesagenturClient.search_jobs_by_location(city, radius_km, max_results=per_field, berufsfeld=bf)
        for bf in berufsfelder
    ])

    seen_urls = set()
    deduped: list[dict] = []
    for j in combined:
        u = j.get("url", "")
        # Leere URL überspringen: würde sonst bei ON CONFLICT(user_id, '') andere
        # URL-lose Jobs überschreiben (rare: ohne Referenznummer + Aggregator-externeURL verworfen).
        if not u or u in seen_urls:
            continue
        seen_urls.add(u)
        deduped.append(j)

    logger.info("[LokalInventar] %d Stellen (dedupe) aus %d Berufsfeldern um '%s'.",
                len(deduped), len(berufsfelder), city)
    return deduped


def extract_unique_companies(portal_jobs: list[dict]) -> list[str]:
    """Extrahiert eindeutige Firmennamen aus Portal-Job-Ergebnissen für zusätzliches Crawling."""
    seen = set()
    names = []
    for job in portal_jobs:
        name = (job.get("company_name") or "").strip()
        if name and name.lower() not in seen and name.lower() not in ("unbekannt", "job-portale", ""):
            seen.add(name.lower())
            names.append(name)
    return names
