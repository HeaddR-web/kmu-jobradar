import asyncio
import logging
import random
import socket
import urllib.parse
from typing import List, Optional
from urllib.parse import quote_plus, urlparse

import httpx
import jellyfish
from bs4 import BeautifulSoup

logger = logging.getLogger(__name__)


class DomainResolver:
    CAREER_KEYWORDS: List[str] = [
        "karriere", "jobs", "arbeiten", "career", "openings",
        "stellen", "vacancies", "team",
    ]

    # Rotierende User-Agents: ein fixer UA über 60 parallele Requests lässt DuckDuckGo
    # sofort blocken (leere Exceptions / Timeouts).
    USER_AGENTS: List[str] = [
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/115.0.0.0 Safari/537.36",
        "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/605.1.15 (KHTML, like Gecko) Version/16.5 Safari/605.1.15",
        "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/114.0.0.0 Safari/537.36",
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64; rv:109.0) Gecko/20100101 Firefox/115.0",
    ]

    @staticmethod
    async def _host_resolves(host: str) -> bool:
        """Prüft per DNS, ob ein Host überhaupt existiert. Verhindert, dass geratene
        Domains (z.B. 'commerzbank-atos.de') als tote DNS-Crawls weitergereicht werden."""
        host = host.replace("https://", "").replace("http://", "").split("/")[0].strip()
        if not host:
            return False
        try:
            loop = asyncio.get_running_loop()
            await loop.getaddrinfo(host, 443, proto=socket.IPPROTO_TCP)
            return True
        except Exception:
            return False

    LEGAL_SUFFIXES: List[str] = [
        "GmbH & Co. KG",
        "GmbH",
        "AG",
        "KG",
        "e.V.",
    ]

    @staticmethod
    def normalize_string(s: str) -> str:
        """Normalisiert Umlaute und Sonderzeichen für einen stabilen Textvergleich."""
        s = s.lower().strip()
        replacements = {
            "ä": "ae", "ö": "oe", "ü": "ue", "ß": "ss",
            "-": " ", "_": " ", "/": " "
        }
        for k, v in replacements.items():
            s = s.replace(k, v)
        # Nur alphanumerische Zeichen und Leerzeichen behalten
        s = "".join(c for c in s if c.isalnum() or c.isspace())
        return " ".join(s.split())

    @classmethod
    def _strip_legal_suffixes(cls, name: str) -> str:
        """Entfernt alle bekannten Rechtsform-Suffixe aus einem Firmennamen."""
        for suffix in cls.LEGAL_SUFFIXES:
            name = name.replace(suffix, "")
        return name.strip()

    @classmethod
    def verify_match(cls, company_name: str, domain_name: str) -> float:
        """
        Berechnet die Übereinstimmung unter Berücksichtigung von Umlauten und Token-Vorkommen.
        Verhindert Jaro-Winkler False-Negatives bei Teilworten und Umlautvarianten.
        """
        # Suffixe bereinigen
        clean_company = cls._strip_legal_suffixes(company_name)
        
        norm_company = cls.normalize_string(clean_company)
        norm_domain = cls.normalize_string(domain_name)
        
        # Basis Jaro-Winkler auf den normalisierten Strings
        jw_score: float = jellyfish.jaro_winkler_similarity(norm_company, norm_domain)
        
        # Heuristik 1: Token-Containment
        # Wenn alle Wörter des Domains im Firmennamen enthalten sind, ist das ein extrem starker Treffer
        company_tokens = set(norm_company.split())
        domain_tokens = set(norm_domain.split())
        
        if domain_tokens and domain_tokens.issubset(company_tokens):
            return max(jw_score, 0.95)  # Aufwerten zu 95% Match
            
        # Heuristik 2: Substring-Matching
        flat_company = norm_company.replace(" ", "")
        flat_domain = norm_domain.replace(" ", "")
        if (flat_domain in flat_company or flat_company in flat_domain) and min(len(flat_domain), len(flat_company)) >= 3:
            return max(jw_score, 0.90)  # Aufwerten zu 90% Match
            
        return jw_score

    @staticmethod
    def extract_clean_domain(url: str) -> str:
        """Extrahiert die reine Second-Level und Top-Level Domain (z.B. 'mueller-it.de') aus einer URL."""
        parsed = urlparse(url)
        netloc = parsed.netloc or parsed.path
        netloc = netloc.replace("www.", "")
        # Nimm nur den Domain-Teil ohne Subdomains
        parts = netloc.split(".")
        if len(parts) >= 2:
            return ".".join(parts[-2:])
        return netloc

    @classmethod
    async def resolve_domain(cls, company_name: str) -> Optional[str]:
        """
        Sucht im Web nach dem Firmennamen und extrahiert die am besten passende Domain.
        Verwendet Jaro-Winkler-Ähnlichkeit zur Verifikation, um Fehlgriffe auszuschließen.
        """
        # Wir entfernen Suffixe wie GmbH, AG, GmbH & Co. KG für die Websuche
        clean_name = cls._strip_legal_suffixes(company_name)

        query = f"{clean_name} offizielle website"
        url = f"https://html.duckduckgo.com/html/?q={quote_plus(query)}"

        # Bis zu 2 Versuche mit Jitter & rotierendem UA, um DuckDuckGo-Blocking zu mildern.
        for attempt in range(2):
            headers = {"User-Agent": random.choice(cls.USER_AGENTS)}
            try:
                await asyncio.sleep(random.uniform(0.1, 0.6))  # Jitter entzerrt parallele Last
                async with httpx.AsyncClient(timeout=15) as client:
                    response = await client.get(url, headers=headers)
                    response.raise_for_status()
                    soup = BeautifulSoup(response.text, 'html.parser')

                    # Finde Suchergebnisse
                    results = soup.find_all('a', class_='result__url')

                    best_domain: Optional[str] = None
                    best_score: float = 0.0

                    # Prüfe die Top-3 Suchergebnisse
                    for result in results[:3]:
                        href = result.get('href', '').strip()
                        if not href:
                            continue

                        raw_url = href
                        # Falls der Link über DuckDuckGo geroutet wird, dekodiere die Ziel-URL
                        if "uddg=" in href or "duckduckgo.com/l/" in href:
                            parsed_href = urllib.parse.urlparse(href)
                            queries = urllib.parse.parse_qs(parsed_href.query)
                            if "uddg" in queries:
                                raw_url = queries["uddg"][0]

                        # Wenn es immer noch auf duckduckgo verweist, überspringen
                        if "duckduckgo.com" in raw_url or not raw_url:
                            continue

                        clean_url = cls.extract_clean_domain(raw_url)
                        # Entferne Domain-Suffix (.de, .com) für den Textvergleich
                        domain_name = clean_url.split(".")[0]

                        score = cls.verify_match(company_name, domain_name)

                        if score > best_score:
                            best_score = score
                            best_domain = clean_url

                    # Schwellenwert: Nur bei hoher Übereinstimmung verifizieren wir
                    if best_score >= 0.80 and best_domain:
                        return f"https://{best_domain}"
                # Erfolgreiche Antwort, aber kein guter Treffer → kein Retry nötig
                break
            except Exception as e:
                # Letzter Versuch fehlgeschlagen → loggen; sonst kurz warten und erneut
                if attempt == 1:
                    logger.warning("Domain-Resolution für %s fehlgeschlagen: %s", company_name, e)
                else:
                    await asyncio.sleep(random.uniform(0.5, 1.2))

        # --- HEURISTISCHER FALLBACK-GUESS ---
        # Nur bei einfachen, kurzen Firmennamen (max 2 Wörter) die plausibel als Domain wirken.
        # "Bechtle AG" → "bechtle.de" ✓  |  "Restaurant Zum Goldenen Stern GmbH" → zu lang.
        # WICHTIG: Geratene Domain nur zurückgeben wenn sie per DNS auch existiert —
        # sonst entstehen tote Crawl-Versuche (getaddrinfo failed).
        try:
            clean_name_flat = cls.normalize_string(clean_name).replace(" ", "-")
            words = [w for w in clean_name_flat.split("-") if w]
            if clean_name_flat and len(clean_name_flat) >= 5 and len(words) <= 2:
                guessed_domain = f"{clean_name_flat}.de"
                if await cls._host_resolves(guessed_domain):
                    logger.info("[Resolver Fallback] Geratene Domain für '%s': %s (DNS ok)", company_name, guessed_domain)
                    return f"https://{guessed_domain}"
                logger.info("[Resolver Fallback] Geratene Domain '%s' existiert nicht (DNS) — verworfen.", guessed_domain)
        except Exception as guess_err:
            logger.error("Fehler beim heuristischen Domain-Rateversuch: %s", guess_err)

        return None

# Kurzer Testlauf
if __name__ == "__main__":
    import asyncio

    async def test() -> None:
        logging.basicConfig(level=logging.DEBUG)
        test_firmen = [
            "Müller IT-Dienstleistungen GmbH",
            "Bechtle AG",
            "Google Germany GmbH"
        ]
        for f in test_firmen:
            domain = await DomainResolver.resolve_domain(f)
            logger.info("Firma: %s -> Domain: %s", f, domain)
            
    asyncio.run(test())
