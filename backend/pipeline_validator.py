"""
Pipeline-Selbstvalidierung: Prüft Job-Ergebnisse auf bekannte Qualitätsprobleme.
Wird nach jedem Suchlauf vom Scheduler aufgerufen und in Tests verwendet.
"""
from collections import Counter
from database import get_db


SECTION_HEADERS = {
    'aufgaben', 'profil', 'wir bieten', 'initiativbewerbung',
    'anforderungen', 'deine aufgaben', 'ihre aufgaben', 'dein profil',
    'verantwortungsbereich', 'deine rolle', 'ihre aufgaben', 'das bringst du mit',
    'das bieten wir', 'deine qualifikationen', 'was wir bieten',
}


def validate_pipeline_results(jobs: list) -> list[str]:
    """
    Prüft eine Job-Liste auf bekannte Qualitätsprobleme.
    Gibt eine Liste von Warnungs-Strings zurück (leer = alles ok).
    """
    warnings = []

    if not jobs:
        return ['Keine Jobs gefunden']

    bad_titles = [j for j in jobs if j.get('title', '').lower().strip() in SECTION_HEADERS]
    if bad_titles:
        warnings.append(
            f'{len(bad_titles)} Jobs mit Abschnittsüberschriften als Titel: '
            + ', '.join(f'"{j["title"]}"' for j in bad_titles[:3])
        )

    apply_jobs = [
        j for j in jobs
        if any(p in j.get('url', '').lower() for p in ('/apply', '/bewerben', '/application'))
    ]
    if apply_jobs:
        warnings.append(f'{len(apply_jobs)} Jobs mit Bewerbungs-URLs statt Stellen-URLs')

    scores = [j.get('fit_score', 0) for j in jobs]
    if len(set(scores)) == 1 and len(scores) > 3:
        warnings.append(
            f'Alle {len(scores)} Jobs haben identischen Score {scores[0]}'
            ' — Matching läuft möglicherweise im Fallback'
        )

    company_counts = Counter(j.get('company_name', '') for j in jobs)
    dominant = [(c, n) for c, n in company_counts.most_common(3) if n > len(jobs) * 0.4]
    if dominant:
        warnings.append(
            'Eine Firma dominiert die Ergebnisse: '
            + ', '.join(f'{c} ({n}x)' for c, n in dominant)
        )

    empty_desc = [j for j in jobs if len(j.get('raw_text', '')) < 50]
    if empty_desc:
        warnings.append(f'{len(empty_desc)} Jobs mit leerer/minimaler Beschreibung (<50 Zeichen)')

    return warnings


def load_jobs_from_db(user_id: int | None = None) -> list[dict]:
    """Lädt aktuelle Jobs aus der DB für die Post-Pipeline-Validierung.

    Mit ``user_id`` werden nur die Jobs dieses Nutzers geladen (U3-Isolation);
    ohne wird — z. B. in alten Tests — der Gesamtbestand betrachtet.
    """
    with get_db() as conn:
        if user_id is not None:
            rows = conn.execute("""
                SELECT j.title, j.fit_score, j.url, j.raw_text, c.name as company_name
                FROM jobs j
                LEFT JOIN companies c ON j.company_id = c.id
                WHERE j.user_id = ?
            """, (user_id,)).fetchall()
        else:
            rows = conn.execute("""
                SELECT j.title, j.fit_score, j.url, j.raw_text, c.name as company_name
                FROM jobs j
                LEFT JOIN companies c ON j.company_id = c.id
            """).fetchall()
        return [dict(r) for r in rows]


def run_post_pipeline_validation(user_id: int | None = None) -> dict:
    """
    Führt die vollständige Post-Pipeline-Validierung durch.
    Gibt ein Ergebnis-Dict zurück: {warnings: [...], job_count: int, ok: bool}
    """
    jobs = load_jobs_from_db(user_id)
    warnings = validate_pipeline_results(jobs)
    return {
        'job_count': len(jobs),
        'warnings': warnings,
        'ok': len(warnings) == 0,
    }
