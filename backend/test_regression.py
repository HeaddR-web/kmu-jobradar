"""Schnelle, netzwerkfreie Regressionstests für konkret aufgetretene Produktions-Bugs.
Diese Fälle waren von den gemockten Integrationstests NICHT abgedeckt und haben in
echten Läufen die gesamte Pipeline lahmgelegt (0 Jobs)."""
import logging

logging.disable(logging.CRITICAL)

from dom_segmenter import DOMSegmenter
from matching_engine import MatchingEngine


def test_jsonld_identifier_object_does_not_become_url():
    """REGRESSION: schema.org JobPosting mit 'identifier' als PropertyValue-Objekt (dict)
    und ohne top-level 'url'. Vorher landete das dict als Job-URL und crashte später die
    Deduplizierung ('cannot use dict as a set element') → 0 Jobs im ganzen Lauf."""
    html = """<html><head>
    <script type="application/ld+json">
    {"@type":"JobPosting","title":"Senior Python Entwickler (m/w/d)",
     "description":"Wir suchen einen erfahrenen Python-Entwickler mit FastAPI und SQL fuer unser Team in Duesseldorf.",
     "hiringOrganization":{"@type":"Organization","name":"TechCorp"},
     "identifier":{"@type":"PropertyValue","name":"req","value":"REQ-12345"}}
    </script></head><body></body></html>"""
    segments = DOMSegmenter.segment_html(html, "https://techcorp.de/karriere")
    assert len(segments) == 1, f"Erwartete 1 Segment, bekam {len(segments)}"
    text, url = segments[0]
    assert isinstance(url, str), f"Job-URL muss ein String sein, war {type(url).__name__}"
    # Fallback auf Seiten-URL, da identifier keine echte URL ist
    assert url == "https://techcorp.de/karriere", f"Erwartete Seiten-URL als Fallback, war {url!r}"
    print("  [OK] JSON-LD identifier-Objekt wird nicht zur Job-URL")


def test_deduplicate_survives_non_string_url():
    """REGRESSION: Selbst wenn doch mal eine Nicht-String-URL durchrutscht, darf
    deduplicate_jobs NIEMALS die ganze Pipeline crashen (Schutzschicht normalize_url)."""
    jobs = [
        {"company_id": 1, "company_name": "A GmbH", "title": "Python Entwickler (m/w/d)",
         "raw_text": "Python FastAPI SQL Entwickler gesucht in Duesseldorf fuer unser Team.",
         "url": {"@type": "PropertyValue", "value": "REQ-1"}},  # bewusst kaputt: dict als URL
        {"company_id": 2, "company_name": "B GmbH", "title": "Java Entwickler",
         "raw_text": "Java Spring Entwickler bei B in Duesseldorf gesucht.",
         "url": "https://b.de/jobs/java"},
    ]
    result = MatchingEngine.deduplicate_jobs(jobs, threshold=0.75)
    assert isinstance(result, list) and len(result) >= 1
    print("  [OK] deduplicate_jobs crasht nicht bei Nicht-String-URL")


def test_normalize_url_handles_non_string():
    """normalize_url muss bei Nicht-String-Input einen hashbaren String zurueckgeben."""
    assert MatchingEngine.normalize_url({"x": 1}) == ""
    assert MatchingEngine.normalize_url(None) == ""
    assert MatchingEngine.normalize_url("https://x.de/") == "https://x.de"
    print("  [OK] normalize_url haertet Nicht-Strings ab")


if __name__ == "__main__":
    print("--- Regressionstests (offline) ---")
    test_jsonld_identifier_object_does_not_become_url()
    test_deduplicate_survives_non_string_url()
    test_normalize_url_handles_non_string()
    print("\n============================================")
    print("  ALLE REGRESSIONSTESTS BESTANDEN")
    print("============================================")
