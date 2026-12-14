"""
ats_router.py — Detection-first ATS-Entdeckung (U7 / KTD4).

Holt Stellen ZUVERLÄSSIG direkt aus den Karriere-Systemen (ATS) der Firmen über
strukturierte, auth-freie Endpunkte, BEVOR die generische DOM-Heuristik greift.

Erkennungs-Wasserfall (billigste Signale zuerst):
  1. URL-/CNAME-Suffix-Match  -> bekannter Anbieter (kein HTML-Abruf nötig)
  2. ein einziger Plain-GET-HTML-Probe -> script[src]-Fingerprint + __NEXT_DATA__
  3. sitemap.xml als Entdeckungshilfe
Danach strukturierter No-Auth-Extraktor (Personio-XML, Greenhouse/Lever/Recruitee/
Ashby/Workable-JSON). Auf Miss: __NEXT_DATA__ / JSON-LD aus dem initialen HTML, sonst
fällt der Aufrufer auf die generische career_crawler+dom_segmenter-Heuristik zurück.

SICHERHEIT: alle bekannten ATS-HTTPS-Endpunkte werden mit verify=True abgerufen.
verify=False bleibt AUSSCHLIESSLICH dem generischen career_crawler-Fallback vorbehalten.

DEFENSIVE (Regression aus qa_findings.md, E2E-0-Jobs-Crash): nur echte String-URLs
werden als Job-Link akzeptiert. Ein Nicht-String (z.B. ein schema.org-`identifier`-
PropertyValue-dict) darf NIE die URL werden -> Fallback auf Basis-/Seiten-URL.
"""
import asyncio
import ipaddress
import json
import logging
import re
import socket
import xml.etree.ElementTree as ET
from dataclasses import dataclass, field
from typing import Dict, List, Optional, Tuple
from urllib.parse import urljoin, urlparse

import httpx
import httpcore

logger = logging.getLogger(__name__)

# XXE-/Entity-Expansion-sicherer XML-Parser für untrusted Feeds (RSS). defusedxml
# deaktiviert externe Entities und DTD-Expansion. Fehlt das Paket, wird der betroffene
# Extraktor übersprungen (kein Rückfall auf das ungehärtete stdlib-ET auf Fremd-Input).
from url_safety import safe_http_url

try:
    from defusedxml.ElementTree import fromstring as _safe_xml_fromstring
except ImportError:  # pragma: no cover
    _safe_xml_fromstring = None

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

# Auth-pflichtige ATS ohne öffentlichen No-Auth-Pfad bleiben OUT OF SCOPE
# (-> Fallback auf Heuristik). Softgarden: Frontend-API v3 braucht einen pro-Mandant
# anzulegenden Client-Token (live 401), kein Slug-only-Pfad. d.vinci: auth-pflichtig.
OUT_OF_SCOPE_PROVIDERS = ("softgarden", "dvinci")

REQUEST_TIMEOUT = 8
# Obergrenze für untrusted Antwort-Bodies (Feed/Detail), VOR dem Parsen geprüft —
# begrenzt Parse-/Expansions-Amplifikation (JSON/XML) aus bösartigen/defekten Feeds.
# Hinweis: bremst die PARSE-Stufe, NICHT den Download (httpx puffert den Body bereits
# vollständig); echtes Download-Memory-Bounding bräuchte client.stream() + Byte-Budget.
MAX_BODY_BYTES = 5_000_000
# Default-Deckel für Detail-Abrufe pro Firma (Anzahl, nicht Rate). Hält das
# Request-Volumen pro Domain im Rahmen; gegen reale Firmen nachjustierbar.
DETAIL_FETCH_CAP = 15
# Kürzeres Timeout für Detail-Abrufe: deckelt die Tail-Latenz der sequenziellen
# Detail-Schleife (Worst Case sonst CAP × Client-Default-Timeout pro Firma).
DETAIL_REQUEST_TIMEOUT = 4.0
USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/115.0.0.0 Safari/537.36"
)


@dataclass
class ATSDetection:
    """Ergebnis der Erkennung: welcher Anbieter, mit welchem Token/Slug/Board."""
    provider: Optional[str] = None
    # Anbieter-spezifischer Identifier (Greenhouse=board_token, Lever=slug,
    # Personio/Recruitee/Workable=subdomain/company, Ashby=board name).
    identifier: Optional[str] = None
    # Roh-HTML aus dem Fingerprint-Probe (falls bereits geladen) — vermeidet doppelten GET.
    html: Optional[str] = field(default=None, repr=False)
    # Quelle der Erkennung: "suffix" (billig, ohne HTML-GET) | "fingerprint" | "none".
    via: str = "none"

    @property
    def found(self) -> bool:
        return self.provider is not None and self.identifier is not None


def _host_of(url_or_domain: str) -> str:
    """Normalisiert eine Eingabe (Domain ODER volle URL) auf den reinen Host (lowercase)."""
    s = (url_or_domain or "").strip()
    if not s:
        return ""
    if "://" not in s:
        s = "http://" + s
    host = urlparse(s).netloc.lower()
    return host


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


def _safe_url(candidate, *fallbacks: str) -> str:
    """
    Gibt NUR eine echte, nicht-leere String-URL zurück.
    Ein Nicht-String (dict/int/None) wird verworfen -> erster nicht-leerer Fallback.
    Das ist die erste Schicht der Zwei-Schichten-URL-Defensive aus qa_findings.md.
    t-122: dazu nur http/https, eine javascript:-URL aus dem ATS-Feed fällt auf
    den nächsten Kandidaten bzw. die Board-URL zurück.
    """
    for cand in (candidate, *fallbacks):
        sicher = safe_http_url(cand)
        if sicher:
            return sicher
    return ""


# --------------------------------------------------------------------------- #
# SSRF-EGRESS-GUARD (Finding 3)
#
# Die serverseitige Fetch-Fläche (Probe/Sitemap/Extraktoren + career_crawler-Fallback)
# stößt GETs auf Hosts an, die aus aufgelösten Firmen-Domains stammen. Ohne Schutz
# könnte ein Angreifer eine Domain auf eine interne/Cloud-Metadaten-IP zeigen lassen
# (z.B. 169.254.169.254) und uns dazu bringen, interne Dienste abzurufen.
#
# Schutz: vor JEDEM ausgehenden Request prüfen, dass (a) das Schema http(s) ist und
# (b) ALLE aufgelösten IPs des Hosts öffentlich routbar sind (kein loopback/privat/
# link-local/reserved, weder IPv4 noch IPv6). Fail-closed: schlägt die Auflösung fehl
# oder ist auch nur EINE IP nicht-öffentlich, wird der Request abgelehnt.
# --------------------------------------------------------------------------- #

# Injizierbar für Offline-Tests: gibt die IP-Strings für einen Host zurück.
def _resolve_host_ips(host: str) -> List[str]:
    """Löst einen Host via DNS auf alle IPs auf (synchron). Wirft bei Fehler."""
    infos = socket.getaddrinfo(host, None)
    return [info[4][0] for info in infos]


def _embedded_ipv4(ip):
    """Gibt das in einer IPv6-Übergangsadresse eingebettete IPv4 zurück, sonst None.

    Deckt die Formen ab, die ein privates/Metadaten-IPv4 hinter einer scheinbar
    globalen IPv6 verstecken: IPv4-mapped (::ffff:a.b.c.d), 6to4 (2002::/16),
    NAT64 (64:ff9b::/96) und Teredo (2001:0::/32, Client-IPv4 XOR-verschleiert).
    CPython klassifiziert diese sonst als is_global -> SSRF-Bypass-Klasse."""
    if not isinstance(ip, ipaddress.IPv6Address):
        return None
    if ip.ipv4_mapped is not None:
        return ip.ipv4_mapped
    packed = ip.packed
    if packed[0:2] == b"\x20\x02":                       # 6to4 2002::/16
        return ipaddress.IPv4Address(packed[2:6])
    if packed[0:12] == b"\x00\x64\xff\x9b" + b"\x00" * 8:  # NAT64 64:ff9b::/96
        return ipaddress.IPv4Address(packed[12:16])
    if packed[0:4] == b"\x20\x01\x00\x00":               # Teredo 2001:0::/32
        return ipaddress.IPv4Address(bytes(b ^ 0xFF for b in packed[12:16]))
    return None


def _ip_is_public(ip_str: str) -> bool:
    """True nur, wenn die IP global routbar ist (kein privat/loopback/link-local/reserved)."""
    try:
        ip = ipaddress.ip_address(ip_str.split("%", 1)[0])  # IPv6-Zone-ID abschneiden
    except ValueError:
        return False
    # Eingebettetes IPv4 einer Übergangs-IPv6 auf das echte Ziel normalisieren, BEVOR
    # klassifiziert wird — sonst rutscht z.B. 2002:a9fe:a9fe:: (6to4 von 169.254.169.254)
    # oder ::ffff:127.0.0.1 als „öffentlich" durch (CVE-Klasse DNS-Rebinding/SSRF).
    embedded = _embedded_ipv4(ip)
    if embedded is not None:
        ip = embedded
    if (ip.is_loopback or ip.is_private or ip.is_link_local
            or ip.is_reserved or ip.is_multicast or ip.is_unspecified):
        return False
    # is_private deckt IPv6-ULA (fc00::/7) ab; link_local deckt fe80::/10 und
    # 169.254.0.0/16 (inkl. Cloud-Metadaten 169.254.169.254) ab.
    return ip.is_global if hasattr(ip, "is_global") else True


def is_safe_public_url(url: str) -> bool:
    """
    Egress-Guard gegen SSRF. Gibt True NUR zurück, wenn:
      - Schema http oder https ist,
      - ein Host vorhanden ist,
      - der Host (oder eine direkt angegebene IP) auf AUSSCHLIESSLICH öffentliche
        IPs auflöst.
    Fail-closed: jeder Zweifel (kaputte URL, DNS-Fehler, eine private IP) -> False.
    """
    if not url or not isinstance(url, str):
        return False
    try:
        p = urlparse(url.strip())
    except Exception:  # noqa: BLE001
        return False
    if p.scheme.lower() not in ("http", "https"):
        return False
    host = p.hostname
    if not host:
        return False

    # Falls der Host bereits eine Literal-IP ist, direkt prüfen (kein DNS).
    try:
        ipaddress.ip_address(host)
        return _ip_is_public(host)
    except ValueError:
        pass

    try:
        ips = _resolve_host_ips(host)
    except Exception as e:  # noqa: BLE001 — Auflösung fehlgeschlagen -> fail-closed
        logger.info("Egress-Guard: DNS-Auflösung für %s fehlgeschlagen -> blockiert: %s", host, e)
        return False
    if not ips:
        return False
    # Fail-closed: ALLE aufgelösten IPs müssen öffentlich sein.
    for ip in ips:
        if not _ip_is_public(ip):
            logger.warning("Egress-Guard: %s -> nicht-öffentliche IP %s -> blockiert.", host, ip)
            return False
    return True


async def _guard_redirect_hook(response: "httpx.Response") -> None:
    """
    httpx-Response-Hook: re-validiert Redirect-Ziele gegen den Egress-Guard.
    Verhindert, dass ein öffentlicher Host per 30x auf eine interne IP umleitet
    (SSRF via Redirect). Wirft bei unsicherem Ziel -> Request bricht ab.
    """
    if response.is_redirect:
        location = response.headers.get("location")
        if location:
            target = urljoin(str(response.url), location)
            if not is_safe_public_url(target):
                logger.warning("Egress-Guard: Redirect-Ziel %s blockiert (SSRF).", target)
                raise httpx.RequestError(f"Egress-Guard: unsicheres Redirect-Ziel {target}")


# --------------------------------------------------------------------------- #
# IP-PINNING-TRANSPORT (DNS-Rebinding/TOCTOU-Härtung)
#
# is_safe_public_url prüft den Host, aber httpx löst beim Connect UNABHÄNGIG erneut
# auf — ein Angreifer mit kurzer TTL kann zwischen Check und Connect auf eine interne
# IP umschwenken. Lösung: EINMAL auflösen, ALLE IPs validieren und fest auf eine
# geprüfte IP verbinden (kein zweites Resolve). httpcore behält den Origin-Host als
# server_hostname -> SNI, Cert-Hostname-Prüfung und Host-Header bleiben korrekt; keine
# URL-Umschreibung, kein verify=False. Referenz: PrefectHQ/prefect PR #21591.
# Hinweis: umhüllt das PRIVATE httpcore-Attribut _pool._network_backend -> Versionspin.
# --------------------------------------------------------------------------- #

class _GuardedBackend(httpcore.AsyncNetworkBackend):
    """Umhüllt einen httpcore-Netzwerk-Backend: löst den Host EINMAL auf, validiert
    ALLE IPs als öffentlich und verbindet nur auf eine geprüfte IP (sonst Fehler).
    Schließt das DNS-Rebinding-TOCTOU-Fenster, da keine zweite Auflösung stattfindet."""

    def __init__(self, wrapped: "httpcore.AsyncNetworkBackend"):
        self._wrapped = wrapped

    async def connect_tcp(self, host, port, timeout=None, local_address=None,
                          socket_options=None):
        # Literal-IP (z.B. bereits gepinnt oder direkt angegeben): nur validieren.
        try:
            ipaddress.ip_address(host)
            is_literal = True
        except ValueError:
            is_literal = False
        if is_literal:
            if not _ip_is_public(host):
                raise httpcore.ConnectError(f"Egress-Guard: nicht-öffentliche IP {host} blockiert.")
            return await self._wrapped.connect_tcp(
                host, port, timeout=timeout, local_address=local_address,
                socket_options=socket_options)

        # Hostname: EINMAL auflösen (off-loop), dann pinnen.
        try:
            ips = await asyncio.to_thread(_resolve_host_ips, host)
        except Exception as e:  # noqa: BLE001 — Auflösung fehlgeschlagen -> fail-closed
            raise httpcore.ConnectError(f"Egress-Guard: Auflösung von {host} fehlgeschlagen: {e}")
        if not ips or any(not _ip_is_public(ip) for ip in ips):
            raise httpcore.ConnectError(
                f"Egress-Guard: {host} -> leere oder nicht-öffentliche Auflösung blockiert.")
        last_exc = None
        for ip in ips:
            try:
                return await self._wrapped.connect_tcp(
                    ip, port, timeout=timeout, local_address=local_address,
                    socket_options=socket_options)
            except Exception as e:  # noqa: BLE001 — nächste geprüfte IP versuchen
                last_exc = e
        raise last_exc if last_exc else httpcore.ConnectError(
            f"Egress-Guard: kein Connect für {host}.")

    async def connect_unix_socket(self, *args, **kwargs):
        # Unix-Sockets sind kein Netz-Egress-Ziel -> unverändert weiterreichen.
        return await self._wrapped.connect_unix_socket(*args, **kwargs)

    async def sleep(self, *args, **kwargs):
        return await self._wrapped.sleep(*args, **kwargs)


class GuardedTransport(httpx.AsyncHTTPTransport):
    """httpx-Transport mit DNS-Rebinding-/SSRF-Schutz: ersetzt den Netzwerk-Backend
    durch _GuardedBackend (Resolve-Validate-Pin). SNI/Cert/Host bleiben unverändert."""

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self._pool._network_backend = _GuardedBackend(self._pool._network_backend)
        # Fail-closed: bestätigt, dass das Wrapping griff. Bricht ein httpx/httpcore-
        # Upgrade die private _pool._network_backend-Struktur, scheitert die
        # Konstruktion laut statt still ungeschützt Egress zuzulassen.
        if not isinstance(self._pool._network_backend, _GuardedBackend):  # pragma: no cover
            raise RuntimeError(
                "GuardedTransport: _network_backend-Wrapping fehlgeschlagen — "
                "httpx/httpcore-Inkompatibilität (Versionspin prüfen).")


def make_guarded_client(*, verify: bool = True, limits=None,
                        timeout: float = REQUEST_TIMEOUT) -> "httpx.AsyncClient":
    """Zentrale Factory für ausgehende ATS-/Discovery-Fetches: gehärteter IP-Pinning-
    Transport, plus Redirect-Egress-Hook als zweite Schicht. Alle Egress-Pfade sollen
    über einen so erzeugten Client laufen (modulweite Härtung). ``verify=False`` (nur
    für den generischen KMU-Crawl mit kaputten Certs) behält das IP-Pinning bei — der
    Tradeoff betrifft nur die TLS-Verifikation, nicht den SSRF-Schutz."""
    transport_kwargs = {"verify": verify}
    if limits is not None:
        transport_kwargs["limits"] = limits
    return httpx.AsyncClient(
        transport=GuardedTransport(**transport_kwargs),
        follow_redirects=True,
        timeout=timeout,
        event_hooks={"response": [_guard_redirect_hook]},
    )


# --------------------------------------------------------------------------- #
# 1. DETECTION
# --------------------------------------------------------------------------- #

# (Anbieter, regex über den Host). Billigste Signale: reines Suffix-/Pfad-Matching.
_SUFFIX_PATTERNS: List[Tuple[str, "re.Pattern"]] = [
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
]


def detect_by_suffix(url_or_domain: str) -> ATSDetection:
    """
    Reines String-Matching auf Host (+ Pfad für Lever/Greenhouse). Löst KEINEN HTTP-GET
    aus — die billigste Stufe des Wasserfalls.
    """
    s = (url_or_domain or "").strip()
    if not s:
        return ATSDetection()
    if "://" not in s:
        s = "http://" + s
    parsed = urlparse(s)
    host = parsed.netloc.lower()
    path = parsed.path or ""

    for provider, pat in _SUFFIX_PATTERNS:
        m = pat.match(host)
        if not m:
            continue
        ident = m.groupdict().get("id")
        if provider == LEVER and ident is None:
            # jobs.lever.co/{slug} oder api.lever.co/v0/postings/{slug}
            parts = [p for p in path.split("/") if p]
            if parts:
                ident = parts[-1] if parts[0] in ("v0", "postings") else parts[0]
        if provider == GREENHOUSE and ident is None:
            # boards.greenhouse.io/{token}
            parts = [p for p in path.split("/") if p]
            if parts:
                ident = parts[0]
        if provider == ASHBY and ident is None:
            # jobs.ashbyhq.com/{board} — Slug steckt im PFAD, nicht im Host-Label.
            parts = [p for p in path.split("/") if p]
            if parts:
                ident = parts[0]
        if provider == SMARTRECRUITERS and ident is None:
            # jobs/careers.smartrecruiters.com/{companyId}[/{postingId}] — companyId
            # steckt im ersten Pfad-Segment. Identisch zum API- und Fingerprint-Token.
            # Char-Class wie die Fingerprints erzwingen, sonst könnte z.B. ".." in den
            # konstruierten API-Pfad geraten (Pfad-Manipulation auf dem Trusted-Host).
            parts = [p for p in path.split("/") if p]
            if parts and re.fullmatch(r"[A-Za-z0-9\-_]+", parts[0]):
                ident = parts[0]
        if ident:
            return ATSDetection(provider=provider, identifier=ident, via="suffix")
    return ATSDetection()


# script[src]-Fingerprints: (Anbieter, regex der den Identifier capturen KANN).
_FINGERPRINT_PATTERNS: List[Tuple[str, "re.Pattern"]] = [
    (GREENHOUSE, re.compile(r"boards\.greenhouse\.io/embed/job_board\?for=(?P<id>[a-z0-9\-_]+)", re.I)),
    (GREENHOUSE, re.compile(r"boards-api\.greenhouse\.io/v1/boards/(?P<id>[a-z0-9\-_]+)", re.I)),
    (LEVER, re.compile(r"jobs\.lever\.co/(?P<id>[a-z0-9\-_]+)", re.I)),
    (LEVER, re.compile(r"api\.lever\.co/v0/postings/(?P<id>[a-z0-9\-_]+)", re.I)),
    (RECRUITEE, re.compile(r"(?P<id>[a-z0-9\-_]+)\.recruitee\.com", re.I)),
    (PERSONIO, re.compile(r"(?P<id>[a-z0-9\-_]+)\.jobs\.personio\.(?:de|com)", re.I)),
    # Ashby: kanonische URL trägt den Slug im PFAD (jobs.ashbyhq.com/{board}) — diese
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
    # Teamtailor: {company}.teamtailor.com — auch auf Custom-Domain-Career-Sites trägt
    # das eingebettete Karriere-Widget diese Host-Referenz.
    (TEAMTAILOR, re.compile(r"(?P<id>[a-z0-9\-_]+)\.teamtailor\.com", re.I)),
]


def detect_by_fingerprint(html: str, page_host: str = "") -> ATSDetection:
    """
    Sucht in einem bereits geladenen HTML nach ATS-Fingerprints in <script src=...>
    (und im Roh-HTML als Fallback). Setzt KEINEN eigenen Request ab — der Aufrufer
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
    # eindeutig — verhindert "www"/"apply" aus dem begleitenden embed.js-Script.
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


def has_next_data(html: str) -> bool:
    """Billiger Check, ob das initiale HTML einen __NEXT_DATA__-State trägt (Next.js-SPA)."""
    return bool(html) and isinstance(html, str) and '__NEXT_DATA__' in html


async def _probe_html(client: httpx.AsyncClient, base: str) -> str:
    """Ein einziger Plain-GET auf die Startseite (verify=True, vom Aufrufer-Client)."""
    if not is_safe_public_url(base):
        logger.warning("HTML-Probe für %s vom Egress-Guard blockiert (SSRF).", base)
        return ""
    try:
        resp = await client.get(base, headers={"User-Agent": USER_AGENT})
        if resp.status_code == 200 and "html" in resp.headers.get("content-type", "").lower():
            return resp.text
    except Exception as e:  # noqa: BLE001 — Erkennung darf den Lauf nie crashen
        logger.info("HTML-Probe für %s fehlgeschlagen: %s", base, e)
    return ""


async def fetch_sitemap_hint(client: httpx.AsyncClient, base: str) -> List[str]:
    """
    sitemap.xml als Entdeckungshilfe: liefert <loc>-URLs, die nach Stellen aussehen.
    Reiner Hinweis-Geber (keine Extraktion) — defensiv, Fehler werden geschluckt.
    """
    out: List[str] = []
    sitemap_url = urljoin(base + "/", "sitemap.xml")
    if not is_safe_public_url(sitemap_url):
        logger.warning("Sitemap-Abruf für %s vom Egress-Guard blockiert (SSRF).", sitemap_url)
        return out
    try:
        resp = await client.get(sitemap_url,
                                headers={"User-Agent": USER_AGENT})
        if resp.status_code != 200:
            return out
        root = ET.fromstring(resp.text)
        for loc in root.iter():
            if loc.tag.lower().endswith("loc") and isinstance(loc.text, str):
                low = loc.text.lower()
                if any(ind in low for ind in ("job", "stelle", "career", "karriere", "vacanc")):
                    out.append(loc.text.strip())
    except Exception:
        return out
    return out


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

    by_fp = detect_by_fingerprint(html, page_host=_host_of(url_or_domain))
    if by_fp.found:
        return by_fp

    # Kein bekannter ATS, aber HTML liegt vor -> für __NEXT_DATA__/JSON-LD-Fallback merken.
    return ATSDetection(html=html, via="none")


# --------------------------------------------------------------------------- #
# 2. NO-AUTH STRUCTURED EXTRACTORS  (alle: verify=True am Aufrufer-Client)
#    Rückgabe einheitlich [(job_text, job_url)] — spiegelt DOMSegmenter.segment_html.
# --------------------------------------------------------------------------- #

def _compose_text(*parts) -> str:
    return "\n".join(p.strip() for p in parts if isinstance(p, str) and p.strip()).strip()


def _coercible_id(value) -> bool:
    """True für eine als Pfad-Segment verwendbare Job-ID: String oder echte Ganzzahl.
    Schließt bool aus (bool ist int-Subklasse -> str(True)=='True' wäre eine Fehl-URL)."""
    return isinstance(value, str) or (isinstance(value, int) and not isinstance(value, bool))


def _is_safe_ats_link(url: str, *host_suffixes: str) -> bool:
    """True nur für http(s)-Links auf einen erwarteten ATS-Host (exakt/Suffix).

    Feed-Inhalt (z.B. RSS-<link>) ist anbieter-/mandanten-kontrolliert. Bevor ein
    solcher Link als ausgelieferte Bewerbungs-URL ODER als Detail-Fetch-Ziel genutzt
    wird, muss er auf den erwarteten ATS-Host eingegrenzt werden — sonst könnte ein
    bösartiger Mandant `javascript:`-, scheme-relative oder Fremdhost-Links plazieren.
    """
    if not isinstance(url, str) or not url.strip():
        return False
    try:
        p = urlparse(url.strip())
    except Exception:  # noqa: BLE001
        return False
    if p.scheme.lower() not in ("http", "https"):
        return False
    host = (p.hostname or "").lower()
    if not host:
        return False
    return any(host == s or host.endswith("." + s) for s in host_suffixes)


def _within_size_limit(resp) -> bool:
    """True, wenn der Antwort-Body unter MAX_BODY_BYTES liegt. Schützt das Parsen
    untrusted Feeds vor Speicher-/Expansions-Amplifikation. Fail-open nur, wenn die
    Größe nicht bestimmbar ist (dann greift weiterhin der Parser-try/except)."""
    try:
        body = getattr(resp, "content", None)
        n = len(body) if body is not None else len(getattr(resp, "text", "") or "")
    except Exception:  # noqa: BLE001
        return True
    if n > MAX_BODY_BYTES:
        logger.warning("Antwort-Body über %d Bytes -> verworfen (Egress-Härtung).", MAX_BODY_BYTES)
        return False
    return True


class _BufferedResponse:
    """Eine bereits eingelesene, größenbegrenzte Antwort, entkoppelt vom Stream.
    Bietet die von den Extraktoren genutzte Teil-Schnittstelle (status_code, headers,
    is_redirect, text, json, content)."""
    __slots__ = ("status_code", "headers", "url", "content")

    def __init__(self, status_code, headers, url, content):
        self.status_code = status_code
        self.headers = headers
        self.url = url
        self.content = content

    @property
    def is_redirect(self) -> bool:
        return self.status_code in (301, 302, 303, 307, 308)

    @property
    def text(self) -> str:
        try:
            return self.content.decode("utf-8", "replace")
        except Exception:  # noqa: BLE001
            return ""

    def json(self):
        return json.loads(self.text)


async def _guarded_get(client: httpx.AsyncClient, url: str, *,
                       follow: bool = True, max_redirects: int = 3,
                       extra_headers: Optional[Dict[str, str]] = None,
                       timeout: Optional[float] = None):
    """SSRF-sicherer, größenbegrenzter GET, unabhängig von der Client-Konfig.

    Prüft die Start-URL UND jedes Redirect-Ziel gegen den Egress-Guard und folgt
    Redirects MANUELL (per-Request follow_redirects=False), sodass kein 30x auf eine
    interne/Metadaten-IP gefolgt wird — selbst wenn der übergebene Client keinen
    Redirect-Hook trägt (R5). ``follow=False`` gibt die erste Response (inkl. 30x)
    zurück, damit der Aufrufer sie auswerten kann (z.B. BambooHR-302).

    Der Body wird per Streaming gelesen und bei Überschreitung von MAX_BODY_BYTES
    ABGEBROCHEN — ein bösartiger/überlanger Feed wird so nie vollständig in den
    Speicher gepuffert (Download-Härtung, nicht nur Parse-Härtung).
    Rückgabe: _BufferedResponse oder None (geblockt / zu groß / Fehler).
    """
    headers = {"User-Agent": USER_AGENT}
    if extra_headers:
        headers.update(extra_headers)
    req_kwargs = {"headers": headers, "follow_redirects": False}
    if timeout is not None:
        req_kwargs["timeout"] = timeout
    current = url
    for _ in range(max_redirects + 1):
        if not is_safe_public_url(current):
            logger.warning("Egress-Guard: %s blockiert (SSRF).", current)
            return None
        try:
            async with client.stream("GET", current, **req_kwargs) as resp:
                status = resp.status_code
                hdrs = resp.headers
                resp_url = str(getattr(resp, "url", current) or current)
                if follow and status in (301, 302, 303, 307, 308):
                    loc = hdrs.get("location")
                    if loc:
                        current = urljoin(resp_url, loc)
                        continue
                    return _BufferedResponse(status, hdrs, resp_url, b"")
                buf = bytearray()
                async for chunk in resp.aiter_bytes():
                    buf += chunk
                    if len(buf) > MAX_BODY_BYTES:
                        logger.warning("Antwort-Body über %d Bytes -> abgebrochen (Egress-Härtung).",
                                       MAX_BODY_BYTES)
                        return None
                return _BufferedResponse(status, hdrs, resp_url, bytes(buf))
        except Exception as e:  # noqa: BLE001
            logger.info("Guarded-GET (%s) fehlgeschlagen: %s", current, e)
            return None
    logger.info("Guarded-GET (%s): zu viele Redirects.", url)
    return None


async def _enrich_with_detail(client, items, detail_fn, cap: int = DETAIL_FETCH_CAP):
    """Reichert Listen-Treffer per gedeckeltem Detail-Abruf um Volltext an.

    items: Liste von (summary_text, job_url, detail_key). Für bis zu ``cap`` Items wird
    ``detail_fn(client, detail_key) -> str`` aufgerufen und der Volltext an den
    summary_text gehängt. Schlägt der Detail-Call fehl oder ist leer, BLEIBT die
    Listen-Kurzfassung erhalten (der Job entfällt nie). Begrenzt das Detail-Volumen
    pro Firma (R4/KTD2).
    Rückgabe: List[(text, url)].
    """
    out: List[Tuple[str, str]] = []
    for i, item in enumerate(items):
        summary, url, key = item
        text = summary
        if i < cap and key:
            try:
                detail = await detail_fn(client, key)
                if detail:
                    text = _compose_text(summary, detail)
            except Exception as e:  # noqa: BLE001
                logger.info("Detail-Anreicherung (%s) fehlgeschlagen: %s", key, e)
        if summary:
            out.append((text, url))
    return out


async def extract_personio(client: httpx.AsyncClient, company: str) -> List[Tuple[str, str]]:
    """Personio: GET https://{company}.jobs.personio.de/xml  (XML, stdlib)."""
    url = f"https://{company}.jobs.personio.de/xml"
    base = f"https://{company}.jobs.personio.de"
    out: List[Tuple[str, str]] = []
    if not is_safe_public_url(url):
        logger.warning("Personio-Extraktor: %s vom Egress-Guard blockiert (SSRF).", url)
        return out
    try:
        resp = await client.get(url, headers={"User-Agent": USER_AGENT})
        if resp.status_code != 200:
            return out
        root = ET.fromstring(resp.text.strip())
    except Exception as e:  # noqa: BLE001
        logger.info("Personio-Extraktor (%s) fehlgeschlagen: %s", company, e)
        return out

    # Personio-XML: <workzag-jobs><position> ... </position></workzag-jobs>
    for pos in root.iter():
        if not pos.tag.lower().endswith("position"):
            continue

        def _txt(tagname: str) -> str:
            for child in pos:
                if child.tag.lower().endswith(tagname):
                    return (child.text or "").strip()
            return ""

        title = _txt("name") or _txt("jobtitle") or _txt("subcompany")
        office = _txt("office")
        descr_parts = []
        for child in pos:
            if child.tag.lower().endswith("jobdescriptions"):
                descr_parts.append("".join(child.itertext()))
        desc = "\n".join(descr_parts)
        pid = _txt("id")
        # Defensive: nur echte String-URL; sonst Job-Board-Basis.
        job_url = _safe_url(f"{base}/job/{pid}" if pid else "", base)
        text = _compose_text(title, f"Ort: {office}" if office else "", desc)
        if title and len(text) >= 10:
            out.append((text, job_url))
    return out


async def extract_greenhouse(client: httpx.AsyncClient, token: str) -> List[Tuple[str, str]]:
    """Greenhouse: GET boards-api.greenhouse.io/v1/boards/{token}/jobs?content=true (JSON)."""
    url = f"https://boards-api.greenhouse.io/v1/boards/{token}/jobs?content=true"
    out: List[Tuple[str, str]] = []
    if not is_safe_public_url(url):
        logger.warning("Greenhouse-Extraktor: %s vom Egress-Guard blockiert (SSRF).", url)
        return out
    try:
        resp = await client.get(url, headers={"User-Agent": USER_AGENT})
        if resp.status_code != 200:
            return out
        data = resp.json()
    except Exception as e:  # noqa: BLE001
        logger.info("Greenhouse-Extraktor (%s) fehlgeschlagen: %s", token, e)
        return out

    base = f"https://boards.greenhouse.io/{token}"
    for job in (data.get("jobs") or []):
        if not isinstance(job, dict):
            continue
        title = job.get("title") if isinstance(job.get("title"), str) else ""
        loc = ""
        if isinstance(job.get("location"), dict):
            loc = job["location"].get("name") or ""
        content = job.get("content") if isinstance(job.get("content"), str) else ""
        job_url = _safe_url(job.get("absolute_url"), base)
        text = _compose_text(title, f"Ort: {loc}" if loc else "", content)
        if title:
            out.append((text, job_url))
    return out


async def extract_lever(client: httpx.AsyncClient, slug: str) -> List[Tuple[str, str]]:
    """Lever: GET https://api.lever.co/v0/postings/{slug}?mode=json (JSON-Array)."""
    url = f"https://api.lever.co/v0/postings/{slug}?mode=json"
    base = f"https://jobs.lever.co/{slug}"
    out: List[Tuple[str, str]] = []
    if not is_safe_public_url(url):
        logger.warning("Lever-Extraktor: %s vom Egress-Guard blockiert (SSRF).", url)
        return out
    try:
        resp = await client.get(url, headers={"User-Agent": USER_AGENT})
        if resp.status_code != 200:
            return out
        data = resp.json()
    except Exception as e:  # noqa: BLE001
        logger.info("Lever-Extraktor (%s) fehlgeschlagen: %s", slug, e)
        return out

    if not isinstance(data, list):
        return out
    for job in data:
        if not isinstance(job, dict):
            continue
        title = job.get("text") if isinstance(job.get("text"), str) else ""
        cats = job.get("categories") if isinstance(job.get("categories"), dict) else {}
        loc = cats.get("location") if isinstance(cats.get("location"), str) else ""
        desc = job.get("descriptionPlain") or job.get("description") or ""
        if not isinstance(desc, str):
            desc = ""
        job_url = _safe_url(job.get("hostedUrl"), job.get("applyUrl"), base)
        text = _compose_text(title, f"Ort: {loc}" if loc else "", desc)
        if title:
            out.append((text, job_url))
    return out


async def extract_recruitee(client: httpx.AsyncClient, company: str) -> List[Tuple[str, str]]:
    """Recruitee: GET https://{company}.recruitee.com/api/offers/ (JSON offers[])."""
    url = f"https://{company}.recruitee.com/api/offers/"
    base = f"https://{company}.recruitee.com"
    out: List[Tuple[str, str]] = []
    if not is_safe_public_url(url):
        logger.warning("Recruitee-Extraktor: %s vom Egress-Guard blockiert (SSRF).", url)
        return out
    try:
        resp = await client.get(url, headers={"User-Agent": USER_AGENT})
        if resp.status_code != 200:
            return out
        data = resp.json()
    except Exception as e:  # noqa: BLE001
        logger.info("Recruitee-Extraktor (%s) fehlgeschlagen: %s", company, e)
        return out

    for job in (data.get("offers") or []):
        if not isinstance(job, dict):
            continue
        title = job.get("title") if isinstance(job.get("title"), str) else ""
        loc = job.get("location") if isinstance(job.get("location"), str) else ""
        desc = job.get("description") if isinstance(job.get("description"), str) else ""
        job_url = _safe_url(job.get("careers_url"), job.get("url"), base)
        text = _compose_text(title, f"Ort: {loc}" if loc else "", desc)
        if title:
            out.append((text, job_url))
    return out


async def extract_ashby(client: httpx.AsyncClient, board: str) -> List[Tuple[str, str]]:
    """Ashby: GET api.ashbyhq.com/posting-api/job-board/{board}?includeCompensation=true (JSON)."""
    url = f"https://api.ashbyhq.com/posting-api/job-board/{board}?includeCompensation=true"
    out: List[Tuple[str, str]] = []
    if not is_safe_public_url(url):
        logger.warning("Ashby-Extraktor: %s vom Egress-Guard blockiert (SSRF).", url)
        return out
    try:
        resp = await client.get(url, headers={"User-Agent": USER_AGENT})
        if resp.status_code != 200:
            return out
        data = resp.json()
    except Exception as e:  # noqa: BLE001
        logger.info("Ashby-Extraktor (%s) fehlgeschlagen: %s", board, e)
        return out

    base = f"https://jobs.ashbyhq.com/{board}"
    for job in (data.get("jobs") or []):
        if not isinstance(job, dict):
            continue
        title = job.get("title") if isinstance(job.get("title"), str) else ""
        loc = job.get("location") if isinstance(job.get("location"), str) else ""
        desc = job.get("descriptionPlain") or job.get("description") or ""
        if not isinstance(desc, str):
            desc = ""
        job_url = _safe_url(job.get("jobUrl"), job.get("applyUrl"), base)
        text = _compose_text(title, f"Ort: {loc}" if loc else "", desc)
        if title:
            out.append((text, job_url))
    return out


async def extract_workable(client: httpx.AsyncClient, subdomain: str) -> List[Tuple[str, str]]:
    """Workable: GET https://www.workable.com/api/accounts/{subdomain}?details=true (JSON)."""
    url = f"https://www.workable.com/api/accounts/{subdomain}?details=true"
    base = f"https://apply.workable.com/{subdomain}"
    out: List[Tuple[str, str]] = []
    if not is_safe_public_url(url):
        logger.warning("Workable-Extraktor: %s vom Egress-Guard blockiert (SSRF).", url)
        return out
    try:
        resp = await client.get(url, headers={"User-Agent": USER_AGENT})
        if resp.status_code != 200:
            return out
        data = resp.json()
    except Exception as e:  # noqa: BLE001
        logger.info("Workable-Extraktor (%s) fehlgeschlagen: %s", subdomain, e)
        return out

    jobs = data.get("jobs") if isinstance(data.get("jobs"), list) else []
    for job in jobs:
        if not isinstance(job, dict):
            continue
        title = job.get("title") if isinstance(job.get("title"), str) else ""
        loc = ""
        if isinstance(job.get("location"), dict):
            loc = job["location"].get("city") or job["location"].get("location_str") or ""
        elif isinstance(job.get("location"), str):
            loc = job["location"]
        desc = job.get("description") if isinstance(job.get("description"), str) else ""
        shortcode = job.get("shortcode") if isinstance(job.get("shortcode"), str) else ""
        job_url = _safe_url(job.get("url"), job.get("application_url"),
                            f"{base}/j/{shortcode}" if shortcode else "", base)
        text = _compose_text(title, f"Ort: {loc}" if loc else "", desc)
        if title:
            out.append((text, job_url))
    return out


def _sr_detail_text(d) -> str:
    """Zieht den Volltext aus einer SmartRecruiters-Posting-Detail-Antwort (jobAd.sections)."""
    if not isinstance(d, dict):
        return ""
    parts: List[str] = []
    jobad = d.get("jobAd")
    if isinstance(jobad, dict):
        sections = jobad.get("sections")
        if isinstance(sections, dict):
            for sec in sections.values():
                if isinstance(sec, dict) and isinstance(sec.get("text"), str):
                    parts.append(sec["text"])
    return _compose_text(*parts)


async def extract_smartrecruiters(client: httpx.AsyncClient, company: str) -> List[Tuple[str, str]]:
    """SmartRecruiters: GET api.smartrecruiters.com/v1/companies/{company}/postings
    (öffentlich, no-auth, JSON). Volltext per gedeckeltem Detail-Call (.../postings/{id})."""
    list_url = f"https://api.smartrecruiters.com/v1/companies/{company}/postings?limit=100"
    base = f"https://jobs.smartrecruiters.com/{company}"
    resp = await _guarded_get(client, list_url)
    if resp is None or resp.status_code != 200 or not _within_size_limit(resp):
        return []
    try:
        data = resp.json()
    except Exception as e:  # noqa: BLE001
        logger.info("SmartRecruiters-Liste (%s) Parse-Fehler: %s", company, e)
        return []
    if not isinstance(data, dict):  # bösartiger/defekter Feed: Top-Level-Array/Skalar
        return []

    items: List[Tuple[str, str, str]] = []
    for job in (data.get("content") or []):
        if not isinstance(job, dict):
            continue
        title = job.get("name") if isinstance(job.get("name"), str) else ""
        loc = ""
        if isinstance(job.get("location"), dict):
            loc = job["location"].get("city") or job["location"].get("region") or ""
        raw_id = job.get("id")
        pid = str(raw_id) if _coercible_id(raw_id) else ""
        job_url = _safe_url(f"{base}/{pid}" if pid else "", base)
        summary = _compose_text(title, f"Ort: {loc}" if loc else "")
        if title:
            items.append((summary, job_url, pid))

    async def _detail(c: httpx.AsyncClient, posting_id: str) -> str:
        url = f"https://api.smartrecruiters.com/v1/companies/{company}/postings/{posting_id}"
        r = await _guarded_get(c, url, timeout=DETAIL_REQUEST_TIMEOUT)
        if r is None or r.status_code != 200 or not _within_size_limit(r):
            return ""
        try:
            return _sr_detail_text(r.json())
        except Exception:  # noqa: BLE001
            return ""

    return await _enrich_with_detail(client, items, _detail)


async def extract_bamboohr(client: httpx.AsyncClient, subdomain: str) -> List[Tuple[str, str]]:
    """BambooHR: GET https://{subdomain}.bamboohr.com/careers/list (öffentlich, no-auth,
    JSON). 302 = kein Careers-Mandant; totalCount 0 = Mandant ohne offene Stellen.
    Volltext per gedeckeltem Detail-Call (/careers/{id}/detail)."""
    list_url = f"https://{subdomain}.bamboohr.com/careers/list"
    base = f"https://{subdomain}.bamboohr.com/careers"
    # follow=False: ein 302 bedeutet 'kein BambooHR-Careers-Mandant' und muss SICHTBAR
    # bleiben (nicht gefolgt werden) — sonst feuert dieser Zweig nie.
    resp = await _guarded_get(client, list_url, follow=False,
                              extra_headers={"Accept": "application/json"})
    if resp is None:
        return []
    if getattr(resp, "is_redirect", False):
        logger.info("BambooHR (%s): 302 -> kein Careers-Mandant.", subdomain)
        return []
    if resp.status_code != 200 or not _within_size_limit(resp):
        return []
    try:
        data = resp.json()
    except Exception as e:  # noqa: BLE001
        logger.info("BambooHR-Liste (%s) Parse-Fehler: %s", subdomain, e)
        return []
    if not isinstance(data, dict):  # bösartiger/defekter Feed: Top-Level-Array/Skalar
        return []

    result = data.get("result") if isinstance(data.get("result"), list) else []
    items: List[Tuple[str, str, str]] = []
    for job in result:
        if not isinstance(job, dict):
            continue
        title = job.get("jobOpeningName") if isinstance(job.get("jobOpeningName"), str) else ""
        loc = ""
        if isinstance(job.get("location"), dict):
            loc = job["location"].get("city") or job["location"].get("state") or ""
        raw_id = job.get("id")
        jid = str(raw_id) if _coercible_id(raw_id) else ""
        job_url = _safe_url(f"{base}/{jid}" if jid else "", base)
        summary = _compose_text(title, f"Ort: {loc}" if loc else "")
        if title:
            items.append((summary, job_url, jid))

    async def _detail(c: httpx.AsyncClient, job_id: str) -> str:
        url = f"https://{subdomain}.bamboohr.com/careers/{job_id}/detail"
        r = await _guarded_get(c, url, extra_headers={"Accept": "application/json"},
                               timeout=DETAIL_REQUEST_TIMEOUT)
        if r is None or r.status_code != 200 or not _within_size_limit(r):
            return ""
        try:
            d = r.json()
        except Exception:  # noqa: BLE001
            return ""
        res = d.get("result") if isinstance(d, dict) else None
        if isinstance(res, dict):
            desc = res.get("description") or res.get("jobDescription") or ""
            return desc if isinstance(desc, str) else ""
        return ""

    return await _enrich_with_detail(client, items, _detail)


async def extract_teamtailor(client: httpx.AsyncClient, company: str) -> List[Tuple[str, str]]:
    """Teamtailor: GET https://{company}.teamtailor.com/jobs.rss (öffentlicher RSS,
    no-auth), XXE-sicher geparst. Reicht der RSS-Inhalt nicht, wird je Job die
    Detailseite gedeckelt per JSON-LD angereichert."""
    if _safe_xml_fromstring is None:
        logger.info("Teamtailor-Extraktor (%s): defusedxml fehlt -> übersprungen.", company)
        return []
    rss_url = f"https://{company}.teamtailor.com/jobs.rss"
    base = f"https://{company}.teamtailor.com/jobs"
    resp = await _guarded_get(client, rss_url)
    if resp is None or resp.status_code != 200 or not _within_size_limit(resp):
        return []
    try:
        root = _safe_xml_fromstring(resp.text.strip())
    except Exception as e:  # noqa: BLE001
        logger.info("Teamtailor-RSS (%s) Parse-Fehler: %s", company, e)
        return []

    items: List[Tuple[str, str, str]] = []
    for item in root.iter():
        if not item.tag.lower().endswith("item"):
            continue
        title = link = desc = ""
        for child in item:
            tag = child.tag.lower()
            if tag.endswith("title"):
                title = (child.text or "").strip()
            elif tag.endswith("link"):
                link = (child.text or "").strip()
            elif tag.endswith("description"):
                desc = (child.text or "").strip()
        # Der RSS-<link> ist mandanten-kontrolliert (Teamtailor ist multi-tenant).
        # Nur auf den erwarteten Teamtailor-Host eingegrenzte http(s)-Links werden als
        # Bewerbungs-URL ausgeliefert UND als Detail-Fetch-Ziel genutzt; sonst Fallback
        # auf die Job-Listenseite und keine Detail-Anreicherung.
        safe_link = link if _is_safe_ats_link(link, "teamtailor.com") else ""
        job_url = _safe_url(safe_link, base)
        summary = _compose_text(title, desc)
        if title:
            items.append((summary, job_url, safe_link))

    async def _detail(c: httpx.AsyncClient, job_link: str) -> str:
        if not isinstance(job_link, str) or not job_link:
            return ""
        r = await _guarded_get(c, job_link, timeout=DETAIL_REQUEST_TIMEOUT)
        if r is None or r.status_code != 200 or not _within_size_limit(r):
            return ""
        try:
            from dom_segmenter import DOMSegmenter
            jobs = DOMSegmenter._extract_json_ld_jobs(r.text, job_link)
        except Exception:  # noqa: BLE001
            return ""
        return jobs[0][0] if jobs else ""

    return await _enrich_with_detail(client, items, _detail)


_EXTRACTORS = {
    PERSONIO: extract_personio,
    GREENHOUSE: extract_greenhouse,
    LEVER: extract_lever,
    RECRUITEE: extract_recruitee,
    ASHBY: extract_ashby,
    WORKABLE: extract_workable,
    SMARTRECRUITERS: extract_smartrecruiters,
    BAMBOOHR: extract_bamboohr,
    TEAMTAILOR: extract_teamtailor,
}


async def run_extractor(detection: ATSDetection, client: httpx.AsyncClient) -> List[Tuple[str, str]]:
    """Ruft den zur Erkennung passenden No-Auth-Extraktor auf."""
    if not detection.found:
        return []
    fn = _EXTRACTORS.get(detection.provider)
    if fn is None:
        return []
    return await fn(client, detection.identifier)


# --------------------------------------------------------------------------- #
# 3 + 4. ÖFFENTLICHE SEAM  (verify=True für ATS) + FALLBACK-Signal
# --------------------------------------------------------------------------- #

async def extract_jobs(
    url_or_domain: str,
    client: Optional[httpx.AsyncClient] = None,
) -> Tuple[List[Tuple[str, str]], ATSDetection]:
    """
    Detection-first-Einstieg für eine aufgelöste Firmen-Domain/URL.

    Gibt (jobs, detection) zurück:
      - jobs: [(job_text, job_url)] aus dem strukturierten ATS-Extraktor ODER aus
        __NEXT_DATA__/JSON-LD des bereits geladenen Probe-HTMLs. Leer = Aufrufer soll
        auf den generischen career_crawler+dom_segmenter-Pfad zurückfallen.
      - detection: Erkennungsergebnis (für Logging / Fallback-Entscheidung).

    SICHERHEIT: nutzt verify=True (eigener Client, falls keiner übergeben wird) und
    re-validiert Redirect-Ziele gegen den Egress-Guard (SSRF, Finding 3).
    """
    owns_client = client is None
    if owns_client:
        client = make_guarded_client()
    try:
        detection = await detect(url_or_domain, client)

        if detection.found:
            jobs = await run_extractor(detection, client)
            if jobs:
                logger.info(
                    "ATS '%s' (%s, via=%s) lieferte %d Stellen für %s.",
                    detection.provider, detection.identifier, detection.via,
                    len(jobs), url_or_domain,
                )
                return jobs, detection

        # Strukturierter Miss -> Fallback aus dem bereits geladenen Probe-HTML
        # (KEIN zweiter Netzaufruf). __NEXT_DATA__ / JSON-LD ohne JS-Rendering.
        if detection.html:
            try:
                from dom_segmenter import DOMSegmenter
                base = _base_url(url_or_domain)
                next_jobs = DOMSegmenter._extract_next_data_jobs(detection.html, base)
                if next_jobs:
                    return next_jobs, detection
                jsonld_jobs = DOMSegmenter._extract_json_ld_jobs(detection.html, base)
                if jsonld_jobs:
                    return jsonld_jobs, detection
            except Exception as e:  # noqa: BLE001
                logger.info("Fallback-Parse (__NEXT_DATA__/JSON-LD) fehlgeschlagen: %s", e)

        # Nichts strukturiert gefunden -> Aufrufer nimmt die generische DOM-Heuristik.
        return [], detection
    finally:
        if owns_client:
            await client.aclose()


# --------------------------------------------------------------------------- #
# BASELINE-UTILITY (plan Verification)
# --------------------------------------------------------------------------- #

async def compare_yield(
    company_urls: List[str],
    crawl_fn=None,
    segment_fn=None,
) -> Dict[str, Dict[str, int]]:
    """
    Dokumentierte Baseline-Utility: vergleicht für eine FESTE Liste von Firmen-URLs
    den Ertrag des ATS-Extraktors gegen die generische DOM-Heuristik und meldet Zähler.

    Rückgabe pro URL: {"ats": <n>, "generic": <n>, "provider": <name|"">}
    plus ein "_total"-Eintrag mit aggregierten Zählern (Firmen mit >=1 Stelle je Pfad).

    crawl_fn / segment_fn sind injizierbar, damit Unit-Tests OHNE Live-Netz laufen
    (Default: echtes CareerCrawler.crawl_site + DOMSegmenter.segment_html).
    """
    if crawl_fn is None:
        from career_crawler import CareerCrawler
        crawl_fn = CareerCrawler.crawl_site
    if segment_fn is None:
        from dom_segmenter import DOMSegmenter
        segment_fn = DOMSegmenter.segment_html

    report: Dict[str, Dict[str, int]] = {}
    ats_hits = 0
    generic_hits = 0

    for url in company_urls:
        # ATS-Pfad
        try:
            ats_jobs, det = await extract_jobs(url)
        except Exception:
            ats_jobs, det = [], ATSDetection()
        ats_n = len(ats_jobs)

        # Generischer DOM-Pfad
        generic_n = 0
        try:
            pages = await crawl_fn(url)
            for page_url, html in (pages or {}).items():
                generic_n += len(segment_fn(html, page_url))
        except Exception:
            generic_n = 0

        report[url] = {
            "ats": ats_n,
            "generic": generic_n,
            "provider": det.provider or "",
        }
        if ats_n > 0:
            ats_hits += 1
        if generic_n > 0:
            generic_hits += 1

    report["_total"] = {
        "companies": len(company_urls),
        "ats_companies_with_jobs": ats_hits,
        "generic_companies_with_jobs": generic_hits,
    }
    return report
