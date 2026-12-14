import asyncio
import logging
import random
from collections import deque
from typing import Dict, List, Tuple
from urllib.parse import urljoin, urlparse

import httpx
from bs4 import BeautifulSoup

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

    CAREER_KEYWORDS: List[str] = [
        "karriere", "jobs", "arbeiten", "career", "openings", "stellen", "vacancies",
        "bewerbung", "jobangebot", "offene-stellen", "join", "team", "recruiting",
        "work-with-us", "stellenangebote", "stelle", "beruf", "ausbildung",
        "praktikum", "karriereseite", "jobportal",
    ]

    BAD_KEYWORDS: List[str] = [
        "impressum", "datenschutz", "agb", "login", "admin", "contact", "kontakt",
        "cookies", "history", "presse", "referenzen", "projekte", "portfolio",
        "leistungen", "services", "blog", "news", "partner", "kunden", "about",
        "ueber-uns", "story", "case-study", "produkte", "products", "events",
    ]

    USER_AGENTS: List[str] = [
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
    ) -> List[Tuple[str, str]]:
        """
        Detection-first-Einstieg (U7/KTD4): versucht ZUERST eine strukturierte
        ATS-Extraktion (ats_router: Suffix/Fingerprint -> No-Auth-JSON/XML, sonst
        __NEXT_DATA__/JSON-LD aus dem Probe-HTML). Erst auf Miss fällt der Pfad auf
        den bestehenden generischen Crawl (`crawl_site`) + `DOMSegmenter.segment_html`
        zurück.

        Gibt eine einheitliche Liste [(job_text, job_url)] zurück — dieselbe Form wie
        `DOMSegmenter.segment_html`, damit der Aufrufer (scheduler) sie 1:1 weiterverwendet.

        SICHERHEIT: die ATS-Stufe nutzt verify=True (ats_router). verify=False bleibt
        ausschließlich dem generischen `crawl_site`-Fallback unten vorbehalten.
        """
        # Lokaler Import vermeidet einen harten Import-Zyklus beim Modul-Laden.
        from ats_router import extract_jobs as ats_extract_jobs
        from dom_segmenter import DOMSegmenter

        # Stufe 1: strukturierte ATS-Erkennung + Extraktion (verify=True)
        try:
            ats_jobs, detection = await ats_extract_jobs(start_url)
            if ats_jobs:
                return ats_jobs
        except Exception as e:  # noqa: BLE001 — Erkennung darf den Lauf nie crashen
            logger.info("ATS-Extraktion für %s fehlgeschlagen, nutze Fallback: %s", start_url, e)

        # Stufe 2 (Fallback): generischer Crawl mit verify=False (kaputte KMU-TLS-Zerts).
        logger.warning(
            "Kein strukturierter ATS-Treffer für %s — generischer Crawl-Fallback mit "
            "verify=False (bewusster Tradeoff, nur öffentliche Stellenseiten).",
            start_url,
        )
        scraped = await cls.crawl_site(start_url, max_depth=max_depth, max_pages=max_pages)
        jobs: List[Tuple[str, str]] = []
        for page_url, html in scraped.items():
            jobs.extend(DOMSegmenter.segment_html(html, page_url))
        return jobs

    @classmethod
    async def crawl_site(
        cls,
        start_url: str,
        max_depth: int = DEFAULT_MAX_DEPTH,
        max_pages: int = DEFAULT_MAX_PAGES,
    ) -> Dict[str, str]:
        """
        Asynchroner BFS Breitensuche-Crawler. Findet relevante Karriereseiten und
        gibt ein Dictionary mit URL -> HTML-Content zurück.
        """
        # Lokaler Import vermeidet einen harten Import-Zyklus beim Modul-Laden.
        from ats_router import is_safe_public_url

        results: Dict[str, str] = {}
        visited: set = set()
        queue: deque = deque([(start_url, 0, 100)])  # (URL, aktuelle_tiefe, link_score)
        parsed_domain: str = urlparse(start_url).netloc
        
        headers = {
            "User-Agent": random.choice(cls.USER_AGENTS),
            "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
            "Accept-Language": "de-DE,de;q=0.9,en-US;q=0.8,en;q=0.7"
        }
        
        limits = httpx.Limits(
            max_keepalive_connections=cls.MAX_KEEPALIVE_CONNECTIONS,
            max_connections=cls.MAX_CONNECTIONS,
        )
        
        # verify=False (vom Nutzer freigegeben): Viele deutsche KMU-Sites haben kaputte/
        # selbstsignierte/abgelaufene TLS-Zertifikate (Hostname-Mismatch etc.). Wir scrapen
        # nur öffentliche Stellenseiten — eine Zertifikatsprüfung darf uns echte Arbeitgeber
        # nicht kosten. Bewusster Tradeoff (kein MITM-Schutz für Crawl-Requests).
        # SSRF: Der gehärtete IP-Pinning-Transport (make_guarded_client) schließt das
        # DNS-Rebinding-TOCTOU auch hier — verify=False betrifft nur die TLS-Verifikation,
        # nicht den Egress-Schutz; Redirects werden pro Hop re-validiert.
        from ats_router import make_guarded_client
        async with make_guarded_client(verify=False, limits=limits, timeout=cls.REQUEST_TIMEOUT) as client:
            while queue and len(visited) < max_pages:
                url, depth, link_score = queue.popleft()
                
                if url in visited:
                    continue
                if depth > max_depth:
                    visited.add(url)  # verhindert Re-Processing derselben URL aus anderen Parent-Pfaden
                    continue

                visited.add(url)
                
                # Wenn nicht auf der Startseite, crawlen wir nur Seiten mit echtem Karriere-Wert.
                # Das verhindert das Laden von Produkten, News, AGBs und Serviceleistungen!
                score = cls.score_url(url, "")
                if depth > 0 and score < 5 and link_score < 10:
                    continue
                    
                # Absoluter Ausschluss bei extrem negativem Score
                if score < -30:
                    continue
                    
                # SSRF-Egress-Guard (Finding 3): bevor wir mit verify=False auf einen
                # aus einer Firmen-Domain abgeleiteten Host GETen, sicherstellen, dass
                # er auf eine öffentliche IP auflöst (kein loopback/privat/link-local/
                # Cloud-Metadaten). Fail-closed: bei Zweifel überspringen.
                if not is_safe_public_url(url):
                    logger.warning("Crawl: %s vom Egress-Guard blockiert (SSRF), übersprungen.", url)
                    continue

                logger.info(
                    "Crawle %s (Tiefe: %d, Score: %d, Parent-Score: %d)...",
                    url, depth, score, link_score,
                )

                try:
                    await asyncio.sleep(random.uniform(0.05, 0.15))

                    response = await client.get(url, headers=headers)
                    if response.status_code != 200 or "text/html" not in response.headers.get("content-type", ""):
                        continue
                    
                    html = response.text
                    
                    # Speichern, wenn die Seite eine echte Karriere-Relevanz aufweist (Score >= 5 oder HTML-Treffer)
                    if score >= 5 or (depth == 0 and any(kw in html.lower() for kw in cls.CAREER_KEYWORDS)):
                        results[url] = html
                    
                    # Wenn wir noch nicht die maximale Tiefe erreicht haben, Links extrahieren
                    if depth < max_depth:
                        soup = BeautifulSoup(html, 'html.parser')
                        links: List[Tuple[str, int]] = []
                        
                        for link in soup.find_all('a', href=True):
                            href = link.get('href')
                            link_text_val = link.text or ""
                            full_url = urljoin(url, href)
                            
                            # Entferne URL-Fragmente (#kontakt etc.)
                            full_url = full_url.split('#')[0]
                            
                            # Erlaube Subdomains (z.B. jobs.firma.de) & bekannte Job-Boards (Personio, recruitee, join.com etc.)
                            link_netloc = urlparse(full_url).netloc.lower()
                            base_parsed_domain = parsed_domain.replace("www.", "").lower()
                            
                            is_internal = (
                                link_netloc == base_parsed_domain or
                                link_netloc.endswith(f".{base_parsed_domain}") or
                                base_parsed_domain.endswith(f".{link_netloc}")
                            )
                            
                            # Typische SaaS Job-Plattformen deutscher KMUs
                            known_job_boards = [
                                "personio.de", "personio.com", "recruitee.com", "softgarden.de", "softgarden.com",
                                "join.com", "jobbase.io", "onlyfy.jobs", "workable.com", "prescreen.io", "jobs.de",
                                "career.com", "dvinci.de", "jobs.personio.de"
                            ]
                            is_job_board = any(jb in link_netloc for jb in known_job_boards)
                            
                            if is_internal or is_job_board:
                                link_score_new = cls.score_url(full_url, link_text_val)
                                # Bei Job-Boards werten wir den Link auf, da dort die echten Inserate liegen!
                                if is_job_board:
                                    link_score_new += 30
                                # Sortiere unbrauchbare Links direkt aus
                                if link_score_new > -20:
                                    links.append((full_url, link_score_new))
                        
                        # Sortiere Links nach Relevanz (hoch priorisierte zuerst crawlen)
                        links.sort(key=lambda x: x[1], reverse=True)
                        
                        # Füge die Top-Links in die Queue ein
                        for next_url, l_score in links[:cls.MAX_LINKS_PER_PAGE]:
                            if next_url not in visited:
                                queue.append((next_url, depth + 1, l_score))
                                
                except Exception as e:
                    logger.error("Fehler beim Laden von %s: %s", url, e)
                    
        return results

if __name__ == "__main__":
    logging.basicConfig(level=logging.DEBUG)

    async def test() -> None:
        url = "https://www.bechtle.com"
        logger.info("Starte Test-Crawl für %s...", url)
        res = await CareerCrawler.crawl_site(url, max_depth=1, max_pages=5)
        logger.info("Crawl beendet. Relevante Seiten gefunden: %d", len(res))
        for key in res.keys():
            logger.info("- Gefunden: %s", key)
            
    asyncio.run(test())
