"""
Qualitäts-Regressions-Tests für den JobRadar Suchlauf.
Fängt Bugs ab die in echten Testläufen aufgetreten sind.

Ausführen:
  python test_quality.py          # alle Tests inkl. BA-API (Netzwerk)
  python test_quality.py --unit   # nur Unit-Tests (kein Netzwerk, schnell)
"""
import asyncio
import os
import sys
from pathlib import Path

# .env laden (optional: ohne Datei laufen die Unit-Tests mit Standardwerten)
_env = Path(__file__).parent.joinpath('.env')
for line in (_env.read_text(encoding='utf-8').splitlines() if _env.exists() else []):
    if '=' in line and not line.startswith('#'):
        k, v = line.split('=', 1)
        os.environ[k.strip()] = v.strip()

UNIT_ONLY = '--unit' in sys.argv

PASS = 0
FAIL = 0

def ok(msg):
    global PASS
    PASS += 1
    print('  [OK] ' + msg)

def fail(msg):
    global FAIL
    FAIL += 1
    print('  [FAIL] ' + msg)


# ============================================================
# 1. DOM-SEGMENTER: Abschnittsüberschriften
# ============================================================
def test_dom_section_headers():
    print('\n--- DOM-Segmenter: Abschnittsüberschriften ---')
    from dom_segmenter import DOMSegmenter

    SECTION_HEADERS = ['Deine Aufgaben', 'Aufgaben', 'Profil', 'Dein Profil',
                       'Wir bieten', 'Initiativbewerbung', 'Dein Verantwortungsbereich']

    for header in SECTION_HEADERS:
        html = f'''<html><body>
          <div>
            <h2>{header}</h2>
            <p>Text text text text text text text</p>
            <p>Profil: Erfahrung gefordert nötig wichtig</p>
            <p>Wir bieten: Remote, Flexibel, gutes Gehalt</p>
          </div>
        </body></html>'''
        blocks = DOMSegmenter.segment_html(html, 'https://example.com')
        titles = [b[0].split('\n')[0] for b in blocks]
        if any(header.lower() == t.lower() for t in titles):
            fail(f'"{header}" sollte nicht als Jobtitel akzeptiert werden')
        else:
            ok(f'"{header}" korrekt gefiltert')

    # Ganze Seite als eine Anzeige: der Titel steht oft im <header>, der sonst verworfen wird
    absatz = '<p>Aufgaben, Anforderungen und Benefits findest du hier ausführlich beschrieben.</p>' * 5
    seite = f'<html><body><header><h1>Systemadministrator (m/w/d)</h1></header><h2>Dein Profil</h2>{absatz}</body></html>'
    erste = [b[0].split('\n')[0] for b in DOMSegmenter.segment_html(seite, 'https://example.com')]
    (ok if erste == ['Systemadministrator (m/w/d)'] else fail)(f'Titel aus dem Seitenkopf: {erste}')

    # Echter Jobtitel soll durchkommen — genug Inhalt für MIN_BLOCK_LENGTH=250
    html_real = '''<html><body>
      <div>
        <h2>Business Analyst (m/w/d)</h2>
        <p>Aufgaben: Prozessanalyse, Erstellung von Business-Anforderungen und Datenauswertung im Bereich Controlling.</p>
        <p>Profil: 3 Jahre Erfahrung in der Prozessanalyse, SQL Kenntnisse und analytisches Denkvermögen erforderlich.</p>
        <p>Wir bieten: Remote Option, 30 Tage Urlaub, flexible Arbeitszeiten und eine marktgerechte Vergütung.</p>
      </div>
    </body></html>'''
    blocks_real = DOMSegmenter.segment_html(html_real, 'https://example.com')
    if blocks_real and 'Business Analyst' in blocks_real[0][0]:
        ok('Echter Jobtitel "Business Analyst (m/w/d)" kommt durch')
    else:
        fail('Echter Jobtitel wurde fälschlicherweise gefiltert')


# ============================================================
# 2. DOM-SEGMENTER: /apply URLs
# ============================================================
def test_dom_apply_urls():
    print('\n--- DOM-Segmenter: /apply URLs ---')
    from dom_segmenter import DOMSegmenter

    html = '''<html><body>
      <div>
        <h2>Data Analyst (m/w/d)</h2>
        <a href="/jobs/123/detail">Zur Stelle</a>
        <a href="/jobs/123/apply">Jetzt bewerben</a>
        <p>Aufgaben: Datenanalyse, Erstellung von Reports und Dashboards sowie Unterstützung von Fachabteilungen bei datengetriebenen Entscheidungen.</p>
        <p>Profil: SQL, Python Kenntnisse erforderlich, Erfahrung mit BI-Tools von Vorteil, analytisches Denkvermögen.</p>
        <p>Wir bieten: Homeoffice möglich, gute Bezahlung, modernes Arbeitsumfeld und regelmäßige Weiterbildungen.</p>
      </div>
    </body></html>'''
    blocks = DOMSegmenter.segment_html(html, 'https://example.com')
    if not blocks:
        fail('Kein Block extrahiert')
        return
    url = blocks[0][1]
    if 'apply' in url.lower():
        fail(f'Apply-URL wurde als Job-URL verwendet: {url}')
    elif '/detail' in url.lower() or not url:
        ok(f'Richtige URL oder leer: {url or "(leer, Fallback auf Seiten-URL)"}')
    else:
        ok(f'URL ohne /apply: {url}')

    # Explizit: Bewerbungsformular-URLs
    apply_variants = ['/apply', '/bewerben', '/application', '/apply/']
    for suffix in apply_variants:
        html2 = f'''<html><body><div>
          <h2>Analyst (m/w/d)</h2>
          <a href="/jobs/99{suffix}">Bewerben</a>
          <p>Aufgaben: Datenanalyse, Anforderungsmanagement und Erstellung von Reports für das Management.</p>
          <p>Profil: Analytisches Denken, SQL-Kenntnisse und Erfahrung im Bereich Business Intelligence erforderlich.</p>
          <p>Wir bieten: Remote möglich, 30 Tage Urlaub, modernes Büro und Weiterbildungsbudget.</p>
        </div></body></html>'''
        blocks2 = DOMSegmenter.segment_html(html2, 'https://example.com')
        if blocks2 and suffix in blocks2[0][1].lower():
            fail(f'"{suffix}" URL wurde trotzdem gesetzt')
        else:
            ok(f'"{suffix}" korrekt ausgeschlossen')


# ============================================================
# 3. KEYWORD-FILTER: Alle Kernwörter müssen vorkommen
# ============================================================
def test_keyword_filter():
    print('\n--- Keyword-Filter: Kernwörter ---')
    from scheduler import _build_core_keywords

    # Business Analyst
    kw = _build_core_keywords('Business Analyst')
    if kw == {'business', 'analyst'}:
        ok('Business Analyst -> {business, analyst}')
    else:
        fail(f'Business Analyst -> {kw} (erwartet: business, analyst)')

    # Software Entwickler
    kw2 = _build_core_keywords('Software Entwickler')
    if 'software' in kw2 and 'entwickler' in kw2:
        ok('Software Entwickler -> enthält beide Kernwörter')
    else:
        fail(f'Software Entwickler -> {kw2}')

    # Leerer String
    if _build_core_keywords('') == set():
        ok('Leerer String -> leeres Set')
    else:
        fail('Leerer String sollte leeres Set geben')

    # Simulation: FEV Elektroniker-Job sollte bei "Business Analyst" rausgefiltert werden
    core = _build_core_keywords('Business Analyst')
    fev_text = 'Ausbildung 2026 Elektroniker für Automatisierung bei FEV GmbH Ingolstadt'
    if not all(kw in fev_text.lower() for kw in core):
        ok('FEV Elektroniker korrekt herausgefiltert bei "Business Analyst" Suche')
    else:
        fail('FEV Elektroniker passiert den Business Analyst Filter — das sollte nicht sein')

    # BA-Job soll durch den Filter kommen
    ba_text = 'Senior Business Analyst (m/w/d) bei Audi AG Ingolstadt Prozessoptimierung'
    if all(kw in ba_text.lower() for kw in core):
        ok('Echter Business Analyst Job kommt durch den Filter')
    else:
        fail(f'Echter BA-Job wurde gefiltert. Keywords: {core}')


# ============================================================
# 4. DEDUPLICATION: Doppelte Titel / URL-Dedup
# ============================================================
def test_deduplication():
    print('\n--- Deduplication ---')
    from matching_engine import MatchingEngine

    ba_text  = 'Business Analyst bei Audi AG, Ingolstadt. Vollzeit, unbefristet.'
    full_text = ('Business Analyst (m/w/d)\nArbeitgeber: Audi AG\nOrt: Ingolstadt\n'
                 'Aufgaben: Prozessanalyse, Anforderungsmanagement.\n'
                 'Profil: 3 Jahre Erfahrung, SQL, JIRA, agile Methoden.\n'
                 'Wir bieten: Remote 2 Tage, 30 Tage Urlaub, Weiterbildungsbudget.')

    # Gleiche URL = Duplikat
    jobs = [
        {'title': 'Business Analyst', 'raw_text': 'analyst job text here', 'url': 'https://a.com/jobs/1', 'company_id': 1},
        {'title': 'Business Analyst', 'raw_text': 'analyst job text here', 'url': 'https://a.com/jobs/1', 'company_id': 1},
        {'title': 'Data Analyst',     'raw_text': 'data analyst different', 'url': 'https://b.com/jobs/2', 'company_id': 2},
    ]
    result = MatchingEngine.deduplicate_jobs(jobs)
    if len(result) == 2:
        ok('Gleiche URL korrekt dedupliziert (3 -> 2)')
    else:
        fail(f'Erwartet 2 Jobs nach Dedup, got {len(result)}')

    # m/w/d vs w/m/d, gleiche company_id → immer Duplikat
    jobs_gd = [
        {'title': 'Business Analyst (m/w/d)', 'raw_text': 'BA bei Firma X. Aufgaben Profil Wir bieten.', 'url': 'https://a.com/1', 'company_id': 10},
        {'title': 'Business Analyst (w/m/d)', 'raw_text': 'BA bei Firma X. Aufgaben Profil Wir bieten.', 'url': 'https://a.com/2', 'company_id': 10},
    ]
    r_gd = MatchingEngine.deduplicate_jobs(jobs_gd)
    if len(r_gd) == 1:
        ok('m/w/d vs w/m/d (gleiche company_id) korrekt dedupliziert')
    else:
        fail(f'm/w/d vs w/m/d nicht dedupliziert: {len(r_gd)} Jobs')

    # BA-kurz vs. gecrawlt-lang, gleiche company_id → hard dedup, Volltext behalten
    jobs_hl = [
        {'title': 'Business Analyst (m/w/d)', 'raw_text': ba_text,  'url': 'https://arbeitsagentur.de/jobdetail/1', 'company_id': 5},
        {'title': 'Business Analyst (m/w/d)', 'raw_text': full_text, 'url': 'https://audi.de/jobs/ba-1',            'company_id': 5},
    ]
    r_hl = MatchingEngine.deduplicate_jobs(jobs_hl)
    if len(r_hl) == 1 and 'audi' in r_hl[0]['url']:
        ok('BA-kurz vs. gecrawlt-lang (hard dedup): Volltext-URL behalten')
    else:
        fail(f'BA vs. gecrawlt: {len(r_hl)} Jobs, URL: {r_hl[0]["url"] if r_hl else "?"}')

    # Verschiedene Firmen, gleicher Titel → KEIN Dedup
    jobs_df = [
        {'title': 'Business Analyst (m/w/d)', 'raw_text': 'BA Audi Ingolstadt Aufgaben Profil Remote.', 'url': 'https://audi.de/1',  'company_id': 10},
        {'title': 'Business Analyst (m/w/d)', 'raw_text': 'BA BMW Muenchen Aufgaben Profil Hybrid.',   'url': 'https://bmw.de/2',   'company_id': 11},
    ]
    r_df = MatchingEngine.deduplicate_jobs(jobs_df)
    if len(r_df) == 2:
        ok('Verschiedene Firmen, gleicher Titel: kein Dedup (korrekt)')
    else:
        fail(f'Verschiedene Firmen fälschlich dedupliziert: {len(r_df)} Jobs')

    # Unbekannte Firma oder Platzhalter-Titel beweisen keine Gleichheit
    for firma, titel in (('Unbekannt', 'Data Analyst (m/w/d)'), ('Alpha GmbH', 'Stellenausschreibung')):
        paar = [
            {'title': titel, 'raw_text': 'Dashboards bauen, SQL und Tableau.', 'url': 'https://d.de/1', 'company_name': firma},
            {'title': titel, 'raw_text': 'Lager leiten, Stapler fahren, Schichtplan.', 'url': 'https://d.de/2', 'company_name': firma},
        ]
        anzahl = len(MatchingEngine.deduplicate_jobs(paar))
        (ok if anzahl == 2 else fail)(f'{firma} / {titel}: {anzahl} von 2 verschiedenen Stellen bleiben')

    # Leere Titel crashen nicht
    jobs2 = [
        {'title': '', 'raw_text': 'text a', 'url': 'https://c.com/1', 'company_id': 99},
        {'title': '', 'raw_text': 'text b', 'url': 'https://d.com/2', 'company_id': 99},
    ]
    try:
        result2 = MatchingEngine.deduplicate_jobs(jobs2)
        ok(f'Leere Titel: kein Crash, {len(result2)} Jobs')
    except Exception as e:
        fail(f'Leere Titel crashen: {e}')


# ============================================================
# 5. BA-API: Kein "Ausbildung" bei angebotsart=1
# ============================================================
async def test_ba_api_no_ausbildung():
    print('\n--- Bundesagentur API: Keine Ausbildungsstellen ---')
    from job_portals import BundesagenturClient
    try:
        jobs = await BundesagenturClient.search_jobs('Assistenz', 'Duesseldorf', 25, max_results=20)
        ausbildung = [j for j in jobs if 'ausbildung' in j['title'].lower()]
        if ausbildung:
            fail(f'{len(ausbildung)} Ausbildungsstellen gefunden (angebotsart=1 greift nicht): ' +
                 ausbildung[0]['title'])
        else:
            ok(f'{len(jobs)} Jobs, keine Ausbildungsstellen')

        # Mindest-Anzahl prüfen
        if len(jobs) >= 5:
            ok(f'Ausreichend Ergebnisse: {len(jobs)} Jobs')
        else:
            fail(f'Zu wenige Ergebnisse: {len(jobs)} Jobs für Assistenz/Düsseldorf')
    except Exception as e:
        fail(f'BA API Fehler: {e}')


# ============================================================
# 6. PIPELINE SELBST-VALIDIERUNG: Ergebnis-Qualität
# ============================================================
from pipeline_validator import validate_pipeline_results


def test_pipeline_validation():
    print('\n--- Pipeline Selbst-Validierung ---')

    # Simuliere schlechte Ergebnisse (wie der Ingolstadt-Bug)
    bad_jobs = [
        {'title': 'Deine Aufgaben', 'fit_score': 55, 'url': 'https://fev.com/jobs/1', 'company_name': 'FEV'},
        {'title': 'Aufgaben', 'fit_score': 55, 'url': 'https://fev.com/jobs/1/apply', 'company_name': 'FEV'},
        {'title': 'Associate Consultant', 'fit_score': 55, 'url': 'https://fev.com/jobs/2', 'company_name': 'FEV'},
        {'title': 'Experte Niedervolt', 'fit_score': 55, 'url': 'https://fev.com/jobs/3', 'company_name': 'FEV'},
        {'title': 'Praktikum', 'fit_score': 55, 'url': 'https://fev.com/jobs/4', 'company_name': 'FEV'},
    ]
    warnings = validate_pipeline_results(bad_jobs)
    if warnings:
        ok(f'Qualitätsprobleme erkannt: {len(warnings)} Warnungen')
        for w in warnings:
            print(f'    -> {w}')
    else:
        fail('Qualitätsprobleme nicht erkannt')

    # Simuliere gute Ergebnisse — raw_text muss >50 Zeichen haben
    good_jobs = [
        {'title': 'Business Analyst (m/w/d)', 'fit_score': 85, 'url': 'https://audi.de/jobs/123',
         'raw_text': 'Aufgaben: Prozessanalyse und Datenauswertung. Profil: SQL, Python. Wir bieten: Remote, 30 Tage Urlaub.',
         'company_name': 'Audi AG'},
        {'title': 'Senior Business Analyst', 'fit_score': 78, 'url': 'https://bmw.de/jobs/456',
         'raw_text': 'Aufgaben: Anforderungsanalyse und Workshops. Profil: 5 Jahre Erfahrung. Wir bieten: Dienstwagen, Boni.',
         'company_name': 'BMW Group'},
        {'title': 'IT Business Analyst', 'fit_score': 72, 'url': 'https://siemens.de/jobs/789',
         'raw_text': 'Aufgaben: IT-Projektleitung und Stakeholder-Management. Profil: JIRA, Agile. Wir bieten: Weiterbildung.',
         'company_name': 'Siemens'},
    ]
    warnings_good = validate_pipeline_results(good_jobs)
    if not warnings_good:
        ok('Gute Ergebnisse: keine Warnungen')
    else:
        fail(f'Falsch-positive Warnung bei guten Ergebnissen: {warnings_good}')


# ============================================================
# 7. BA-CLIENT: Eckdaten reichen für die Bewertung
# ============================================================
def test_ba_text_aus_eckdaten():
    """Die Trefferliste enthält keine Beschreibung, der Text entsteht aus den Eckdaten."""
    print('\n--- BA-Client: Text aus Eckdaten ---')
    from job_portals import BundesagenturClient

    raw = BundesagenturClient._parse_stellenangebot({
        "referenznummer": "TEST-001", "stellenangebotsTitel": "Business Analyst (m/w/d)", "firma": "Muster GmbH",
        "stellenlokationen": [{"adresse": {"ort": "Düsseldorf", "plz": "40210"}}],
    }, "Düsseldorf")["raw_text"]
    if len(raw) >= 50:
        ok(f'{len(raw)} Zeichen aus Titel, Firma und Ort')
    else:
        fail(f'nur {len(raw)} Zeichen, zu kurz für die Bewertung')


# ============================================================
# 8. KEIN GEMINI-WEG (Entscheidung 12.10.2026)
# ============================================================
async def test_kein_gemini_weg():
    """Profildaten dürfen nie an Gemini gehen, auch nicht mit gesetztem Key.

    Zwei Ebenen: (1) Quelltext aller Backend-Module enthält keinen Gemini-Aufruf
    und liest GEMINI_API_KEY nicht. (2) Verhalten: mit gesetztem Key (oben aus der
    .env geladen, sonst ein Dummy) wird kein google.genai.Client erzeugt und kein
    Google-API-Host aufgelöst, das Ergebnis ist exakt das regelbasierte.
    """
    print('\n--- Kein Gemini-Weg ---')
    import re
    import socket

    from matching_engine import MatchingEngine

    # (1) Quelltext-Sperre über alle Backend-Module (Kommentarzeilen ausgenommen)
    backend = Path(__file__).parent
    key_read = re.compile(r"environ(\.get)?\s*[\(\[]\s*['\"]GEMINI_API_KEY")
    verboten = ('genai', 'generate_content', 'generativelanguage')
    spuren = []
    for mod in sorted(backend.glob('*.py')):
        if mod.name.startswith('test_'):
            continue
        src = mod.read_text(encoding='utf-8')
        code = '\n'.join(zeile for zeile in src.splitlines() if not zeile.lstrip().startswith('#'))
        hits = [v for v in verboten if v in code]
        if key_read.search(code):
            hits.append('liest GEMINI_API_KEY')
        if hits:
            spuren.append(f'{mod.name}: {hits}')
    if spuren:
        fail(f'Gemini-Spuren im Backend: {spuren}')
    else:
        ok('Kein Backend-Modul ruft Gemini auf oder liest GEMINI_API_KEY')

    # (2) Verhalten mit gesetztem Key
    versuche = {'client': 0, 'dns': 0}
    orig_gai = socket.getaddrinfo

    def _gai(host, *a, **k):
        if isinstance(host, str) and ('googleapis' in host or 'generativelanguage' in host):
            versuche['dns'] += 1
            raise OSError('Gemini-Host im Test gesperrt')
        return orig_gai(host, *a, **k)

    genai_mod = None
    try:
        from google import genai as genai_mod
    except Exception:
        pass
    orig_client = getattr(genai_mod, 'Client', None)

    class _ZaehlClient:
        def __init__(self, *a, **k):
            versuche['client'] += 1
            raise RuntimeError('Gemini-Client im Test gesperrt')

    gesetzt_vorher = os.environ.get('GEMINI_API_KEY')
    if not gesetzt_vorher:
        os.environ['GEMINI_API_KEY'] = 'test-key-not-real'
    socket.getaddrinfo = _gai
    if genai_mod is not None:
        genai_mod.Client = _ZaehlClient
    try:
        profil = {'skills': ['Python', 'SQL'], 'target_roles': ['Data Analyst'],
                  'locations': ['Düsseldorf'], 'radius_km': 30,
                  'name': 'Testperson', 'email': 'test@example.invalid',
                  'priorities_text': 'Homeoffice wichtig'}
        job = 'Data Analyst (m/w/d)\nPython und SQL, Homeoffice möglich, Düsseldorf.'
        ev = await MatchingEngine.evaluate_fit(job, profil, job_city='Düsseldorf')
        rb = MatchingEngine._rule_based_matching(job, profil)

        # job_city wird genutzt: Text ohne Ort, Portal sagt Berlin → Standort-Abzug
        job_ohne_ort = 'Data Analyst (m/w/d)\nPython und SQL.'
        ev_berlin = await MatchingEngine.evaluate_fit(job_ohne_ort, profil, job_city='Berlin')
        ev_ohne = await MatchingEngine.evaluate_fit(job_ohne_ort, profil)
    finally:
        socket.getaddrinfo = orig_gai
        if genai_mod is not None:
            genai_mod.Client = orig_client
        if not gesetzt_vorher:
            os.environ.pop('GEMINI_API_KEY', None)

    if versuche == {'client': 0, 'dns': 0}:
        ok('Mit gesetztem Key: 0 Gemini-Clients, 0 Google-API-Verbindungen')
    else:
        fail(f'Gemini-Versuch trotz Abschaltung: {versuche}')
    if ev.model_dump() == rb.model_dump():
        ok('Bewertung ist exakt das regelbasierte Ergebnis')
    else:
        fail('Bewertung weicht vom regelbasierten Ergebnis ab')
    if ev_berlin.fit_score <= 25 < ev_ohne.fit_score:
        ok(f'job_city fließt in die Standort-Prüfung ein (Berlin {ev_berlin.fit_score}, ohne Ort {ev_ohne.fit_score})')
    else:
        fail(f'job_city wirkt nicht (Berlin {ev_berlin.fit_score}, ohne Ort {ev_ohne.fit_score})')

    # Dieselbe Anzeige, nur ein anderer Ort im Text: weit weg muss höchstens 25 geben
    vor_ort = 'Data Analyst (m/w/d)\nPython und SQL, Arbeitsort Düsseldorf.'
    nah = MatchingEngine._rule_based_matching(vor_ort, profil).fit_score
    fern = MatchingEngine._rule_based_matching(vor_ort.replace('Düsseldorf', 'Berlin'), profil).fit_score
    if fern <= 25 < nah:
        ok(f'Regelwerk wertet einen fremden Ort ab (Düsseldorf {nah}, Berlin {fern})')
    else:
        fail(f'Regelwerk ignoriert den Ort (Düsseldorf {nah}, Berlin {fern})')

    # Kürzel zählen nur als ganzes Wort: "pr" steckt auch in "Projektleiter"
    from matching_engine import _DIRECTION_ROLES, _first_direction
    for rolle, erwartet in (('projektleiter', None), ('research assistent', None),
                            ('pr manager', 'marketing'), ('manager pr', 'marketing')):
        richtung = _first_direction([rolle], _DIRECTION_ROLES)
        if richtung == erwartet:
            ok(f'Zielrolle "{rolle}" ergibt Richtung {richtung}')
        else:
            fail(f'Zielrolle "{rolle}" ergibt Richtung {richtung}, erwartet {erwartet}')


# ============================================================
# 11. COMPOUND KEYWORDS: Bindestrich-Normalisierung
# ============================================================
def test_titel_klammer():
    """Regression: "(m/w/d)" am Titelende verlor früher die schließende Klammer."""
    print('\n--- Titel aus dem Anzeigentext ---')
    from job_title import title_from_text
    faelle = {
        "Python Entwickler (m/w/d)\nText": "Python Entwickler (m/w/d)",
        "* Python Entwickler (m/w/d) *\nText": "Python Entwickler (m/w/d)",
        "Senior Berater\nText": "Senior Berater",
        "(Senior) Backend Entwickler (Python) (m/w/d)\nText": "(Senior) Backend Entwickler (Python) (m/w/d)",
        "[Remote] Entwickler (m/w/d)\nText": "[Remote] Entwickler (m/w/d)",
        "(Python Entwickler)\nText": "Python Entwickler",
        "Python Entwickler (m/w/d\nText": "Python Entwickler (m/w/d)",
        # Überschriften und Eckdaten sind kein Titel
        "Dein Profil\nPython Entwickler (m/w/d)": "Python Entwickler (m/w/d)",
        "Das bringst du mit:\nPython": "Stellenausschreibung",
        "Deine Aufgaben als Entwickler\nPython": "Stellenausschreibung",
        "Küchenhilfe\nDeine Aufgaben\nDu unterstützt den Küchenmanager": "Küchenhilfe",
        "• Arbeitsort: Berlin\nText zur Stelle": "Text zur Stelle",
        "Initiativbewerbung (m/w/d)\nDeine Aufgaben": "Stellenausschreibung",
        "Koch\nDeine Aufgaben\nDu unterstützt den Küchenmanager": "Koch",
        "Profil Manager Stahlbau\nText": "Profil Manager Stahlbau",
        "Aufgaben\nBerufsbezeichnung: Softwareentwickler/in": "Stellenausschreibung",
        # Steht direkt danach der Ort oder Arbeitgeber, ist die erste Zeile der Titel aus der Quelle
        "Data Scientist\nOrt: Berlin\nDu arbeitest mit Entwicklern": "Data Scientist",
        # Echte Titel, die nur so anfangen wie eine Überschrift
        "Profilschleifer (m/w/d)\nText": "Profilschleifer (m/w/d)",
        "Benefits Manager (m/w/d)\nText": "Benefits Manager (m/w/d)",
    }
    for text, soll in faelle.items():
        ist = title_from_text(text)
        (ok if ist == soll else fail)(f'Titel {ist!r}, erwartet {soll!r}')


def test_compound_keyword_matching():
    print('\n--- Compound Keywords: Bindestrich-Normalisierung ---')
    import re as _re

    def matches(profession: str, job_text: str) -> bool:
        from scheduler import _build_core_keywords
        kws = _build_core_keywords(profession)
        if not kws:
            return True
        job_lower = job_text.lower()
        job_compact = _re.sub(r'[-\s]+', '', job_lower)
        return all(kw in job_lower or kw in job_compact for kw in kws)

    if matches('Teamassistenz', 'Wir suchen eine Team-Assistenz (m/w/d) in Vollzeit'):
        ok('Teamassistenz matcht "Team-Assistenz" (Bindestrich)')
    else:
        fail('Teamassistenz findet "Team-Assistenz" nicht')

    # "Assistentin im Team" ist KEIN Bindestrich-Fall — "teamassistenz" ≠ "assistentin im team"
    # Das ist korrekt: compound-Normalisierung hilft bei Bindestrichen, nicht bei Wort-Umsortierung
    if not matches('Teamassistenz', 'Assistentin im Team Sekretariat'):
        ok('Teamassistenz lehnt "Assistentin im Team" ab (korrekt — kein Bindestrich-Fall)')

    if not matches('Teamassistenz', 'Softwareentwickler Python Django Remote'):
        ok('Teamassistenz filtert irrelevanten Job korrekt raus')
    else:
        fail('Teamassistenz matcht fälschlich Python-Job')

    if matches('Business Analyst', 'Senior Business Analyst (m/w/d) Ingolstadt'):
        ok('Zwei-Wort-Profession "Business Analyst" matcht normal')
    else:
        fail('"Business Analyst" matcht nicht')


# ============================================================
# 12. JSON-LD: Schema.org JobPosting Extraktion
# ============================================================
def test_json_ld_extraction():
    print('\n--- JSON-LD: Schema.org JobPosting ---')
    from dom_segmenter import DOMSegmenter

    html_with_jsonld = '''<html><head>
      <script type="application/ld+json">
      {
        "@context": "https://schema.org/",
        "@type": "JobPosting",
        "title": "Data Scientist (m/w/d)",
        "description": "Wir suchen einen erfahrenen Data Scientist. Aufgaben: ML-Modelle entwickeln und deployen. Profil: Python, TensorFlow, SQL. Wir bieten: Remote-Option, 30 Urlaubstage, Weiterbildung.",
        "hiringOrganization": {"@type": "Organization", "name": "AI GmbH"},
        "jobLocation": {"@type": "Place", "address": {"addressLocality": "Berlin"}},
        "url": "https://ai-gmbh.de/jobs/data-scientist"
      }
      </script>
    </head><body><p>Normale Seite ohne Job-HTML</p></body></html>'''

    blocks = DOMSegmenter.segment_html(html_with_jsonld, 'https://ai-gmbh.de')
    if blocks and 'Data Scientist' in blocks[0][0]:
        ok(f'JSON-LD JobPosting extrahiert: "{blocks[0][0][:50]}..."')
    else:
        fail(f'JSON-LD nicht erkannt: {len(blocks)} Blöcke gefunden')

    if blocks and 'ai-gmbh.de/jobs' in blocks[0][1]:
        ok(f'JSON-LD Job-URL korrekt: {blocks[0][1]}')
    else:
        fail(f'JSON-LD URL fehlt oder falsch: {blocks[0][1] if blocks else "?"}')

    # Normales HTML ohne JSON-LD soll weiter funktionieren
    html_normal = '''<html><body><div>
      <h2>Python Developer (m/w/d)</h2>
      <p>Aufgaben: FastAPI entwickeln und testen, Code-Reviews durchführen.</p>
      <p>Profil: 3 Jahre Python-Erfahrung, Git-Kenntnisse, agiles Arbeiten.</p>
      <p>Wir bieten: Remote, 30 Urlaubstage, Weiterbildungsbudget.</p>
    </div></body></html>'''
    blocks2 = DOMSegmenter.segment_html(html_normal, 'https://x.com')
    if blocks2:
        ok('Normales HTML ohne JSON-LD weiterhin erkannt')
    else:
        fail('JSON-LD-Fallback bricht normales DOM-Scraping')


# ============================================================
# 13. MULTI-SOURCE CONFIDENCE: Quellen-Zählung
# ============================================================
def test_multi_source_confidence():
    print('\n--- Multi-Source Confidence ---')
    from matching_engine import MatchingEngine

    # Drei Quellen für denselben Job
    jobs = [
        {'title': 'ML Engineer (m/w/d)', 'raw_text': 'ML Engineer Python TensorFlow Aufgaben Profil Remote.', 'url': 'https://a.de/1', 'company_id': 1, 'company_name': 'AI Corp', 'source': 'bundesagentur'},
        {'title': 'ML Engineer (m/w/d)', 'raw_text': 'ML Engineer Python TensorFlow Aufgaben Profil Remote.', 'url': 'https://a.de/2', 'company_id': 1, 'company_name': 'AI Corp', 'source': 'career_page'},
    ]
    result = MatchingEngine.deduplicate_jobs(jobs)
    if len(result) == 1 and result[0].get('source_count', 0) >= 2:
        ok(f'source_count={result[0]["source_count"]} für 2-Quellen-Job')
    else:
        fail(f'source_count fehlt oder falsch: {result[0] if result else "kein Ergebnis"}')

    # Einzelner Job → source_count=1
    jobs2 = [
        {'title': 'Backend Dev (m/w/d)', 'raw_text': 'Backend Python FastAPI Aufgaben Profil Wir bieten.', 'url': 'https://b.de/1', 'company_id': 2, 'company_name': 'Dev GmbH', 'source': 'crawled'},
    ]
    r2 = MatchingEngine.deduplicate_jobs(jobs2)
    if r2 and r2[0].get('source_count', 1) == 1:
        ok('Einzelner Job hat source_count=1')
    else:
        fail(f'Einzelner Job source_count falsch: {r2}')


# ============================================================
# 14. THESAURUS: Synonym-Abdeckung für bekannte Suchbegriffe
# ============================================================
def test_thesaurus_coverage():
    print('\n--- Thesaurus: Synonym-Abdeckung ---')
    from matching_engine import JobThesaurus

    # Assistenz muss breite Gruppe haben (Bug aus Testlauf 2026-06-02)
    assistenz_syns = JobThesaurus.get_synonyms('Assistenz')
    required = {'sekretär', 'teamassistenz', 'sachbearbeiter', 'office manager'}
    missing = required - {s.lower() for s in assistenz_syns}
    if missing:
        fail(f'Assistenz-Synonymgruppe fehlt: {missing}')
    else:
        ok(f'Assistenz hat {len(assistenz_syns)} Synonyme inkl. aller Pflicht-Begriffe')

    # Business Analyst Synonymgruppe
    ba_syns = JobThesaurus.get_synonyms('Business Analyst')
    if 'analyst' in ba_syns and 'prozess' in ba_syns:
        ok(f'Business Analyst hat {len(ba_syns)} Synonyme')
    else:
        fail(f'Business Analyst Synonymgruppe unvollständig: {ba_syns}')

    # Unbekannter Begriff → nur sich selbst zurückgeben
    unknown_syns = JobThesaurus.get_synonyms('XYZUnbekannt123')
    if unknown_syns == {'xyzunbekannt123'}:
        ok('Unbekannter Begriff gibt nur sich selbst zurück')
    else:
        fail(f'Unbekannter Begriff gibt unerwartet {unknown_syns} zurück')


# ============================================================
# 12. STANDORT-FILTER: validate_pipeline_results erkennt Standort-Probleme
# ============================================================
def test_location_filter_detection():
    print('\n--- Standort-Filter: Erkennung falscher Standorte ---')

    # Jobs mit klar anderem Standort haben Score ≤ 25 laut Matching-Prompt-Regel
    # validate_pipeline_results soll NICHT selbst den Standort prüfen (das macht Gemini),
    # aber es soll erkennen wenn alle Scores zu ähnlich sind (Matching-Fallback-Signal)
    munich_jobs = [
        {'title': 'Business Analyst München', 'fit_score': 25, 'url': 'https://x.com/1', 'raw_text': 'text', 'company_name': 'X'},
        {'title': 'Data Analyst Berlin',       'fit_score': 25, 'url': 'https://y.com/2', 'raw_text': 'text', 'company_name': 'Y'},
        {'title': 'IT Analyst Hamburg',        'fit_score': 25, 'url': 'https://z.com/3', 'raw_text': 'text', 'company_name': 'Z'},
        {'title': 'Analyst Frankfurt',         'fit_score': 25, 'url': 'https://w.com/4', 'raw_text': 'text', 'company_name': 'W'},
    ]
    warnings = validate_pipeline_results(munich_jobs)
    location_warning = any('identischen Score' in w for w in warnings)
    if location_warning:
        ok('Identische Scores (Standort-Penalty) korrekt als Matching-Problem erkannt')
    else:
        fail(f'Identische Scores nicht erkannt. Warnungen: {warnings}')

    # Gemischte Scores = kein false positive
    mixed_jobs = [
        {'title': 'BA Düsseldorf', 'fit_score': 85, 'url': 'https://a.com/1', 'raw_text': 'text', 'company_name': 'A'},
        {'title': 'BA Düsseldorf', 'fit_score': 70, 'url': 'https://b.com/2', 'raw_text': 'text', 'company_name': 'B'},
        {'title': 'BA Düsseldorf', 'fit_score': 60, 'url': 'https://c.com/3', 'raw_text': 'text', 'company_name': 'C'},
        {'title': 'BA Düsseldorf', 'fit_score': 50, 'url': 'https://d.com/4', 'raw_text': 'text', 'company_name': 'D'},
    ]
    warnings_mixed = validate_pipeline_results(mixed_jobs)
    score_warnings = [w for w in warnings_mixed if 'identischen Score' in w]
    if not score_warnings:
        ok('Gemischte Scores erzeugen keinen false-positive Alarm')
    else:
        fail(f'False positive bei gemischten Scores: {score_warnings}')


# ============================================================
# 13. JOB-PFLICHTFELDER: Alle gespeicherten Jobs haben vollständige Felder
# ============================================================
def test_job_field_completeness():
    print('\n--- Job-Pflichtfelder: Vollständigkeit ---')

    REQUIRED_FIELDS = ['title', 'fit_score', 'url', 'raw_text']

    complete_job = {
        'title': 'Business Analyst (m/w/d)',
        'fit_score': 78,
        'url': 'https://audi.de/jobs/123',
        'raw_text': 'Aufgaben: Prozessanalyse. Profil: SQL-Kenntnisse.',
        'company_name': 'Audi AG',
    }
    missing = [f for f in REQUIRED_FIELDS if not complete_job.get(f)]
    if not missing:
        ok('Vollständiger Job hat alle Pflichtfelder')
    else:
        fail(f'Vollständiger Job fehlt: {missing}')

    # Kaputte Jobs mit fehlenden Feldern
    broken_jobs = [
        {'title': '', 'fit_score': 0, 'url': '', 'raw_text': '', 'company_name': ''},
        {'fit_score': 55, 'url': 'https://x.com/1', 'raw_text': 'text'},
    ]
    warnings = validate_pipeline_results(broken_jobs)
    if warnings:
        ok(f'Kaputte Jobs korrekt als Qualitätsproblem erkannt: {len(warnings)} Warnungen')
    else:
        fail('Kaputte Jobs (leere Felder) nicht erkannt')

    # Pipeline-Validator erkennt leere Beschreibung
    short_desc_jobs = [
        {'title': 'Analyst', 'fit_score': 70, 'url': 'https://a.com/1', 'raw_text': 'kurz', 'company_name': 'X'},
        {'title': 'Analyst', 'fit_score': 65, 'url': 'https://b.com/2', 'raw_text': 'noch kürzer', 'company_name': 'Y'},
    ]
    w2 = validate_pipeline_results(short_desc_jobs)
    short_warning = any('minimaler Beschreibung' in w or 'leerer' in w for w in w2)
    if short_warning:
        ok('Kurze Beschreibungen (<50 Zeichen) korrekt erkannt')
    else:
        fail(f'Kurze Beschreibungen nicht erkannt. Warnungen: {w2}')


# ============================================================
# 15. MULTIPLE LOCATIONS: parse_locations and multiple city matching
# ============================================================
def test_multiple_locations_matching():
    print('\n--- Multiple Locations: Parsing & Matching ---')
    from matching_engine import MatchingEngine, parse_locations

    # Test Parsing
    if parse_locations("München und Nürnberg") == ["München", "Nürnberg"]:
        ok('parse_locations("München und Nürnberg") -> ["München", "Nürnberg"]')
    else:
        fail(f'Failed parsing "München und Nürnberg": {parse_locations("München und Nürnberg")}')

    if parse_locations("München, Nürnberg; Berlin") == ["München", "Nürnberg", "Berlin"]:
        ok('parse_locations("München, Nürnberg; Berlin") -> ["München", "Nürnberg", "Berlin"]')
    else:
        fail(f'Failed parsing: {parse_locations("München, Nürnberg; Berlin")}')

    # Test Rule-based matching location penalty
    profile = {
        "skills": ["Python"],
        "target_roles": ["Python Developer"],
        "locations": ["München", "Nürnberg"],
        "radius_km": 25
    }

    # Job in Munich -> no penalty (score should be reasonably high, e.g., > 30)
    job_munich = "Softwareentwickler Python in München gesucht. Stack: Git, SQL."
    eval_m = MatchingEngine._rule_based_matching(job_munich, profile)
    if eval_m.fit_score > 30:
        ok(f'Job in München not penalized (score: {eval_m.fit_score})')
    else:
        fail(f'Job in München penalized (score: {eval_m.fit_score})')

    # Job in Nuremberg -> no penalty
    job_nuremberg = "Softwareentwickler Python in Nürnberg gesucht. Stack: Git, SQL."
    eval_n = MatchingEngine._rule_based_matching(job_nuremberg, profile)
    if eval_n.fit_score > 30:
        ok(f'Job in Nürnberg not penalized (score: {eval_n.fit_score})')
    else:
        fail(f'Job in Nürnberg penalized (score: {eval_n.fit_score})')

    # Job in Berlin -> penalty (score should be <= 25)
    job_berlin = "Softwareentwickler Python in Berlin gesucht. Stack: Git, SQL."
    eval_b = MatchingEngine._rule_based_matching(job_berlin, profile)
    if eval_b.fit_score <= 25:
        ok(f'Job in Berlin correctly penalized (score: {eval_b.fit_score})')
    else:
        fail(f'Job in Berlin not penalized (score: {eval_b.fit_score})')


# ============================================================
# MAIN
# ============================================================
async def main():
    print('=' * 60)
    if UNIT_ONLY:
        print('  JOBRADAR UNIT-TESTS (kein Netzwerk)')
    else:
        print('  JOBRADAR QUALITÄTS-REGRESSIONS-TESTS')
    print('=' * 60)

    test_dom_section_headers()
    test_dom_apply_urls()
    test_keyword_filter()
    test_deduplication()
    test_pipeline_validation()
    test_ba_text_aus_eckdaten()
    await test_kein_gemini_weg()
    test_titel_klammer()
    test_compound_keyword_matching()
    test_json_ld_extraction()
    test_multi_source_confidence()
    test_thesaurus_coverage()
    test_location_filter_detection()
    test_job_field_completeness()
    test_multiple_locations_matching()

    if not UNIT_ONLY:
        await test_ba_api_no_ausbildung()

    print()
    print('=' * 60)
    if FAIL == 0:
        print(f'  ALLE {PASS} TESTS BESTANDEN')
    else:
        print(f'  {PASS} bestanden, {FAIL} FEHLGESCHLAGEN')
    print('=' * 60)
    return FAIL


if __name__ == '__main__':
    failures = asyncio.run(main())
    sys.exit(failures)
