import json
import logging
import re

from bs4 import BeautifulSoup, Tag

from job_title import is_section_header
from url_safety import safe_http_url

logger = logging.getLogger(__name__)


class DOMSegmenter:
    JOB_KEYWORDS: list[str] = [
        "aufgaben", "profil", "wir bieten", "anforderungen",
        "qualifikation", "voraussetzungen", "benefits", "erwartet",
    ]

    INVALID_HEADINGS: list[str] = [
        "referenzen", "partner", "impressum", "kontakt", "leistungen", "projekte",
        "über uns", "blog", "portfolio", "vision", "kunden", "news", "historie", "events",
        "case study", "cookies", "datenschutz", "about us", "team",
    ]

    MIN_BLOCK_LENGTH: int = 250
    MAX_BLOCK_LENGTH: int = 6000

    @classmethod
    def clean_html(cls, soup: BeautifulSoup) -> None:
        """Entfernt unbrauchbare Tags wie Scripts, Styles, Footer und Header aus dem DOM."""
        for tag in soup(["script", "style", "nav", "footer", "header", "noscript", "svg", "iframe"]):
            tag.decompose()

    JOB_URL_INDICATORS: list[str] = [
        "job", "stelle", "detail", "position", "vacancy", "opening",
        "karriere", "career", "bewerbung", "angebot", "inserat",
    ]

    # Pfadenden die keine Stellenanzeige sind
    APPLY_SUFFIXES: list[str] = [
        "/apply", "/bewerben", "/bewerbung", "/application",
        "/apply/", "/bewerben/", "/application/",
        "?apply", "?action=apply", "/jetzt-bewerben",
    ]

    @classmethod
    def _extract_job_url(cls, container: Tag, base_url: str) -> str:
        """Versucht den job-spezifischen Link aus einem Container zu extrahieren."""
        for a in container.find_all("a", href=True):
            href = str(a["href"]).strip()
            if not href or href.startswith(("#", "mailto:", "tel:")):
                continue
            # nur http/https mit Host (fängt auch "JaVaScRiPt:" und "java\tscript:").
            href = safe_http_url(href, base_url)
            if not href:
                continue
            href_lower = href.lower()

            # Bewerbungsseiten/-formulare ausschließen
            if any(href_lower.endswith(s) or s in href_lower for s in cls.APPLY_SUFFIXES):
                continue

            has_id = bool(re.search(r'/\d{4,}', href) or re.search(r'[?&](id|ref|jobid)=', href_lower))
            has_indicator = any(ind in href_lower for ind in cls.JOB_URL_INDICATORS)
            if has_id or has_indicator:
                return href
        return ""

    @staticmethod
    def _json_ld_text(item: dict) -> str:
        """Titel, Arbeitgeber, Ort und Beschreibung eines JobPosting als Text."""
        def part(source: object, *names: str) -> str:
            """Erster nicht leerer Text unter den genannten Feldern."""
            if not isinstance(source, dict):
                return ""
            return next((v for n in names if isinstance(v := source.get(n), str) and v), "")

        place = item.get("jobLocation")
        if isinstance(place, list):
            place = place[0] if place else None
        address = place.get("address") if isinstance(place, dict) else None
        company = part(item.get("hiringOrganization"), "name")
        location = part(address, "addressLocality", "addressRegion")
        lines = [
            part(item, "title", "name"),
            f"Arbeitgeber: {company}" if company else "",
            f"Ort: {location}" if location else "",
            part(item, "description"),
        ]
        return "\n".join(line for line in lines if line).strip()

    @classmethod
    def _extract_json_ld_jobs(cls, html: str, base_url: str) -> list[tuple[str, str]]:
        """
        Extrahiert Jobs aus Schema.org-JSON-LD-Script-Tags.
        Viele moderne Karriereseiten (LinkedIn, Personio, Greenhouse) nutzen
        <script type="application/ld+json"> mit @type=JobPosting.
        """
        blocks: list[tuple[str, str]] = []
        soup = BeautifulSoup(html, 'html.parser')
        for script in soup.find_all("script", type="application/ld+json"):
            try:
                data = json.loads(script.string or "")
            except (ValueError, RecursionError) as e:  # RecursionError: absichtlich tief verschachtelt
                logger.debug("JSON-LD auf %s nicht lesbar: %s", base_url, e)
                continue
            for item in data if isinstance(data, list) else [data]:
                if not isinstance(item, dict) or str(item.get("@type", "")).lower() != "jobposting":
                    continue
                text = cls._json_ld_text(item)
                # Strukturierte Daten sind verlässlich, darum reicht hier weniger Text.
                if len(text) >= 50:
                    # "identifier" taugt nicht als Link (interne Nummer oder Objekt).
                    # Fremde Adressen nur als http/https, sonst die Seite selbst.
                    blocks.append((text, safe_http_url(item.get("url"), base_url) or base_url))
        return blocks

    # Schlüssel, unter denen Next.js-SPAs ihre Job-Listen typischerweise ablegen.
    NEXT_JOB_LIST_KEYS: list[str] = [
        "jobs", "positions", "openings", "vacancies", "postings", "offers",
        "stellen", "stellenangebote", "jobPostings", "jobList", "results",
    ]
    # Feld-Namen für Titel / URL / Beschreibung innerhalb eines Next.js-Job-Objekts.
    NEXT_TITLE_KEYS: list[str] = ["title", "name", "jobTitle", "position", "titel"]
    NEXT_URL_KEYS: list[str] = ["url", "absolute_url", "applyUrl", "link", "permalink", "slug"]
    NEXT_DESC_KEYS: list[str] = ["description", "content", "jobDescription", "text", "beschreibung"]

    @classmethod
    def _extract_next_data_jobs(cls, html: str, base_url: str = "") -> list[tuple[str, str]]:
        """
        Extrahiert Jobs aus dem <script id="__NEXT_DATA__">-JSON moderner Next.js-SPAs
        OHNE JS-Rendering. Die initiale HTML-Antwort enthält den serialisierten State,
        in dem die Stellenliste meist schon vollständig steckt.
        Gibt [(text, job_url)] zurück; URL nur als echte String-URL, sonst base_url.
        """
        if not html or not isinstance(html, str):
            return []
        soup = BeautifulSoup(html, "html.parser")
        tag = soup.find("script", id="__NEXT_DATA__")
        if tag is None:
            return []
        raw = tag.string or tag.get_text() or ""
        try:
            data = json.loads(raw)
        except (ValueError, RecursionError):
            return []

        found: list[dict] = []

        def _looks_like_job(obj: dict) -> bool:
            keys = {k.lower() for k in obj.keys()}
            has_title = any(t in obj for t in cls.NEXT_TITLE_KEYS)
            has_jobish = bool(keys & {"description", "jobdescription", "absolute_url",
                                      "applyurl", "location", "department", "beschreibung"})
            return has_title and has_jobish

        def _walk(node: object, depth: int = 0) -> None:
            if depth > 8 or len(found) > 500:
                return
            if isinstance(node, dict):
                if _looks_like_job(node):
                    found.append(node)
                    return
                for v in node.values():
                    _walk(v, depth + 1)
            elif isinstance(node, list):
                for v in node:
                    _walk(v, depth + 1)

        _walk(data)

        blocks: list[tuple[str, str]] = []
        for job in found:
            title = ""
            for k in cls.NEXT_TITLE_KEYS:
                v = job.get(k)
                if isinstance(v, str) and v.strip():
                    title = v.strip()
                    break
            desc = ""
            for k in cls.NEXT_DESC_KEYS:
                v = job.get(k)
                if isinstance(v, str) and v.strip():
                    desc = v.strip()
                    break
            # Defensive (qa_findings E2E-Crash): nur eine echte String-URL akzeptieren.
            # Ein dict/int (z.B. ein PropertyValue- oder ID-Objekt) darf NIE die URL werden.
            # nur http/https übernehmen, sonst nächster Schlüssel bzw. Seiten-URL.
            url = base_url
            for k in cls.NEXT_URL_KEYS:
                cand = safe_http_url(job.get(k), base_url)
                if cand:
                    url = cand
                    break

            parts = [p for p in [title, desc] if p]
            text = "\n".join(parts).strip()
            if len(text) >= 30:
                blocks.append((text, url))
        return blocks

    @classmethod
    def segment_html(cls, html: str, base_url: str = "") -> list[tuple[str, str]]:
        """
        Analysiert die DOM-Struktur und trennt wiederkehrende Job-Container ab.
        Gibt eine Liste von (text, job_url) Tupeln zurück.
        job_url ist der job-spezifische Link wenn gefunden, sonst leerer String.
        Akzeptiert leere Strings und None sicher (kein Crash).
        """
        if not html or not isinstance(html, str):
            return []

        # Phase 1: Schema.org JSON-LD, trifft auf LinkedIn, Personio, Greenhouse, viele KMU-Seiten zu
        json_ld_blocks = cls._extract_json_ld_jobs(html, base_url)
        if json_ld_blocks:
            return json_ld_blocks  # Strukturierte Daten sind verlässlicher als DOM-Scraping

        # Phase 1b: __NEXT_DATA__-State moderner Next.js-SPAs (ohne JS-Rendering)
        next_blocks = cls._extract_next_data_jobs(html, base_url)
        if next_blocks:
            return next_blocks

        soup = BeautifulSoup(html, 'html.parser')
        page_heading = soup.find("h1")
        page_title = " ".join(page_heading.get_text().split()) if page_heading else ""
        cls.clean_html(soup)

        job_blocks: list[tuple[str, str]] = []
        visited_nodes: set[int] = set()

        containers = soup.find_all(["div", "section", "article", "li"])

        for container in containers:
            if not isinstance(container, Tag):
                continue

            node_id = id(container)
            if node_id in visited_nodes:
                continue

            text = container.get_text(separator="\n").strip()
            text_len = len(text)

            if cls.MIN_BLOCK_LENGTH <= text_len <= cls.MAX_BLOCK_LENGTH:
                headings = container.find_all(["h1", "h2", "h3", "h4"])
                has_heading = len(headings) > 0

                invalid_heading = False
                for h in headings:
                    h_text = h.get_text().lower().strip()
                    if any(bh in h_text for bh in cls.INVALID_HEADINGS):
                        invalid_heading = True
                        break

                matched_kws = sum(1 for kw in cls.JOB_KEYWORDS if kw in text.lower())

                if has_heading and not invalid_heading and matched_kws >= 2:
                    heading_text = headings[0].get_text().strip()
                    heading_clean = " ".join(heading_text.split())

                    # Abschnittsüberschriften als Jobtitel ablehnen
                    if is_section_header(heading_clean):
                        continue

                    for child in container.find_all(["div", "section", "article", "li"]):
                        visited_nodes.add(id(child))

                    cleaned_lines = []
                    for line in text.split("\n"):
                        line_clean = " ".join(line.split())
                        if line_clean:
                            cleaned_lines.append(line_clean)
                    cleaned_text = "\n".join(cleaned_lines)

                    if heading_clean and not cleaned_text.startswith(heading_clean):
                        cleaned_text = f"{heading_clean}\n{cleaned_text}"

                    job_url = cls._extract_job_url(container, base_url)
                    job_blocks.append((cleaned_text, job_url))
                    visited_nodes.add(node_id)

        # Fallback: gesamter Seitentext wenn keine Blöcke gefunden
        if not job_blocks:
            page_text = soup.get_text(separator="\n").strip()
            cleaned_lines = []
            for line in page_text.split("\n"):
                line_clean = " ".join(line.split())
                if line_clean:
                    cleaned_lines.append(line_clean)
            page_text_clean = "\n".join(cleaned_lines)
            if any(kw in page_text_clean.lower() for kw in cls.JOB_KEYWORDS) and len(page_text_clean) > 200:
                page_headings = [page_title, *(" ".join(h.get_text().split())
                                               for h in soup.find_all(["h1", "h2", "h3", "h4"]))]
                heading_clean = next((h for h in page_headings if h and not is_section_header(h)), "")
                if heading_clean and not page_text_clean.startswith(heading_clean):
                    page_text_clean = f"{heading_clean}\n{page_text_clean}"
                job_blocks.append((page_text_clean, ""))

        return job_blocks
