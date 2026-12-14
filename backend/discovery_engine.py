import logging
from typing import Dict, List, Tuple

import httpx

logger = logging.getLogger(__name__)


class DiscoveryEngine:
    OSM_OVERPASS_URL = "https://overpass-api.de/api/interpreter"
    NOMINATIM_URL = "https://nominatim.openstreetmap.org/search"
    USER_AGENT = "JobRadarEnterpriseCrawler/1.0 (contact: info@jobradar.local)"
    
    OVERPASS_SERVERS: List[str] = [
        "https://overpass-api.de/api/interpreter",
        "https://overpass.kumi.systems/api/interpreter",
        "https://overpass.openstreetmap.fr/api/interpreter",
        "https://overpass.private.coffee/api/interpreter",
        "https://overpass.nchc.org.tw/api/interpreter"
    ]

    # Lokale Geodatentabelle für alle deutschen, österreichischen und Schweizer Großstädte (100% ausfallsicher)
    LOCAL_GEODATA: Dict[str, Tuple[float, float]] = {
        "berlin": (52.5200, 13.4050),
        "hamburg": (53.5511, 9.9937),
        "muenchen": (48.1351, 11.5820),
        "munich": (48.1351, 11.5820),
        "koeln": (50.9375, 6.9603),
        "cologne": (50.9375, 6.9603),
        "frankfurt": (50.1109, 8.6821),
        "stuttgart": (48.7758, 9.1829),
        "duesseldorf": (51.2277, 6.7735),
        "leipzig": (51.3397, 12.3731),
        "dortmund": (51.5136, 7.4653),
        "essen": (51.4556, 7.0116),
        "bremen": (53.0793, 8.8017),
        "dresden": (51.0504, 13.7373),
        "hannover": (52.3759, 9.7320),
        "nuernberg": (49.4521, 11.0767),
        "nuremberg": (49.4521, 11.0767),
        "duisburg": (51.4344, 6.7623),
        "bochum": (51.4818, 7.2162),
        "wuppertal": (51.2562, 7.1508),
        "bielefeld": (52.0302, 8.5315),
        "bonn": (50.7374, 7.0982),
        "muenster": (51.9607, 7.6261),
        "karlsruhe": (49.0069, 8.4037),
        "mannheim": (49.4875, 8.4660),
        "augsburg": (48.3705, 10.8978),
        "wiesbaden": (50.0782, 8.2398),
        "gelsenkirchen": (51.5177, 7.0857),
        "moenchengladbach": (51.1854, 6.4417),
        "braunschweig": (52.2689, 10.5268),
        "chemnitz": (50.8278, 12.9214),
        "kiel": (54.3233, 10.1228),
        "aachen": (50.7753, 6.0839),
        "halle": (51.4828, 11.9686),
        "magdeburg": (52.1205, 11.6276),
        "freiburg": (47.9990, 7.8421),
        "krefeld": (51.3388, 6.5853),
        "luebeck": (53.8655, 10.6866),
        "mainz": (49.9929, 8.2473),
        "erfurt": (50.9848, 11.0299),
        "oberhausen": (51.4970, 6.8833),
        "rostock": (54.0834, 12.1088),
        "kassel": (51.3127, 9.4797),
        "hagen": (51.3671, 7.4633),
        "saarbruecken": (49.2402, 6.9969),
        "hamm": (51.6811, 7.8188),
        "muelheim": (51.4283, 6.8794),
        "ludwigshafen": (49.4811, 8.4353),
        "potsdam": (52.3989, 13.0656),
        "leverkusen": (51.0459, 6.9953),
        "oldenburg": (53.1439, 8.2139),
        "osnabrueck": (52.2799, 8.0472),
        "solingen": (51.1706, 7.0844),
        "heidelberg": (49.3988, 8.6724),
        "darmstadt": (49.8738, 8.6506),
        "herne": (51.5427, 7.2223),
        "regensburg": (49.0134, 12.1016),
        "neuss": (51.1983, 6.6908),
        "paderborn": (51.7189, 8.7575),
        "offenbach": (50.1055, 8.7610),
        "ingolstadt": (48.7665, 11.4258),
        "wien": (48.2082, 16.3738),
        "vienna": (48.2082, 16.3738),
        "zuerich": (47.3769, 8.5417),
        "zurich": (47.3769, 8.5417),
        "salzburg": (47.8095, 13.0550),
        "graz": (47.0707, 15.4395),
        "linz": (48.3069, 14.2858),
        "innsbruck": (47.2692, 11.4041),
        "bern": (46.9480, 7.4474),
        "basel": (47.5596, 7.5886),
        "genf": (46.2044, 6.1432),
        "geneva": (46.2044, 6.1432),
    }

    @classmethod
    async def geocode_address(cls, city: str) -> Tuple[float, float]:
        """
        Konvertiert einen Stadtnamen oder eine Postleitzahl in Breiten- und Längengrad.
        Nutzt ein lokales Geocoding-Wörterbuch für höchste Stabilität und Geschwindigkeit,
        und greift auf Nominatim (OpenStreetMap) als Fallback zurück.
        """
        # Normalisiere den Namen zur Suche
        city_clean = city.lower().strip().replace("ä", "ae").replace("ö", "oe").replace("ü", "ue").replace("ß", "ss")
        
        # 1. Lokaler Schnell-Lookup (Case-Insensitive & Umlaut-tolerant)
        for city_key, coords in cls.LOCAL_GEODATA.items():
            if city_key in city_clean:
                logger.info("Lokales Geocoding-Treffer für '%s': %s", city, coords)
                return coords
                
        # 2. Remote Fallback über Nominatim
        headers = {"User-Agent": cls.USER_AGENT}
        params = {
            "q": city,
            "format": "json",
            "limit": 1,
            "addressdetails": 1
        }
        
        async with httpx.AsyncClient(timeout=15) as client:
            try:
                response = await client.get(cls.NOMINATIM_URL, params=params, headers=headers)
                response.raise_for_status()
                data = response.json()
                if not data:
                    raise ValueError(f"Ort '{city}' konnte geografisch nicht ermittelt werden.")
                
                lat = float(data[0]["lat"])
                lon = float(data[0]["lon"])
                logger.info("Nominatim Geocoding-Treffer für '%s': (%s, %s)", city, lat, lon)
                return lat, lon
            except Exception as e:
                logger.error("Fehler bei der Geokodierung für '%s': %s", city, e)
                raise

    @classmethod
    async def search_osm_companies(cls, lat: float, lon: float, radius_km: int, direction: str) -> List[Dict]:
        """
        Führt eine geografische Abfrage via Overpass QL im Kreisradius durch, um KMU-Firmen zu finden.
        """
        # Capping the OSM search radius to 50km to prevent Overpass timeouts
        effective_radius_km = min(radius_km, 50)
        radius_meters = effective_radius_km * 1000
        
        # Bestimme OSM office-Tags basierend auf der Fachrichtung (inclusive company/yes für maximale Trefferquote)
        direction_lower = direction.lower()
        if "it" in direction_lower or "software" in direction_lower:
            office_filter = '["office"~"it|company|yes|telecommunication"]'
        elif "beratung" in direction_lower or "consulting" in direction_lower:
            office_filter = '["office"~"consulting|company|yes"]'
        elif "finanz" in direction_lower or "finance" in direction_lower or "controlling" in direction_lower:
            office_filter = '["office"~"financial|insurance|company|yes"]'
        elif "marketing" in direction_lower or "vertrieb" in direction_lower or "sales" in direction_lower:
            office_filter = '["office"~"advertising|marketing|company|yes"]'
        elif "personal" in direction_lower or "hr" in direction_lower or "recruiting" in direction_lower:
            office_filter = '["office"~"employment|company|yes"]'
        elif "engineering" in direction_lower or "ingenieur" in direction_lower or "technik" in direction_lower:
            office_filter = '["office"~"engineer|company|yes|industrial"]'
        elif "logistik" in direction_lower or "logistics" in direction_lower or "supply" in direction_lower:
            office_filter = '["office"~"logistics|company|yes|transport"]'
        elif "health" in direction_lower or "gesundheit" in direction_lower or "medizin" in direction_lower:
            office_filter = '["office"~"medical|company|yes|health"]'
        elif any(kw in direction_lower for kw in ["flugbegleiter", "steward", "cabin crew", "flight attendant", "travel", "reise", "airport", "flughafen", "airline", "luftfahrt"]):
            office_filter = '["office"~"airline|travel|logistics|company|yes"]'
        elif direction_lower in ["sonstiges", "other", "allgemein", ""]:
            # Branchenunabhängige Suche: Alle Arten von Unternehmen und Büros scannen
            office_filter = '["office"~"it|company|yes|consulting|financial|telecommunication|advertising|employment|engineer|logistics|medical"]'
        else:
            # Allround-Fallback: Finde alle registrierten Büros / Unternehmen
            office_filter = '["office"~"it|company|yes|consulting|financial|telecommunication"]'

        # Overpass QL Query: NUR echte Arbeitgeber (office-Tags + relevante Gewerbe-Amenities).
        # WICHTIG: Keine ungefilterten ["website"]["name"]-Zeilen — die ziehen sonst JEDES
        # OSM-Element mit Name+Website rein (Restaurants, Hotels, Apotheken, Fähren, ganze
        # Städte) und hebeln den office_filter aus. Das blähte die Treffer um Faktor ~8 auf
        # und führte dazu, dass die Pipeline hunderte branchenfremde Betriebe crawlte.
        query = f"""
        [out:json][timeout:60];
        (
          node{office_filter}(around:{radius_meters},{lat},{lon});
          way{office_filter}(around:{radius_meters},{lat},{lon});
          node["amenity"~"bank|coworking"]["name"]["website"](around:{radius_meters},{lat},{lon});
          way["amenity"~"bank|coworking"]["name"]["website"](around:{radius_meters},{lat},{lon});
          node["building"~"commercial|office"]["name"]["website"]["office"](around:{radius_meters},{lat},{lon});
          way["building"~"commercial|office"]["name"]["website"]["office"](around:{radius_meters},{lat},{lon});
        );
        out body center;
        """
        
        headers = {
            "User-Agent": cls.USER_AGENT,
            "Content-Type": "application/x-www-form-urlencoded"
        }
        
        data = None
        for server_url in cls.OVERPASS_SERVERS:
            logger.info("Versuche OSM-Abfrage über Overpass-Server: %s", server_url)
            async with httpx.AsyncClient(timeout=65) as client:
                try:
                    response = await client.post(server_url, data={"data": query}, headers=headers)
                    response.raise_for_status()
                    data = response.json()
                    logger.info("Erfolgreiche OSM-Abfrage über Server: %s", server_url)
                    break
                except Exception as e:
                    logger.warning("Fehler bei Overpass-Server %s (%s). Probiere nächsten Server...", server_url, e)
                    continue
                    
        if not data:
            logger.error("Kritisch: Alle Overpass-Server sind fehlgeschlagen oder ausgelastet.")
            return []
            
        try:
            companies: List[Dict] = []
            elements = data.get("elements", [])
            
            for el in elements:
                tags = el.get("tags", {})
                name = tags.get("name", tags.get("operator", tags.get("brand", "")))
                
                # Firmen ohne Namen ignorieren
                if not name:
                    continue
                    
                street = tags.get("addr:street", "")
                housenumber = tags.get("addr:housenumber", "")
                street_full = f"{street} {housenumber}".strip() if street else ""
                
                # Geografische Koordinaten auslesen (OSM gibt bei Ways 'center' aus)
                c_lat = el.get("lat", el.get("center", {}).get("lat", 0.0))
                c_lon = el.get("lon", el.get("center", {}).get("lon", 0.0))
                
                company_data = {
                    "name": name,
                    "street": street_full,
                    "city": tags.get("addr:city", ""),
                    "postcode": tags.get("addr:postcode", ""),
                    "website": tags.get("website", tags.get("contact:website", "")),
                    "latitude": c_lat,
                    "longitude": c_lon
                }
                companies.append(company_data)
            
            # Namen deduplizieren
            unique_companies: List[Dict] = []
            seen_names: set = set()
            for c in companies:
                norm_name = c["name"].lower().strip()
                if norm_name not in seen_names:
                    seen_names.add(norm_name)
                    unique_companies.append(c)
                    
            return unique_companies
        except Exception as e:
            logger.error("Fehler beim Verarbeiten der OSM-Ergebnisse: %s", e)
            return []

# Kurzer Testlauf
if __name__ == "__main__":
    import asyncio

    async def test() -> None:
        logging.basicConfig(level=logging.DEBUG)
        logger.info("Geokodiere Düsseldorf...")
        try:
            lat, lon = await DiscoveryEngine.geocode_address("Düsseldorf")
            logger.info("Koordinaten: %s, %s", lat, lon)
            logger.info("Suche IT-Firmen im Umkreis von 5km...")
            companies = await DiscoveryEngine.search_osm_companies(lat, lon, 5, "IT")
            logger.info("Gefundene Firmen: %d", len(companies))
            for c in companies[:5]:
                logger.info("- %s (%s), Website: %s", c['name'], c['city'], c['website'])
        except Exception as e:
            logger.error("Test gescheitert: %s", e)
            
    asyncio.run(test())
