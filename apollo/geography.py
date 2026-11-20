"""Location matching for Spanish concert listings."""

import unicodedata


def normalized(value: str) -> str:
    return " ".join(unicodedata.normalize("NFKC", value).casefold().split())


def place_key(value: str) -> str:
    value = unicodedata.normalize("NFKD", normalized(value))
    return " ".join("".join(
        char if char.isalnum() else " "
        for char in value if not unicodedata.combining(char)
    ).split())


# Municipality names from Spain's INE, with common venue-listing spellings below.
_MUNICIPALITIES = """
Abadiño
Abanto y Ciérvana-Abanto Zierbena
Ajangiz
Alonsotegi
Amorebieta-Etxano
Amoroto
Arakaldo
Arantzazu
Areatza
Arrankudiaga
Arratzu
Arrieta
Arrigorriaga
Artea
Artzentales
Atxondo
Aulesti
Bakio
Balmaseda
Barakaldo
Barrika
Basauri
Bedia
Berango
Bermeo
Berriatua
Berriz
Bilbao
Busturia
Derio
Dima
Durango
Ea
Elantxobe
Elorrio
Erandio
Ereño
Ermua
Errigoiti
Etxebarri
Etxebarria
Forua
Fruiz
Galdakao
Galdames
Gamiz-Fika
Garai
Gatika
Gautegiz Arteaga
Gernika-Lumo
Getxo
Gizaburuaga
Gordexola
Gorliz
Güeñes
Ibarrangelu
Igorre
Ispaster
Iurreta
Izurtza
Karrantza Harana/Valle de Carranza
Kortezubi
Lanestosa
Larrabetzu
Laukiz
Leioa
Lekeitio
Lemoa
Lemoiz
Lezama
Loiu
Mallabia
Mañaria
Markina-Xemein
Maruri-Jatabe
Meñaka
Mendata
Mendexa
Morga
Mundaka
Mungia
Munitibar-Arbatzegi Gerrikaitz
Murueta
Muskiz
Muxika
Nabarniz
Ondarroa
Orozko
Ortuella
Otxandio
Plentzia
Portugalete
Santurtzi
Sestao
Sondika
Sopela
Sopuerta
Sukarrieta
Trucios-Turtzioz
Ubide
Ugao-Miraballes
Urduliz
Urduña/Orduña
Usansolo
Valle de Trápaga-Trapagaran
Zaldibar
Zalla
Zamudio
Zaratamo
Zeanuri
Zeberio
Zierbena
Ziortza-Bolibar
"""
_BIZKAIA_CITIES = {place_key(name): place_key(name) for name in _MUNICIPALITIES.strip().splitlines()}
_CITY_ALIASES = {
    "Abanto y Ciérvana-Abanto Zierbena": ("Abanto Zierbena", "Abanto y Ciérvana"),
    "Amorebieta-Etxano": ("Amorebieta", "Zornotza"),
    "Barakaldo": ("Baracaldo", "Ansio"),
    "Bilbao": ("Bilbo", "Bilbao/Bilbo", "Bilbo/Bilbao", "Bolueta", "Zorrotzaurre"),
    "Galdakao": ("Galdácano",),
    "Gernika-Lumo": ("Gernika", "Guernica", "Guernica y Luno"),
    "Getxo": ("Guecho", "Algorta", "Las Arenas"),
    "Karrantza Harana/Valle de Carranza": ("Karrantza", "Carranza", "Valle de Carranza", "Karrantza Harana"),
    "Leioa": ("Lejona",),
    "Markina-Xemein": ("Markina", "Marquina-Jeméin"),
    "Mungia": ("Munguía",),
    "Munitibar-Arbatzegi Gerrikaitz": ("Munitibar",),
    "Muskiz": ("Musques",),
    "Santurtzi": ("Santurce",),
    "Sopela": ("Sopelana",),
    "Trucios-Turtzioz": ("Trucios", "Turtzioz"),
    "Ugao-Miraballes": ("Ugao", "Miravalles"),
    "Urduña/Orduña": ("Urduña", "Orduña"),
    "Valle de Trápaga-Trapagaran": ("Valle de Trápaga", "Trapagaran"),
}
for city, aliases in _CITY_ALIASES.items():
    _BIZKAIA_CITIES.update({place_key(alias): place_key(city) for alias in aliases})

_BIZKAIA_PROVINCES = {
    "bizkaia", "vizcaya", "biscay", "es bi", "bi", "48",
    "provincia de bizkaia", "provincia de vizcaya", "bizkaia euskadi",
}
_REGIONS = {"euskadi", "pais vasco", "basque country", "euskal herria", "es pv", "pv", "euskadi pais vasco"}


def city_key(city: str) -> str:
    key = place_key(city)
    return _BIZKAIA_CITIES.get(key, key)


def is_in_spain(country: str) -> bool:
    return place_key(country) in {"es", "esp", "spain", "espana"}


def is_in_bizkaia(city: str, province: str | None) -> bool:
    region = place_key(province or "")
    if region in _BIZKAIA_PROVINCES:
        return True
    if region and region == place_key(city):
        return region in _BIZKAIA_CITIES
    if region and region not in _REGIONS:
        return False
    return place_key(city) in _BIZKAIA_CITIES


_VENUE_ALIASES = {
    "fever": "santana 27",
    "sala fever": "santana 27",
    "sala santana 27": "santana 27",
    "santana 27 fever": "santana 27",
    "sala santana 27 fever club": "santana 27",
    "santana 27 fever club": "santana 27",
    "bilbao arena": "bilbao arena miribilla",
    "palacio de los deportes bilbao arena miribilla": "bilbao arena miribilla",
    "sonora": "sala sonora",
    "mytho": "sala mytho",
    "sala mito": "sala mytho",
    "el crystal": "crystal",
    "sala crystal": "crystal",
    "el crystal bilbao": "crystal",
    "cristal": "crystal",
    "bilbao exhibition centre": "bec",
    "bilbao exhibition centre bec": "bec",
}


def venue_key(venue: str) -> str:
    key = place_key(venue)
    return _VENUE_ALIASES.get(key, key)
