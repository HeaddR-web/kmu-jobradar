"""Bewertung und Deduplizierung von Stellenanzeigen, rein lokal und regelbasiert.

Jede Bewertung ist nachvollziehbar: Skills, Suchrichtung, Arbeitsmodell und Ort
ergeben zusammen den Fit-Score, eine Funktion je Regel.
"""
import re
from collections import defaultdict
from collections.abc import Iterable
from urllib.parse import urlparse

import numpy as np
from pydantic import BaseModel, Field
from sklearn.feature_extraction.text import TfidfVectorizer
from sklearn.metrics.pairwise import cosine_similarity as _sklearn_cosine

from job_title import NO_TITLE, title_from_text
from url_safety import safe_http_url

# Firmenname für Stellen, deren Quelle keinen Arbeitgeber nennt
UNKNOWN_EMPLOYER = "Unbekannt"


# Bekannte Aggregator-/Pay-to-play-Portale: als Quelle ausgeschlossen.
# Diese Hosts werden im Dedup abgewertet UND vom BundesagenturClient genutzt, um
# BA-Jobs zu erkennen, deren ``externeURL`` auf einen Aggregator zeigt (dann wird
# auf die arbeitsagentur.de-Detailseite zurückgefallen). ``arbeitsagentur.de``
# gehört BEWUSST nicht hierher, es ist das BA-Fallback-Ziel, kein Aggregator.
AGGREGATOR_HOSTS = (
    "adzuna.de", "adzuna.com", "indeed.com", "stepstone.de",
    "monster.de", "xing.com", "arbeitnow.com",
)


def is_aggregator_url(url: str) -> bool:
    """True, wenn ``url`` auf einen bekannten Aggregator-Host zeigt."""
    if not url or not isinstance(url, str):
        return False
    try:
        host = urlparse(url).netloc.lower()
    except ValueError:
        return False
    return any(h in host for h in AGGREGATOR_HOSTS)


# Vertrauenswürdige, direkte Arbeitgeber-/ATS-Hosts: NUR diese ``externeURL``-Links
# werden dem Nutzer direkt gezeigt. Hintergrund: BA-``externeURL`` zeigt häufig auf
# kleine, volatile Job-Portale (z.B. online-stellenmarkt.net), die 404en oder
# umziehen, ein hoch gerankter Job mit totem Link darf nicht passieren. Eine
# ALLOWLIST scheitert sicher: ist ein Host unbekannt, fällt der Link auf die stabile
# arbeitsagentur.de-Detailseite zurück (200), statt einen 404 zu riskieren. Diese
# Liste bei Bedarf um weitere bekannte ATS erweitern.
TRUSTED_ATS_HOSTS = (
    "personio.de", "personio.com", "jobs.personio.de",
    "myworkdayjobs.com", "softgarden.io", "softgarden.de",
    "smartrecruiters.com", "greenhouse.io", "lever.co", "ashbyhq.com",
    "recruitee.com", "successfactors.eu", "successfactors.com",
    "concludis.de", "d-vinci.de", "rexx-systems.com", "guidecom.de",
    "join.com", "talention.com", "prescreen.io", "umantis.com", "workwise.io",
    "teamtailor.com", "bamboohr.com",
)


def is_trusted_ats_url(url: str) -> bool:
    """True, wenn ``url`` auf einen bekannten, direkten Arbeitgeber-/ATS-Host zeigt.

    Nur dann wird die ``externeURL`` eines BA-Treffers direkt verlinkt; sonst wird
    auf die verlässliche arbeitsagentur.de-Detailseite zurückgefallen (siehe
    ``BundesagenturClient._parse_stellenangebot``). Allowlist statt Blocklist, damit
    unbekannte/volatile Job-Portale per Default NICHT verlinkt werden (fail-safe)."""
    if not url or not isinstance(url, str):
        return False
    try:
        host = urlparse(url).netloc.lower()
    except ValueError:
        return False
    # Exakter bzw. Suffix-Host-Match (KEIN Substring-Containment): sonst gälte ein
    # gefälschter Host wie ``teamtailor.com.evil.example`` als vertrauenswürdig und ein
    # bösartiger BA-``externeURL`` würde direkt ausgeliefert statt auf arbeitsagentur.de
    # zurückzufallen.
    host = host.split("@")[-1].split(":")[0]  # Userinfo/Port abschneiden
    return any(host == h or host.endswith("." + h) for h in TRUSTED_ATS_HOSTS)


# --- Zeitarbeit-/Personaldienstleister-Erkennung ---------------------
# Drei Signale: (1) generische Namensmuster, wortgenau/suffix-verankert (KEIN bares
# „arbeit"/„personal" → keine False-Positives auf „Arbeiterwohlfahrt"/„… Personal AG");
# (2) explizite Marken der größten deutschen Personaldienstleister (das generische
# Muster verfehlt Randstad/Hays/Manpower etc.); (3) typische Vermittler-Phrasen im
# Anzeigentext. Treffer werden getaggt + im Ranking abgewertet, NIE gelöscht.
_STAFFING_NAME_RE = re.compile(
    r"zeitarbeit|leiharbeit|zeitpersonal|personaldienst|personalservice"
    r"|personalvermittl|arbeitsvermittl|\barbeit\s+(gmbh|ag|kg|mbh|se)\b",
    re.IGNORECASE,
)
_STAFFING_BRANDS = (
    "randstad", "hays", "adecco", "manpower", "gulp", "orizon", "piening",
    "persona service", "tempton", "timepartner", "trenkwalder", "akkodis",
    "expertum", "dekra arbeit", "i.k. hofmann", "ik hofmann", "zag personal",
    "amadeus fire", "brunel", "ferchau",
)
_STAFFING_TEXT_RE = re.compile(
    r"arbeitnehmer[üu]berlassung|f[üu]r unseren kunden"
    r"|im auftrag unseres mandanten|im kundenauftrag|personaldienstleister",
    re.IGNORECASE,
)


def is_staffing_agency(name: str, raw_text: str = "") -> bool:
    """True, wenn Arbeitgebername oder Anzeigentext auf einen Personaldienstleister/
    Zeitarbeit hindeuten. Read-time-fähig (von scheduler-Persistenz UND main.get_jobs
    genutzt), damit kein Schreibpfad das Flag verlieren kann."""
    n = (name or "").lower()
    if name and _STAFFING_NAME_RE.search(name):
        return True
    if any(b in n for b in _STAFFING_BRANDS):
        return True
    if raw_text and _STAFFING_TEXT_RE.search(raw_text):
        return True
    return False


def parse_locations(location_str: str) -> list[str]:
    """
    Parses a string of locations separated by common delimiters into a list of cleaned city names.
    e.g., "München und Nürnberg" -> ["München", "Nürnberg"]
    e.g., "München, Nürnberg; Berlin" -> ["München", "Nürnberg", "Berlin"]
    """
    if not location_str:
        return []
    # Replace " und ", " and ", " oder ", " or " with a comma (case-insensitive, word boundaries)
    s = re.sub(r'\b(und|and|oder|or)\b', ',', location_str, flags=re.IGNORECASE)
    # Split by comma, semicolon, slash, vertical bar
    parts = re.split(r'[,;/|]+', s)
    return [p.strip() for p in parts if p.strip()]


class JobFitEvaluation(BaseModel):
    title: str = Field(default="Stellenausschreibung", description="Der exakte, bereinigte und professionelle Titel der Stelle (z.B. 'Python Software Entwickler').")
    fit_score: int = Field(description="Gesamter Fit-Score der Stelle von 0 bis 100.")
    pros: list[str] = Field(default_factory=list, description="Positive Aspekte und Übereinstimmungen.")
    cons: list[str] = Field(default_factory=list, description="Fehlende Qualifikationen oder Nachteile.")
    red_flags: list[str] = Field(default_factory=list, description="Potenzielle Warnsignale in der Ausschreibung.")
    cv_adjustments: list[str] = Field(default_factory=list, description="Empfohlene Keywords oder Ergänzungen für den Lebenslauf.")


class JobThesaurus:
    # Bidirektionale Mapping-Tabellen für Gruppen
    SYNONYM_GROUPS: list[set] = [
        # IT & Development
        {"developer", "entwickler", "engineer", "ingenieur", "programmierer", "coder", "programmer", "entwicklung"},
        {"architect", "architekt"},
        {"sysadmin", "systemadministrator", "administrator", "admin", "netzwerkadministrator"},
        {"devops", "sre", "reliability", "cloud"},
        {"data", "daten", "analytics", "scientist", "analyst", "engineer"},

        # Consulting & Beratung
        {"consultant", "berater", "consulting", "beratung", "advisor"},
        {"analyst", "business analyst", "data analyst", "datenanalyst",
         "it business analyst", "systemanalytiker", "fachanalyst", "prozessanalyst",
         "requirements", "requirements engineer", "anforderungsanalyse",
         "anforderungsmanagement", "anforderungsmanager", "prozess", "process",
         "business intelligence", "business intelligence analyst", "bi analyst",
         "wirtschaftsinformatiker", "data scientist", "reporting"},
        {"scrum", "agile", "coach", "product owner"},

        # Finance
        {"controller", "controlling", "finanzcontroller"},
        {"accountant", "buchhalter", "accounting", "buchhaltung", "bookkeeper"},
        {"auditor", "wirtschaftsprüfer", "prüfung"},
        {"tax", "steuer", "steuerberater"},

        # Marketing & Sales
        {"sales", "vertrieb", "verkäufer", "account manager", "key account"},
        {"marketing", "marketer", "growth"},
        {"bizdev", "business development", "geschaeftsentwicklung"},
        {"seo", "sea", "performance marketing"},
        {"pr", "public relations", "content", "copywriter", "texter"},

        # HR
        {"recruiter", "recruiting", "talent", "headhunter", "sourcer", "sourcing"},
        {"hr", "human resources", "personal", "personalreferent", "hrbp", "business partner"},

        # Assistenz & Office Management
        {"assistenz", "assistent", "assistentin", "teamassistenz", "officemanager",
         "office manager", "büromanager", "sekretär", "sekretärin", "sekretariat",
         "chefsekretär", "vorstandsassistenz", "geschäftsführungsassistenz",
         "sachbearbeiter", "sachbearbeiterin", "koordination", "office management",
         "verwaltungsassistenz", "projektassistenz"},

        # Kaufleute & Handel (KldB 2010: 6xxx)
        {"kaufmann", "kauffrau", "kaufleute", "einzelhandelskaufmann", "einzelhandel",
         "großhandelskaufmann", "großhandel", "industriekaufmann", "industriekauffrau",
         "speditionskaufmann", "handelsfachwirt", "verkäufer", "kassierer"},

        # Logistik & Supply Chain
        {"logistik", "logistiker", "lagerlogistik", "lagerfachkraft", "lagerist",
         "lagerleiter", "supply chain", "spedition", "transport", "fuhrpark",
         "disposition", "kommissionierung", "versand", "wareneingang"},

        # Pflege & Gesundheit (KldB 2010: 8xxx)
        {"pflege", "pflegefachkraft", "pflegekraft", "pflegehelfer", "altenpfleger",
         "altenpflegerin", "krankenpfleger", "krankenschwester", "gesundheits",
         "pflegeassistent", "pflegedienstleitung", "stationsleitung"},

        # Elektrotechnik & Elektronik (KldB 2010: 2xxx)
        {"elektrotechniker", "elektriker", "elektroniker", "elektroingenieur",
         "elektrotechnik", "elektroinstallateur", "elektromonteur", "betriebselektriker",
         "schaltschrankbauer", "steuerungstechnik", "energietechnik"},

        # Mechatronik & Automatisierung
        {"mechatroniker", "mechatronik", "automationstechniker", "automatisierung",
         "roboter", "robotik", "sps", "siemens", "industrieautomation",
         "produktionstechniker", "fertigungstechnik", "anlagenmechaniker"},

        # Verwaltung & öffentlicher Dienst
        {"verwaltung", "verwaltungsfachkraft", "verwaltungsangestellte", "amtsleiter",
         "behörde", "öffentlicher dienst", "beamter", "beamtin", "kommunal",
         "stadtverwaltung", "kreisverwaltung", "bürokaufmann", "bürokauffrau"},

        # Luftfahrt & Kabinenpersonal
        {"stewardess", "steward", "flugbegleiter", "flugbegleiterin", "cabin crew", "flight attendant"},
    ]

    @classmethod
    def get_synonyms(cls, term: str) -> set:
        """
        Gibt eine Menge von Synonymen für einen gegebenen Begriff zurück.
        Berücksichtigt sowohl den exakten Begriff als auch seine Teilwörter.
        """
        term_lower = term.lower().strip()
        synonyms = {term_lower}

        # Analysiere auch Einzelwörter
        words = [w for w in re.split(r'\W+', term_lower) if w and len(w) > 2]

        for group in cls.SYNONYM_GROUPS:
            if term_lower in group or any(w in group for w in words):
                synonyms.update(group)

        return synonyms


# --- Bewertung: Wortlisten und Regeln ------------------------------------------

# Kürzel, die als Teil anderer Wörter ständig vorkommen: „pr“ in „Projekt“, „erp“ in
# „Verpackung“, „sea“ in „Research“. Sie zählen nur als ganzes Wort.
_WHOLE_WORDS = frozenset({"it", "pr", "sea", "erp"})


def _mentions(text: str, keyword: str) -> bool:
    """True, wenn ``keyword`` in ``text`` vorkommt (beides klein geschrieben)."""
    if keyword in _WHOLE_WORDS:
        return re.search(rf"\b{keyword}\b", text) is not None
    return keyword in text


def _mentions_any(text: str, keywords: Iterable[str]) -> bool:
    return any(_mentions(text, kw) for kw in keywords)


# Woran eine Suchrichtung in der Zielrolle erkannt wird. Die Reihenfolge entscheidet,
# wenn eine Rolle zu mehreren Richtungen passt („IT Consultant“ zählt als IT).
_DIRECTION_ROLES: dict[str, tuple[str, ...]] = {
    "it": ("it", "software", "developer", "programm", "tech"),
    "consulting": ("beratung", "consulting", "berater", "strategy"),
    "finance": ("finanz", "finance", "buchhalt", "controlling"),
    "marketing": ("marketing", "vertrieb", "sales", "pr"),
    "aviation": ("flugbegleiter", "steward", "cabin crew", "flight attendant", "luftfahrt", "airline"),
}

# Nennt die Anzeige keines dieser Wörter, passt sie nicht zur Richtung: (Wörter, Faktor, Deckel).
# Der Luftfahrt-Filter trennt zum Beispiel Flugbegleiter von „Kitchen Steward“.
_DIRECTION_FILTERS: dict[str, tuple[tuple[str, ...], float, int]] = {
    "it": (("software", "entwickler", "developer", "development", "it", "code", "dev", "tech", "system"), 0.25, 25),
    "aviation": (("flugbegleiter", "stewardess", "cabin crew", "flight attendant", "kabine", "flughafen",
                  "airline", "borddienst", "aviation", "luftfahrt"), 0.2, 20),
}

_ANALYSIS_ROLES = ("analyst", "analyse", "analytic", "business intelligence", "requirements", "anforderung")
_ANALYSIS_TITLES = ("analyst", "analyse", "analytic", "intelligence", "requirements", "anforderung",
                    "consultant", "berater")
_ENGINEERING_TITLES = ("entwickler", "developer", "ingenieur", "engineer", "konstrukteur", "konstruktion",
                       "programmier", "projektplan", "fertigungs", "produktionsplan")
_REMOTE_JOB_WORDS = ("remote", "homeoffice", "home office", "bundesweit", "deutschlandweit")
_UMLAUTS = str.maketrans({"ä": "ae", "ö": "oe", "ü": "ue", "Ä": "ae", "Ö": "oe", "Ü": "ue", "ß": "ss"})


def _first_line(text: str) -> str:
    return text.split("\n", 1)[0]


def _first_direction(target_roles: list[str], candidates: Iterable[str]) -> str | None:
    """Erste Richtung aus ``candidates``, die zu einer der Zielrollen passt, sonst ``None``."""
    for direction in candidates:
        if any(_mentions_any(role, _DIRECTION_ROLES[direction]) for role in target_roles):
            return direction
    return None


def _remote_points(job: str, user_profile: dict, target_roles: list[str]) -> int:
    """Punkte fürs Arbeitsmodell. Wer nicht remote sucht, bekommt immer 15."""
    wants_remote = (
        any("remote" in role or "home" in role for role in target_roles)
        or user_profile.get("work_model") == "remote"
        or any("remote" in loc.lower() for loc in user_profile.get("locations", []))
    )
    if not wants_remote:
        return 15
    if _mentions_any(job, ("homeoffice", "remote", "home-office")):
        return 20
    if _mentions_any(job, ("hybrid", "flexibel")):
        return 12
    return 0


def _profile_cities(locations: object) -> list[str]:
    """Wunschorte klein geschrieben, aus Freitext oder Liste."""
    entries = [locations] if isinstance(locations, str) else locations if isinstance(locations, list) else []
    return [city.lower() for entry in entries if isinstance(entry, str) for city in parse_locations(entry)]


def _is_elsewhere(job: str, locations: object) -> bool:
    """True, wenn die Anzeige eine andere bekannte Stadt nennt, aber keinen Wunschort."""
    from job_portals import BundesagenturClient  # erst hier: job_portals importiert dieses Modul

    cities = _profile_cities(locations)
    if not cities or _mentions_any(job, _REMOTE_JOB_WORDS):
        return False
    normalized_job = job.translate(_UMLAUTS)
    normalized_cities = [city.translate(_UMLAUTS) for city in cities]
    if any(city in job for city in cities) or any(city in normalized_job for city in normalized_cities):
        return False
    others = set(BundesagenturClient.CITY_TO_PLZ) - set(cities) - set(normalized_cities)
    return any(re.search(rf"\b{re.escape(city)}\b", normalized_job) for city in others)


def _is_other_job_family(title: str, target_roles: list[str]) -> bool:
    """Gesucht ist Analyse, die Stelle ist Entwicklung, Konstruktion oder Fertigung.

    „Requirements Engineer“ und Ähnliches bleibt verschont, weil der Titel selbst
    einen Analyse-Bezug hat.
    """
    return (
        any(_mentions_any(role, _ANALYSIS_ROLES) for role in target_roles)
        and _mentions_any(title, _ENGINEERING_TITLES)
        and not _mentions_any(title, _ANALYSIS_TITLES)
    )


def _find_red_flags(job: str) -> list[str]:
    flags = []
    if _mentions_any(job, ("belastbarkeit", "stressresistent")):
        flags.append("Hinweis auf potenziell hohe Arbeitsbelastung ('Belastbarkeit' gefordert).")
    if "familienunternehmen" in job and "flache hierarchie" in job:
        flags.append("Flache Hierarchien in Familienunternehmen bedeuten oft fehlende Aufstiegschancen.")
    return flags


# --- Deduplizierung -----------------------------------------------------------

_TRACKING_PARAMS = frozenset({"utm_source", "utm_medium", "utm_campaign", "ref", "clickid", "gclid"})
_GENDER_MARKER = re.compile(r"\([mwdgfnx/ ]+\)", re.IGNORECASE)
_LEGAL_FORM = re.compile(r"\b(gmbh|ag|kg|co|inc|ltd|mbh|se|ev|plc)\b")
_NOT_ALNUM = re.compile(r"[^a-z0-9äöü]")


def _title_key(title: str | None) -> str:
    """Titel ohne „(m/w/d)“ und Satzzeichen, damit „(w/m/d)“ als derselbe Titel gilt."""
    return _NOT_ALNUM.sub("", _GENDER_MARKER.sub("", (title or "").lower()))[:30]


def _company_key(name: str) -> str:
    return _NOT_ALNUM.sub("", _LEGAL_FORM.sub("", name.lower()))[:25]


def _url_specificity(url: str) -> int:
    """Wie wahrscheinlich ``url`` direkt auf die einzelne Stelle zeigt (höher ist besser)."""
    parsed = urlparse(url)
    host = parsed.netloc.lower()
    path = parsed.path.lower().strip("/")
    parts = [p for p in path.split("/") if p]
    score = len(parts) * 10
    score += 15 * sum(
        word in path
        for word in ("job", "detail", "stelle", "vacanc", "position", "offer", "inserat", "beruf", "opening")
    )
    if re.search(r"\d", path):
        score += 20
    if len(parts) <= 1:
        score -= 25 * sum(
            word in path for word in ("karriere", "jobs", "career", "arbeiten", "team", "join", "recruiting")
        )
    # Die Seite des Arbeitgebers schlägt jedes Portal. arbeitsagentur.de steht nicht in
    # AGGREGATOR_HOSTS, weil sie als Rückfall-Link erlaubt ist, zählt hier aber als Portal.
    if any(portal in host for portal in ("arbeitsagentur.de", *AGGREGATOR_HOSTS)):
        score -= 30
    return score


def _identity_key(job: dict) -> tuple | None:
    """Schlüssel „gleiche Firma, gleicher Titel“, ohne Firmenname über die company_id.

    Unbekannte Firma oder fehlender Titel beweisen keine Gleichheit. Solche Stellen
    bekommen keinen Schlüssel und werden erst über den Text verglichen.
    """
    title = _title_key(job.get("title"))
    cname = job.get("company_name") or ""
    if not title or cname == UNKNOWN_EMPLOYER or job.get("title") == NO_TITLE:
        return None
    if cname:
        return ("name", _company_key(cname), title)
    if job.get("company_id"):
        return ("id", job["company_id"], title)
    return None


def _drop_same_url(jobs: list[dict]) -> list[dict]:
    seen: set[str] = set()
    unique = []
    for job in jobs:
        url = job["url"]
        if url and url in seen:
            continue
        seen.add(url)
        unique.append(job)
    return unique


def _merge_same_identity(jobs: list[dict]) -> list[dict]:
    """Behält je Firma und Titel die Fassung mit dem längsten Text."""
    groups: dict[tuple, list[dict]] = defaultdict(list)
    without_key = []
    for job in jobs:
        key = _identity_key(job)
        if key:
            groups[key].append(job)
        else:
            without_key.append(job)

    merged = []
    for group in groups.values():
        best = max(group, key=lambda j: (len(j.get("raw_text") or ""), _url_specificity(j["url"])))
        if len(group) > 1:
            best["source_count"] = len(group)
            best["confirmed_sources"] = sorted({j.get("source", "crawled") for j in group})
        merged.append(best)
    return merged + without_key


def _term_overlap(text_a: str, text_b: str) -> float:
    """Anteil der Wörter ab 5 Zeichen des kürzeren Texts, die auch im längeren stehen."""
    short, long = sorted((text_a.lower(), text_b.lower()), key=len)
    words = set(re.findall(r"[a-züöäß]{5,}", short))
    return sum(word in long for word in words) / len(words) if words else 0.0


def _is_same_text(text_a: str, text_b: str, similarity: float, threshold: float) -> bool:
    """Entscheidet über Dublette. Ein Kurztext neben dem Volltext braucht weniger Ähnlichkeit."""
    if similarity >= threshold:
        return True
    if not text_a or not text_b:
        return False
    ratio = min(len(text_a), len(text_b)) / max(len(text_a), len(text_b))
    if ratio >= 0.5:
        return False
    return (
        similarity >= 0.50
        or (ratio < 0.25 and similarity >= 0.35)
        or _term_overlap(text_a, text_b) >= 0.55
    )


def _text_similarities(texts: list[str]) -> np.ndarray:
    """Kosinus-Ähnlichkeit aller Texte untereinander, mit einem einzigen TF-IDF-Lauf."""
    try:
        return _sklearn_cosine(TfidfVectorizer().fit_transform(texts))
    except ValueError:  # kein einziges verwertbares Wort in allen Texten
        return np.zeros((len(texts), len(texts)))


def _group_same_text(jobs: list[dict], threshold: float) -> list[list[dict]]:
    """Gruppiert Stellen mit gleichem Text. Verglichen wird mit der ersten Stelle je Gruppe."""
    if len(jobs) == 1:
        return [jobs]
    texts = [job.get("raw_text") or "" for job in jobs]
    similarities = _text_similarities(texts)
    groups: dict[int, list[dict]] = {}
    for i, job in enumerate(jobs):
        for first, group in groups.items():
            if _is_same_text(texts[i], texts[first], float(similarities[i, first]), threshold):
                group.append(job)
                break
        else:
            groups[i] = [job]
    return list(groups.values())


def _pick_best(group: list[dict]) -> dict:
    """Stelle mit dem direktesten Link, ergänzt um Zahl und Namen aller Quellen."""
    best = max(group, key=lambda j: _url_specificity(j["url"]))
    sources = {j.get("source", "crawled") for j in group}
    best["source_count"] = max(len(group), best.get("source_count", 1))
    best["confirmed_sources"] = sorted(sources | set(best.get("confirmed_sources", [])))
    return best


class MatchingEngine:
    # --- Class-level keyword constants for rule-based matching ---
    IT_KEYWORDS: list[str] = [
        "software", "entwickler", "entwicklung", "developer", "development", "it",
        "programmieren", "programming", "cloud", "agile", "git", "scrum", "sql",
        "code", "support", "admin", "system", "netzwerk", "tech", "technology",
        "fastapi", "python", "react",
    ]
    CONSULTING_KEYWORDS: list[str] = [
        "beratung", "consulting", "consultant", "berater", "analyse", "strategy",
        "strategie", "projekt", "project", "management", "kunden", "client",
        "business", "prozess", "process", "konzept",
    ]
    FINANCE_KEYWORDS: list[str] = [
        "finanzen", "finance", "buchhaltung", "accounting", "controlling", "steuern",
        "tax", "audit", "wirtschaft", "zahlen", "excel", "analyse", "bank", "kredit",
        "erp", "sap", "reporting",
    ]
    MARKETING_KEYWORDS: list[str] = [
        "marketing", "vertrieb", "sales", "pr", "social media", "content", "seo",
        "sea", "kunden", "kommunikation", "communication", "werbung", "advertising",
        "kampagne",
    ]
    AVIATION_KEYWORDS: list[str] = [
        "flugbegleiter", "flugbegleiterin", "steward", "stewardess", "cabin crew", "flight attendant",
        "kabine", "flug", "bord", "passagier", "crew", "airline", "aviation", "flughafen", "service",
    ]

    @staticmethod
    def calculate_cosine_similarity(text1: str, text2: str) -> float:
        """
        Berechnet die Kosinus-Ähnlichkeit zweier Texte mittels TF-IDF-Vektorisierung.
        Leere Texte und Texte ohne verwertbares Wort ergeben 0.0.
        """
        if not text1 or not text2:
            return 0.0
        return float(_text_similarities([text1, text2])[0, 1])

    @staticmethod
    def normalize_url(url: str) -> str:
        # Schutzschicht: Nicht-String-URLs (z.B. dict aus fehlerhaftem JSON-LD) dürfen
        # niemals die Deduplizierung crashen. Immer einen hashbaren String zurückgeben.
        if not isinstance(url, str):
            return ""
        # Alles außer http/https mit Host wird leer. Vorher wurde aus
        # "javascript:x" ein ausführbares "javascript://x".
        url = safe_http_url(url)
        if not url:
            return ""
        parsed = urlparse(url)
        kept = [part for part in (parsed.query.split("&") if parsed.query else [])
                if not ("=" in part and part.split("=", 1)[0].lower() in _TRACKING_PARAMS)]
        query = f"?{'&'.join(kept)}" if kept else ""
        return f"{parsed.scheme.lower()}://{parsed.netloc.lower()}{parsed.path.rstrip('/')}{query}"

    @classmethod
    def deduplicate_jobs(cls, jobs: list[dict], threshold: float = 0.75) -> list[dict]:
        """
        Filtert doppelte Anzeigen in drei Stufen, von billig nach teuer:
        gleiche URL, gleiche Firma mit gleichem Titel, ähnlicher Text bei gleichem Titelanfang.
        """
        for job in jobs:
            job["url"] = cls.normalize_url(job.get("url", ""))

        buckets: dict[str, list[dict]] = defaultdict(list)
        for job in _merge_same_identity(_drop_same_url(jobs)):
            buckets[_title_key(job.get("title"))[:20] or f"ohne-titel-{id(job)}"].append(job)

        return [_pick_best(group) for bucket in buckets.values() for group in _group_same_text(bucket, threshold)]

    @classmethod
    async def evaluate_fit(cls, job_text: str, user_profile: dict, job_city: str = "") -> JobFitEvaluation:
        """
        Bewertet eine Stellenanzeige gegen das Benutzerprofil, rein lokal und regelbasiert.

        Das Profil (Name, Wohnort, Werdegang) verlässt den Rechner dabei nie.

        job_city (Arbeitsort laut Portal) wird an den Text gehängt, wenn er dort
        noch nicht steht, damit die Standort-Prüfung im Regelwerk ihn sieht.
        """
        text = job_text or ""
        city = (job_city or "").strip()
        if city and city.lower() not in text.lower():
            text = f"{text}\nArbeitsort: {city}"
        return cls._rule_based_matching(text, user_profile)

    @classmethod
    def _skill_points(cls, job_text: str, matched: int, total: int, target_roles: list[str]) -> float:
        """Bis zu 55 Punkte: Anteil der genannten Skills, ohne Skills die Nähe von Titel und Zielrolle."""
        if total:
            return matched / total * 55
        title, roles = _first_line(job_text), " ".join(target_roles)
        if title and roles:
            return int(cls.calculate_cosine_similarity(title, roles) * 55)
        return 15

    @classmethod
    def _direction_points(cls, job: str, direction: str | None) -> int:
        """Bis zu 25 Punkte. Schon drei passende Begriffe geben 10."""
        keywords = {
            "it": cls.IT_KEYWORDS, "consulting": cls.CONSULTING_KEYWORDS, "finance": cls.FINANCE_KEYWORDS,
            "marketing": cls.MARKETING_KEYWORDS, "aviation": cls.AVIATION_KEYWORDS,
        }.get(direction or "", [])
        return int(min(25, sum(_mentions(job, kw) for kw in keywords) / 3 * 10))

    @classmethod
    def _rule_based_matching(cls, job_text: str, user_profile: dict) -> JobFitEvaluation:
        """Setzt den Fit-Score aus den Einzelregeln zusammen und begründet ihn."""
        job = job_text.lower()
        target_roles = [role.lower() for role in user_profile.get("target_roles", [])]
        skills = [skill.lower() for skill in user_profile.get("skills", [])]
        matched = [skill.title() for skill in skills if skill in job]
        missing = [skill.title() for skill in skills if skill not in job]
        direction = _first_direction(target_roles, _DIRECTION_ROLES)

        points = (
            10
            + cls._skill_points(job_text, len(matched), len(skills), target_roles)
            + cls._direction_points(job, direction)
            + _remote_points(job, user_profile, target_roles)
        )
        fit_score = int(min(100, points))
        if _is_elsewhere(job, user_profile.get("locations", [])):
            fit_score = int(min(25, fit_score * 0.4))
        filter_direction = _first_direction(target_roles, _DIRECTION_FILTERS)
        if filter_direction:
            required, factor, cap = _DIRECTION_FILTERS[filter_direction]
            if not _mentions_any(job, required):
                fit_score = int(min(cap, fit_score * factor))

        pros: list[str] = []
        cons: list[str] = []
        if fit_score > 50 and _is_other_job_family(_first_line(job), target_roles):
            fit_score = 50
            cons.append("Andere Tätigkeits-Familie: Engineering/Technik statt Analyse. "
                        "Verwandt, aber nicht die gesuchte Rolle.")
        if matched:
            pros.append(f"Gute Abdeckung deiner Kernkompetenzen: {', '.join(matched[:3])}")
        if _mentions_any(job, ("remote", "homeoffice")):
            pros.append("Bietet flexible Homeoffice-Optionen an.")
        if missing:
            cons.append(f"Folgende deiner Skills wurden nicht explizit genannt: {', '.join(missing[:2])}")
        if "reisebereitschaft" in job:
            cons.append("Stelle erfordert eventuell Reisetätigkeit.")

        return JobFitEvaluation(
            title=title_from_text(job_text),
            fit_score=fit_score,
            pros=pros,
            cons=cons,
            red_flags=_find_red_flags(job),
            cv_adjustments=missing[:3],
        )
