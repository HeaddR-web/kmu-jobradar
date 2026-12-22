import sqlite3

from database import get_db
from matching_engine import MatchingEngine


def cleanup_database() -> None:
    print("[DB Cleanup] Starte Altdatenbank-Deduplizierung & URL-Normalisierungs-Säuberungsskript...")
    with get_db() as conn:
        cursor = conn.cursor()
        try:
            # 1. Alle Stellen abfragen
            cursor.execute("SELECT id, company_id, title, raw_text, parsed_json, fit_score, matching_reasons, url, status, created_at FROM jobs")
            rows = cursor.fetchall()
            jobs = [dict(row) for row in rows]

            deleted_count = 0

            # 2. URLs normalisieren und in der DB aktualisieren
            updated_count = 0
            unsicher_count = 0
            for job in jobs:
                original_url = job["url"]
                normalized = MatchingEngine.normalize_url(original_url)
                if original_url and not normalized:
                    # Keine http(s)-URL (z.B. javascript:). Nicht auf "" setzen,
                    # sonst kollidiert die zweite solche Zeile an UNIQUE(user_id, url)
                    # und würde unten still gelöscht. Zeile bleibt, get_jobs leert den Link.
                    unsicher_count += 1
                    continue
                if original_url != normalized:
                    try:
                        cursor.execute("UPDATE jobs SET url = ? WHERE id = ?", (normalized, job["id"]))
                        job["url"] = normalized
                        updated_count += 1
                    except sqlite3.IntegrityError:
                        # Normalisierte URL existiert bereits → absolutes Duplikat, sofort löschen
                        cursor.execute("DELETE FROM jobs WHERE id = ?", (job["id"],))
                        deleted_count += 1

            if unsicher_count:
                print(f"[DB Cleanup] {unsicher_count} Jobs mit unsicherer oder ungültiger URL unverändert gelassen (Link wird im Dashboard ausgeblendet).")
            if updated_count > 0 or deleted_count > 0:
                conn.commit()
                print(f"[DB Cleanup] URLs von {updated_count} Jobs normalisiert und {deleted_count} direkte Duplikate bereinigt.")

            # Nach URL-Normalisierung erneut laden, inkl. user_id, damit die
            # Deduplizierung NUR innerhalb desselben Nutzers wirkt:
            # ein Job von Nutzer A darf nie wegen Ähnlichkeit zu Nutzer B gelöscht werden.
            cursor.execute("SELECT id, user_id, company_id, title, raw_text, parsed_json, fit_score, matching_reasons, url, status, created_at FROM jobs")
            rows = cursor.fetchall()
            jobs = [dict(row) for row in rows]

            # 3. Mathematische Deduplizierung pro Nutzer (cosine similarity & URL-Spezifität)
            jobs_by_user: dict = {}
            for job in jobs:
                jobs_by_user.setdefault(job.get("user_id"), []).append(job)

            unique_ids: set[int] = set()
            for user_jobs in jobs_by_user.values():
                for j in MatchingEngine.deduplicate_jobs(user_jobs, threshold=0.75):
                    unique_ids.add(j["id"])

            # 4. Duplikate aus der Datenbank löschen
            for job in jobs:
                if job["id"] not in unique_ids:
                    cursor.execute("DELETE FROM jobs WHERE id = ?", (job["id"],))
                    deleted_count += 1

            conn.commit()
            print(f"[DB Cleanup] Säuberung beendet. Insgesamt {deleted_count} Duplikate gelöscht. {len(unique_ids)} einzigartige Jobs verbleiben.")
        except sqlite3.Error as e:
            conn.rollback()
            print(f"[DB Cleanup] Abgebrochen, offene Änderungen verworfen: {e}")

if __name__ == "__main__":
    cleanup_database()
