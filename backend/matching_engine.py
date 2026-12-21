# ==========================================================================
# SYSTEM IMPORTS & WARNING FILTERS (PEP 8 COMPLIANT)
# ==========================================================================
import asyncio
import logging
import re
import warnings
from typing import Dict, List

warnings.filterwarnings("ignore", category=FutureWarning)

# ==========================================================================
# THIRD-PARTY IMPORTS
# ==========================================================================
import numpy as np
from pydantic import BaseModel, Field
from urllib.parse import urlparse
from sklearn.feature_extraction.text import TfidfVectorizer
from sklearn.metrics.pairwise import cosine_similarity as _sklearn_cosine

from url_safety import safe_http_url

logger = logging.getLogger(__name__)


# Bekannte Aggregator-/Pay-to-play-Portale (R4/AE1): als Quelle ausgeschlossen.
# Diese Hosts werden im Dedup abgewertet UND vom BundesagenturClient genutzt, um
# BA-Jobs zu erkennen, deren ``externeURL`` auf einen Aggregator zeigt (dann wird
# auf die arbeitsagentur.de-Detailseite zurückgefallen). ``arbeitsagentur.de``
# gehört BEWUSST nicht hierher — es ist das BA-Fallback-Ziel, kein Aggregator.
AGGREGATOR_HOSTS = (
    "adzuna.de", "adzuna.com", "indeed.com", "stepstone.de",
    "monster.de", "xing.com", "arbeitnow.com",
)


def is_aggregator_url(url: str) -> bool:
    """True, wenn ``url`` auf einen bekannten Aggregator-Host zeigt (R4/AE1)."""
    if not url or not isinstance(url, str):
        return False
    try:
        host = urlparse(url).netloc.lower()
    except Exception:
        return False
    return any(h in host for h in AGGREGATOR_HOSTS)


# Vertrauenswürdige, direkte Arbeitgeber-/ATS-Hosts: NUR diese ``externeURL``-Links
# werden dem Nutzer direkt gezeigt. Hintergrund: BA-``externeURL`` zeigt häufig auf
# kleine, volatile Job-Portale (z.B. online-stellenmarkt.net), die 404en oder
# umziehen — ein hoch gerankter Job mit totem Link darf nicht passieren. Eine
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
    except Exception:
        return False
    # Exakter bzw. Suffix-Host-Match (KEIN Substring-Containment): sonst gälte ein
    # gefälschter Host wie ``teamtailor.com.evil.example`` als vertrauenswürdig und ein
    # bösartiger BA-``externeURL`` würde direkt ausgeliefert statt auf arbeitsagentur.de
    # zurückzufallen.
    host = host.split("@")[-1].split(":")[0]  # Userinfo/Port abschneiden
    return any(host == h or host.endswith("." + h) for h in TRUSTED_ATS_HOSTS)


# --- U4/KTD4: Zeitarbeit-/Personaldienstleister-Erkennung ---------------------
# Drei Signale: (1) generische Namensmuster, wortgenau/suffix-verankert (KEIN bares
# „arbeit"/„personal" → keine False-Positives auf „Arbeiterwohlfahrt"/„… Personal AG");
# (2) explizite Marken der größten deutschen Personaldienstleister (das generische
# Muster verfehlt Randstad/Hays/Manpower etc.); (3) typische Vermittler-Phrasen im
# Anzeigentext. Treffer werden getaggt + im Ranking abgewertet, NIE gelöscht (R3).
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


def parse_locations(location_str: str) -> List[str]:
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
    pros: List[str] = Field(default_factory=list, description="Positive Aspekte und Übereinstimmungen.")
    cons: List[str] = Field(default_factory=list, description="Fehlende Qualifikationen oder Nachteile.")
    red_flags: List[str] = Field(default_factory=list, description="Potenzielle Warnsignale in der Ausschreibung.")
    cv_adjustments: List[str] = Field(default_factory=list, description="Empfohlene Keywords oder Ergänzungen für den Lebenslauf.")


class JobThesaurus:
    # Bidirektionale Mapping-Tabellen für Gruppen
    SYNONYM_GROUPS: List[set] = [
        # IT & Development
        {"developer", "entwickler", "engineer", "ingenieur", "programmierer", "coder", "programmer", "entwicklung"},
        {"architect", "architekt"},
        {"sysadmin", "systemadministrator", "administrator", "admin", "netzwerkadministrator", "sysadmin"},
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


class MatchingEngine:
    # --- Class-level keyword constants for rule-based matching ---
    IT_KEYWORDS: List[str] = [
        "software", "entwickler", "entwicklung", "developer", "development", "it",
        "programmieren", "programming", "cloud", "agile", "git", "scrum", "sql",
        "code", "support", "admin", "system", "netzwerk", "tech", "technology",
        "fastapi", "python", "react",
    ]
    CONSULTING_KEYWORDS: List[str] = [
        "beratung", "consulting", "consultant", "berater", "analyse", "strategy",
        "strategie", "projekt", "project", "management", "kunden", "client",
        "business", "prozess", "process", "konzept",
    ]
    FINANCE_KEYWORDS: List[str] = [
        "finanzen", "finance", "buchhaltung", "accounting", "controlling", "steuern",
        "tax", "audit", "wirtschaft", "zahlen", "excel", "analyse", "bank", "kredit",
        "erp", "sap", "reporting",
    ]
    MARKETING_KEYWORDS: List[str] = [
        "marketing", "vertrieb", "sales", "pr", "social media", "content", "seo",
        "sea", "kunden", "kommunikation", "communication", "werbung", "advertising",
        "kampagne",
    ]
    AVIATION_KEYWORDS: List[str] = [
        "flugbegleiter", "flugbegleiterin", "steward", "stewardess", "cabin crew", "flight attendant",
        "kabine", "flug", "bord", "passagier", "crew", "airline", "aviation", "flughafen", "service",
    ]

    @staticmethod
    def calculate_cosine_similarity(text1: str, text2: str) -> float:
        """
        Berechnet die Kosinus-Ähnlichkeit zweier Texte mittels TF-IDF-Vektorisierung.
        Verhindert I/O- oder Division-by-Zero-Fehler bei leeren Texten.
        """
        if not text1 or not text2:
            return 0.0
        try:
            vectorizer = TfidfVectorizer().fit_transform([text1, text2])
            vectors = vectorizer.toarray()
            # Kosinus-Ähnlichkeitsberechnung
            numerator = np.dot(vectors[0], vectors[1])
            denominator = np.linalg.norm(vectors[0]) * np.linalg.norm(vectors[1])
            if denominator == 0.0:
                return 0.0
            return float(numerator / denominator)
        except Exception as e:
            logger.error("Fehler bei Kosinus-Berechnung: %s", e)
            return 0.0

    @staticmethod
    def normalize_url(url: str) -> str:
        # Schutzschicht: Nicht-String-URLs (z.B. dict aus fehlerhaftem JSON-LD) dürfen
        # niemals die Deduplizierung crashen. Immer einen hashbaren String zurückgeben.
        if not isinstance(url, str):
            return ""
        # t-122: alles außer http/https mit Host wird leer. Vorher wurde aus
        # "javascript:x" ein ausführbares "javascript://x".
        url = safe_http_url(url)
        if not url:
            return ""
        try:
            parsed = urlparse(url)
            scheme = parsed.scheme.lower()
            netloc = parsed.netloc.lower()
            path = parsed.path.rstrip('/')
            
            query_parts = []
            if parsed.query:
                for part in parsed.query.split('&'):
                    if '=' in part:
                        key, val = part.split('=', 1)
                        if key.lower() not in ['utm_source', 'utm_medium', 'utm_campaign', 'ref', 'clickid', 'gclid']:
                            query_parts.append(f"{key}={val}")
                    else:
                        query_parts.append(part)
            
            query = "?" + "&".join(query_parts) if query_parts else ""
            return f"{scheme}://{netloc}{path}{query}"
        except Exception:
            return url

    @classmethod
    def deduplicate_jobs(cls, jobs: List[Dict], threshold: float = 0.75) -> List[Dict]:
        """
        Filtert doppelte Jobanzeigen heraus.
        Stufe 1: URL-Dedup. Stufe 2: Batch-TF-IDF pro Titel-Bucket — ein Vectorizer-Fit
        pro Bucket statt einem pro Paar.
        """
        def get_url_specificity(url: str) -> int:
            try:
                parsed = urlparse(url)
                host = parsed.netloc.lower()
                path = parsed.path.lower().strip('/')
                parts = [p for p in path.split('/') if p]
                score = len(parts) * 10
                for ind in ["job", "detail", "stelle", "vacanc", "position", "offer", "inserat", "beruf", "opening"]:
                    if ind in path:
                        score += 15
                if re.search(r'\d+', path):
                    score += 20
                for gen in ["karriere", "jobs", "career", "arbeiten", "team", "join", "recruiting"]:
                    if len(parts) <= 1 and gen in path:
                        score -= 25
                # Direkte Unternehmens-URLs bevorzugen gegenüber Job-Portalen.
                # arbeitsagentur.de gehört hier dazu (Karriereseite > BA-Detail),
                # auch wenn es kein Aggregator ist (siehe AGGREGATOR_HOSTS).
                portal_hosts = ("arbeitsagentur.de",) + AGGREGATOR_HOSTS
                if any(h in host for h in portal_hosts):
                    score -= 30
                return score
            except Exception:
                return 0

        # Geschlechtsneutrale Normalisierung für Titel-Vergleiche (wie LinkedIn/StepStone)
        _gender_re = re.compile(r'\([mwdgfnx/ ]+\)', re.IGNORECASE)

        def _norm_title(t: str) -> str:
            t = _gender_re.sub('', (t or '').lower())
            return re.sub(r'[^a-z0-9äöü]', '', t)[:30]

        for job in jobs:
            job["url"] = cls.normalize_url(job.get("url", ""))

        # Stufe 1: URL-Dedup — O(n)
        seen_urls: set = set()
        url_deduped: List[Dict] = []
        for job in jobs:
            url = job.get("url", "")
            if url and url in seen_urls:
                continue
            if url:
                seen_urls.add(url)
            url_deduped.append(job)

        # Stufe 2: Hard-Dedup — LinkedIn-Muster: Gleiche Firma + gleicher Titel = immer Duplikat.
        # Wichtig: Portal-Jobs (Bundesagentur) teilen sich eine company_id ("Job-Portale").
        # Deshalb: wenn company_name vorhanden → als Key nutzen, nicht company_id.
        # Crawled-Jobs haben keine company_name → nutzen company_id (eindeutig pro Firma).
        def _norm_company(c: str) -> str:
            c = re.sub(r'\b(gmbh|ag|kg|co|inc|ltd|mbh|se|ev|plc)\b', '', (c or '').lower())
            return re.sub(r'[^a-z0-9äöü]', '', c)[:25]

        from collections import defaultdict
        company_title_groups: dict = defaultdict(list)
        no_key: List[Dict] = []
        for job in url_deduped:
            nt = _norm_title(job.get("title") or "")
            cname = job.get("company_name") or ""
            cid   = job.get("company_id")
            if cname and nt:
                key = ("name", _norm_company(cname), nt)
            elif cid and nt:
                key = ("id", cid, nt)
            else:
                key = None
            if key:
                company_title_groups[key].append(job)
            else:
                no_key.append(job)

        hard_deduped: List[Dict] = []
        for group in company_title_groups.values():
            if len(group) == 1:
                hard_deduped.append(group[0])
            else:
                # Beste Version behalten: längster Text + spezifischste URL
                best = max(group, key=lambda j: (
                    len(j.get("raw_text") or ""),
                    get_url_specificity(j.get("url", ""))
                ))
                # Multi-Source Confidence bereits hier zählen
                sources = {j.get("source", "crawled") for j in group}
                best["source_count"] = len(group)
                best["confirmed_sources"] = sorted(sources)
                hard_deduped.append(best)
        hard_deduped.extend(no_key)

        # Stufe 3: Batch-Cosine pro Titel-Bucket (gender-marker-bereinigt)
        # Löst: "Business Analyst (m/w/d)" vs "Business Analyst (w/m/d)" landen jetzt im selben Bucket
        buckets: dict = defaultdict(list)
        for job in hard_deduped:
            title_key = _norm_title(job.get("title") or "")[:20] or f"_notitle_{id(job)}"
            buckets[title_key].append(job)

        unique_groups: List[List[Dict]] = []
        for bucket_jobs in buckets.values():
            if len(bucket_jobs) == 1:
                unique_groups.append(bucket_jobs)
                continue

            texts = [j.get("raw_text") or "" for j in bucket_jobs]

            sim_matrix = None
            try:
                non_empty = [(i, t) for i, t in enumerate(texts) if t.strip()]
                if len(non_empty) >= 2:
                    idxs, txts = zip(*non_empty)
                    mat = TfidfVectorizer().fit_transform(txts)
                    raw_sims = _sklearn_cosine(mat)
                    idx_map = {orig: row for row, orig in enumerate(idxs)}
                    sim_matrix = (raw_sims, idx_map)
            except Exception:
                pass

            def get_sim(i: int, j: int) -> float:
                if sim_matrix:
                    raw, idx_map = sim_matrix
                    ri, rj = idx_map.get(i), idx_map.get(j)
                    if ri is not None and rj is not None:
                        return float(raw[ri, rj])
                return cls.calculate_cosine_similarity(texts[i], texts[j])

            def key_term_overlap(i: int, j: int) -> float:
                """
                Anteil der signifikanten Wörter (≥5 Zeichen) des kürzeren Texts
                die im längeren Text vorkommen. Fängt BA-kurz vs. Volltext-Duplikate.
                """
                ti, tj = texts[i], texts[j]
                short, long = (ti, tj) if len(ti) <= len(tj) else (tj, ti)
                words = set(re.findall(r'[a-züöäß]{5,}', short.lower()))
                if not words:
                    return 0.0
                long_lower = long.lower()
                return sum(1 for w in words if w in long_lower) / len(words)

            def is_duplicate(i: int, j: int) -> bool:
                sim = get_sim(i, j)
                if sim >= threshold:
                    return True
                # Adaptiver Threshold für stark asymmetrische Texte
                li, lj = len(texts[i]), len(texts[j])
                if li > 0 and lj > 0:
                    ratio = min(li, lj) / max(li, lj)
                    if ratio < 0.5:
                        # Cosine-Kurzschluss bei kleinem Threshold
                        if ratio < 0.25 and sim >= 0.35:
                            return True
                        elif sim >= 0.50:
                            return True
                        # Key-Term-Overlap: gleicher Firmenname + gleicher Ort + Rolle
                        if key_term_overlap(i, j) >= 0.55:
                            return True
                return False

            bucket_groups: List[List[Dict]] = []
            rep_indices: List[int] = []
            for i, job in enumerate(bucket_jobs):
                found = False
                for g_idx, group in enumerate(bucket_groups):
                    rep = rep_indices[g_idx]
                    if is_duplicate(i, rep):
                        group.append(job)
                        found = True
                        break
                if not found:
                    bucket_groups.append([job])
                    rep_indices.append(i)
            unique_groups.extend(bucket_groups)

        final_jobs: List[Dict] = []
        for group in unique_groups:
            group.sort(key=lambda x: get_url_specificity(x.get("url", "")), reverse=True)
            winner = group[0]
            # Multi-Source Confidence: Stage-2-Zähler nicht überschreiben wenn schon > 1
            sources = {j.get("source", "crawled") for j in group}
            stage2_count = winner.get("source_count", 1)
            winner["source_count"] = max(len(group), stage2_count)
            stage2_sources = winner.get("confirmed_sources", [])
            winner["confirmed_sources"] = sorted(set(list(sources) + stage2_sources))
            final_jobs.append(winner)

        return final_jobs

    @classmethod
    async def evaluate_fit_with_llm(cls, job_text: str, user_profile: Dict, job_city: str = "") -> JobFitEvaluation:
        """
        Bewertet eine Stellenanzeige gegen das Benutzerprofil, rein lokal und regelbasiert.

        Bis 12.10.2026 lief hier eine Gemini-Bewertung, die das komplette Profil
        (Name, E-Mail, Wohnort, Erfahrungs-Text, Freitext) an Google geschickt hat.
        Entscheidung vom 12.10.2026: nur freigegebene öffentliche Texte
        an Gemini. Deshalb ist der Gemini-Weg ganz entfernt, ein gesetzter
        GEMINI_API_KEY wird ignoriert. Der Name bleibt, damit die Aufrufer in
        main.py und scheduler.py unverändert bleiben.

        job_city (Arbeitsort laut Portal) wird an den Text gehängt, wenn er dort
        noch nicht steht, damit die Standort-Prüfung im Regelwerk ihn sieht.
        """
        text = job_text or ""
        city = (job_city or "").strip()
        if city and city.lower() not in text.lower():
            text = f"{text}\nArbeitsort: {city}"
        return cls._rule_based_matching(text, user_profile)

    @staticmethod
    def _titel_saeubern(zeile: str) -> str:
        """Entfernt Aufzählungszeichen am Rand, ohne ein "(m/w/d)" am Ende anzuschneiden."""
        titel = zeile.strip(" -*#•[]()")
        if titel.count("(") > titel.count(")"):
            titel += ")"
        return titel

    @classmethod
    def _extract_title_from_text(cls, job_text: str) -> str:
        """
        Extrahiert den wahrscheinlichsten Jobtitel aus dem Rohtext einer Stellenanzeige.
        Sucht nach Gender-Markierungen und bekannten Rollen-Keywords.
        """
        lines = [line.strip() for line in job_text.split("\n") if line.strip()]

        gender_markers = ["(m/w/d)", "(gn)", "(m/w/x)", "(w/m/d)", "(m/f/d)", "/w/d", "/m/d"]
        role_keywords = [
            "entwickler", "developer", "ingenieur", "engineer", "berater", "consultant",
            "manager", "administrator", "admin", "spezialist", "specialist", "expert",
            "architekt", "architect", "praktikant", "student", "ausbildung", "trainee",
            "fachkraft", "mitarbeiter", "lead", "senior", "junior", "head of",
        ]

        # 1. Suche nach Zeilen mit Gender-Markierungen (sehr starkes Indiz für einen Jobtitel)
        for line in lines[:15]:
            if any(marker in line.lower() for marker in gender_markers):
                clean_line = cls._titel_saeubern(line)
                if 5 < len(clean_line) < 120:
                    return clean_line

        # 2. Suche nach Zeilen mit bekannten Job-Keywords
        for line in lines[:15]:
            if any(keyword in line.lower() for keyword in role_keywords):
                clean_line = cls._titel_saeubern(line)
                if 5 < len(clean_line) < 100:
                    return clean_line

        # 3. Fallback auf die erste aussagekräftige Zeile
        if lines:
            for line in lines[:5]:
                clean_line = cls._titel_saeubern(line)
                if 5 < len(clean_line) < 80:
                    return clean_line

        return "Stellenausschreibung"

    @classmethod
    def _rule_based_matching(cls, job_text: str, user_profile: Dict) -> JobFitEvaluation:
        """
        Ein deterministischer, regelbasierter Matching-Algorithmus.
        Berechnet den Fit-Score über Schnittmengen von Skills und Keyword-Analysen.
        """
        job_lower = job_text.lower()
        skills = [s.lower() for s in user_profile.get("skills", [])]
        
        matched_skills: List[str] = []
        missing_skills: List[str] = []
        
        # 1. Skill-Match berechnen
        for skill in skills:
            if skill in job_lower:
                matched_skills.append(skill.title())
            else:
                missing_skills.append(skill.title())
                
        # 2. Score berechnen (Schnittmenge der Skills bildet die Basis)
        total_skills = len(skills)
        if total_skills > 0:
            skill_score = (len(matched_skills) / total_skills) * 55  # Max 55 Punkte für Skills
        else:
            # Kein Skills-Profil → TF-IDF-Ähnlichkeit zwischen Job-Titel und Zielrolle
            # Verhindert dass jeder Job pauschal 30 Punkte bekommt (Indeed/LinkedIn-Prinzip)
            target_roles = " ".join(user_profile.get("target_roles", []))
            job_title_line = job_text.split("\n")[0] if job_text else ""
            if target_roles and job_title_line:
                tfidf_sim = cls.calculate_cosine_similarity(job_title_line, target_roles)
                skill_score = int(tfidf_sim * 55)
            else:
                skill_score = 15  # minimaler Basis-Score statt 30
            
        # 2b. Branchen- & Richtungs-Boost berechnen (Max 25 Punkte)
        direction_boost = 0
        target_roles = [r.lower() for r in user_profile.get("target_roles", [])]
        
        # Bestimme Suchrichtung aus den Rollen
        is_it = any(any((kw in r if kw != "it" else "it" in re.split(r'\W+', r)) for kw in ["it", "software", "developer", "programm", "tech"]) for r in target_roles)
        is_consulting = any(any(kw in r for kw in ["beratung", "consulting", "berater", "strategy"]) for r in target_roles)
        is_finance = any(any(kw in r for kw in ["finanz", "finance", "buchhalt", "controlling"]) for r in target_roles)
        is_marketing = any(any(kw in r for kw in ["marketing", "vertrieb", "sales", "pr"]) for r in target_roles)
        is_aviation = any(any(kw in r for kw in ["flugbegleiter", "steward", "cabin crew", "flight attendant", "luftfahrt", "airline"]) for r in target_roles)
        
        matched_direction_kws = 0
        total_direction_kws = 1
        
        if is_it:
            matched_direction_kws = sum(1 for kw in cls.IT_KEYWORDS if (kw in job_lower if kw != "it" else re.search(r'\bit\b', job_lower)))
            total_direction_kws = len(cls.IT_KEYWORDS)
        elif is_consulting:
            matched_direction_kws = sum(1 for kw in cls.CONSULTING_KEYWORDS if kw in job_lower)
            total_direction_kws = len(cls.CONSULTING_KEYWORDS)
        elif is_finance:
            matched_direction_kws = sum(1 for kw in cls.FINANCE_KEYWORDS if kw in job_lower)
            total_direction_kws = len(cls.FINANCE_KEYWORDS)
        elif is_marketing:
            matched_direction_kws = sum(1 for kw in cls.MARKETING_KEYWORDS if kw in job_lower)
            total_direction_kws = len(cls.MARKETING_KEYWORDS)
        elif is_aviation:
            matched_direction_kws = sum(1 for kw in cls.AVIATION_KEYWORDS if kw in job_lower)
            total_direction_kws = len(cls.AVIATION_KEYWORDS)
            
        # Berechne den Boost (bis zu 25 zusätzliche Punkte bei starker Übereinstimmung)
        if total_direction_kws > 0:
            direction_boost = int(min(25, (matched_direction_kws / 3) * 10))  # Schon bei 3 passenden Wörtern gibt es guten Boost
            
        # Extra-Punkte für Arbeitsmodell
        remote_score = 0
        target_remote = (
            any("remote" in r.lower() or "home" in r.lower() for r in user_profile.get("target_roles", [])) or
            user_profile.get("work_model") == "remote" or
            any("remote" in loc.lower() for loc in user_profile.get("locations", []))
        )
        if target_remote:
            if "homeoffice" in job_lower or "remote" in job_lower or "home-office" in job_lower:
                remote_score = 20
            elif "hybrid" in job_lower or "flexibel" in job_lower:
                remote_score = 12
        else:
            remote_score = 15
            
        fit_score = int(min(100, max(0, skill_score + remote_score + direction_boost + 10)))  # +10 Base-Score

        # Standort-Penalty: wenn Job einen konkreten anderen Ort nennt
        locs = user_profile.get("locations", [])
        if isinstance(locs, str):
            user_cities = parse_locations(locs)
        elif isinstance(locs, list):
            user_cities = []
            for l in locs:
                if isinstance(l, str):
                    user_cities.extend(parse_locations(l))
        else:
            user_cities = []

        is_remote_job = any(kw in job_lower for kw in ["remote", "homeoffice", "home office", "bundesweit", "deutschlandweit"])
        if user_cities and not is_remote_job:
            def _norm(s: str) -> str:
                return re.sub(r'ß', 'ss', re.sub(r'[äÄ]', 'ae', re.sub(r'[öÖ]', 'oe', re.sub(r'[üÜ]', 'ue', s))))

            user_cities_lower = [c.lower() for c in user_cities]
            user_cities_norm = [_norm(c.lower()) for c in user_cities]
            job_lower_norm = _norm(job_lower)

            # Check if any preferred city matches the job text
            any_city_matched = False
            for uc, ucn in zip(user_cities_lower, user_cities_norm):
                if uc in job_lower or ucn in job_lower_norm:
                    any_city_matched = True
                    break

            if not any_city_matched:
                # Alle bekannten Städte aus BundesagenturClient.CITY_TO_PLZ als Referenzliste
                try:
                    from job_portals import BundesagenturClient
                    known_cities = set(BundesagenturClient.CITY_TO_PLZ.keys())
                except Exception:
                    known_cities = {"berlin", "hamburg", "muenchen", "koeln", "frankfurt", "stuttgart",
                                    "duesseldorf", "leipzig", "dortmund", "essen", "bremen", "dresden",
                                    "hannover", "nuernberg", "duisburg", "bochum", "bielefeld", "bonn",
                                    "muenster", "karlsruhe", "mannheim", "augsburg", "wien", "zuerich"}

                for other in known_cities:
                    if other not in user_cities_norm and other not in user_cities_lower:
                        if re.search(r'\b' + re.escape(other) + r'\b', job_lower_norm):
                            fit_score = int(min(25, fit_score * 0.4))
                            break

        # Strikter Filter für unpassende Richtungen im Fallback
        if is_it:
            # Wenn keines der IT-Keywords im Text steht, setze den Score drastisch auf unter 30
            if not any(kw in job_lower if kw != "it" else re.search(r'\bit\b', job_lower) for kw in ["software", "entwickler", "developer", "development", "it", "code", "dev", "tech", "system"]):
                fit_score = int(min(25, fit_score * 0.25))
        elif is_aviation:
            # Wenn keines der typischen Luftfahrt-Keywords vorkommt, Fit-Score drastisch absenken (Filter für z.B. Kitchen Steward)
            if not any(kw in job_lower for kw in ["flugbegleiter", "stewardess", "cabin crew", "flight attendant", "kabine", "flughafen", "airline", "borddienst", "aviation", "luftfahrt"]):
                fit_score = int(min(20, fit_score * 0.2))

        # 3. Pros & Cons generieren
        pros: List[str] = []
        cons: List[str] = []
        red_flags: List[str] = []

        # Familien-Deckel (früher Pendant zur Gemini-3-Stufen-Regel, Stufe b):
        # Sucht der Kandidat analytische/konzeptionelle Rollen, ist die Stelle aber
        # hands-on Engineering/Entwicklung/Konstruktion/Produktionsplanung → Score
        # auf max. 50 deckeln (verwandtes Umfeld, andere Tätigkeits-Familie). Eng
        # verwandte Rollen mit Analyse-Bezug (z. B. "Requirements Engineer") sind
        # über analysis_title geschützt und werden NICHT gedeckelt.
        is_analysis = any(any(kw in r for kw in (
            "analyst", "analyse", "analytic", "business intelligence",
            "requirements", "anforderung", "prozessanalyst",
        )) for r in target_roles)
        if is_analysis and fit_score > 50:
            title_line = (job_text.split("\n", 1)[0] if job_text else "").lower()
            eng_title = any(kw in title_line for kw in (
                "entwickler", "developer", "ingenieur", "engineer", "konstrukteur",
                "konstruktion", "programmier", "softwareentwickl", "projektplan",
                "fertigungs", "produktionsplan",
            ))
            analysis_title = any(kw in title_line for kw in (
                "analyst", "analyse", "analytic", "intelligence", "requirements",
                "anforderung", "consultant", "berater",
            ))
            if eng_title and not analysis_title:
                fit_score = min(fit_score, 50)
                cons.append("Andere Tätigkeits-Familie: Engineering/Technik statt Analyse — verwandt, aber nicht die gesuchte Rolle.")

        if matched_skills:
            pros.append(f"Gute Abdeckung deiner Kernkompetenzen: {', '.join(matched_skills[:3])}")
        if "remote" in job_lower or "homeoffice" in job_lower:
            pros.append("Bietet flexible Homeoffice-Optionen an.")
            
        if missing_skills[:2]:
            cons.append(f"Folgende deiner Skills wurden nicht explizit genannt: {', '.join(missing_skills[:2])}")
        if "reisebereitschaft" in job_lower:
            cons.append("Stelle erfordert eventuell Reisetätigkeit.")
            
        # Red Flags scannen
        if "belastbarkeit" in job_lower or "stressresistent" in job_lower:
            red_flags.append("Hinweis auf potenziell hohe Arbeitsbelastung ('Belastbarkeit' gefordert).")
        if "familienunternehmen" in job_lower and "flache hierarchie" in job_lower:
            red_flags.append("Flache Hierarchien in Familienunternehmen bedeuten oft fehlende Aufstiegschancen.")

        cv_adjustments = list(missing_skills[:3])

        # Raten des Titels im Fallback mit hoher Präzision
        title_fallback = cls._extract_title_from_text(job_text)

        return JobFitEvaluation(
            title=title_fallback,
            fit_score=fit_score,
            pros=pros,
            cons=cons,
            red_flags=red_flags,
            cv_adjustments=cv_adjustments
        )

if __name__ == "__main__":
    import asyncio

    logging.basicConfig(level=logging.DEBUG)
    
    profile = {
        "skills": ["Python", "FastAPI", "React", "Docker", "SQL"],
        "target_roles": ["Softwareentwickler Remote"],
        "locations": ["Düsseldorf"],
        "radius_km": 50
    }
    
    test_job = """
    Wir suchen einen Senior Software Developer (m/w/d) in Düsseldorf mit Homeoffice-Option.
    Dein Stack: Python, FastAPI und React. 
    Du bringst Belastbarkeit und Reisebereitschaft mit. Docker ist ein Plus.
    """
    
    async def test() -> None:
        eval_res = await MatchingEngine.evaluate_fit_with_llm(test_job, profile)
        logger.info("Job-Bewertung:")
        logger.info("Score: %d", eval_res.fit_score)
        logger.info("Vorteile: %s", eval_res.pros)
        logger.info("Nachteile: %s", eval_res.cons)
        logger.info("Warnsignale: %s", eval_res.red_flags)
        logger.info("Keywords: %s", eval_res.cv_adjustments)
        
    asyncio.run(test())
