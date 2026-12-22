"""Prüfung fremder URLs auf http/https (gespeicherte XSS).

Job-Links und Firmen-Websites kommen aus Quellen, die wir nicht kontrollieren
(JSON-LD und __NEXT_DATA__ gecrawlter Karriereseiten, Job-Portale, OSM). Das
Frontend öffnet sie per window.open bzw. als href. Eine URL wie
``javascript:alert(document.cookie)`` würde dort im Kontext des Dashboards
ausgeführt. Deshalb gilt überall: nur http/https mit Host, alles andere fällt weg.
"""
from urllib.parse import urljoin, urlparse

ERLAUBTE_SCHEMATA = ("http", "https")


def is_safe_http_url(url: object) -> bool:
    """True nur für einen String mit Schema http/https, Host und gültigem Port."""
    if not isinstance(url, str):
        return False
    # Steuerzeichen und Leerraum: Browser ignorieren sie beim Schema-Lesen
    # ("java\tscript:"), urlparse nicht. Wer sie enthält, fliegt raus.
    if any(ord(ch) < 33 or ord(ch) == 127 for ch in url):
        return False
    try:
        parsed = urlparse(url)
        _ = parsed.port  # wirft ValueError bei Port außerhalb 0..65535
    except ValueError:
        return False
    return parsed.scheme.lower() in ERLAUBTE_SCHEMATA and bool(parsed.hostname)


def _wie_browser(url: str) -> str:
    """Bereinigt wie der URL-Parser des Browsers: Rand-Leerraum weg, Tab/CR/LF
    überall weg, Leerzeichen in der Mitte prozent-kodiert. So bleiben echte Links
    wie ".../stelle Koch (m/w/d)" erhalten, statt verworfen zu werden."""
    url = url.strip()
    for ch in "\t\r\n":
        url = url.replace(ch, "")
    return url.replace(" ", "%20")


def safe_http_url(cand: object, base_url: str = "") -> str:
    """Gibt eine sichere absolute http(s)-URL zurück oder "".

    Referenzen ohne Schema ("/jobs/1", "jobs/1", "?id=5", "//host/x", ein slug)
    werden gegen ``base_url`` aufgelöst, wenn die eine sichere URL ist. Eine
    Referenz mit Schema (auch "javascript:") lässt urljoin unverändert, sie
    fällt danach an der Prüfung durch.
    """
    if not isinstance(cand, str):
        return ""
    cand = _wie_browser(cand)
    if not cand:
        return ""
    try:
        hat_schema = bool(urlparse(cand).scheme)
    except ValueError:
        return ""
    if not hat_schema and is_safe_http_url(base_url):
        cand = urljoin(base_url, cand)
    return cand if is_safe_http_url(cand) else ""
