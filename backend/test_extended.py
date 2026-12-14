"""
JobRadar — Erweitertes Test-Suite
Testet Grenzfälle, Bugs und Regressionen in allen Kern-Modulen.
"""
import sys
import os
import asyncio

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from matching_engine import MatchingEngine, JobThesaurus
from dom_segmenter import DOMSegmenter
from domain_resolver import DomainResolver

# Globaler Fehlercounter
errors = []

def check(label, condition, got=None):
    if condition:
        print(f"   [OK] {label}")
    else:
        print(f"   [FAIL] {label}" + (f" | Erhalten: {got}" if got is not None else ""))
        errors.append(label)

# =============================================================================
# 1. COSINE SIMILARITY — Grenzfaelle
# =============================================================================
def test_cosine_edge_cases():
    print("\n[1] Kosinus-Aehnlichkeit Grenzfaelle...")
    try:
        r1 = MatchingEngine.calculate_cosine_similarity("", "irgendwas")
        check("Leerer erster String -> 0.0", r1 == 0.0, r1)

        r2 = MatchingEngine.calculate_cosine_similarity("irgendwas", "")
        check("Leerer zweiter String -> 0.0", r2 == 0.0, r2)

        r3 = MatchingEngine.calculate_cosine_similarity("", "")
        check("Beide Strings leer -> 0.0", r3 == 0.0, r3)

        r4 = MatchingEngine.calculate_cosine_similarity("hello", "hello")
        check("Identische Strings -> 1.0", r4 == 1.0, r4)

        r5 = MatchingEngine.calculate_cosine_similarity("a" * 10000, "b" * 10000)
        check("Sehr lange komplett verschiedene Strings -> < 0.1", r5 < 0.1, r5)
    except Exception as e:
        print(f"   [FAIL] Exception: {e}")
        errors.append("cosine_edge")

# =============================================================================
# 2. URL-NORMALISIERUNG — Sonderfaelle
# =============================================================================
def test_url_normalization_edge_cases():
    print("\n[2] URL-Normalisierung Sonderfaelle...")
    try:
        u1 = MatchingEngine.normalize_url("https://example.com/jobs/")
        check("Trailing slash entfernt", u1 == "https://example.com/jobs", u1)

        u2 = MatchingEngine.normalize_url("https://example.com/job?id=42&utm_source=google&utm_medium=cpc")
        check("UTM-Parameter entfernt", "utm_source" not in u2, u2)
        check("Normale Parameter behalten", "id=42" in u2, u2)

        u3 = MatchingEngine.normalize_url("HTTPS://EXAMPLE.COM/Jobs")
        check("Host wird kleingeschrieben", "EXAMPLE" not in u3, u3)

        # Bug-Kandidat: Was passiert mit komplett kaputten URLs?
        u4 = MatchingEngine.normalize_url("kein-url-string")
        check("Kaputte URL gibt irgendeinen String zurueck (kein Crash)", isinstance(u4, str), type(u4))
    except Exception as e:
        print(f"   [FAIL] Exception: {e}")
        errors.append("url_norm_edge")

# =============================================================================
# 3. DOM-SEGMENTER — Robustheit
# =============================================================================
def test_dom_segmenter_robustness():
    print("\n[3] DOM-Segmenter Robustheit...")
    try:
        r1 = DOMSegmenter.segment_html("")
        check("Leeres HTML -> leere Liste", r1 == [], r1)

        r2 = DOMSegmenter.segment_html("<html><body><p>Hallo Welt</p></body></html>")
        check("Nicht-Job HTML -> 0 Segmente", len(r2) == 0, len(r2))

        r3 = DOMSegmenter.segment_html(None)  # BUG-KANDIDAT!
        check("None-Eingabe -> kein Crash", isinstance(r3, list), type(r3))
    except TypeError as e:
        print(f"   [FAIL BUG BESTAETIGT] None-Eingabe verursacht TypeError: {e}")
        errors.append("dom_none_input_bug")
    except Exception as e:
        print(f"   [FAIL] Unerwartete Exception: {e}")
        errors.append("dom_robustness")

    try:
        broken_html = "<<<<<nicht-html>>>>> <script>alert(1)</script> <b>test"
        r4 = DOMSegmenter.segment_html(broken_html)
        check("Kaputtes HTML -> kein Crash", isinstance(r4, list), type(r4))
    except Exception as e:
        print(f"   [FAIL] Kaputtes HTML verursacht Crash: {e}")
        errors.append("dom_broken_html")

# =============================================================================
# 4. DEDUPLIZIERUNG — Grenzfaelle
# =============================================================================
def test_deduplication_edge_cases():
    print("\n[4] Deduplizierung Grenzfaelle...")
    try:
        r1 = MatchingEngine.deduplicate_jobs([], threshold=0.75)
        check("Leeres Array -> leere Liste", r1 == [], r1)

        jobs_single = [{"company_id": 1, "title": "Test", "raw_text": "Python Developer gesucht.", "url": "https://a.de/job/1"}]
        r2 = MatchingEngine.deduplicate_jobs(jobs_single)
        check("Einzelner Job bleibt erhalten", len(r2) == 1, len(r2))

        # BUG-KANDIDAT: Job ohne 'url' Key -> KeyError?
        jobs_no_url = [{"company_id": 1, "title": "Test", "raw_text": "Python gesucht."}]
        try:
            r3 = MatchingEngine.deduplicate_jobs(jobs_no_url)
            check("Job ohne URL-Key -> kein KeyError Crash", isinstance(r3, list), type(r3))
        except KeyError as e:
            print(f"   [FAIL BUG BESTAETIGT] Fehlender URL-Key verursacht KeyError: {e}")
            errors.append("dedup_missing_url_bug")

        # BUG-KANDIDAT: Job mit leerem raw_text -> Division by Zero in TF-IDF?
        jobs_empty_text = [
            {"company_id": 1, "title": "Job A", "raw_text": "", "url": "https://a.de/1"},
            {"company_id": 1, "title": "Job B", "raw_text": "", "url": "https://a.de/2"},
        ]
        r4 = MatchingEngine.deduplicate_jobs(jobs_empty_text)
        check("Jobs mit leerem Text -> kein Crash", isinstance(r4, list), type(r4))

    except Exception as e:
        print(f"   [FAIL] Unerwartete Exception: {e}")
        errors.append("dedup_edge")

# =============================================================================
# 5. TITEL-EXTRAKTION — Grenzfaelle
# =============================================================================
def test_title_extraction():
    print("\n[5] Jobtitel-Extraktion Grenzfaelle...")
    try:
        t1 = MatchingEngine._extract_title_from_text("Python Developer (m/w/d)\nAufgaben: ...")
        check("Titel mit (m/w/d) erkannt", "m/w/d" in t1 or "python" in t1.lower(), t1)

        t2 = MatchingEngine._extract_title_from_text("")
        check("Leerer Text -> kein Crash, gibt String zurueck", isinstance(t2, str), type(t2))

        t3 = MatchingEngine._extract_title_from_text("\n\n\n   \n")  # Nur Whitespace
        check("Nur Whitespace -> kein Crash", isinstance(t3, str), type(t3))

        t4 = MatchingEngine._extract_title_from_text("a" * 200)  # Sehr langer einzeiliger Text
        check("Sehr langer Text -> Fallback-Titel", isinstance(t4, str), type(t4))
    except Exception as e:
        print(f"   [FAIL] Exception: {e}")
        errors.append("title_extract")

# =============================================================================
# 6. JARO-WINKLER — Grenzfaelle
# =============================================================================
def test_jaro_winkler_edge_cases():
    print("\n[6] Jaro-Winkler Grenzfaelle...")
    try:
        # Sehr kurze Strings
        s1 = DomainResolver.verify_match("IT", "it")
        check("Sehr kurzer Name normaler Score-Bereich", 0.0 <= s1 <= 1.0, s1)

        # Leerer Domain-Name — BUG-KANDIDAT
        try:
            s2 = DomainResolver.verify_match("Google GmbH", "")
            check("Leere Domain -> kein Crash, gibt Score zurueck", 0.0 <= s2 <= 1.0, s2)
        except Exception as e:
            print(f"   [FAIL BUG BESTAETIGT] Leere Domain verursacht Exception: {e}")
            errors.append("jaro_empty_domain_bug")

        # Leerer Firmenname
        try:
            s3 = DomainResolver.verify_match("", "google")
            check("Leerer Firmenname -> kein Crash", 0.0 <= s3 <= 1.0, s3)
        except Exception as e:
            print(f"   [FAIL BUG BESTAETIGT] Leerer Firmenname verursacht Exception: {e}")
            errors.append("jaro_empty_company_bug")
    except Exception as e:
        print(f"   [FAIL] Unerwartete Exception: {e}")
        errors.append("jaro_edge")

# =============================================================================
# 7. THESAURUS — Grenzfaelle
# =============================================================================
def test_thesaurus_edge_cases():
    print("\n[7] Thesaurus Grenzfaelle...")
    try:
        r1 = JobThesaurus.get_synonyms("")
        check("Leerer String -> Set (kein Crash)", isinstance(r1, set), type(r1))

        r2 = JobThesaurus.get_synonyms("   ")
        check("Nur Whitespace -> Set (kein Crash)", isinstance(r2, set), type(r2))

        r3 = JobThesaurus.get_synonyms("XYZ_UNKNOWN_TERM_123")
        check("Unbekannter Begriff -> gibt nur sich selbst zurueck", isinstance(r3, set), type(r3))

        # Gross-/Kleinschreibung
        r4 = JobThesaurus.get_synonyms("ENTWICKLER")
        r5 = JobThesaurus.get_synonyms("entwickler")
        check("Gross-/Kleinschreibung: Gleiches Ergebnis", r4 == r5, (r4, r5))
    except Exception as e:
        print(f"   [FAIL] Exception: {e}")
        errors.append("thesaurus_edge")

# =============================================================================
# 8. RULE-BASED MATCHING — Grenzfaelle (kein API-Key Fallback)
# =============================================================================
async def test_rule_based_matching():
    print("\n[8] Regelbasiertes Matching (Fallback ohne API-Key)...")
    try:
        import os
        # Sicherstellen dass kein API Key verwendet wird
        orig_key = os.environ.pop("GEMINI_API_KEY", None)

        profile = {"skills": ["Python", "FastAPI"], "target_roles": ["Python Entwickler"], "locations": ["Duesseldorf"], "radius_km": 25}

        # Normaler Job-Text
        eval1 = await MatchingEngine.evaluate_fit_with_llm("Python Developer (m/w/d). Aufgaben: FastAPI entwickeln.", profile)
        check("Normaler Job: Score im Bereich 0-100", 0 <= eval1.fit_score <= 100, eval1.fit_score)
        check("Normaler Job: Hat Title", len(eval1.title) > 0, eval1.title)

        # Leerer Job-Text -> BUG-KANDIDAT
        eval2 = await MatchingEngine.evaluate_fit_with_llm("", profile)
        check("Leerer Jobtext -> kein Crash, Score 0-100", 0 <= eval2.fit_score <= 100, eval2.fit_score)

        # Leeres Profil
        eval3 = await MatchingEngine.evaluate_fit_with_llm("Python Developer gesucht.", {})
        check("Leeres Profil -> kein Crash, Score 0-100", 0 <= eval3.fit_score <= 100, eval3.fit_score)

        if orig_key:
            os.environ["GEMINI_API_KEY"] = orig_key
    except Exception as e:
        print(f"   [FAIL] Exception: {e}")
        errors.append("rule_based_matching")

# =============================================================================
# MAIN
# =============================================================================
if __name__ == "__main__":
    # Windows UTF-8
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")

    print("=" * 60)
    print("  JOBRADAR — ERWEITERTES GRENZFALL & REGRESSIONS TEST-SUITE")
    print("=" * 60)

    test_cosine_edge_cases()
    test_url_normalization_edge_cases()
    test_dom_segmenter_robustness()
    test_deduplication_edge_cases()
    test_title_extraction()
    test_jaro_winkler_edge_cases()
    test_thesaurus_edge_cases()
    asyncio.run(test_rule_based_matching())

    print()
    print("=" * 60)
    if errors:
        print(f"  ERGEBNIS: {len(errors)} BUGS / FEHLER GEFUNDEN:")
        for e in errors:
            print(f"    - {e}")
        print("=" * 60)
        sys.exit(1)
    else:
        print("  ERGEBNIS: ALLE TESTS BESTANDEN — Keine Bugs gefunden!")
        print("=" * 60)
