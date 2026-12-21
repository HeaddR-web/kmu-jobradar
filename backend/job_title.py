"""Was ein Stellentitel ist und was nicht.

Eine Stelle bekommt ihren Titel aus der Quelle (Portal, strukturierte Seitendaten).
Nur wenn dort nichts Brauchbares steht, wird er aus dem Anzeigentext gelesen.
Überschriften wie „Dein Profil“ und Eckdaten wie „Berufsbezeichnung: …“ sind nie ein Titel.
"""
import re
from itertools import takewhile

NO_TITLE = "Stellenausschreibung"

GENDER_MARKERS = ("(m/w/d)", "(gn)", "(m/w/x)", "(w/m/d)", "(m/f/d)", "/w/d", "/m/d")
ROLE_KEYWORDS = (
    "entwickler", "developer", "ingenieur", "engineer", "berater", "consultant",
    "manager", "administrator", "admin", "spezialist", "specialist", "expert",
    "architekt", "architect", "praktikant", "student", "ausbildung", "trainee",
    "fachkraft", "mitarbeiter", "lead", "senior", "junior", "head of",
)

# Gelten auch mit Zusatz dahinter: „Dein Profil bei uns“
SECTION_PHRASES = (
    "deine aufgaben", "ihre aufgaben", "dein profil", "ihr profil", "wir bieten", "das bieten wir",
    "was wir bieten", "dein verantwortungsbereich", "das bringst du mit", "was du mitbringst",
    "deine rolle", "ihre rolle", "deine qualifikationen", "deine benefits", "unsere benefits",
    "über uns", "initiativbewerbung",
)
# Gelten nur allein: „Benefits Manager“ ist ein Beruf
SECTION_WORDS = (
    "aufgaben", "profil", "anforderungen", "qualifikationen", "voraussetzungen", "benefits",
    "verantwortungsbereich", "stellenbeschreibung", "aufgabenbereich",
)
_SECTION_PHRASE = re.compile(rf"(?:{'|'.join(SECTION_PHRASES)})\b")

# Eckdaten, die die Quellen dieses Projekts zeilenweise vor den Anzeigentext schreiben
_FACT_LINE = re.compile(
    r"(?:Berufsbezeichnung|Arbeitgeber|Ort|Arbeitsort|Arbeitszeit|Vertrag|Eintrittsdatum):", re.IGNORECASE)


def is_section_header(line: str) -> bool:
    """„Dein Profil“, „Aufgaben:“ und Ähnliches. Mit „(m/w/d)“ ist es immer ein Titel."""
    text = " ".join(line.lower().split()).strip(" -*#•:.!?")
    if text.startswith("initiativbewerbung"):
        return True
    if any(marker in text for marker in GENDER_MARKERS):
        return False
    return text in SECTION_WORDS or bool(_SECTION_PHRASE.match(text))


def _open_brackets(text: str) -> int:
    """Zahl der nicht geschlossenen Klammern, -1 bei einer schließenden ohne öffnende."""
    depth = 0
    for char in text:
        depth += (char == "(") - (char == ")")
        if depth < 0:
            return -1
    return depth


def clean_title(line: str) -> str:
    """Entfernt Aufzählungszeichen am Rand und lässt Klammern paarweise stehen."""
    title = " ".join(line.split()).strip(" -*#•")
    if re.fullmatch(r"\([^()]*\)|\[[^\[\]]*\]", title):
        title = title[1:-1].strip()
    return title + ")" if _open_brackets(title) == 1 else title


def is_usable_title(title: str) -> bool:
    """Falsch bei Platzhaltern, Überschriften, Eckdaten und vorn abgeschnittenen Titeln."""
    return (len(title) > 3 and title != NO_TITLE
            and _open_brackets(title) >= 0
            and not _FACT_LINE.match(title) and not is_section_header(title))


def title_from_text(text: str) -> str:
    """Wahrscheinlichster Titel in einem Anzeigentext, sonst ``NO_TITLE``."""
    lines = [clean_title(line) for line in text.split("\n") if line.strip()][:15]
    if len(lines) > 1 and _FACT_LINE.match(lines[1]) and is_usable_title(lines[0]):
        return lines[0]  # so bauen Portal und Karriereseiten-Leser ihre Texte auf

    # Nach der ersten Überschrift folgen Stichpunkte, dort zählt nur noch eine Zeile mit „(m/w/d)“
    intro = list(takewhile(lambda line: not is_section_header(line), lines))
    for candidates, words, max_length in ((lines, GENDER_MARKERS, 120), (intro, ROLE_KEYWORDS, 100),
                                          (intro[:5], ("",), 80)):
        for line in candidates:
            if (any(word in line.lower() for word in words) and 3 < len(line) < max_length
                    and not _FACT_LINE.match(line) and not is_section_header(line)):
                return line
    return NO_TITLE


def choose_title(source_title: str, text: str) -> str:
    """Titel der Quelle, sofern brauchbar, sonst der aus dem Anzeigentext."""
    title = clean_title(source_title or "")
    return title if is_usable_title(title) else title_from_text(text)
