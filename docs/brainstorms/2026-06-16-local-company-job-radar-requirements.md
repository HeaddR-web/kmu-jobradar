---
date: 2026-06-16
topic: local-company-job-radar
---

# Lokales Job-Radar: Firmen sichtbar machen, die zahlen müssten, um gefunden zu werden

## Summary

Ein Mehrnutzer-Job-Radar, das Firmen zeigt, die in der Nähe einstellen — direkt von ihren eigenen Karriereseiten, sortiert nach Passung statt nach Werbebudget. Profil und Umkreis werden einmal angelegt, danach scannt das Produkt im Hintergrund und meldet neue passende Treffer. v1 deckt Registrierung, Profil und eine erste Suche mit echten lokalen Treffern ab — für den Ersteller und Freunde; der Nordstern ist eine öffentliche App-Store-App für Fremde.

---

## Problem Frame

Die großen Portale (Indeed, Stepstone, Xing) zeigen nicht, wer am besten passt und in der Nähe einstellt — sie zeigen, wer für Sichtbarkeit bezahlt hat. Eine gut passende Firma wenige Kilometer entfernt, die kein Werbebudget einsetzt, existiert dort für den Suchenden schlicht nicht. Das Problem ist nicht „klein gegen groß", sondern der **Pay-to-play-Filter**, der das Angebot verzerrt.

Wer das umgehen will, macht es heute von Hand: Google Maps öffnen, Gewerbegebiete absuchen, einzeln auf die Karriereseiten der Firmen gehen. Das ist langsam, lückenhaft und übersieht genau die unbeworbenen Firmen, um die es geht. Die eigene Karriereseite einer Firma ist der bezahlungsneutrale Kanal — sie kostet niemanden etwas, um dort gefunden zu werden. Das Produkt automatisiert diesen manuellen Rundgang und sortiert ihn nach Passung.

---

## Key Decisions

- **Bezahlungs-neutral, nicht portal-feindlich.** Die Trennlinie ist gekauftes Ranking, nicht Firmengröße. Karriereseiten sind die primäre Quelle; die Bundesagentur für Arbeit bleibt als öffentliche, kostenlose Quelle drin; Aggregatoren mit gekauftem Ranking fliegen raus.
- **Radar statt Suchmaschine.** Einmal einrichten, dann Hintergrund-Scans mit Benachrichtigung. Das macht die lange Pipeline-Laufzeit irrelevant und passt dazu, dass Jobsuche über Wochen läuft, nicht in einem Klick.
- **Kurzprofil + Freitext statt CV-Upload.** Niedrige Einstiegshürde für ein „einmal einrichten"-Produkt; das LLM nutzt den Freitext für feinere Passung. CV-Upload bleibt optional/später (er wurde früher bewusst entfernt, siehe `backend/main.py`).
- **v1 für Freunde, Nordstern öffentlich.** v1 ist ein selbst gehosteter Kreis (Ersteller + Freunde) mit echter Registrierung; gebaut wird in eine Richtung, die den späteren öffentlichen App-Store-Launch nicht verbaut.
- **Lokale Entdeckung ist die Kernwette.** Das Versprechen ruht auf dem heute schwächsten Pipeline-Teil. Wird er nicht stark, verkommt das Produkt zu „Bundesagentur mit Umkreisfilter".

---

## Actors

- A1. **Jobsuchende:r** — legt Profil + Umkreis an, empfängt Radar-Benachrichtigungen, sieht und öffnet Treffer.
- A2. **Radar-System** — scannt im Hintergrund, bewertet Passung, benachrichtigt bei neuen Treffern.
- A3. **Quellen (passiv)** — Karriereseiten lokaler Firmen (primär) und die BA-API (sekundär). Werden gelesen, handeln nicht.

---

## Key Flows

- F1. **Onboarding & erste Suche**
  - **Trigger:** Neue:r Nutzer:in registriert sich.
  - **Akteure:** A1, A2
  - **Schritte:** Registrieren → Kurzprofil + optionaler Freitext + Umkreis anlegen → erste Suche startet → Treffer strömen ein, sobald sie bewertet sind → nach Passung sortierte lokale Treffer werden angezeigt, jeder mit sichtbarer Herkunft.
  - **Abgedeckt von:** R6, R11, R12, R14

- F2. **Radar-Lauf**
  - **Trigger:** Geplanter Hintergrund-Scan für ein eingerichtetes Profil.
  - **Akteure:** A2, A3
  - **Schritte:** Umkreis-Firmen + Karriereseiten + BA scannen → gegen Profil auf Passung bewerten → nur neue, ausreichend passende Treffer ermitteln → Nutzer:in per E-Mail/Push benachrichtigen.
  - **Abgedeckt von:** R1, R7, R9, R10

```mermaid
flowchart TB
  P[Profil + Umkreis] --> S[Hintergrund-Scan]
  S --> L[Lokale Karriereseiten]
  S --> B[Bundesagentur API]
  L --> M[Passungs-Bewertung]
  B --> M
  M --> N{Neu und passend?}
  N -->|ja| A[Benachrichtigung]
  N -->|nein| X[verwerfen]
  A --> P
```

---

## Requirements

**Entdeckung & Quellen**

- R1. Das Produkt findet Firmen im gewählten Umkreis über offene Geodaten und liest offene Stellen direkt von deren eigenen Karriereseiten.
- R2. Karriereseiten lokaler Firmen sind die primäre Quelle und werden im Ergebnis als Hauptangebot dargestellt.
- R3. Die Bundesagentur-für-Arbeit-API ergänzt als sekundäre, bezahlungsneutrale Quelle, damit Ergebnisse nie leer sind.
- R4. Aggregatoren sind als Quelle ausgeschlossen — kommerzielle mit gekauftem Ranking (Indeed, Stepstone, Xing, Adzuna) ebenso wie kostenlose Aggregatoren-Feeds (Arbeitnow). Treffer kommen ausschließlich direkt von der Karriereseite oder von der Bundesagentur.
- R5. Jeder Treffer zeigt sichtbar seine Herkunft an (lokale Karriereseite vs. Bundesagentur).

**Passung**

- R6. Nutzer:innen legen ein Kurzprofil an — Rolle/Keywords, Standort, Umkreis, Erfahrungsniveau — plus ein optionales Freitextfeld „was mir wichtig ist".
- R7. Treffer werden per LLM nach Passung zum Profil bewertet, inklusive expliziter Standort-Prüfung gegen den gewählten Umkreis.
- R8. Jobs unterhalb einer Mindest-Passung werden Nutzer:innen nicht angezeigt.

**Radar & Benachrichtigung**

- R9. Nutzer:innen richten ihr Radar einmal ein; danach scannt das Produkt selbstständig in regelmäßigen Intervallen im Hintergrund.
- R10. Nur neue, ausreichend passende Treffer lösen eine Benachrichtigung aus. v1 benachrichtigt per E-Mail — nicht über den heutigen Telegram-Bot; Push folgt mit der Mobile-App.
- R11. Die erste Suche nach dem Einrichten liefert einströmend früh erste Treffer, damit die lange Laufzeit den Erstkontakt nicht zerstört.

**Nutzer & Accounts**

- R12. Nutzer:innen können sich registrieren und ein eigenes Profil samt Radar führen.
- R13. Profil-, Such- und Trefferdaten sind pro Nutzer:in voneinander isoliert.

**Erste Version (v1)**

- R14. v1 umfasst Registrierung, Profil-Einrichtung und eine erste Suche, die echte lokale Treffer liefert — nutzbar vom Ersteller und Freunden auf einem selbst betriebenen Server.

---

## Acceptance Examples

- AE1. **Deckt R4 ab.** Ein Treffer, der nur über Indeed/Stepstone/Xing/Adzuna existiert, erscheint nie in den Ergebnissen.
- AE2. **Deckt R7, R8 ab.** Eine Stelle, die klar in einer anderen Stadt außerhalb des Umkreises liegt, wird niedrig bewertet und nicht angezeigt; Remote/bundesweit wird nicht bestraft.
- AE3. **Deckt R9, R10 ab.** Ein zweiter Radar-Lauf, der dieselben bereits gemeldeten Treffer findet, löst keine erneute Benachrichtigung aus — nur ein neuer, passender Treffer tut das.
- AE4. **Deckt R3 ab.** Finden die lokalen Karriereseiten in einem Lauf nichts, füllt die BA-Quelle, sodass das Ergebnis nicht leer ist — die lokalen Treffer bleiben aber als Hauptangebot markiert.

---

## Success Criteria

- Eine neue Person (Ersteller oder Freund:in) registriert sich, legt ein Profil an, startet die erste Suche und findet mindestens eine echt passende lokale Firma, die sie vorher nicht kannte — in vertretbarer Wartezeit.
- Der Großteil der hervorgehobenen Treffer stammt von lokalen Karriereseiten, nicht von der BA. Dies ist das messbare Gegenteil des heutigen Zustands, bei dem echte Treffer fast nur aus Portalen kamen — und der eigentliche Beweis, dass die Differenzierung real ist.
- Angezeigte Treffer sind standort- und passungs-korrekt (kein Ort außerhalb des Umkreises, keine offensichtlich branchenfremden Stellen).

---

## Scope Boundaries

**Verschoben (später, nicht v1)**

- Öffentlicher Massen-Self-Serve und Monetarisierung — v1 ist ein privater Freundeskreis.
- Native Mobile-App und App-Store-Launch — der Nordstern; v1 darf Web sein.
- CV-Upload zur Profil-Ableitung — optional, nach v1.

**Außerhalb der Produkt-Identität**

- Kommerzielle Pay-to-play-Aggregatoren als Quelle — ihre Aufnahme würde genau den Filter zurückholen, gegen den das Produkt antritt.
- „Noch ein Stellenportal" — das Produkt ordnet nach Passung und Nähe, nicht nach Werbebudget; ein nach Reichweite/Bezahlung sortiertes Ranking ist explizit nicht das Ziel.

---

## Dependencies / Assumptions

- **Kosten pro Nutzer.** Hintergrund-Radar × viele Nutzer = wiederkehrende HTTP-Abrufe + LLM-Calls. Vor öffentlicher Skalierung braucht es eine Kosten-/Drossel-Strategie. Als Solo-Tool existierte dieses Thema nicht.
- **Recht & Daten.** Karriereseiten-Scraping im großen Stil (robots/AGB, der bewusste `verify=False`-Tradeoff) und DSGVO für gespeicherte Profildaten Dritter werden bei „für Fremde" zu echten Themen.
- **Kernrisiko Entdeckung.** Das Produktversprechen hängt daran, dass die lokale Karriereseiten-Entdeckung stark wird. Heute ist sie der schwächste Teil — laut den Testläufen vom 2026-06-15 kamen echte Treffer fast nur aus den Portalen. Moderne SPA-Karriereseiten werden teils nicht segmentiert.
- **Externe Dienste.** OSM/Overpass, Gemini-API und die BA-API müssen verfügbar sein.
- **Annahme:** Der Pay-to-play-Bias der großen Portale ist auf absehbare Zeit stabil — das Wertversprechen ruht darauf.
- **Laufzeit.** Die kolportierten ~13 Minuten pro Lauf stammen aus den Testläufen, nicht aus Code-Instrumentierung; vor Versprechen Richtung Nutzer zu messen.

---

## Outstanding Questions

**In der Planung zu beantworten**

- Wie wird „neuer Treffer" definiert und in welchem Intervall läuft das Radar?
- Mehrnutzer-Architektur: Auth, Registrierung, Datentrennung pro Nutzer (heute eine einzige `user_profile`-Zeile, keine Accounts).
- Wie die lokale Entdeckung stark wird (z. B. Erkennung gängiger Bewerbungs-/ATS-Systeme, Rendering von SPA-Karriereseiten) — der technische Kern.
- Kosten-Kontrolle und Scan-Planung für mehrere Nutzer.
- Persistieren der Treffer-Herkunft (heute wird nur `source_count` gespeichert, keine `source`-Spalte) als Voraussetzung für R5.

---

## Sources / Research

- `backend/database.py` — eine einzige `user_profile`-Tabelle ohne `user_id`; nur `source_count`, keine `source`-Spalte.
- `backend/main.py` — `/api/upload-cv` entfernt; Onboarding stößt die asynchrone Pipeline an; kein Auth/Registrierung.
- `backend/scheduler.py` — Pipeline-Orchestrierung; `MIN_SAVE_SCORE = 20`; Telegram-Alert ab Score ≥ 80; `INSERT INTO jobs` ohne `source`-Spalte.
- `backend/discovery_engine.py` — OSM/Overpass-Discovery mit Office-Filtern und Ausschluss-Keywords.
- `backend/career_crawler.py`, `backend/dom_segmenter.py` — BFS-Crawl (Tiefe 2) und Job-Extraktion; SPA-Karriereseiten teils nicht erfasst.
- `backend/job_portals.py` — BA-, Adzuna- und Arbeitnow-Quellen.
- `frontend/index.html`, `frontend/app.js`, `frontend/style.css` — reines Web-Frontend; kein Mobile-Projekt im Repo.
- Projekt-QA, Testläufe 2026-06-15 — „echte Jobs kamen fast nur aus BA/Adzuna-Portalen" (belegt die Schwäche der lokalen Entdeckung).
