"""
ats_router.py: erkennt das Bewerbungssystem einer Firma und liest die Stellen direkt aus.

Viele Firmen veröffentlichen ihre Stellen über Personio, Greenhouse, Lever und
ähnliche Systeme. Deren öffentliche Schnittstellen sind zuverlässiger als jede
HTML-Auswertung, deshalb kommen sie zuerst dran. Erkannt wird vom billigsten zum
teuersten Hinweis:

  1. Adresse der Karriereseite (kein Abruf nötig)
  2. ein einziger Abruf der Startseite, darin eingebundene Skripte und Links
  3. __NEXT_DATA__ oder JSON-LD aus demselben HTML

Findet sich nichts, übernimmt der Aufrufer mit career_crawler und dom_segmenter.

Alle Antworten sind fremde Eingaben: Abrufe laufen über egress.guarded_get, XML
über defusedxml, und als Link zählt nur eine geprüfte http(s)-Adresse.
"""
import logging
import re
from collections.abc import Awaitable, Callable, Iterable
from dataclasses import dataclass, field
from typing import Any
from urllib.parse import urlparse
from xml.etree.ElementTree import Element, ParseError

import httpx
from bs4 import BeautifulSoup
from defusedxml.ElementTree import fromstring as parse_untrusted_xml

from dom_segmenter import DOMSegmenter
from egress import USER_AGENT, BufferedResponse, guarded_get, is_safe_public_url, make_guarded_client
from url_safety import safe_http_url

logger = logging.getLogger(__name__)

# (Stellentext, Link zur Stelle)
Job = tuple[str, str]

# Anbieter-Konstanten (vermeiden Tippfehler an den Verzweigungen).
PERSONIO = "personio"
GREENHOUSE = "greenhouse"
LEVER = "lever"
RECRUITEE = "recruitee"
ASHBY = "ashby"
WORKABLE = "workable"
SMARTRECRUITERS = "smartrecruiters"
BAMBOOHR = "bamboohr"
TEAMTAILOR = "teamtailor"
SOFTGARDEN = "softgarden"

# Auth-pflichtige ATS ohne öffentlichen No-Auth-Pfad bleiben OUT OF SCOPE
# (-> Fallback auf Heuristik). d.vinci: auth-pflichtig.
OUT_OF_SCOPE_PROVIDERS = ("dvinci",)

# Default-Deckel für Detail-Abrufe pro Firma (Anzahl, nicht Rate). Hält das
# Request-Volumen pro Domain im Rahmen; gegen reale Firmen nachjustierbar.
DETAIL_FETCH_CAP = 15
# Kürzeres Timeout für Detail-Abrufe: deckelt die Tail-Latenz der sequenziellen
# Detail-Schleife (Worst Case sonst CAP × Client-Default-Timeout pro Firma).
DETAIL_REQUEST_TIMEOUT = 4.0

@dataclass
class ATSDetection:
    """Ergebnis der Erkennung: welcher Anbieter, mit welchem Token/Slug/Board."""
    provider: str | None = None
    # Anbieter-spezifischer Identifier (Greenhouse=board_token, Lever=slug,
    # Personio/Recruitee/Workable=subdomain/company, Ashby=board name).
    identifier: str | None = None
    # Roh-HTML aus dem Fingerprint-Probe (falls bereits geladen), vermeidet doppelten GET.
    html: str | None = field(default=None, repr=False)
    # Quelle der Erkennung: "suffix" (billig, ohne HTML-GET) | "fingerprint" | "none".
    via: str = "none"

    @property
    def found(self) -> bool:
        return self.provider is not None and self.identifier is not None


def _base_url(url_or_domain: str) -> str:
    """Baut eine abrufbare Basis-URL (https) aus Domain oder URL."""
    s = (url_or_domain or "").strip()
    if not s:
        return ""
    if "://" not in s:
        s = "https://" + s
    p = urlparse(s)
    scheme = p.scheme or "https"
    return f"{scheme}://{p.netloc}"


def _safe_url(*candidates: object) -> str:
    """
    Gibt NUR eine echte, nicht-leere String-URL zurück.
    Ein Nicht-String (dict/int/None) wird verworfen -> erster nicht-leerer Fallback.
    Das ist die erste Schicht der Zwei-Schichten-URL-Defensive aus qa_findings.md.
    dazu nur http/https, eine javascript:-URL aus dem ATS-Feed fällt auf
    den nächsten Kandidaten bzw. die Board-URL zurück.
    """
    for candidate in candidates:
        url = safe_http_url(candidate)
        if url:
            return url
    return ""


# --------------------------------------------------------------------------- #
# 1. ERKENNUNG
# --------------------------------------------------------------------------- #

# (Anbieter, regex über den Host). Billigste Signale: reines Suffix-/Pfad-Matching.
# softgarden.io trägt neben den Firmen auch eigene Dienste (Bilder, Anmeldung, Schnittstelle).
_SOFTGARDEN_HOST = r"(?<![a-z0-9\-_.])(?!(?:www|app|api|static|dev)\.)(?P<id>[a-z0-9\-]+)\.softgarden\.io"

_SUFFIX_PATTERNS: list[tuple[str, re.Pattern[str]]] = [
    (PERSONIO, re.compile(r"^(?P<id>[a-z0-9\-]+)\.jobs\.personio\.(de|com)$")),
    (RECRUITEE, re.compile(r"^(?P<id>[a-z0-9\-]+)\.recruitee\.com$")),
    (LEVER, re.compile(r"^jobs\.lever\.co$")),       # slug steckt im Pfad
    (LEVER, re.compile(r"^api\.lever\.co$")),
    (GREENHOUSE, re.compile(r"^boards\.greenhouse\.io$")),  # token im Pfad
    (GREENHOUSE, re.compile(r"^(?P<id>[a-z0-9\-]+)\.greenhouse\.io$")),
    (ASHBY, re.compile(r"^jobs\.ashbyhq\.com$")),  # board-slug steckt im Pfad (kanonische URL)
    (ASHBY, re.compile(r"^(?P<id>[a-z0-9\-]+)\.ashbyhq\.com$")),  # echte Subdomain
    (WORKABLE, re.compile(r"^(?P<id>[a-z0-9\-]+)\.workable\.com$")),
    (SMARTRECRUITERS, re.compile(r"^jobs\.smartrecruiters\.com$")),  # companyId im Pfad
    (SMARTRECRUITERS, re.compile(r"^careers\.smartrecruiters\.com$")),  # companyId im Pfad
    (BAMBOOHR, re.compile(r"^(?P<id>[a-z0-9\-]+)\.bamboohr\.com$")),
    (TEAMTAILOR, re.compile(r"^(?P<id>[a-z0-9\-]+)\.teamtailor\.com$")),
    (SOFTGARDEN, re.compile(rf"^{_SOFTGARDEN_HOST}$")),
]


def _identifier_from_path(provider: str, path: str) -> str | None:
    parts = [p for p in path.split("/") if p]
    if not parts:
        return None
    if provider == LEVER and parts[0] in ("v0", "postings"):
        return parts[-1]  # api.lever.co/v0/postings/{slug}
    # Bei SmartRecruiters landet der Name in einem API-Pfad, ".." darf da nicht rein.
    if provider == SMARTRECRUITERS and not re.fullmatch(r"[A-Za-z0-9\-_]+", parts[0]):
        return None
    return parts[0]


def detect_by_suffix(url_or_domain: str) -> ATSDetection:
    """
    Reines String-Matching auf Host (+ Pfad für Lever/Greenhouse). Löst KEINEN HTTP-GET
    aus, die billigste Stufe des Wasserfalls.
    """
    s = (url_or_domain or "").strip()
    if not s:
        return ATSDetection()
    if "://" not in s:
        s = "http://" + s
    parsed = urlparse(s)
    host = parsed.netloc.lower()

    for provider, pat in _SUFFIX_PATTERNS:
        m = pat.match(host)
        if not m:
            continue
        # Ohne Firmenname im Host steckt er im Pfad, z. B. boards.greenhouse.io/{token}.
        ident = m.groupdict().get("id") or _identifier_from_path(provider, parsed.path)
        if ident:
            return ATSDetection(provider=provider, identifier=ident, via="suffix")
    return ATSDetection()


# script[src]-Fingerprints: (Anbieter, regex der den Identifier capturen KANN).
_FINGERPRINT_PATTERNS: list[tuple[str, re.Pattern[str]]] = [
    (GREENHOUSE, re.compile(r"boards\.greenhouse\.io/embed/job_board\?for=(?P<id>[a-z0-9\-_]+)", re.I)),
    (GREENHOUSE, re.compile(r"boards-api\.greenhouse\.io/v1/boards/(?P<id>[a-z0-9\-_]+)", re.I)),
    (LEVER, re.compile(r"jobs\.lever\.co/(?P<id>[a-z0-9\-_]+)", re.I)),
    (LEVER, re.compile(r"api\.lever\.co/v0/postings/(?P<id>[a-z0-9\-_]+)", re.I)),
    (RECRUITEE, re.compile(r"(?P<id>[a-z0-9\-_]+)\.recruitee\.com", re.I)),
    (PERSONIO, re.compile(r"(?P<id>[a-z0-9\-_]+)\.jobs\.personio\.(?:de|com)", re.I)),
    # Ashby: kanonische URL trägt den Slug im PFAD (jobs.ashbyhq.com/{board}), diese
    # Pfad-Variante MUSS vor dem Bare-Host-Pattern stehen, sonst würde "jobs" gecaptured.
    (ASHBY, re.compile(r"jobs\.ashbyhq\.com/(?P<id>[a-z0-9\-_]+)", re.I)),
    (ASHBY, re.compile(r"api\.ashbyhq\.com/posting-api/job-board/(?P<id>[a-z0-9\-_]+)", re.I)),
    (ASHBY, re.compile(r"(?P<id>[a-z0-9\-_]+)\.ashbyhq\.com", re.I)),  # echte Subdomain
    # Workable: die Pfad-Variante (apply.workable.com/{account}) MUSS vor dem Bare-Host
    # stehen, sonst würde "apply" gecaptured. Der Bare-Host schließt reservierte Labels
    # (www, apply, careers, jobs, assets) per Negative-Lookahead aus.
    (WORKABLE, re.compile(r"apply\.workable\.com/(?P<id>[a-z0-9\-_]+)", re.I)),
    (WORKABLE, re.compile(r"(?!www\.|apply\.|careers\.|jobs\.|assets\.)(?P<id>[a-z0-9\-_]+)\.workable\.com", re.I)),
    # SmartRecruiters: companyId aus der öffentlichen Posting-API bzw. der Job-Board-URL.
    # CamelCase-IDs (z.B. "BoschGroup") sind üblich -> breitere Zeichenklasse.
    (SMARTRECRUITERS, re.compile(r"api\.smartrecruiters\.com/v1/companies/(?P<id>[A-Za-z0-9\-_]+)", re.I)),
    (SMARTRECRUITERS, re.compile(r"jobs\.smartrecruiters\.com/(?P<id>[A-Za-z0-9\-_]+)", re.I)),
    # BambooHR: {subdomain}.bamboohr.com (Career-Embed verweist auf die Subdomain).
    (BAMBOOHR, re.compile(r"(?P<id>[a-z0-9\-_]+)\.bamboohr\.com", re.I)),
    # Teamtailor: {company}.teamtailor.com, auch auf Custom-Domain-Career-Sites trägt
    # das eingebettete Karriere-Widget diese Host-Referenz.
    (TEAMTAILOR, re.compile(r"(?P<id>[a-z0-9\-_]+)\.teamtailor\.com", re.I)),
    (SOFTGARDEN, re.compile(_SOFTGARDEN_HOST, re.I)),
]


def detect_by_fingerprint(html: str) -> ATSDetection:
    """
    Sucht in einem bereits geladenen HTML nach ATS-Fingerprints in <script src=...>
    (und im Roh-HTML als Fallback). Setzt KEINEN eigenen Request ab, der Aufrufer
    übergibt das HTML aus genau EINEM Plain-GET-Probe.
    """
    if not html or not isinstance(html, str):
        return ATSDetection()

    # script[src]-Werte sammeln (BeautifulSoup vermeiden -> kein harter Import-Zwang hier).
    srcs = re.findall(r"<script[^>]+src=[\"']([^\"']+)[\"']", html, flags=re.I)
    haystacks = srcs + [html]  # zuerst die präzisen src-Attribute, dann das Roh-HTML

    # Out-of-scope-ATS bewusst erkennen, aber NICHT extrahieren (Fallback erzwingen).
    for oop in OUT_OF_SCOPE_PROVIDERS:
        if oop in html.lower():
            logger.info("ATS '%s' erkannt, aber out-of-scope -> Fallback-Heuristik.", oop)

    # Workable-Widget: das kanonische .whr-embed trägt den Account NUR im
    # data-account-Attribut (nicht in einem Host-Label). Höchste Priorität, da
    # eindeutig, verhindert "www"/"apply" aus dem begleitenden embed.js-Script.
    whr = re.search(
        r"<[^>]*\bclass=[\"'][^\"']*\bwhr-embed\b[^\"']*[\"'][^>]*\bdata-account=[\"']([a-z0-9\-_]+)[\"']",
        html, flags=re.I,
    ) or re.search(
        r"<[^>]*\bdata-account=[\"']([a-z0-9\-_]+)[\"'][^>]*\bclass=[\"'][^\"']*\bwhr-embed\b[^\"']*[\"']",
        html, flags=re.I,
    )
    if whr:
        return ATSDetection(provider=WORKABLE, identifier=whr.group(1),
                            html=html, via="fingerprint")

    for hay in haystacks:
        for provider, pat in _FINGERPRINT_PATTERNS:
            m = pat.search(hay)
            if m:
                ident = m.groupdict().get("id")
                if ident:
                    return ATSDetection(provider=provider, identifier=ident,
                                        html=html, via="fingerprint")
    return ATSDetection()


async def _probe_html(client: httpx.AsyncClient, base: str) -> str:
    """Ein einziger Plain-GET auf die Startseite (verify=True, vom Aufrufer-Client)."""
    if not is_safe_public_url(base):
        logger.warning("HTML-Probe für %s vom Egress-Guard blockiert (SSRF).", base)
        return ""
    try:
        resp = await client.get(base, headers={"User-Agent": USER_AGENT})
        if resp.status_code == 200 and "html" in resp.headers.get("content-type", "").lower():
            return resp.text
    except Exception as e:  # noqa: BLE001 (eine kaputte Firmenseite darf den Suchlauf nicht beenden)
        logger.info("HTML-Probe für %s fehlgeschlagen: %s", base, e)
    return ""


async def detect(url_or_domain: str, client: httpx.AsyncClient) -> ATSDetection:
    """
    Voller Erkennungs-Wasserfall (billig zuerst):
      1) Suffix-Match (KEIN HTTP-GET)
      2) ein Plain-GET-HTML-Probe -> Fingerprint
    """
    by_suffix = detect_by_suffix(url_or_domain)
    if by_suffix.found:
        return by_suffix

    base = _base_url(url_or_domain)
    if not base:
        return ATSDetection()
    html = await _probe_html(client, base)
    if not html:
        return ATSDetection()

    by_fp = detect_by_fingerprint(html)
    if by_fp.found:
        return by_fp

    # Kein bekannter ATS, aber HTML liegt vor -> für __NEXT_DATA__/JSON-LD-Fallback merken.
    return ATSDetection(html=html, via="none")


# --------------------------------------------------------------------------- #
# 2. EXTRAKTOREN: je System ein öffentlicher Endpunkt ohne Anmeldung
# --------------------------------------------------------------------------- #

def _compose_text(*parts: object) -> str:
    return "\n".join(p.strip() for p in parts if isinstance(p, str) and p.strip()).strip()


def _job_text(title: str, location: str, description: str = "") -> str:
    return _compose_text(title, f"Ort: {location}" if location else "", description)


def _dicts(value: object) -> list[dict[str, Any]]:
    """Die Einträge einer Stellenliste. Hat der Feed eine andere Form, ist sie leer."""
    return [entry for entry in value if isinstance(entry, dict)] if isinstance(value, list) else []


def _field(data: object, *keys: str) -> Any:
    """Der erste nicht leere Wert unter den Schlüsseln, None bei jeder anderen Form."""
    if isinstance(data, dict):
        for key in keys:
            if data.get(key):
                return data[key]
    return None


def _string(data: object, *keys: str) -> str:
    """Wie _field, aber nur Text zählt."""
    if isinstance(data, dict):
        for key in keys:
            if isinstance(data.get(key), str) and data[key]:
                return data[key]
    return ""


def _path_id(value: object) -> str:
    """Stellen-ID als Pfadteil: Text oder Zahl. bool ist in Python auch int, aber keine ID."""
    if isinstance(value, bool) or not isinstance(value, (str, int)):
        return ""
    return str(value)


def _is_safe_ats_link(url: str, *host_suffixes: str) -> bool:
    """True nur für http(s)-Links auf den erwarteten ATS-Host oder eine Subdomain.

    Links im Feed bestimmt die Firma, nicht der Anbieter. Ohne diese Grenze könnte ein
    Eintrag auf einen fremden Host zeigen und würde von hier aus abgerufen.
    """
    if not safe_http_url(url):
        return False
    host = (urlparse(url.strip()).hostname or "").lower()
    return any(host == suffix or host.endswith("." + suffix) for suffix in host_suffixes)


async def _fetch_ok(client: httpx.AsyncClient, url: str, **options: Any) -> BufferedResponse | None:
    """Antwort nur bei Status 200, Optionen wie bei guarded_get."""
    resp = await guarded_get(client, url, **options)
    return resp if resp is not None and resp.status_code == 200 else None


async def _fetch_json(client: httpx.AsyncClient, url: str, **options: Any) -> Any:
    """Gelesenes JSON, None bei Abruf- oder Lesefehler."""
    resp = await _fetch_ok(client, url, **options)
    if resp is None:
        return None
    try:
        return resp.json()
    except (ValueError, RecursionError) as e:  # RecursionError: absichtlich tief verschachtelt
        logger.info("Antwort von %s ist kein lesbares JSON: %s", url, e)
        return None


async def _fetch_xml(client: httpx.AsyncClient, url: str) -> Iterable[Element]:
    """Alle Elemente eines XML-Feeds, leer bei Abruf- oder Lesefehler."""
    resp = await _fetch_ok(client, url)
    if resp is None:
        return ()
    try:
        root: Element = parse_untrusted_xml(resp.text.strip())
    except (ParseError, ValueError) as e:  # ValueError: defusedxml lehnt Entities und DTDs ab
        logger.info("Antwort von %s ist kein lesbares XML: %s", url, e)
        return ()
    return root.iter()


def _child_text(node: Element, tag: str) -> str:
    """Text des ersten Kindes mit diesem Namen, Namensräume werden ignoriert."""
    for child in node:
        if child.tag.lower().endswith(tag):
            return (child.text or "").strip()
    return ""


async def _enrich_with_detail(
    client: httpx.AsyncClient,
    items: list[tuple[str, str, str]],
    detail_fn: Callable[[httpx.AsyncClient, str], Awaitable[str]],
) -> list[Job]:
    """Hängt an die ersten DETAIL_FETCH_CAP Stellen den Volltext der Einzelseite.

    items: (Kurztext, Link, Schlüssel für detail_fn). Ohne Volltext bleibt der
    Kurztext stehen, eine Stelle fällt hier nie weg.
    """
    out: list[Job] = []
    for i, (summary, url, key) in enumerate(items):
        detail = await detail_fn(client, key) if key and i < DETAIL_FETCH_CAP else ""
        out.append((_compose_text(summary, detail), url))
    return out


async def extract_personio(client: httpx.AsyncClient, company: str) -> list[Job]:
    """Personio: XML-Feed je Firma."""
    base = f"https://{company}.jobs.personio.de"
    out: list[Job] = []
    for position in await _fetch_xml(client, f"{base}/xml"):
        if not position.tag.lower().endswith("position"):
            continue
        title = (_child_text(position, "name") or _child_text(position, "jobtitle")
                 or _child_text(position, "subcompany"))
        description = "\n".join("".join(child.itertext()) for child in position
                                if child.tag.lower().endswith("jobdescriptions"))
        job_id = _child_text(position, "id")
        text = _job_text(title, _child_text(position, "office"), description)
        if title and len(text) >= 10:
            out.append((text, _safe_url(f"{base}/job/{job_id}" if job_id else "", base)))
    return out


async def extract_greenhouse(client: httpx.AsyncClient, token: str) -> list[Job]:
    """Greenhouse: Job-Board-API mit Volltext."""
    data = await _fetch_json(client, f"https://boards-api.greenhouse.io/v1/boards/{token}/jobs?content=true")
    base = f"https://boards.greenhouse.io/{token}"
    return [
        (_job_text(title, _string(job.get("location"), "name"), _string(job, "content")),
         _safe_url(job.get("absolute_url"), base))
        for job in _dicts(_field(data, "jobs")) if (title := _string(job, "title"))
    ]


async def extract_lever(client: httpx.AsyncClient, slug: str) -> list[Job]:
    """Lever: Postings-API, die Antwort ist direkt die Liste."""
    data = await _fetch_json(client, f"https://api.lever.co/v0/postings/{slug}?mode=json")
    base = f"https://jobs.lever.co/{slug}"
    return [
        (_job_text(title, _string(job.get("categories"), "location"),
                   _string(job, "descriptionPlain", "description")),
         _safe_url(job.get("hostedUrl"), job.get("applyUrl"), base))
        for job in _dicts(data) if (title := _string(job, "text"))
    ]


async def extract_recruitee(client: httpx.AsyncClient, company: str) -> list[Job]:
    """Recruitee: Offers-API je Firma."""
    base = f"https://{company}.recruitee.com"
    data = await _fetch_json(client, f"{base}/api/offers/")
    return [
        (_job_text(title, _string(job, "location"), _string(job, "description")),
         _safe_url(job.get("careers_url"), job.get("url"), base))
        for job in _dicts(_field(data, "offers")) if (title := _string(job, "title"))
    ]


async def extract_ashby(client: httpx.AsyncClient, board: str) -> list[Job]:
    """Ashby: Posting-API je Board."""
    data = await _fetch_json(
        client, f"https://api.ashbyhq.com/posting-api/job-board/{board}?includeCompensation=true")
    base = f"https://jobs.ashbyhq.com/{board}"
    return [
        (_job_text(title, _string(job, "location"), _string(job, "descriptionPlain", "description")),
         _safe_url(job.get("jobUrl"), job.get("applyUrl"), base))
        for job in _dicts(_field(data, "jobs")) if (title := _string(job, "title"))
    ]


async def extract_workable(client: httpx.AsyncClient, subdomain: str) -> list[Job]:
    """Workable: Account-API mit Volltext."""
    data = await _fetch_json(client, f"https://www.workable.com/api/accounts/{subdomain}?details=true")
    base = f"https://apply.workable.com/{subdomain}"
    out: list[Job] = []
    for job in _dicts(_field(data, "jobs")):
        title = _string(job, "title")
        if not title:
            continue
        # Der Ort kommt je nach Konto als Text oder als Objekt.
        location = _string(job, "location") or _string(job.get("location"), "city", "location_str")
        shortcode = _string(job, "shortcode")
        out.append((
            _job_text(title, location, _string(job, "description")),
            _safe_url(job.get("url"), job.get("application_url"),
                      f"{base}/j/{shortcode}" if shortcode else "", base),
        ))
    return out


async def extract_smartrecruiters(client: httpx.AsyncClient, company: str) -> list[Job]:
    """SmartRecruiters: Postings-API, der Volltext steckt in der Einzelabfrage."""
    api = f"https://api.smartrecruiters.com/v1/companies/{company}/postings"
    base = f"https://jobs.smartrecruiters.com/{company}"
    data = await _fetch_json(client, f"{api}?limit=100")

    items: list[tuple[str, str, str]] = []
    for job in _dicts(_field(data, "content")):
        title, job_id = _string(job, "name"), _path_id(job.get("id"))
        if title:
            items.append((_job_text(title, _string(job.get("location"), "city", "region")),
                          _safe_url(f"{base}/{job_id}" if job_id else "", base), job_id))

    async def detail(c: httpx.AsyncClient, posting_id: str) -> str:
        posting = await _fetch_json(c, f"{api}/{posting_id}", timeout=DETAIL_REQUEST_TIMEOUT)
        sections = _field(_field(posting, "jobAd"), "sections")
        if not isinstance(sections, dict):
            return ""
        return _compose_text(*(_string(section, "text") for section in sections.values()))

    return await _enrich_with_detail(client, items, detail)


async def extract_bamboohr(client: httpx.AsyncClient, subdomain: str) -> list[Job]:
    """BambooHR: Karriere-Liste als JSON, der Volltext steckt in der Einzelabfrage."""
    base = f"https://{subdomain}.bamboohr.com/careers"
    accept = {"Accept": "application/json"}
    # Eine Umleitung heißt hier: diese Firma hat keine Karriereseite bei BambooHR.
    data = await _fetch_json(client, f"{base}/list", follow=False, extra_headers=accept)

    items: list[tuple[str, str, str]] = []
    for job in _dicts(_field(data, "result")):
        title, job_id = _string(job, "jobOpeningName"), _path_id(job.get("id"))
        if title:
            items.append((_job_text(title, _string(job.get("location"), "city", "state")),
                          _safe_url(f"{base}/{job_id}" if job_id else "", base), job_id))

    async def detail(c: httpx.AsyncClient, job_id: str) -> str:
        opening = await _fetch_json(c, f"{base}/{job_id}/detail", extra_headers=accept,
                                    timeout=DETAIL_REQUEST_TIMEOUT)
        return _string(_field(opening, "result"), "description", "jobDescription")

    return await _enrich_with_detail(client, items, detail)


async def extract_teamtailor(client: httpx.AsyncClient, company: str) -> list[Job]:
    """Teamtailor: RSS-Feed, der Volltext steckt als JSON-LD auf der Einzelseite."""
    base = f"https://{company}.teamtailor.com/jobs"

    items: list[tuple[str, str, str]] = []
    for item in await _fetch_xml(client, f"{base}.rss"):
        if not item.tag.lower().endswith("item"):
            continue
        title, link = _child_text(item, "title"), _child_text(item, "link")
        if title:
            safe_link = link if _is_safe_ats_link(link, "teamtailor.com") else ""
            items.append((_compose_text(title, _child_text(item, "description")),
                          _safe_url(safe_link, base), safe_link))

    async def detail(c: httpx.AsyncClient, link: str) -> str:
        page = await _fetch_ok(c, link, timeout=DETAIL_REQUEST_TIMEOUT)
        jobs = DOMSegmenter._extract_json_ld_jobs(page.text, link) if page else []
        return jobs[0][0] if jobs else ""

    return await _enrich_with_detail(client, items, detail)


async def extract_softgarden(client: httpx.AsyncClient, company: str) -> list[Job]:
    """softgarden: öffentliche Stellenliste als HTML, der Volltext steckt als JSON-LD auf der Einzelseite.

    Die Schnittstelle von softgarden verlangt einen Token je Firma, die Karriereseite nicht.
    Geblättert wird dort nur im Browser, das erste HTML enthält schon alle Stellen.
    """
    base = f"https://{company}.softgarden.io"
    page = await _fetch_ok(client, f"{base}/de/vacancies")
    if page is None:
        return []

    items: list[tuple[str, str, str]] = []
    # Auch die Kopfzeile trägt die Klasse matchElement, nur echte Stellen haben job_id_<Nummer>.
    for row in BeautifulSoup(page.text, "html.parser").find_all(id=re.compile(r"^job_id_[0-9]+$")):
        link = row.select_one(".title a")
        title = link.get_text(" ", strip=True) if link else ""
        if not title:
            continue
        # Alle Orte stehen nur hier, das JSON-LD der Einzelseite nennt bloß den ersten.
        places = [span.get_text(" ", strip=True).strip(", ") for span in row.select(".location-view-item")]
        # Der Link entsteht aus der Nummer, so kann kein fremder Link aus der Seite mitkommen.
        url = f"{base}/job/{str(row['id']).removeprefix('job_id_')}?l=de"
        items.append((_job_text(title, ", ".join(dict.fromkeys(p for p in places if p))), url, url))

    async def detail(c: httpx.AsyncClient, url: str) -> str:
        posting = await _fetch_ok(c, url, timeout=DETAIL_REQUEST_TIMEOUT)
        jobs = DOMSegmenter._extract_json_ld_jobs(posting.text, url) if posting else []
        # Die Beschreibung ist HTML. Blieben die Tags stehen, läse die Bewertung sie mit.
        return BeautifulSoup(jobs[0][0], "html.parser").get_text(" ").strip() if jobs else ""

    return await _enrich_with_detail(client, items, detail)


_EXTRACTORS: dict[str, Callable[[httpx.AsyncClient, str], Awaitable[list[Job]]]] = {
    PERSONIO: extract_personio,
    GREENHOUSE: extract_greenhouse,
    LEVER: extract_lever,
    RECRUITEE: extract_recruitee,
    ASHBY: extract_ashby,
    WORKABLE: extract_workable,
    SMARTRECRUITERS: extract_smartrecruiters,
    BAMBOOHR: extract_bamboohr,
    TEAMTAILOR: extract_teamtailor,
    SOFTGARDEN: extract_softgarden,
}


async def run_extractor(detection: ATSDetection, client: httpx.AsyncClient) -> list[Job]:
    """Liest die Stellen mit dem Extraktor des erkannten Systems aus."""
    if detection.provider is None or detection.identifier is None:
        return []
    extractor = _EXTRACTORS.get(detection.provider)
    return await extractor(client, detection.identifier) if extractor else []


# --------------------------------------------------------------------------- #
# 3. EINSTIEG
# --------------------------------------------------------------------------- #

async def extract_jobs(url_or_domain: str,
                       client: httpx.AsyncClient | None = None) -> tuple[list[Job], ATSDetection]:
    """Einstieg: Stellen einer Firma über ihr Bewerbungssystem holen.

    Leere Liste heißt: nichts Strukturiertes gefunden, der Aufrufer nimmt die
    allgemeine HTML-Auswertung. Die Erkennung kommt fürs Protokoll mit zurück.
    """
    if client is None:
        async with make_guarded_client() as own_client:
            return await extract_jobs(url_or_domain, own_client)

    detection = await detect(url_or_domain, client)
    jobs = await run_extractor(detection, client)
    if jobs:
        logger.info("ATS '%s' (%s, via=%s) lieferte %d Stellen für %s.",
                    detection.provider, detection.identifier, detection.via, len(jobs), url_or_domain)
    elif detection.html:
        jobs = _jobs_from_page(detection.html, _base_url(url_or_domain))
    return jobs, detection


def _jobs_from_page(html: str, base: str) -> list[Job]:
    """Stellen aus __NEXT_DATA__ oder JSON-LD des schon geladenen HTML, ohne neuen Abruf."""
    try:
        return (DOMSegmenter._extract_next_data_jobs(html, base)
                or DOMSegmenter._extract_json_ld_jobs(html, base))
    except Exception as e:  # noqa: BLE001 (fremdes HTML darf den Suchlauf nicht beenden)
        logger.info("Auswertung von __NEXT_DATA__/JSON-LD fehlgeschlagen: %s", e)
        return []


# --------------------------------------------------------------------------- #
# MESSWERKZEUG
# --------------------------------------------------------------------------- #

async def compare_yield(
    company_urls: list[str],
    crawl_fn: Callable[[str], Awaitable[dict[str, str]]] | None = None,
    segment_fn: Callable[[str, str], list[Job]] | None = None,
) -> dict[str, dict[str, Any]]:
    """Vergleicht je Firma, wie viele Stellen Bewerbungssystem und HTML-Auswertung liefern.

    Rückgabe je URL: {"ats": n, "generic": n, "provider": name}, dazu "_total" mit
    der Zahl der Firmen, bei denen der jeweilige Weg etwas gefunden hat.
    """
    if crawl_fn is None:
        from career_crawler import CareerCrawler
        crawl_fn = CareerCrawler.crawl_site
    if segment_fn is None:
        segment_fn = DOMSegmenter.segment_html

    report: dict[str, dict[str, Any]] = {}
    for url in company_urls:
        try:
            ats_jobs, detection = await extract_jobs(url)
        except Exception as e:  # noqa: BLE001 (ein Ausfall zählt in der Messung als null Stellen)
            logger.info("Messung ATS für %s fehlgeschlagen: %s", url, e)
            ats_jobs, detection = [], ATSDetection()
        try:
            pages = await crawl_fn(url)
            generic = sum(len(segment_fn(html, page_url)) for page_url, html in (pages or {}).items())
        except Exception as e:  # noqa: BLE001 (siehe oben)
            logger.info("Messung HTML für %s fehlgeschlagen: %s", url, e)
            generic = 0
        report[url] = {"ats": len(ats_jobs), "generic": generic, "provider": detection.provider or ""}

    rows = list(report.values())
    report["_total"] = {
        "companies": len(company_urls),
        "ats_companies_with_jobs": sum(row["ats"] > 0 for row in rows),
        "generic_companies_with_jobs": sum(row["generic"] > 0 for row in rows),
    }
    return report
