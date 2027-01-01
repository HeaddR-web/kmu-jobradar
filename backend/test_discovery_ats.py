"""
test_discovery_ats.py — U7-Tests für die Detection-first-ATS-Entdeckung.

Bespoke-Stil: def test_*, [OK]/[FAIL], PASS/FAIL-Zähler, raise SystemExit am Ende.
ALLE HTTP-Aufrufe sind gemockt (httpx.AsyncClient monkeypatched) — KEINE Live-Calls.

Abgedeckt:
  - Erkennung per URL-Suffix routet zum korrekten Anbieter
  - Erkennung per script[src]-Fingerprint extrahiert Token/Slug
  - Personio-XML-Mock -> Stellen mit gültigen String-URLs
  - Greenhouse/Lever/Recruitee-JSON-Mocks -> Stellen
  - __NEXT_DATA__-HTML -> Stellen ohne JS-Rendering
  - unbekanntes/bespoke System -> generischer DOM-Fallback, kein Crash
  - JSON-LD-`identifier` als dict wird NIE die Job-URL (Regression E2E-Crash)
  - Erkennung billig-zuerst: bekanntes URL-Suffix löst KEINEN HTML-GET aus
"""
import asyncio
import json

import ats_router
import egress
from ats_router import (
    ASHBY,
    GREENHOUSE,
    LEVER,
    PERSONIO,
    RECRUITEE,
    WORKABLE,
    compare_yield,
    detect,
    detect_by_fingerprint,
    detect_by_suffix,
    extract_jobs,
)
from dom_segmenter import DOMSegmenter

PASS = 0
FAIL = 0


def check(cond, label):
    global PASS, FAIL
    if cond:
        PASS += 1
        print(f"[OK]   {label}")
    else:
        FAIL += 1
        print(f"[FAIL] {label}")


def run(coro):
    return asyncio.run(coro)


# --------------------------------------------------------------------------- #
# Mock-Infrastruktur: ein fakes httpx.AsyncClient, das URL -> (status, body) mappt.
# --------------------------------------------------------------------------- #

class FakeResponse:
    def __init__(self, status_code=200, text="", content_type="application/json",
                 location=None, headers=None):
        self.status_code = status_code
        self.text = text
        self.headers = {"content-type": content_type}
        if location:
            self.headers["location"] = location
        if headers:
            self.headers.update(headers)
        self.url = ""

    @property
    def content(self):
        return self.text.encode("utf-8", "replace")

    @property
    def is_redirect(self):
        return self.status_code in (301, 302, 303, 307, 308)

    def json(self):
        return json.loads(self.text)

    async def aiter_bytes(self, chunk_size=65536):
        data = self.content
        for i in range(0, len(data), chunk_size):
            yield data[i:i + chunk_size]


class _FakeStreamCtx:
    """Async-Context-Manager-Hülle für client.stream(...)."""

    def __init__(self, resp):
        self._resp = resp

    async def __aenter__(self):
        return self._resp

    async def __aexit__(self, *args):
        return False


class FakeAsyncClient:
    """Ersetzt httpx.AsyncClient. routes: dict url-substring -> FakeResponse.
    Zählt jeden GET in get_calls (für den 'billig-zuerst'-Test)."""

    routes = {}
    get_calls = []

    def __init__(self, *args, **kwargs):
        pass

    async def __aenter__(self):
        return self

    async def __aexit__(self, *args):
        return False

    async def aclose(self):
        return None

    async def get(self, url, **kwargs):
        FakeAsyncClient.get_calls.append(url)
        for key, resp in FakeAsyncClient.routes.items():
            if key in url:
                return resp
        return FakeResponse(status_code=404, text="", content_type="text/html")

    def stream(self, method, url, **kwargs):
        # Spiegelt httpx.AsyncClient.stream: synchroner Aufruf -> Async-CM.
        FakeAsyncClient.get_calls.append(url)
        for key, resp in FakeAsyncClient.routes.items():
            if key in url:
                resp.url = url
                return _FakeStreamCtx(resp)
        return _FakeStreamCtx(FakeResponse(status_code=404, text="", content_type="text/html"))


_REAL_ASYNC_CLIENT = egress.httpx.AsyncClient


def install_routes(routes):
    FakeAsyncClient.routes = routes
    FakeAsyncClient.get_calls = []
    egress.httpx.AsyncClient = FakeAsyncClient


def restore_httpx():
    egress.httpx.AsyncClient = _REAL_ASYNC_CLIENT


# --------------------------------------------------------------------------- #
# DNS-Mock: der SSRF-Egress-Guard löst Hosts via _resolve_host_ips auf. Wir
# monkeypatchen den Resolver, damit die GESAMTE Suite OFFLINE und deterministisch
# läuft (keine echten DNS-Lookups). Default: jeder Host ist eine öffentliche IP.
# --------------------------------------------------------------------------- #

_REAL_RESOLVER = egress._resolve_host_ips

# host -> [ip, ...]. Hosts ohne Eintrag gelten als öffentlich (93.184.216.34).
_DNS_MAP = {}


def _fake_resolver(host):
    return _DNS_MAP.get(host, ["93.184.216.34"])  # genuine öffentliche IP (offline-deterministisch)


def install_resolver(dns_map=None):
    global _DNS_MAP
    _DNS_MAP = dns_map or {}
    egress._resolve_host_ips = _fake_resolver


def restore_resolver():
    egress._resolve_host_ips = _REAL_RESOLVER


# Resolver global mocken: alle Tests laufen ohne Live-DNS.
install_resolver()


# --------------------------------------------------------------------------- #
# Tests
# --------------------------------------------------------------------------- #

def test_detect_by_suffix_routes_provider():
    cases = [
        ("https://acme.jobs.personio.de", PERSONIO, "acme"),
        ("https://acme.recruitee.com", RECRUITEE, "acme"),
        ("https://jobs.lever.co/acme", LEVER, "acme"),
        ("https://boards.greenhouse.io/acmecorp", GREENHOUSE, "acmecorp"),
        ("https://acme.ashbyhq.com", ASHBY, "acme"),
        ("https://acme.workable.com", WORKABLE, "acme"),
    ]
    for url, prov, ident in cases:
        d = detect_by_suffix(url)
        check(d.provider == prov and d.identifier == ident and d.via == "suffix",
              f"suffix {url} -> {prov}/{ident} (got {d.provider}/{d.identifier})")


def test_detect_by_fingerprint_extracts_token():
    gh_html = '<html><head><script src="https://boards.greenhouse.io/embed/job_board?for=acmecorp"></script></head></html>'
    d = detect_by_fingerprint(gh_html)
    check(d.provider == GREENHOUSE and d.identifier == "acmecorp",
          f"fingerprint greenhouse -> {d.provider}/{d.identifier}")

    lever_html = '<html><body><script src="https://jobs.lever.co/superslug/main.js"></script></body></html>'
    d2 = detect_by_fingerprint(lever_html)
    check(d2.provider == LEVER and d2.identifier == "superslug",
          f"fingerprint lever -> {d2.provider}/{d2.identifier}")

    rec_html = '<script src="https://wonderco.recruitee.com/api/offers.js"></script>'
    d3 = detect_by_fingerprint(rec_html)
    check(d3.provider == RECRUITEE and d3.identifier == "wonderco",
          f"fingerprint recruitee -> {d3.provider}/{d3.identifier}")


def test_personio_xml_extractor():
    xml = """<?xml version="1.0"?>
    <workzag-jobs>
      <position>
        <id>12345</id>
        <name>Senior Python Entwickler (m/w/d)</name>
        <office>Düsseldorf</office>
        <jobDescriptions>
          <jobDescription><name>Aufgaben</name><value>Du baust Scraper.</value></jobDescription>
        </jobDescriptions>
      </position>
      <position>
        <id>67890</id>
        <name>Data Analyst</name>
        <office>Remote</office>
        <jobDescriptions><jobDescription><value>SQL und Python.</value></jobDescription></jobDescriptions>
      </position>
    </workzag-jobs>"""
    install_routes({"acme.jobs.personio.de/xml": FakeResponse(200, xml, "application/xml")})
    jobs = run(ats_router.extract_personio(FakeAsyncClient(), "acme"))
    restore_httpx()
    check(len(jobs) == 2, f"personio: 2 Stellen (got {len(jobs)})")
    if jobs:
        all_str = all(isinstance(u, str) and u.startswith("https://") for _, u in jobs)
        check(all_str, "personio: alle Job-URLs sind echte https-Strings")
        check("Senior Python" in jobs[0][0], "personio: Titel im Text enthalten")


def test_greenhouse_json_extractor():
    body = json.dumps({"jobs": [
        {"title": "Backend Engineer", "absolute_url": "https://boards.greenhouse.io/acme/jobs/111",
         "location": {"name": "Berlin"}, "content": "Wir suchen dich."},
        {"title": "Frontend Engineer", "absolute_url": "https://boards.greenhouse.io/acme/jobs/222",
         "location": {"name": "Remote"}, "content": "React."},
    ]})
    install_routes({"boards-api.greenhouse.io/v1/boards/acme/jobs": FakeResponse(200, body)})
    jobs = run(ats_router.extract_greenhouse(FakeAsyncClient(), "acme"))
    restore_httpx()
    check(len(jobs) == 2, f"greenhouse: 2 Stellen (got {len(jobs)})")
    check(all(isinstance(u, str) and u.startswith("http") for _, u in jobs),
          "greenhouse: alle URLs echte Strings")
    # Manche Server stellen dem JSON eine unsichtbare Kennung voran (BOM).
    install_routes({"boards-api.greenhouse.io/v1/boards/acme/jobs": FakeResponse(200, "\ufeff" + body)})
    jobs = run(ats_router.extract_greenhouse(FakeAsyncClient(), "acme"))
    check(len(jobs) == 2, f"greenhouse: 2 Stellen trotz BOM (got {len(jobs)})")


def test_lever_json_extractor():
    body = json.dumps([
        {"text": "Sales Manager", "hostedUrl": "https://jobs.lever.co/acme/abc",
         "categories": {"location": "Köln"}, "descriptionPlain": "Verkauf."},
    ])
    install_routes({"api.lever.co/v0/postings/acme": FakeResponse(200, body)})
    jobs = run(ats_router.extract_lever(FakeAsyncClient(), "acme"))
    restore_httpx()
    check(len(jobs) == 1 and jobs[0][1] == "https://jobs.lever.co/acme/abc",
          f"lever: 1 Stelle mit korrekter URL (got {jobs})")


def test_recruitee_json_extractor():
    body = json.dumps({"offers": [
        {"title": "UX Designer", "careers_url": "https://acme.recruitee.com/o/ux-designer",
         "location": "Hamburg", "description": "Design."},
        {"title": "QA Engineer", "careers_url": "https://acme.recruitee.com/o/qa",
         "location": "Remote", "description": "Tests."},
    ]})
    install_routes({"acme.recruitee.com/api/offers": FakeResponse(200, body)})
    jobs = run(ats_router.extract_recruitee(FakeAsyncClient(), "acme"))
    restore_httpx()
    check(len(jobs) == 2, f"recruitee: 2 Stellen (got {len(jobs)})")
    check(jobs[0][1].startswith("https://acme.recruitee.com"),
          "recruitee: Job-URL aus careers_url")


def test_next_data_html_no_js():
    next_json = {
        "props": {"pageProps": {"jobs": [
            {"title": "Cloud Architect", "url": "/jobs/cloud-architect",
             "description": "Du designst Cloud-Infrastruktur und betreust Kubernetes."},
            {"title": "DevOps Engineer", "applyUrl": "https://acme.com/apply/devops",
             "description": "CI/CD-Pipelines und Terraform."},
        ]}}
    }
    html = ('<html><body><div id="root"></div>'
            f'<script id="__NEXT_DATA__" type="application/json">{json.dumps(next_json)}</script>'
            '</body></html>')
    jobs = DOMSegmenter._extract_next_data_jobs(html, "https://acme.com")
    check(len(jobs) == 2, f"__NEXT_DATA__: 2 Stellen ohne JS (got {len(jobs)})")
    if len(jobs) == 2:
        check(jobs[0][1] == "https://acme.com/jobs/cloud-architect",
              "__NEXT_DATA__: relative URL korrekt absolutiert")
        check(all(isinstance(u, str) for _, u in jobs), "__NEXT_DATA__: alle URLs Strings")
    # auch über die öffentliche segment_html-Phase 1b erreichbar
    seg = DOMSegmenter.segment_html(html, "https://acme.com")
    check(len(seg) == 2, f"segment_html nutzt __NEXT_DATA__-Phase (got {len(seg)})")


def test_unknown_site_falls_back_no_crash():
    # bespoke Seite ohne ATS-Fingerprint, ohne __NEXT_DATA__/JSON-LD
    html = "<html><body><h1>Willkommen</h1><p>Wir sind eine Firma.</p></body></html>"
    install_routes({"bespoke-firma.de": FakeResponse(200, html, "text/html")})
    jobs, det = run(extract_jobs("https://bespoke-firma.de"))
    restore_httpx()
    check(jobs == [] and not det.found,
          f"bespoke: kein ATS-Treffer, leere Liste (Aufrufer-Fallback) (got {len(jobs)})")
    # generische DOM-Heuristik crasht auf der Seite nicht
    try:
        seg = DOMSegmenter.segment_html(html, "https://bespoke-firma.de")
        check(isinstance(seg, list), "bespoke: generische DOM-Heuristik kein Crash")
    except Exception as e:
        check(False, f"bespoke: generische DOM-Heuristik crasht: {e}")


def test_jsonld_identifier_dict_regression():
    # Regression E2E-Crash: identifier ist ein PropertyValue-dict, kein String.
    jsonld = {
        "@type": "JobPosting",
        "title": "Projektmanager (m/w/d)",
        "description": "Du leitest Projekte und koordinierst Teams im Tagesgeschäft.",
        "identifier": {"@type": "PropertyValue", "name": "REQ-123", "value": 123},
        # KEIN top-level url -> muss auf base_url zurückfallen, NIE auf das dict
    }
    html = (f'<html><head><script type="application/ld+json">{json.dumps(jsonld)}</script>'
            '</head><body></body></html>')
    jobs = DOMSegmenter._extract_json_ld_jobs(html, "https://acme.de/karriere")
    check(len(jobs) == 1, f"jsonld: 1 Stelle (got {len(jobs)})")
    if jobs:
        url = jobs[0][1]
        check(isinstance(url, str), "jsonld: URL ist ein String, NIE ein dict (Regression)")
        check(url == "https://acme.de/karriere",
              f"jsonld: identifier-dict wird nicht zur URL, Fallback auf base (got {url!r})")


def test_detection_is_cheap_first():
    # bekanntes URL-Suffix darf KEINEN HTML-GET auslösen
    install_routes({})  # leere Routen -> jeder GET wäre sofort sichtbar
    det = run(detect("https://acme.jobs.personio.de", FakeAsyncClient()))
    restore_httpx()
    check(det.provider == PERSONIO and det.via == "suffix",
          f"cheap-first: Suffix-Erkennung (got {det.provider}/{det.via})")
    check(len(FakeAsyncClient.get_calls) == 0,
          f"cheap-first: KEIN HTML-GET bei bekanntem Suffix (got {len(FakeAsyncClient.get_calls)} GETs)")


def test_full_extract_jobs_personio_end_to_end():
    xml = """<?xml version="1.0"?>
    <workzag-jobs><position><id>1</id><name>Tester</name><office>Essen</office>
    <jobDescriptions><jobDescription><value>Du testest.</value></jobDescription></jobDescriptions>
    </position></workzag-jobs>"""
    install_routes({"acme.jobs.personio.de/xml": FakeResponse(200, xml, "application/xml")})
    jobs, det = run(extract_jobs("https://acme.jobs.personio.de"))
    n_html_gets = sum(1 for c in FakeAsyncClient.get_calls if "/xml" not in c)
    restore_httpx()
    check(det.provider == PERSONIO and len(jobs) == 1,
          f"e2e personio: erkannt + 1 Stelle (got {det.provider}/{len(jobs)})")
    check(n_html_gets == 0, "e2e personio: kein zusätzlicher HTML-Probe-GET (cheap-first)")


def test_ashby_canonical_path_form():
    # Finding 1: kanonische Ashby-URL trägt den Board-Slug im PFAD, nicht im Host.
    # Suffix-Erkennung: jobs.ashbyhq.com/acmecorp -> board "acmecorp" (NICHT "jobs").
    d = detect_by_suffix("https://jobs.ashbyhq.com/acmecorp")
    check(d.provider == ASHBY and d.identifier == "acmecorp" and d.via == "suffix",
          f"ashby path-form suffix -> {d.provider}/{d.identifier} (erwartet ashby/acmecorp)")

    # Subdomain-Form bleibt erhalten (Regression-Schutz).
    d_sub = detect_by_suffix("https://acme.ashbyhq.com")
    check(d_sub.provider == ASHBY and d_sub.identifier == "acme",
          f"ashby subdomain-form suffix -> {d_sub.provider}/{d_sub.identifier} (erwartet ashby/acme)")

    # Fingerprint: <a href="https://jobs.ashbyhq.com/acmecorp"> -> "acmecorp".
    fp_html = '<html><body><a href="https://jobs.ashbyhq.com/acmecorp">Karriere</a></body></html>'
    d_fp = detect_by_fingerprint(fp_html)
    check(d_fp.provider == ASHBY and d_fp.identifier == "acmecorp",
          f"ashby fingerprint path -> {d_fp.provider}/{d_fp.identifier} (erwartet ashby/acmecorp)")

    # extract routet zum Board "acmecorp" (api.ashbyhq.com/.../job-board/acmecorp).
    body = json.dumps({"jobs": [
        {"title": "Platform Engineer", "location": "Berlin",
         "jobUrl": "https://jobs.ashbyhq.com/acmecorp/abc", "descriptionPlain": "Du baust Plattformen."},
    ]})
    install_routes({"job-board/acmecorp": FakeResponse(200, body)})
    jobs, det = run(extract_jobs("https://jobs.ashbyhq.com/acmecorp"))
    routed_to_acmecorp = any("job-board/acmecorp" in c for c in FakeAsyncClient.get_calls)
    restore_httpx()
    check(det.provider == ASHBY and det.identifier == "acmecorp" and len(jobs) == 1,
          f"ashby e2e: erkannt als acmecorp + 1 Stelle (got {det.provider}/{det.identifier}/{len(jobs)})")
    check(routed_to_acmecorp, "ashby e2e: Extraktor ruft job-board/acmecorp (nicht /jobs)")


def test_workable_canonical_embeds():
    # Finding 2: whr-embed-Widget trägt den Account NUR im data-account-Attribut.
    # Das begleitende embed.js auf www.workable.com darf NICHT "www" liefern.
    widget_html = (
        '<html><body>'
        '<div class="whr-embed" data-account="acmecorp"></div>'
        '<script src="https://www.workable.com/assets/embed.js"></script>'
        '</body></html>'
    )
    d1 = detect_by_fingerprint(widget_html)
    check(d1.provider == WORKABLE and d1.identifier == "acmecorp",
          f"workable whr-embed -> {d1.provider}/{d1.identifier} (erwartet workable/acmecorp, NICHT www)")

    # apply.workable.com/{account}-Link -> "acmecorp" (NICHT "apply").
    apply_html = '<html><body><a href="https://apply.workable.com/acmecorp/">Jobs</a></body></html>'
    d2 = detect_by_fingerprint(apply_html)
    check(d2.provider == WORKABLE and d2.identifier == "acmecorp",
          f"workable apply-link -> {d2.provider}/{d2.identifier} (erwartet workable/acmecorp, NICHT apply)")

    # Subdomain-Form {account}.workable.com bleibt erhalten (Regression-Schutz).
    sub = detect_by_suffix("https://acme.workable.com")
    check(sub.provider == WORKABLE and sub.identifier == "acme",
          f"workable subdomain-form -> {sub.provider}/{sub.identifier} (erwartet workable/acme)")
    sub_fp = detect_by_fingerprint('<script src="https://acme.workable.com/x.js"></script>')
    check(sub_fp.provider == WORKABLE and sub_fp.identifier == "acme",
          f"workable subdomain fingerprint -> {sub_fp.provider}/{sub_fp.identifier} (erwartet workable/acme)")


def test_ssrf_egress_guard():
    # Finding 3: is_safe_public_url blockiert nicht-öffentliche Ziele (fail-closed),
    # erlaubt aber normale öffentliche Hosts. DNS ist gemockt -> offline.
    install_resolver({
        "internal.evil.test": ["10.0.0.5"],          # private -> blockiert
        "public.example.test": ["93.184.216.34"],    # öffentlich -> erlaubt
    })
    try:
        # Literal-IPs (kein DNS nötig)
        check(egress.is_safe_public_url("http://127.0.0.1/") is False,
              "guard: 127.0.0.1 (loopback) blockiert")
        check(egress.is_safe_public_url("http://169.254.169.254/") is False,
              "guard: 169.254.169.254 (Cloud-Metadaten/link-local) blockiert")
        check(egress.is_safe_public_url("http://10.0.0.5/") is False,
              "guard: 10.0.0.5 (privat) blockiert")
        check(egress.is_safe_public_url("http://192.168.1.1/") is False,
              "guard: 192.168.1.1 (privat) blockiert")
        check(egress.is_safe_public_url("http://[::1]/") is False,
              "guard: ::1 (IPv6 loopback) blockiert")
        # Host der via DNS auf eine private IP zeigt
        check(egress.is_safe_public_url("http://internal.evil.test/") is False,
              "guard: Host mit privater DNS-Auflösung blockiert")
        # localhost (löst typ. auf loopback auf -> via Map)
        install_resolver({"localhost": ["127.0.0.1"], "public.example.test": ["93.184.216.34"]})
        check(egress.is_safe_public_url("http://localhost/") is False,
              "guard: localhost blockiert")
        # Nicht-http(s)-Schema
        check(egress.is_safe_public_url("file:///etc/passwd") is False,
              "guard: nicht-http(s)-Schema blockiert")
        check(egress.is_safe_public_url("ftp://public.example.test/") is False,
              "guard: ftp-Schema blockiert")
        # leere/kaputte Eingabe -> fail-closed
        check(egress.is_safe_public_url("") is False, "guard: leere URL blockiert")
        # Normaler öffentlicher Host -> erlaubt
        check(egress.is_safe_public_url("https://public.example.test/karriere") is True,
              "guard: normaler öffentlicher Host erlaubt")
    finally:
        install_resolver()  # globalen Default-Resolver wiederherstellen

    # Der Probe/Extraktor verweigert den Abruf eines blockierten Ziels.
    install_resolver({"blocked.evil.test": ["169.254.169.254"]})
    install_routes({"blocked.evil.test": FakeResponse(200, "<html></html>", "text/html")})
    html = run(ats_router._probe_html(FakeAsyncClient(), "http://blocked.evil.test"))
    probe_fetched = any("blocked.evil.test" in c for c in FakeAsyncClient.get_calls)
    restore_httpx()
    install_resolver()
    check(html == "" and not probe_fetched,
          "guard: _probe_html verweigert Abruf eines blockierten Hosts (kein GET)")


def test_compare_yield_baseline_offline():
    # Baseline-Utility ohne Live-Netz: crawl_fn/segment_fn injiziert.
    xml = """<?xml version="1.0"?>
    <workzag-jobs><position><id>1</id><name>Rolle A</name><office>Bonn</office>
    <jobDescriptions><jobDescription><value>Text.</value></jobDescription></jobDescriptions>
    </position></workzag-jobs>"""
    install_routes({"acme.jobs.personio.de/xml": FakeResponse(200, xml, "application/xml")})

    async def fake_crawl(url, **kwargs):
        return {url: "<html><body><h1>x</h1></body></html>"}

    def fake_segment(html, base=""):
        return [("Generischer Job\nText", base)]

    report = run(compare_yield(
        ["https://acme.jobs.personio.de"], crawl_fn=fake_crawl, segment_fn=fake_segment,
    ))
    restore_httpx()
    entry = report.get("https://acme.jobs.personio.de", {})
    check(entry.get("ats") == 1 and entry.get("provider") == PERSONIO,
          f"baseline: ATS-Yield gezählt (got {entry})")
    check(report["_total"]["ats_companies_with_jobs"] == 1,
          "baseline: Aggregat-Zähler korrekt")


# --------------------------------------------------------------------------- #
# Neue No-Auth-Provider (SmartRecruiters, BambooHR, Teamtailor) — U1/U2/U3
# --------------------------------------------------------------------------- #

def test_smartrecruiters_extractor():
    # Detection: Suffix (companyId im Pfad) + Fingerprint.
    d = detect_by_suffix("https://jobs.smartrecruiters.com/AcmeCorp")
    check(d.provider == ats_router.SMARTRECRUITERS and d.identifier == "AcmeCorp",
          f"smartrecruiters suffix -> {d.provider}/{d.identifier} (erwartet AcmeCorp)")
    d_fp = detect_by_fingerprint(
        '<script src="https://api.smartrecruiters.com/v1/companies/AcmeCorp/postings"></script>')
    check(d_fp.provider == ats_router.SMARTRECRUITERS and d_fp.identifier == "AcmeCorp",
          f"smartrecruiters fingerprint -> {d_fp.provider}/{d_fp.identifier}")

    # Liste (2 Postings) + Detail-Anreicherung.
    lst = json.dumps({"content": [
        {"id": "111", "name": "Backend Engineer", "location": {"city": "München"}},
        {"id": "222", "name": "Data Analyst", "location": {"city": "Remote"}},
    ]})
    detail1 = json.dumps({"jobAd": {"sections": {"jobDescription": {"text": "Du baust APIs."}}}})
    detail2 = json.dumps({"jobAd": {"sections": {"jobDescription": {"text": "Du baust Dashboards."}}}})
    install_routes({
        "/v1/companies/AcmeCorp/postings/111": FakeResponse(200, detail1),
        "/v1/companies/AcmeCorp/postings/222": FakeResponse(200, detail2),
        "/v1/companies/AcmeCorp/postings": FakeResponse(200, lst),
    })
    jobs = run(ats_router.extract_smartrecruiters(FakeAsyncClient(), "AcmeCorp"))
    restore_httpx()
    check(len(jobs) == 2, f"smartrecruiters: 2 Stellen (got {len(jobs)})")
    if len(jobs) == 2:
        check(all(isinstance(u, str) and u.startswith("https://jobs.smartrecruiters.com/AcmeCorp")
                  for _, u in jobs), "smartrecruiters: Job-URLs korrekt aufgebaut")
        check("Du baust APIs." in jobs[0][0] and "Backend Engineer" in jobs[0][0],
              "smartrecruiters: Detail-Volltext an Listen-Kurzfassung angereichert")


def test_smartrecruiters_detail_cap_and_fallback():
    # Mehr Postings als der Cap -> nur DETAIL_FETCH_CAP Detail-Calls; Rest behält Kurzfassung.
    n = ats_router.DETAIL_FETCH_CAP + 3
    content = [{"id": str(i), "name": f"Rolle {i}", "location": {"city": "Köln"}} for i in range(n)]
    install_routes({
        "/v1/companies/Big/postings": FakeResponse(200, json.dumps({"content": content})),
        # KEINE Detail-Routen -> jeder Detail-GET ist 404 -> Fallback auf Kurzfassung.
    })
    jobs = run(ats_router.extract_smartrecruiters(FakeAsyncClient(), "Big"))
    detail_calls = sum(1 for c in FakeAsyncClient.get_calls if "/postings/" in c)
    restore_httpx()
    check(len(jobs) == n, f"smartrecruiters cap: alle {n} Stellen erhalten (got {len(jobs)})")
    check(detail_calls == ats_router.DETAIL_FETCH_CAP,
          f"smartrecruiters cap: genau {ats_router.DETAIL_FETCH_CAP} Detail-Calls (got {detail_calls})")
    check(all(t and isinstance(u, str) for t, u in jobs),
          "smartrecruiters cap: Detail-404 lässt Job mit Kurzfassung bestehen (kein Drop)")


def test_bamboohr_extractor():
    # Liste 200 -> 2 Stellen.
    lst = json.dumps({"meta": {"totalCount": 2}, "result": [
        {"id": 11, "jobOpeningName": "Recruiter", "location": {"city": "Berlin"}},
        {"id": 22, "jobOpeningName": "Sales Rep", "location": {"city": "Hamburg"}},
    ]})
    install_routes({
        "/careers/11/detail": FakeResponse(200, json.dumps({"result": {"description": "Du rekrutierst."}})),
        "/careers/22/detail": FakeResponse(200, json.dumps({"result": {"description": "Du verkaufst."}})),
        "acme.bamboohr.com/careers/list": FakeResponse(200, lst),
    })
    jobs = run(ats_router.extract_bamboohr(FakeAsyncClient(), "acme"))
    restore_httpx()
    check(len(jobs) == 2, f"bamboohr: 2 Stellen (got {len(jobs)})")
    check(any("Du rekrutierst." in t for t, _ in jobs), "bamboohr: Detail-Volltext angereichert")

    # 302 auf der Liste -> kein Mandant -> [].
    install_routes({"acme.bamboohr.com/careers/list":
                    FakeResponse(302, "", "text/html", location="https://www.bamboohr.com/")})
    jobs_302 = run(ats_router.extract_bamboohr(FakeAsyncClient(), "acme"))
    restore_httpx()
    check(jobs_302 == [], f"bamboohr: 302 -> [] (Nicht-Mandant) (got {len(jobs_302)})")

    # totalCount 0 -> [] (Mandant ohne offene Stellen, kein Fehler).
    install_routes({"acme.bamboohr.com/careers/list":
                    FakeResponse(200, json.dumps({"meta": {"totalCount": 0}, "result": []}))})
    jobs_empty = run(ats_router.extract_bamboohr(FakeAsyncClient(), "acme"))
    restore_httpx()
    check(jobs_empty == [], f"bamboohr: totalCount 0 -> [] (got {len(jobs_empty)})")


def test_teamtailor_rss_extractor():
    rss = """<?xml version="1.0" encoding="UTF-8"?>
    <rss version="2.0"><channel>
      <item><title>Frontend Developer</title>
        <link>https://acme.teamtailor.com/jobs/123</link>
        <description>React und TypeScript.</description></item>
      <item><title>Backend Developer</title>
        <link>https://acme.teamtailor.com/jobs/456</link>
        <description>Go und Postgres.</description></item>
    </channel></rss>"""
    install_routes({"acme.teamtailor.com/jobs.rss": FakeResponse(200, rss, "application/rss+xml")})
    jobs = run(ats_router.extract_teamtailor(FakeAsyncClient(), "acme"))
    restore_httpx()
    check(len(jobs) == 2, f"teamtailor: 2 Stellen aus RSS (got {len(jobs)})")
    if len(jobs) == 2:
        check(jobs[0][1] == "https://acme.teamtailor.com/jobs/123",
              "teamtailor: Job-URL aus <link>")
        check("Frontend Developer" in jobs[0][0], "teamtailor: Titel im Text")

    # Suffix-Detection.
    d = detect_by_suffix("https://acme.teamtailor.com")
    check(d.provider == ats_router.TEAMTAILOR and d.identifier == "acme",
          f"teamtailor suffix -> {d.provider}/{d.identifier}")


def test_teamtailor_xxe_safe():
    # XXE/DTD-Payload muss abgewiesen werden: [] zurück, KEIN Dateizugriff/keine Expansion.
    xxe = ('<?xml version="1.0"?>\n'
           '<!DOCTYPE rss [<!ENTITY xxe SYSTEM "file:///etc/passwd">]>\n'
           '<rss version="2.0"><channel><item><title>&xxe;</title>'
           '<link>https://acme.teamtailor.com/jobs/1</link></item></channel></rss>')
    install_routes({"acme.teamtailor.com/jobs.rss": FakeResponse(200, xxe, "application/rss+xml")})
    jobs = run(ats_router.extract_teamtailor(FakeAsyncClient(), "acme"))
    restore_httpx()
    check(jobs == [], f"teamtailor XXE: DTD/Entity-Payload -> [] (kein Crash, kein Leak) (got {jobs})")

    # Leerer / kaputter Feed -> [] (kein Crash).
    install_routes({"acme.teamtailor.com/jobs.rss": FakeResponse(200, "<rss><channel></channel></rss>")})
    empty = run(ats_router.extract_teamtailor(FakeAsyncClient(), "acme"))
    restore_httpx()
    check(empty == [], "teamtailor: leerer Feed -> []")
    install_routes({"acme.teamtailor.com/jobs.rss": FakeResponse(200, "<rss><broken")})
    malformed = run(ats_router.extract_teamtailor(FakeAsyncClient(), "acme"))
    restore_httpx()
    check(malformed == [], "teamtailor: malformed XML -> [] (kein Crash)")


# Aufbau wie auf echten Karriereseiten (01.01.2027), Firma und Stellen erfunden.
SOFTGARDEN_LISTE = """<div class="matchContainer">
  <div class="matchElement matchHeadline"><div class="matchValue title">Titel</div></div>
  <div class="outputContainer">
    <div class="matchElement" id="job_id_111">
      <div class="matchValue date">30.11.26</div><div target="_blank" class="matchValue title">
        <a href="../job/111/IT-Support?jobDbPVId=1&amp;l=de" target="_blank">IT Support 1st &amp; 2nd Level (m/w/d)</a>
      </div><div class="matchValue audience">Berufseinsteiger</div><div class="matchValue ProjectGeoLocationCity">
        <div><div class="location-container"><span class="location-view-item">Lübeck,</span></div></div>
        <div><div class="location-container"><span class="location-view-item">Hamburg</span></div></div>
      </div></div><div class="matchElement" id="job_id_222"><div class="matchValue title">
        <a href="../job/222/Verkauf?l=de">Verkauf (m/w/d)</a></div></div>
  </div></div>"""
SOFTGARDEN_STELLE = """<html><script type="application/ld+json">{"@type": "JobPosting",
  "title": "IT Support 1st & 2nd Level (m/w/d)", "description": "<p>Du hilfst den <b>Kollegen</b> der W&amp;B.</p><ul><li>Java</li><li>Linux</li></ul>",
  "baseSalary": {"value": {"minValue": 0.0, "maxValue": 0.0}},
  "jobLocation": {"address": {"addressLocality": "Lübeck"}}}</script></html>"""


def test_softgarden_extractor():
    install_routes({
        "acme.softgarden.io/job/111": FakeResponse(200, SOFTGARDEN_STELLE, "text/html"),
        "acme.softgarden.io/de/vacancies": FakeResponse(200, SOFTGARDEN_LISTE, "text/html"),
    })
    jobs = run(ats_router.extract_softgarden(FakeAsyncClient(), "acme"))
    restore_httpx()
    check(len(jobs) == 2, f"softgarden: 2 Stellen, Kopfzeile zählt nicht (got {len(jobs)})")
    if len(jobs) == 2:
        check(jobs[0][0].startswith("IT Support 1st & 2nd Level (m/w/d)\nOrt: Lübeck, Hamburg\n"),
              f"softgarden: Titel und beide Orte aus der Liste (got {jobs[0][0][:80]!r})")
        volltext = " ".join(jobs[0][0].split())
        check("Du hilfst den Kollegen der W&B. Java Linux" in volltext and "<" not in volltext,
              f"softgarden: Volltext der Einzelseite ohne HTML-Tags (got {volltext[-60:]!r})")
        check(jobs[0][1] == "https://acme.softgarden.io/job/111?l=de", f"softgarden: Link (got {jobs[0][1]})")
        check(jobs[1][0] == "Verkauf (m/w/d)", "softgarden: ohne Ort und Einzelseite bleibt der Titel")

    # Unbekannte Firma: softgarden antwortet mit 404.
    install_routes({})
    unknown = run(ats_router.extract_softgarden(FakeAsyncClient(), "gibtsnicht"))
    restore_httpx()
    check(unknown == [], "softgarden: unbekannte Firma -> []")


def test_softgarden_hostile_and_broken():
    seite = ('<div id="job_id_5"><div class="title"><a href="https://evil.example/job/5">Falle</a></div></div>'
             '<div id="job_id_../../x"><div class="title"><a href="#">Pfad</a></div></div>'
             '<div id="job_id_6"><div class="title"></div></div><div id="job_id_7"></div>')
    install_routes({"/de/vacancies": FakeResponse(200, seite, "text/html")})
    jobs = run(ats_router.extract_softgarden(FakeAsyncClient(), "acme"))
    hit_evil = any("evil.example" in call for call in FakeAsyncClient.get_calls)
    restore_httpx()
    check(jobs == [("Falle", "https://acme.softgarden.io/job/5?l=de")] and not hit_evil,
          f"softgarden hostile: kein fremder Link, kaputte Einträge fallen weg (got {jobs})")


def test_softgarden_detection():
    d = detect_by_suffix("https://acme.softgarden.io/de/vacancies")
    check(d.provider == ats_router.SOFTGARDEN and d.identifier == "acme", f"softgarden suffix -> {d.identifier}")
    check(not detect_by_suffix("https://app.softgarden.io/x").found, "softgarden: app. ist keine Firma")
    d = detect_by_fingerprint('<img src="https://app.softgarden.io/logo.png">'
                              '<a href="https://acme.softgarden.io/de/vacancies">Jobs</a>')
    check(d.provider == ats_router.SOFTGARDEN and d.identifier == "acme",
          f"softgarden fingerprint: Firma statt app. (got {d.identifier})")


def test_redirect_ssrf_guard_on_extractor():
    # Ein erkannter Provider, dessen Feed per 30x auf eine PRIVATE IP umleitet, darf
    # NICHT gefolgt werden -> Extraktor liefert [] und stellt keinen internen Request.
    install_resolver({
        "acme.bamboohr.com": ["93.184.216.34"],     # öffentlich
        "internal.evil.test": ["10.0.0.5"],          # privat -> Redirect-Ziel
    })
    install_routes({
        "acme.bamboohr.com/careers/list":
            FakeResponse(302, "", "text/html", location="http://internal.evil.test/secret"),
        "internal.evil.test": FakeResponse(200, "SECRET", "text/html"),
    })
    # BambooHR nutzt follow=False; der 302 wird als 'kein Mandant' gewertet -> [].
    jobs = run(ats_router.extract_bamboohr(FakeAsyncClient(), "acme"))
    hit_internal = any("internal.evil.test" in c for c in FakeAsyncClient.get_calls)
    restore_httpx()
    install_resolver()
    check(jobs == [] and not hit_internal,
          f"redirect-guard: kein Abruf des internen Redirect-Ziels (got jobs={jobs}, hit={hit_internal})")

    # SmartRecruiters folgt Redirects (follow=True) -> der Guard MUSS das private Ziel blocken.
    install_resolver({
        "api.smartrecruiters.com": ["93.184.216.34"],
        "internal.evil.test": ["10.0.0.5"],
    })
    install_routes({
        "/v1/companies/acme/postings":
            FakeResponse(302, "", "application/json", location="http://internal.evil.test/x"),
        "internal.evil.test": FakeResponse(200, '{"content":[]}', "application/json"),
    })
    jobs2 = run(ats_router.extract_smartrecruiters(FakeAsyncClient(), "acme"))
    hit_internal2 = any("internal.evil.test" in c for c in FakeAsyncClient.get_calls)
    restore_httpx()
    install_resolver()
    check(jobs2 == [] and not hit_internal2,
          f"redirect-guard: SmartRecruiters folgt 30x NICHT auf private IP (got jobs={jobs2}, hit={hit_internal2})")


def test_response_size_cap():
    # Beide Antworten sind gültiges JSON mit einer Stelle und unterscheiden sich nur
    # in der Länge. Die Grenze steht hier fest als Zahl, nicht aus der Konstante.
    liste = '{"content": [{"id": "1", "name": "Engineer"}]}'
    for groesse, erwartet in ((5_000_000, 1), (5_000_001, 0)):
        install_routes({"/v1/companies/acme/postings/1": FakeResponse(404),
                        "/v1/companies/acme/postings": FakeResponse(200, liste.ljust(groesse))})
        jobs = run(ats_router.extract_smartrecruiters(FakeAsyncClient(), "acme"))
        restore_httpx()
        check(len(jobs) == erwartet, f"size-cap: {groesse} Bytes -> {erwartet} Stelle(n) (got {len(jobs)})")


def test_detected_provider_failure_falls_through():
    # Graceful Degradation (R3): erkannter Provider, Feed 500 -> extract_jobs gibt
    # ([], detection) zurück (keine Sackgasse, kein Crash). Suffix-Erkennung trägt kein
    # HTML, daher kein NEXT_DATA/JSON-LD-Fallback -> leere Liste an den Aufrufer.
    install_routes({"/v1/companies/acme/postings": FakeResponse(500, "boom")})
    jobs, det = run(extract_jobs("https://jobs.smartrecruiters.com/acme"))
    restore_httpx()
    check(det.provider == ats_router.SMARTRECRUITERS and jobs == [],
          f"graceful: erkannt aber Feed-Fehler -> ([], detection) (got {det.provider}/{len(jobs)})")


def test_out_of_scope_consolidated():
    check(set(ats_router.OUT_OF_SCOPE_PROVIDERS) == {"dvinci"},
          f"out-of-scope: nur noch dvinci (got {ats_router.OUT_OF_SCOPE_PROVIDERS})")
    for prov in ("smartrecruiters", "bamboohr", "teamtailor", "softgarden"):
        check(prov in ats_router._EXTRACTORS,
              f"out-of-scope: {prov} ist jetzt verdrahtet")


def test_trusted_ats_suffix_match():
    from matching_engine import is_trusted_ats_url
    # Neue Hosts werden getrustet (exakt + Subdomain).
    check(is_trusted_ats_url("https://teamtailor.com/x"), "trust: teamtailor.com exakt")
    check(is_trusted_ats_url("https://acme.teamtailor.com/jobs/1"), "trust: *.teamtailor.com")
    check(is_trusted_ats_url("https://acme.bamboohr.com/careers/1"), "trust: *.bamboohr.com")
    check(is_trusted_ats_url("https://jobs.smartrecruiters.com/acme/1"),
          "trust: smartrecruiters.com (bereits vorhanden)")
    # Gefälschte Hosts mit dem Token als Substring/Präfix dürfen NICHT trusten.
    check(not is_trusted_ats_url("https://teamtailor.com.evil.example/x"),
          "trust: teamtailor.com.evil.example NICHT getrustet")
    check(not is_trusted_ats_url("https://bamboohr.com.evil.example/x"),
          "trust: bamboohr.com.evil.example NICHT getrustet")
    check(not is_trusted_ats_url("https://eviltteamtailor.com/x"),
          "trust: eviltteamtailor.com NICHT getrustet (kein Substring-Match)")
    # Regression: bestehende Hosts bleiben getrustet.
    check(is_trusted_ats_url("https://acme.jobs.personio.de/x"), "trust: personio bleibt getrustet")


def test_extractors_reject_non_dict_json():
    # Bösartiger/defekter Feed: Die Antwort ist gültiges JSON, aber falsch geformt.
    # Kein Extraktor darf daran abstürzen. Lever liefert von Haus aus eine Liste,
    # deshalb gehören Listen ohne Objekte und Objekte ohne Liste beide dazu.
    json_extraktoren = [
        ats_router.extract_greenhouse, ats_router.extract_lever, ats_router.extract_recruitee,
        ats_router.extract_ashby, ats_router.extract_workable,
        ats_router.extract_smartrecruiters, ats_router.extract_bamboohr,
    ]
    for extraktor in json_extraktoren:
        for body in ("[1,2,3]", '"error"', "42", "null", '{"jobs": 5, "offers": 5, "content": 5, "result": 5}'):
            install_routes({"https://": FakeResponse(200, body)})
            try:
                ergebnis = run(extraktor(FakeAsyncClient(), "acme"))
            except Exception as e:
                ergebnis = f"Absturz {type(e).__name__}: {e}"
            abgerufen = len(FakeAsyncClient.get_calls)
            restore_httpx()
            check(ergebnis == [] and abgerufen >= 1,
                  f"{extraktor.__name__}: {body} -> [] (got {ergebnis}, {abgerufen} Abrufe)")


def test_personio_entity_expansion_rejected():
    # Feeds sind fremde Eingaben. Ein XML mit eigener Entity-Definition wird komplett
    # verworfen, derselbe Feed ohne Definition liefert die Stelle.
    def feed(kopf, titel):
        return (f'<?xml version="1.0"?>{kopf}<workzag-jobs><position><id>7</id>'
                f"<name>{titel}</name></position></workzag-jobs>")

    faelle = [
        ("ohne Entity", feed("", "Pflegekraft"), 1),
        ("mit Entity", feed('<!DOCTYPE x [<!ENTITY a "Pflegekraft">]>', "&a;"), 0),
    ]
    for name, xml, erwartet in faelle:
        install_routes({"https://": FakeResponse(200, xml, "application/xml")})
        jobs = run(ats_router.extract_personio(FakeAsyncClient(), "acme"))
        restore_httpx()
        check(len(jobs) == erwartet, f"personio {name}: {erwartet} Stelle(n) (got {jobs})")


def test_teamtailor_hostile_link_not_delivered():
    # Mandanten-kontrollierter <link> auf Fremdhost / javascript: darf NICHT als
    # Bewerbungs-URL ausgeliefert und NICHT als Detail-Ziel gefetcht werden.
    rss = """<?xml version="1.0" encoding="UTF-8"?>
    <rss version="2.0"><channel>
      <item><title>Phish Role</title><link>https://evil.example/phish</link>
        <description>x</description></item>
      <item><title>Scheme Role</title><link>javascript:alert(1)</link>
        <description>y</description></item>
    </channel></rss>"""
    install_routes({"acme.teamtailor.com/jobs.rss": FakeResponse(200, rss, "application/rss+xml")})
    jobs = run(ats_router.extract_teamtailor(FakeAsyncClient(), "acme"))
    hit_evil = any("evil.example" in c for c in FakeAsyncClient.get_calls)
    restore_httpx()
    check(len(jobs) == 2, f"teamtailor hostile: beide Stellen erhalten (got {len(jobs)})")
    check(all(u == "https://acme.teamtailor.com/jobs" for _, u in jobs),
          f"teamtailor hostile: Fremdhost/js-Link verworfen -> Fallback auf Basis (got {[u for _,u in jobs]})")
    check(not hit_evil, "teamtailor hostile: KEIN Detail-Fetch auf evil.example")


def test_smartrecruiters_path_identifier_validated():
    # companyId aus dem Pfad mit Metazeichen ('..') wird NICHT als Identifier akzeptiert.
    d = detect_by_suffix("https://jobs.smartrecruiters.com/..")
    check(not d.found,
          f"smartrecruiters: '..' im Pfad nicht als companyId akzeptiert (got {d.provider}/{d.identifier})")
    # Saubere ID bleibt gültig.
    ok = detect_by_suffix("https://jobs.smartrecruiters.com/Acme-Corp_1")
    check(ok.provider == ats_router.SMARTRECRUITERS and ok.identifier == "Acme-Corp_1",
          f"smartrecruiters: saubere companyId akzeptiert (got {ok.provider}/{ok.identifier})")


def test_guarded_get_follows_safe_redirect():
    # Happy-Path des manuellen Redirect-Loops: 30x auf einen ANDEREN ÖFFENTLICHEN Host
    # wird gefolgt und der 200-Body konsumiert.
    install_resolver({
        "api.smartrecruiters.com": ["93.184.216.34"],
        "public.other.test": ["93.184.216.34"],
    })
    lst = json.dumps({"content": [{"id": "1", "name": "Engineer", "location": {"city": "Berlin"}}]})
    install_routes({
        "/v1/companies/acme/postings": FakeResponse(302, "", "application/json",
                                                    location="https://public.other.test/real"),
        "public.other.test/real": FakeResponse(200, lst),
    })
    jobs = run(ats_router.extract_smartrecruiters(FakeAsyncClient(), "acme"))
    followed = any("public.other.test/real" in c for c in FakeAsyncClient.get_calls)
    restore_httpx()
    install_resolver()
    check(followed and len(jobs) == 1,
          f"guarded-get: sicherer Redirect gefolgt + Body konsumiert (got followed={followed}, jobs={len(jobs)})")


# --------------------------------------------------------------------------- #
# Egress-Härtung: IP-Pinning-Transport gegen DNS-Rebinding/SSRF-TOCTOU (U1-U3)
# --------------------------------------------------------------------------- #

def test_ip_is_public_ipv6_mapped_hardening():
    # IPv4-mapped und IPv6-interne Formen dürfen NICHT als öffentlich gelten.
    check(not egress._ip_is_public("::ffff:127.0.0.1"), "ipv4-mapped loopback abgelehnt")
    check(not egress._ip_is_public("::ffff:10.0.0.5"), "ipv4-mapped privat abgelehnt")
    check(not egress._ip_is_public("::ffff:169.254.169.254"), "ipv4-mapped metadata abgelehnt")
    check(not egress._ip_is_public("::1"), "ipv6 loopback abgelehnt")
    check(not egress._ip_is_public("fe80::1"), "ipv6 link-local abgelehnt")
    check(not egress._ip_is_public("fc00::1"), "ipv6 ULA abgelehnt")
    # 6to4 (2002::/16) mit eingebettetem internem IPv4 -> über Extraktion abgelehnt.
    check(not egress._ip_is_public("2002:a9fe:a9fe::"), "6to4 eingebettetes metadata (169.254.169.254) abgelehnt")
    check(not egress._ip_is_public("2002:0a00:0001::"), "6to4 eingebettetes privates v4 (10.0.0.1) abgelehnt")
    check(not egress._ip_is_public("2002:7f00:0001::"), "6to4 eingebettetes loopback (127.0.0.1) abgelehnt")
    # NAT64 (64:ff9b::/96) mit eingebettetem internem IPv4 -> abgelehnt.
    check(not egress._ip_is_public("64:ff9b::a9fe:a9fe"), "NAT64 eingebettetes metadata abgelehnt")
    check(not egress._ip_is_public("64:ff9b::a00:5"), "NAT64 eingebettetes privates v4 (10.0.0.5) abgelehnt")
    # Gegenprobe: dieselben Bereiche mit öffentlichem Ziel bleiben erreichbar. Sonst
    # könnte ein pauschales Nein für IPv6-Übergangsadressen die Prüfungen oben erfüllen.
    check(egress._ip_is_public("::ffff:93.184.216.34"), "ipv4-mapped öffentlich erlaubt")
    check(egress._ip_is_public("64:ff9b::5db8:d822"), "NAT64 mit öffentlichem v4 (93.184.216.34) erlaubt")
    check(egress._ip_is_public("93.184.216.34"), "öffentliche v4 erlaubt")
    check(egress._ip_is_public("2606:2800:220:1:248:1893:25c8:1946"), "öffentliche v6 erlaubt")


def test_redirect_hook():
    # Der Hook wird einzeln geprüft: im fertigen Client fängt der IP-Schutz der
    # Verbindung dieselben Fälle ab und würde einen kaputten Hook verdecken.
    def blockiert(ziel):
        antwort = egress.httpx.Response(
            302, headers={"location": ziel}, request=egress.httpx.Request("GET", "https://firma.example/karriere"))
        try:
            run(egress._guard_redirect_hook(antwort))
        except egress.httpx.RequestError:
            return True
        return False

    check(blockiert("http://169.254.169.254/latest/meta-data"), "redirect-hook: Metadaten-Adresse blockiert")
    check(blockiert("http://127.0.0.1:8000/"), "redirect-hook: eigener Rechner blockiert")
    check(not blockiert("/jobs"), "redirect-hook: relative Weiterleitung auf derselben Seite erlaubt")
    check(not blockiert("https://andere.example/jobs"), "redirect-hook: öffentliche Seite erlaubt")


class _RecordingBackend:
    """Fake-httpcore-Backend: zeichnet den Connect-Ziel-Host auf (für den Pinning-Beweis)."""

    def __init__(self):
        self.connected = []

    async def connect_tcp(self, host, port, timeout=None, local_address=None, socket_options=None):
        self.connected.append(host)
        return object()

    async def connect_unix_socket(self, *a, **k):
        return object()

    async def sleep(self, *a, **k):
        return None


def test_guarded_backend_resolves_once_and_pins():
    install_resolver({
        "good.test": ["93.184.216.34"],
        "bad.test": ["10.0.0.5"],
        "mixed.test": ["93.184.216.34", "10.0.0.1"],
    })
    try:
        rec = _RecordingBackend()
        be = egress._GuardedBackend(rec)

        # Pinning: Connect-Ziel ist die GEPRÜFTE IP, nicht der Hostname (kein 2. Resolve).
        run(be.connect_tcp("good.test", 443))
        check(rec.connected == ["93.184.216.34"],
              f"guarded backend: auf geprüfte IP gepinnt (got {rec.connected})")

        # Private Auflösung -> Fehler, KEIN Connect.
        rec.connected = []
        raised = False
        try:
            run(be.connect_tcp("bad.test", 443))
        except Exception:
            raised = True
        check(raised and rec.connected == [],
              "guarded backend: private Auflösung abgelehnt, kein Connect")

        # Gemischte Auflösung (eine private Geschwister-IP) -> Fehler.
        rec.connected = []
        raised = False
        try:
            run(be.connect_tcp("mixed.test", 443))
        except Exception:
            raised = True
        check(raised and rec.connected == [],
              "guarded backend: gemischte Auflösung abgelehnt (eine private IP verwirft alles)")

        # Literal-IP: öffentlich erlaubt, loopback abgelehnt (ohne Resolve).
        rec.connected = []
        run(be.connect_tcp("93.184.216.34", 443))
        check(rec.connected == ["93.184.216.34"], "guarded backend: öffentliche Literal-IP erlaubt")
        rec.connected = []
        raised = False
        try:
            run(be.connect_tcp("127.0.0.1", 443))
        except Exception:
            raised = True
        check(raised and rec.connected == [], "guarded backend: Loopback-Literal abgelehnt")
    finally:
        restore_resolver()


def test_make_guarded_client_uses_guarded_transport():
    # Reale httpx-Konstruktion (NICHT gemockt): die Factory installiert den
    # gehärteten Transport + Backend.
    client = egress.make_guarded_client()
    try:
        transport = client._transport
        check(isinstance(transport, egress.GuardedTransport),
              f"factory: GuardedTransport gesetzt (got {type(transport).__name__})")
        backend = transport._pool._network_backend
        check(isinstance(backend, egress._GuardedBackend),
              f"factory: _GuardedBackend installiert (got {type(backend).__name__})")
    finally:
        run(client.aclose())


def test_oversized_detail_body_keeps_summary():
    # Übergroßer DETAIL-Body wird im Stream abgebrochen (-> None); der Job bleibt mit
    # seiner Listen-Kurzfassung erhalten (kein Drop, kein Crash, kein Voll-Puffer).
    lst = json.dumps({"content": [{"id": "1", "name": "Engineer", "location": {"city": "Berlin"}}]})
    huge = json.dumps({"jobAd": {"sections": {"jobDescription": {"text": "x" * 5_000_000}}}})
    install_routes({
        "/v1/companies/acme/postings/1": FakeResponse(200, huge),
        "/v1/companies/acme/postings": FakeResponse(200, lst),
    })
    jobs = run(ats_router.extract_smartrecruiters(FakeAsyncClient(), "acme"))
    restore_httpx()
    check(len(jobs) == 1, f"oversized detail: Job erhalten (got {len(jobs)})")
    if jobs:
        check("Engineer" in jobs[0][0] and "x" * 100 not in jobs[0][0],
              "oversized detail: Kurzfassung behalten, Riesen-Body NICHT angereichert")


if __name__ == "__main__":
    test_detect_by_suffix_routes_provider()
    test_detect_by_fingerprint_extracts_token()
    test_personio_xml_extractor()
    test_greenhouse_json_extractor()
    test_lever_json_extractor()
    test_recruitee_json_extractor()
    test_next_data_html_no_js()
    test_unknown_site_falls_back_no_crash()
    test_jsonld_identifier_dict_regression()
    test_detection_is_cheap_first()
    test_full_extract_jobs_personio_end_to_end()
    test_ashby_canonical_path_form()
    test_workable_canonical_embeds()
    test_ssrf_egress_guard()
    test_compare_yield_baseline_offline()
    # Neue Provider + Härtung (U1-U4)
    test_smartrecruiters_extractor()
    test_smartrecruiters_detail_cap_and_fallback()
    test_bamboohr_extractor()
    test_teamtailor_rss_extractor()
    test_teamtailor_xxe_safe()
    test_softgarden_extractor()
    test_softgarden_hostile_and_broken()
    test_softgarden_detection()
    test_redirect_ssrf_guard_on_extractor()
    test_response_size_cap()
    test_detected_provider_failure_falls_through()
    test_out_of_scope_consolidated()
    test_trusted_ats_suffix_match()
    # Review-Fixes (Härtung)
    test_extractors_reject_non_dict_json()
    test_personio_entity_expansion_rejected()
    test_teamtailor_hostile_link_not_delivered()
    test_smartrecruiters_path_identifier_validated()
    test_guarded_get_follows_safe_redirect()
    test_oversized_detail_body_keeps_summary()
    # Egress-Härtung (IP-Pinning-Transport)
    test_ip_is_public_ipv6_mapped_hardening()
    test_redirect_hook()
    test_guarded_backend_resolves_once_and_pins()
    test_make_guarded_client_uses_guarded_transport()

    print(f"\n==== {PASS} PASS / {FAIL} FAIL ====")
    raise SystemExit(1 if FAIL else 0)
