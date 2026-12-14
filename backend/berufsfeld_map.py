"""Beruf → BA-Berufsfeld-Mapping (U1/KTD5, berufsfeld-first).

Hintergrund: Die standort-first-Abfrage ohne Stichwort liefert das volle lokale
Inventar nach Aktualität sortiert (~4800 Jobs/30 km um Ingolstadt) — ein Deckel
schneidet relevante Nischenrollen weg, bevor das Fit-Ranking sie sieht
(empirisch im Plan-U3-Gate bestätigt). Lösung: serverseitig per BA-`berufsfeld`
auf thematisch passende Felder eingrenzen (z. B. „Business Analyst" → Informatik
+ IT-Systemanalyse + Unternehmensorganisation + Controlling), das schrumpft das
Inventar auf Dutzende relevante Treffer, die komplett geholt und gerankt werden.

Die `berufsfeld`-Werte stammen aus der echten BA-Facetten-Taxonomie (KldB-basiert,
116 Felder). Stadtname/Begriff des Nutzers wird auf ein oder mehrere Felder
gemappt; greift kein Mapping (unbekannter Beruf), liefert ``map_profession_to_berufsfelder``
eine leere Liste und der Aufrufer fällt auf die Keyword-Synonym-Suche zurück.
"""
from typing import List

# Kuratiertes Mapping: Beruf-Stichwort (lowercase, Teilwort) -> BA-Berufsfeld-Werte.
# Reihenfolge der Gruppen ist egal; bei mehreren Treffern werden die Felder vereinigt.
_PROFESSION_BERUFSFELD = [
    # --- IT / Software / Analyse ---
    # Bewusst KEIN bloßes „analyst" (matcht sonst „Laboranalyst" etc.) — nur spezifische
    # Formen. Substring-Matching bleibt (deutsche Komposita: „systemanalyt"→Systemanalytiker).
    (("business analyst", "data analyst", "datenanalyst", "business intelligence",
      "requirements", "anforderung", "wirtschaftsinformatik", "systemanalyt", "prozessanalyst"),
     # BEWUSST OHNE "Softwareentwicklung und Programmierung": dieses Feld ist
     # engineering-lastig (Entwickler/Konstrukteure) und schwemmte fachfremde
     # Hands-on-Build-Rollen in die Analyst-Suche. Analyse-/BI-Rollen liegen in
     # "Informatik" + "IT-Systemanalyse" + "Unternehmensorganisation" + "Controlling".
     # Entwickler bekommen "Softwareentwicklung" weiter über ihre eigene Gruppe.
     ["Informatik",
      "IT-Systemanalyse, -Anwendungsberatung und -Vertrieb",
      "Unternehmensorganisation und -strategie",
      "Rechnungswesen, Controlling und Revision"]),
    (("software", "entwickler", "developer", "programmier", "informatik", "devops", "fullstack",
      "backend", "frontend", "data scientist", "data engineer",
      "python", "java", "javascript", "typescript", "sql", "php", "c#", ".net", "golang",
      "rust", "kotlin", "react", "angular", "node"),
     ["Softwareentwicklung und Programmierung",
      "Informatik",
      "IT-Systemanalyse, -Anwendungsberatung und -Vertrieb"]),
    (("it-admin", "systemadmin", "administrator", "netzwerk", "it-support", "sysadmin", "it security", "it-security"),
     ["IT-Netzwerktechnik, -Administration, -Organisation",
      "Informatik"]),
    # --- Wirtschaft / Finanzen ---
    (("controller", "controlling", "buchhalt", "accountant", "accounting", "rechnungswesen", "revision", "bilanz"),
     ["Rechnungswesen, Controlling und Revision"]),
    (("steuer", "tax"),
     ["Steuerberatung", "Rechnungswesen, Controlling und Revision"]),
    # KEIN bloßes „bank" (matcht sonst „Datenbank…"); banking via spezifischere Tokens.
    (("finanz", "versicherung", "bankkauf", "kreditinstitut", "kreditberat"),
     ["Versicherungs- und Finanzdienstleistungen"]),
    # KEIN bloßes „berater"/„beratung" (matcht sonst Ernährungs-/Anlage-/Politikberater).
    (("consultant", "unternehmensberat", "strategieberat", "it-berater", "sap berater",
      "projektmanager", "projektleiter", "pmo"),
     ["Unternehmensorganisation und -strategie",
      "IT-Systemanalyse, -Anwendungsberatung und -Vertrieb"]),
    # --- Marketing / Vertrieb / HR ---
    (("marketing", "werbung", "seo", "social media", "content", "kommunikation"),
     ["Werbung und Marketing"]),
    (("vertrieb", "sales", "account manager", "key account", "einkauf"),
     ["Einkauf und Vertrieb"]),
    (("personal", "hr", "recruit", "human resources", "personalreferent"),
     ["Personalwesen und -dienstleistung"]),
    # --- Office / Verwaltung ---
    (("assistenz", "assistent", "sekret", "office", "sachbearbeiter", "verwaltung", "büro", "buero"),
     ["Büro und Sekretariat", "Verwaltung"]),
    # --- Technik / Ingenieurwesen ---
    (("maschinenbau", "mechatronik", "konstrukteur", "konstruktion", "automatisierung"),
     ["Maschinenbau- und Betriebstechnik",
      "Mechatronik und Automatisierungstechnik",
      "Technische Forschung und Entwicklung"]),
    (("elektro", "elektronik", "elektrotechnik"),
     ["Elektrotechnik", "Energietechnik"]),
    (("ingenieur", "engineer"),
     ["Technische Forschung und Entwicklung",
      "Maschinenbau- und Betriebstechnik",
      "Technische Produktionsplanung und -steuerung"]),
    # --- Logistik ---
    (("logistik", "lager", "spedition", "supply chain", "disposition", "kommissionier"),
     ["Lagerwirtschaft, Post und Zustellung, Güterumschlag",
      "Kaufleute - Verkehr und Logistik"]),
    # --- Gesundheit / Pflege ---
    (("pflege", "altenpfleg", "krankenpfleg", "gesundheit", "medizin", "arzt", "therapie"),
     ["Krankenpflege, Rettungsdienst und Geburtshilfe",
      "Altenpflege",
      "Arzt- und Praxishilfe"]),
    # --- Handel / Verkauf ---
    (("verkäufer", "verkaeufer", "verkauf", "einzelhandel", "kassier", "handel"),
     ["Verkauf (ohne Produktspezialisierung)",
      "Verkauf von Lebensmitteln"]),
    # --- Event / Veranstaltung ---
    (("event", "veranstaltung", "messe", "kongress"),
     ["Veranstaltungsservice und -management",
      "Tourismus und Sport",
      "Werbung und Marketing"]),
]


def map_profession_to_berufsfelder(profession: str) -> List[str]:
    """Mappt einen Freitext-Beruf auf passende BA-Berufsfelder (vereinigt, dedupliziert).

    Greift kein Stichwort, wird ``[]`` zurückgegeben — der Aufrufer fällt dann auf die
    Keyword-Synonym-Suche zurück (kein blinder Voll-Inventar-Sweep).
    """
    if not profession or not profession.strip():
        return []
    term = profession.lower()
    fields: List[str] = []
    for keywords, berufsfelder in _PROFESSION_BERUFSFELD:
        if any(kw in term for kw in keywords):
            for bf in berufsfelder:
                if bf not in fields:
                    fields.append(bf)
    return fields
