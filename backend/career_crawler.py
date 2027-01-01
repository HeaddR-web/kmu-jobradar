import asyncio
import logging
import random
from collections import deque
from urllib.parse import urljoin, urlparse

import httpx
from bs4 import BeautifulSoup

import egress
from dom_segmenter import DOMSegmenter

logger = logging.getLogger(__name__)


class CareerCrawler:
    """Asynchroner BFS-Crawler zum Auffinden von Karriereseiten auf Unternehmenswebsites."""

    # Karriereseiten liegen fast immer 1–2 Klicks von der Startseite entfernt.
    # Tiefe 2 + 30 Seiten findet sie zuverlässig, ohne sich in Produkt-/News-/Blog-
    # Seiten zu verlaufen (Tiefe 5 × 80 Seiten war 5–10× zu teuer pro Firma).
    DEFAULT_MAX_DEPTH: int = 2
    DEFAULT_MAX_PAGES: int = 30

    MAX_KEEPALIVE_CONNECTIONS: int = 25
    MAX_CONNECTIONS: int = 50
    REQUEST_TIMEOUT: int = 8
    MAX_LINKS_PER_PAGE: int = 35

    CAREER_KEYWORDS: list[str] = [
        "karriere", "jobs", "arbeiten", "career", "openings", "stellen", "vacancies",
        "bewerbung", "jobangebot", "offene-stellen", "join", "team", "recruiting",
        "work-with-us", "stellenangebote", "stelle", "beruf", "ausbildung",
        "praktikum", "karriereseite", "jobportal",
    ]

    BAD_KEYWORDS: list[str] = [
        "impressum", "datenschutz", "agb", "login", "admin", "contact", "kontakt",
        "cookies", "history", "presse", "referenzen", "projekte", "portfolio",
        "leistungen", "services", "blog", "news", "partner", "kunden", "about",
        "ueber-uns", "story", "case-study", "produkte", "products", "events",
    ]

    # Bewerbungsplattformen, denen der Crawler auch außerhalb der Firmendomain folgt.
    JOB_BOARDS: tuple[str, ...] = (
        "personio.de", "personio.com", "recruitee.com", "softgarden.de", "softgarden.com",
        "softgarden.io",
        "join.com", "jobbase.io", "onlyfy.jobs", "workable.com", "prescreen.io", "jobs.de",
        "career.com", "dvinci.de",
    )
    JOB_BOARD_BONUS: int = 30

    USER_AGENTS: list[str] = [
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/115.0.0.0 Safari/537.36",
        "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/605.1.15 (KHTML, like Gecko) Version/16.5 Safari/605.1.15",
        "Mozilla/5.0 (Linux; Android 10; K) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/114.0.0.0 Mobile Safari/537.36",
    ]

    def __repr__(self) -> str:
        return (
            f"<CareerCrawler max_depth={self.DEFAULT_MAX_DEPTH} "
            f"max_pages={self.DEFAULT_MAX_PAGES}>"
        )

    @classmethod
    def score_url(cls, url: str, link_text: str) -> int:
        """
        Bewertet eine URL und den dazugehörigen Linktext semantisch nach Relevanz.
        Höhere Scores bedeuten eine höhere Priorität beim Crawlen.
        """
        score: int = 0
        url_lower = url.lower()
        text_lower = link_text.lower()
        
        # Positive Treffer
        for kw in cls.CAREER_KEYWORDS:
            if kw in url_lower:
                score += 15
            if kw in text_lower:
                score += 20
        
        # Negative Treffer (Ausschlusskriterien) - massiver Abzug
        for bad in cls.BAD_KEYWORDS:
            if bad in url_lower or bad in text_lower:
                score -= 100
                
        # Bevorzuge HTML-Pfade gegenüber Bildern/PDFs direkt
        if url_lower.endswith((".pdf", ".jpg", ".png", ".zip", ".docx")):
            score -= 50
            
        return score

    @classmethod
    async def discover_jobs(
        cls,
        start_url: str,
        max_depth: int = DEFAULT_MAX_DEPTH,
        max_pages: int = DEFAULT_MAX_PAGES,
    ) -> list[tuple[str, str]]:
        """
        Detection-first-Einstieg: versucht ZUERST eine strukturierte
        ATS-Extraktion (ats_router: Suffix/Fingerprint -> No-Auth-JSON/XML, sonst
        __NEXT_DATA__/JSON-LD aus dem Probe-HTML). Erst auf Miss fällt der Pfad auf
        den bestehenden generischen Crawl (`crawl_site`) + `DOMSegmenter.segment_html`
        zurück.

        Gibt eine einheitliche Liste [(job_text, job_url)] zurück, dieselbe Form wie
        `DOMSegmenter.segment_html`, damit der Aufrufer (scheduler) sie 1:1 weiterverwendet.

        SICHERHEIT: die ATS-Stufe nutzt verify=True (ats_router). verify=False bleibt
        ausschließlich dem generischen `crawl_site`-Fallback unten vorbehalten.
        """
        # Lokal, weil ats_router seinerseits den Crawler importiert.
        from ats_router import extract_jobs as ats_extract_jobs

        # Stufe 1: strukturierte ATS-Erkennung + Extraktion (verify=True)
        try:
            ats_jobs, _ = await ats_extract_jobs(start_url)
            if ats_jobs:
                return ats_jobs
        except Exception as e:  # noqa: BLE001 (die Erkennung darf den Lauf nie beenden)
            logger.info("ATS-Extraktion für %s fehlgeschlagen, nutze Fallback: %s", start_url, e)

        # Stufe 2 (Fallback): generischer Crawl mit verify=False (kaputte KMU-TLS-Zerts).
        logger.warning(
            "Kein strukturierter ATS-Treffer für %s, generischer Crawl-Fallback mit "
            "verify=False (bewusster Tradeoff, nur öffentliche Stellenseiten).",
            start_url,
        )
        scraped = await cls.crawl_site(start_url, max_depth=max_depth, max_pages=max_pages)
        jobs: list[tuple[str, str]] = []
        for page_url, html in scraped.items():
            jobs.extend(DOMSegmenter.segment_html(html, page_url))
        return jobs

    @classmethod
    async def crawl_site(
        cls,
        start_url: str,
        max_depth: int = DEFAULT_MAX_DEPTH,
        max_pages: int = DEFAULT_MAX_PAGES,
    ) -> dict[str, str]:
        """
        Asynchroner BFS Breitensuche-Crawler. Findet relevante Karriereseiten und
        gibt ein Dictionary mit URL -> HTML-Content zurück.
        """
        results: dict[str, str] = {}
        visited: set[str] = set()
        queue: deque[tuple[str, int, int]] = deque([(start_url, 0, 100)])  # (URL, Tiefe, Link-Score)
        site = urlparse(start_url).netloc.replace("www.", "").lower()

        headers = {
            "User-Agent": random.choice(cls.USER_AGENTS),
            "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
            "Accept-Language": "de-DE,de;q=0.9,en-US;q=0.8,en;q=0.7",
        }
        limits = httpx.Limits(
            max_keepalive_connections=cls.MAX_KEEPALIVE_CONNECTIONS,
            max_connections=cls.MAX_CONNECTIONS,
        )

        # verify=False ist ein bewusster Kompromiss: viele kleine Firmenseiten haben
        # abgelaufene oder falsch ausgestellte Zertifikate. Gelesen werden nur öffentliche
        # Stellenseiten. Der Schutz vor internen Adressen hängt nicht daran, er sitzt im
        # Transport und prüft jede Umleitung neu.
        async with egress.make_guarded_client(verify=False, limits=limits, timeout=cls.REQUEST_TIMEOUT) as client:
            while queue and len(visited) < max_pages:
                url, depth, link_score = queue.popleft()
                if url in visited:
                    continue
                visited.add(url)

                score = cls.score_url(url, "")
                if not cls._worth_loading(depth, score, link_score):
                    continue
                if not egress.is_safe_public_url(url):
                    logger.warning("Crawl: %s vom Egress-Guard blockiert (SSRF), übersprungen.", url)
                    continue

                logger.info("Crawle %s (Tiefe: %d, Score: %d, Parent-Score: %d)...", url, depth, score, link_score)
                await asyncio.sleep(random.uniform(0.05, 0.15))
                html = await cls._load_html(client, url, headers)
                if html is None:
                    continue

                if score >= 5 or (depth == 0 and any(kw in html.lower() for kw in cls.CAREER_KEYWORDS)):
                    results[url] = html
                if depth < max_depth:
                    queue.extend(
                        (next_url, depth + 1, next_score)
                        for next_url, next_score in cls._ranked_links(html, url, site)
                        if next_url not in visited
                    )
        return results

    @staticmethod
    def _worth_loading(depth: int, score: int, link_score: int) -> bool:
        """Unterhalb der Startseite zählen nur Adressen mit erkennbarem Karriere-Bezug."""
        if score < -30:
            return False
        return depth == 0 or score >= 5 or link_score >= 10

    @staticmethod
    async def _load_html(client: httpx.AsyncClient, url: str, headers: dict[str, str]) -> str | None:
        """Lädt eine Seite. None, wenn sie nicht lädt oder kein HTML ist."""
        try:
            response = await client.get(url, headers=headers)
        except (httpx.HTTPError, httpx.InvalidURL, ValueError) as e:
            logger.warning("Fehler beim Laden von %s: %s", url, e)
            return None
        if response.status_code != 200 or "text/html" not in response.headers.get("content-type", ""):
            return None
        return response.text

    @classmethod
    def _ranked_links(cls, html: str, page_url: str, site: str) -> list[tuple[str, int]]:
        """Links einer Seite mit Score, beste zuerst, höchstens MAX_LINKS_PER_PAGE.

        Es bleiben nur Links auf dieselbe Domain (samt Subdomains) und auf bekannte
        Bewerbungsplattformen.
        """
        links: list[tuple[str, int]] = []
        for link in BeautifulSoup(html, "html.parser").find_all("a", href=True):
            try:
                target = urljoin(page_url, str(link["href"])).split("#")[0]
                host = urlparse(target).netloc.lower()
            except ValueError:  # kaputte Adresse, z. B. eine halbe IPv6-Klammer
                continue
            is_internal = host == site or host.endswith(f".{site}") or site.endswith(f".{host}")
            is_job_board = any(board in host for board in cls.JOB_BOARDS)
            if not (is_internal or is_job_board):
                continue
            score = cls.score_url(target, link.text or "")
            if is_job_board:
                score += cls.JOB_BOARD_BONUS
            if score > -20:
                links.append((target, score))
        links.sort(key=lambda item: item[1], reverse=True)
        return links[:cls.MAX_LINKS_PER_PAGE]
