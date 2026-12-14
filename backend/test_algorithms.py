import asyncio
import sys
import os

# Pfad importierbar machen
sys.path.append(os.path.dirname(os.path.abspath(__file__)))

from domain_resolver import DomainResolver
from matching_engine import MatchingEngine
from dom_segmenter import DOMSegmenter

def test_jaro_winkler():
    print("\n--- TEST: Jaro-Winkler & Token Domain Verification ---")
    tests = [
        ("Müller IT-Systeme GmbH", "mueller-it.de", True),
        ("Müller IT-Systeme GmbH", "bakery-mueller.com", False),
        ("Bechtle Holding AG", "bechtle.com", True),
        ("Google Germany GmbH", "google.com", True)
    ]
    
    success = True
    for name, domain, expected in tests:
        domain_name = domain.split(".")[0]
        score = DomainResolver.verify_match(name, domain_name)
        passed = (score >= 0.80) == expected
        print(f"Match check: '{name}' vs '{domain}' | Score: {score:.4f} | Pass: {passed}")
        if not passed:
            success = False
            
    assert success, "Jaro-Winkler Verifikationstest fehlgeschlagen!"
    print("[OK] Jaro-Winkler Test bestanden!")

def test_cosine_similarity():
    print("\n--- TEST: Cosine Similarity Job Deduplication ---")
    text_orig = "Wir suchen einen Senior Python Entwickler mit guten Kenntnissen in FastAPI, React und SQLite in Düsseldorf."
    text_dup = "Wir suchen einen Senior Python Entwickler mit Kenntnissen in FastAPI, React und SQLite in Düsseldorf. Bewerbe dich jetzt!"
    text_diff = "Für unser Team in München suchen wir eine Bürohilfe im Bereich Marketing und Eventmanagement."
    
    sim_dup = MatchingEngine.calculate_cosine_similarity(text_orig, text_dup)
    sim_diff = MatchingEngine.calculate_cosine_similarity(text_orig, text_diff)
    
    print(f"Ähnlichkeit Duplikat: {sim_dup:.4f} (Erwartet >= 0.80)")
    print(f"Ähnlichkeit Anderes Jobangebot: {sim_diff:.4f} (Erwartet < 0.30)")
    
    assert sim_dup >= 0.80, "Deduplizierungserkennung fehlgeschlagen!"
    assert sim_diff < 0.30, "Falsch-Positive Ähnlichkeit erkannt!"
    print("[OK] Cosine Similarity Deduplizierungstest bestanden!")

def test_dom_segmenter():
    print("\n--- TEST: DOM Segmenter ---")
    sample_html = """
    <html>
      <body>
        <article class="job">
          <h2>React Lead (m/w/d)</h2>
          <p>Für unser wachsendes Team suchen wir ab sofort einen erfahrenen React Lead (m/w/d).</p>
          <p>Aufgaben: Eigenverantwortliche Web-Entwicklung moderner User Interfaces und Mentoring von Junioren.</p>
          <p>Profil: Sehr gute React-Kenntnisse und solide Kenntnisse in TypeScript.</p>
          <p>Wir bieten: Flexible Arbeitszeiten, 30 Tage Urlaub und ein tolles Büro.</p>
        </article>
        <article class="job">
          <h2>Python Junior (m/w/d)</h2>
          <p>Zur Unterstützung suchen wir einen motivierten Python Junior (m/w/d) für das Backend.</p>
          <p>Aufgaben: Backend-Entwicklung mit Python und Wartung von Schnittstellen mit FastAPI.</p>
          <p>Profil: Erste praktische Erfahrung mit FastAPI und SQL-Datenbanken.</p>
          <p>Wir bieten: Frisches Obst, flache Hierarchien und ein nettes Team.</p>
        </article>
      </body>
    </html>
    """
    
    segments = DOMSegmenter.segment_html(sample_html)
    print(f"Segmente gefunden: {len(segments)}")
    for i, (text, url) in enumerate(segments, 1):
        print(f"Segment {i}: {text[:80]}...")

    assert len(segments) == 2, "DOM-Segmentierungs-Algorithmus hat falsche Anzahl an Blöcken extrahiert!"
    print("[OK] DOM Segmentierungstest bestanden!")

def test_url_normalization_and_specificity():
    print("\n--- TEST: URL-Normalization & Specificity Deduplication ---")
    
    # 1. Test URL-Normalisierung
    url_orig = "https://example.com/karriere/detail-123/?utm_source=feed&ref=page"
    url_norm = MatchingEngine.normalize_url(url_orig)
    print(f"Normalisierte URL: '{url_norm}' (Erwartet: 'https://example.com/karriere/detail-123')")
    assert url_norm == "https://example.com/karriere/detail-123", "URL-Normalisierung fehlgeschlagen!"
    
    # 2. Test Deduplizierung mit URL-Spezifitäts-Vergleich
    jobs = [
        {
            "company_id": 1,
            "title": "Python Developer",
            "raw_text": "Wir suchen einen Python Developer mit Erfahrung in FastAPI und SQL.",
            "url": "https://example.com/karriere"
        },
        {
            "company_id": 1,
            "title": "Python Developer",
            "raw_text": "Wir suchen einen Python Developer mit Erfahrung in FastAPI und SQL.",
            "url": "https://example.com/jobs/detail-567/"
        }
    ]
    
    unique = MatchingEngine.deduplicate_jobs(jobs, threshold=0.75)
    print(f"Deduplizierte Jobs: {len(unique)} (Erwartet: 1)")
    assert len(unique) == 1, "Deduplizierung hat fehlgeschlagen!"
    
    # Verifiziere, dass die spezifischere URL behalten wurde
    best_url = unique[0]["url"]
    print(f"Behaltene URL: '{best_url}' (Erwartet: 'https://example.com/jobs/detail-567')")
    assert best_url == "https://example.com/jobs/detail-567", "Spezifischere URL wurde nicht bevorzugt!"
    
    print("[OK] URL-Normalisierung und Spezifitäts-Deduplizierungstest bestanden!")

def test_job_thesaurus():
    print("\n--- TEST: Job Thesaurus Synonym Expansion ---")
    from matching_engine import JobThesaurus
    
    # 1. Test "Berater" -> sollte "consultant" enthalten
    syns_berater = JobThesaurus.get_synonyms("Berater")
    print(f"Synonyme für 'Berater': {syns_berater}")
    assert "consultant" in syns_berater, "Synonym 'consultant' nicht für 'Berater' gefunden!"
    assert "beratung" in syns_berater, "Synonym 'beratung' nicht für 'Berater' gefunden!"
    
    # 2. Test "Entwickler" -> sollte "developer" und "engineer" enthalten
    syns_entw = JobThesaurus.get_synonyms("Entwickler")
    print(f"Synonyme für 'Entwickler': {syns_entw}")
    assert "developer" in syns_entw, "Synonym 'developer' nicht für 'Entwickler' gefunden!"
    assert "engineer" in syns_entw, "Synonym 'engineer' nicht für 'Entwickler' gefunden!"
    
    # 3. Test unbekannter Begriff -> sollte nur sich selbst enthalten
    syns_xyz = JobThesaurus.get_synonyms("Astronaut")
    print(f"Synonyme für 'Astronaut': {syns_xyz}")
    assert syns_xyz == {"astronaut"}, "Unbekannter Begriff hat falsche Synonyme erhalten!"
    
    print("[OK] Job Thesaurus Synonym-Expansionstest bestanden!")

if __name__ == "__main__":
    print("=== STARTE ALGORITHMEN-UNITTESTS ===")
    try:
        test_jaro_winkler()
        test_cosine_similarity()
        test_dom_segmenter()
        test_url_normalization_and_specificity()
        test_job_thesaurus()
        print("\n====================================")
        print("   ALLE ALGORITHMUS-TESTS BESTANDEN!")
        print("====================================")
    except AssertionError as e:
        print(f"\n[FAIL] TEST FEHLGESCHLAGEN: {e}")
        sys.exit(1)
