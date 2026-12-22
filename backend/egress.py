"""
egress.py: der einzige Weg ins Netz für Adressen, die von außen kommen.

Firmen-Domains und Links aus Stellen-Feeds sind fremde Eingaben. Drei Schichten
verhindern, dass sie auf interne Dienste oder Cloud-Metadaten zeigen (SSRF):

  1. is_safe_public_url: Schema und alle aufgelösten IPs prüfen, bevor etwas rausgeht
  2. _guard_redirect_hook und guarded_get: jedes Umleitungsziel genauso prüfen
  3. GuardedTransport: nur auf eine bereits geprüfte IP verbinden (DNS-Rebinding)

Im Zweifel wird abgelehnt.
"""
import asyncio
import ipaddress
import json
import logging
import socket
from collections.abc import Iterable, Mapping
from typing import Any
from urllib.parse import urljoin, urlparse

import httpcore
import httpx

logger = logging.getLogger(__name__)

REQUEST_TIMEOUT = 8
# Obergrenze für fremde Antworten. Der Download bricht dort ab, eine überlange
# Antwort liegt also nie vollständig im Speicher.
MAX_BODY_BYTES = 5_000_000
USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/115.0.0.0 Safari/537.36"
)


# --------------------------------------------------------------------------- #
# SSRF-EGRESS-GUARD (Finding 3)
#
# Die serverseitige Fetch-Fläche (Startseiten-Abruf, Extraktoren, career_crawler)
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
def _resolve_host_ips(host: str) -> list[str]:
    """Löst einen Host via DNS auf alle IPs auf (synchron). Wirft bei Fehler."""
    infos = socket.getaddrinfo(host, None)
    return [str(info[4][0]) for info in infos]


def _embedded_ipv4(ip: ipaddress.IPv4Address | ipaddress.IPv6Address) -> ipaddress.IPv4Address | None:
    """Gibt das in einer IPv6-Übergangsadresse eingebettete IPv4 zurück, sonst None.

    Deckt die Formen ab, die ein privates/Metadaten-IPv4 hinter einer scheinbar
    globalen IPv6 verstecken: IPv4-mapped (::ffff:a.b.c.d), 6to4 (2002::/16),
    NAT64 (64:ff9b::/96) und Teredo (2001:0::/32, Client-IPv4 XOR-verschleiert).
    Das ipaddress-Modul lehnt manche dieser Bereiche pauschal ab, andere gelten je nach
    Python-Version als global. Entscheidend ist deshalb immer das eingebettete Ziel."""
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
    # klassifiziert wird, sonst rutscht z.B. 2002:a9fe:a9fe:: (6to4 von 169.254.169.254)
    # oder ::ffff:127.0.0.1 als „öffentlich" durch (CVE-Klasse DNS-Rebinding/SSRF).
    embedded = _embedded_ipv4(ip)
    if embedded is not None:
        ip = embedded
    if (ip.is_loopback or ip.is_private or ip.is_link_local
            or ip.is_reserved or ip.is_multicast or ip.is_unspecified):
        return False
    # is_private deckt IPv6-ULA (fc00::/7) ab; link_local deckt fe80::/10 und
    # 169.254.0.0/16 (inkl. Cloud-Metadaten 169.254.169.254) ab.
    return ip.is_global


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
    except ValueError:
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
    except Exception as e:  # noqa: BLE001 (jeder Fehler bei der Auflösung heißt ablehnen)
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
# auf, ein Angreifer mit kurzer TTL kann zwischen Check und Connect auf eine interne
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

    def __init__(self, wrapped: httpcore.AsyncNetworkBackend) -> None:
        self._wrapped = wrapped

    async def connect_tcp(self, host: str, port: int, timeout: float | None = None,
                          local_address: str | None = None,
                          socket_options: Iterable[Any] | None = None) -> httpcore.AsyncNetworkStream:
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
        except Exception as e:
            raise httpcore.ConnectError(f"Egress-Guard: Auflösung von {host} fehlgeschlagen: {e}") from e
        if not ips or any(not _ip_is_public(ip) for ip in ips):
            raise httpcore.ConnectError(
                f"Egress-Guard: {host} -> leere oder nicht-öffentliche Auflösung blockiert.")
        last_exc: Exception | None = None
        for ip in ips:
            try:
                return await self._wrapped.connect_tcp(
                    ip, port, timeout=timeout, local_address=local_address,
                    socket_options=socket_options)
            except (OSError, httpcore.ConnectError, httpcore.ConnectTimeout) as e:
                last_exc = e  # nächste geprüfte IP versuchen
        raise last_exc or httpcore.ConnectError(f"Egress-Guard: kein Connect für {host}.")

    async def connect_unix_socket(self, *args: Any, **kwargs: Any) -> httpcore.AsyncNetworkStream:
        # Unix-Sockets sind kein Netz-Egress-Ziel -> unverändert weiterreichen.
        return await self._wrapped.connect_unix_socket(*args, **kwargs)

    async def sleep(self, seconds: float) -> None:
        await self._wrapped.sleep(seconds)


class GuardedTransport(httpx.AsyncHTTPTransport):
    """httpx-Transport mit DNS-Rebinding-/SSRF-Schutz: ersetzt den Netzwerk-Backend
    durch _GuardedBackend (Resolve-Validate-Pin). SNI/Cert/Host bleiben unverändert."""

    def __init__(self, **kwargs: Any) -> None:
        super().__init__(**kwargs)
        # Privates httpcore-Attribut, daher die Versionsgrenzen in requirements.txt.
        # Benennt ein Update es um, scheitert schon dieser Zugriff laut, statt still
        # ohne Schutz weiterzulaufen.
        pool: Any = self._pool
        pool._network_backend = _GuardedBackend(pool._network_backend)


def make_guarded_client(*, verify: bool = True, limits: httpx.Limits | None = None,
                        timeout: float = REQUEST_TIMEOUT) -> httpx.AsyncClient:
    """Erzeugt den Client für alle Abrufe fremder Adressen.

    ``verify=False`` ist nur für Firmenseiten mit kaputtem Zertifikat gedacht. Es
    schaltet die Zertifikatsprüfung ab, nicht den SSRF-Schutz.
    """
    transport = GuardedTransport(verify=verify, **({"limits": limits} if limits else {}))
    return httpx.AsyncClient(
        transport=transport,
        follow_redirects=True,
        timeout=timeout,
        event_hooks={"response": [_guard_redirect_hook]},
    )


class BufferedResponse:
    """Vollständig gelesene, größenbegrenzte Antwort, unabhängig von der Verbindung."""
    __slots__ = ("status_code", "headers", "content")

    def __init__(self, status_code: int, headers: Mapping[str, str], content: bytes) -> None:
        self.status_code = status_code
        self.headers = headers
        self.content = content

    @property
    def text(self) -> str:
        return self.content.decode("utf-8", "replace")

    def json(self) -> Any:
        return json.loads(self.content)  # aus Bytes: erkennt BOM und UTF-16 selbst


async def guarded_get(client: httpx.AsyncClient, url: str, *,
                      follow: bool = True, max_redirects: int = 3,
                      extra_headers: dict[str, str] | None = None,
                      timeout: float = REQUEST_TIMEOUT) -> BufferedResponse | None:
    """GET mit SSRF-Prüfung und Größenlimit, egal wie der Client eingestellt ist.

    Umleitungen werden von Hand verfolgt, damit jedes Ziel vor dem Abruf geprüft
    wird. ``follow=False`` liefert die Umleitung selbst zurück. None heißt: blockiert,
    zu groß, zu viele Umleitungen oder Netzfehler.
    """
    headers = {"User-Agent": USER_AGENT, **(extra_headers or {})}
    current = url
    for _ in range(max_redirects + 1):
        if not is_safe_public_url(current):
            logger.warning("Egress-Guard: %s blockiert (SSRF).", current)
            return None
        try:
            async with client.stream("GET", current, headers=headers,
                                     follow_redirects=False, timeout=timeout) as resp:
                if follow and resp.status_code in (301, 302, 303, 307, 308):
                    location = resp.headers.get("location")
                    if location:
                        current = urljoin(current, location)
                        continue
                    return BufferedResponse(resp.status_code, resp.headers, b"")
                body = bytearray()
                async for chunk in resp.aiter_bytes():
                    body += chunk
                    if len(body) > MAX_BODY_BYTES:
                        logger.warning("Antwort von %s über %d Bytes, abgebrochen.", current, MAX_BODY_BYTES)
                        return None
                return BufferedResponse(resp.status_code, resp.headers, bytes(body))
        except Exception as e:  # noqa: BLE001 (eine kaputte Firmenseite darf den Suchlauf nicht beenden)
            logger.info("Abruf von %s fehlgeschlagen: %s", current, e)
            return None
    logger.info("Abruf von %s: zu viele Umleitungen.", url)
    return None
