"""Suchort prüfen, bevor ein Suchlauf startet.

Jeder Lauf braucht mindestens einen Ort, der sich auf der Karte finden lässt: von
dort aus werden Firmen und Stellen gesucht. Ohne brauchbaren Ort gibt es eine klare
Meldung statt einer stillen Ersatzsuche an einem anderen Ort.
"""
import json
from typing import List, NamedTuple, Optional, Tuple

from discovery_engine import DiscoveryEngine
from matching_engine import parse_locations


class SearchLocation(NamedTuple):
    name: str
    lat: float
    lon: float


class SearchLocationError(ValueError):
    """Kein brauchbarer Suchort. Der Text ist direkt für die Oberfläche gedacht."""


def _is_place_name(part: str) -> bool:
    """Postleitzahl oder Name. "Remote" ist eine Arbeitsform, kein Ort."""
    return any(ch.isalnum() for ch in part) and part.lower() != "remote"


async def locate_search_cities(city: Optional[str]) -> Tuple[List[SearchLocation], List[str]]:
    """Löst die Ortseingabe in Koordinaten auf.

    Gibt die gefundenen Orte und die Namen der nicht gefundenen zurück. Wirft
    ``SearchLocationError``, wenn kein einziger Ort übrig bleibt.
    """
    names = [part.strip() for part in parse_locations(city or "") if _is_place_name(part.strip())]
    if not names:
        raise SearchLocationError(
            "Bitte gib einen Ort an, von dem aus gesucht werden soll. Das gilt auch für Remote-Stellen."
        )

    found: List[SearchLocation] = []
    missing: List[str] = []
    service_down = False
    for name in names:
        try:
            lat, lon = await DiscoveryEngine.geocode_address(name)
            found.append(SearchLocation(name, lat, lon))
        except Exception as e:
            missing.append(name)
            # Unbekannter Ort: ValueError. Eine kaputte Antwort des Dienstes ist auch einer.
            if isinstance(e, ValueError) and not isinstance(e, json.JSONDecodeError):
                continue
            print(f"[Suchort] Ortsdienst für {name!r} nicht erreichbar: {e}")
            service_down = True

    if not found:
        listed = ", ".join(missing)
        if service_down:
            raise SearchLocationError(
                f"Der Ortsdienst ist gerade nicht erreichbar, '{listed}' konnte nicht geprüft werden. "
                "Bitte versuche es in ein paar Minuten noch einmal."
            )
        raise SearchLocationError(f"Ort nicht gefunden: {listed}. Bitte prüfe die Schreibweise.")
    return found, missing
