"""Resolve a latitude/longitude to a BMKG ADM4 (kelurahan/desa) code.

BMKG's forecast API accepts only ADM4 codes. Coordinates are reverse-geocoded to place names
with OpenStreetMap Nominatim, then matched by name against the bundled Kemendagri wilayah
list (app/data/wilayah.csv, Permendagri 72/2019, the code scheme BMKG uses). The match is
name-based, so an ambiguous or unknown place raises LocationError instead of guessing.
"""
import csv
import logging
import re
from pathlib import Path
import httpx

log = logging.getLogger(__name__)

WILAYAH_CSV = Path(__file__).parent / 'data' / 'wilayah.csv'
ADM4_PATTERN = re.compile(r'^\d{2}\.\d{2}\.\d{2}\.\d{4}$')
VILLAGE_KEYS = ('village', 'suburb', 'quarter', 'neighbourhood', 'hamlet')
DISTRICT_KEYS = ('city_district', 'suburb', 'district', 'municipality')
CITY_KEYS = ('city', 'county', 'regency', 'town', 'municipality', 'state_district')
_PREFIXES = re.compile(r'^(kota administrasi|kota adm|kabupaten administrasi|kab adm|kota|kabupaten|kab|kecamatan|kec|kelurahan|kel|desa)\b')


class LocationError(Exception):
    """The coordinates could not be mapped to exactly one ADM4 code."""


def normalize_name(name):
    text = re.sub(r'[^a-z0-9 ]', ' ', str(name).lower())
    text = re.sub(r'\s+', ' ', text).strip()
    text = _PREFIXES.sub('', text).strip()
    return text.replace(' ', '')


class WilayahIndex:
    def __init__(self, path=WILAYAH_CSV):
        self.names = {}        # code -> display name
        self.villages = {}     # normalized village name -> [adm4 codes]
        self.cities = {}       # normalized city name -> [adm2 codes]
        with open(path, encoding='utf-8', newline='') as handle:
            for row in csv.reader(handle):
                if len(row) != 2:
                    continue
                code, name = row
                self.names[code] = name
                key = normalize_name(name)
                if ADM4_PATTERN.match(code):
                    self.villages.setdefault(key, []).append(code)
                elif re.fullmatch(r'\d{2}\.\d{2}', code):
                    self.cities.setdefault(key, []).append(code)

    def exists(self, adm4):
        return bool(ADM4_PATTERN.match(adm4)) and adm4 in self.names

    def resolve(self, address):
        def values(keys):
            seen = []
            for k in keys:
                v = address.get(k)
                if v and normalize_name(v) not in seen:
                    seen.append(normalize_name(v))
            return seen

        cities = {c for name in values(CITY_KEYS) for c in self.cities.get(name, [])}
        if not cities:
            raise LocationError('Could not identify the city/regency for these coordinates')
        village_names = values(VILLAGE_KEYS)
        matches = [code for name in village_names for code in self.villages.get(name, [])
                   if code.rsplit('.', 2)[0] in cities or code[:5] in cities]
        matches = list(dict.fromkeys(matches))
        if len(matches) > 1:
            districts = set(values(DISTRICT_KEYS))
            narrowed = [c for c in matches if normalize_name(self.names.get(c.rsplit('.', 1)[0], '')) in districts]
            matches = narrowed or matches
        if len(matches) > 1:
            primary = normalize_name(address.get('village', ''))
            narrowed = [c for c in matches if normalize_name(self.names[c]) == primary]
            matches = narrowed or matches
        if not matches:
            raise LocationError('No kelurahan/desa matched these coordinates')
        if len(matches) > 1:
            raise LocationError('Coordinates match more than one kelurahan/desa; pass adm4 instead')
        return matches[0]


class Geocoder:
    def __init__(self, index, url, user_agent, timeout=5):
        self.index, self.url = index, url
        self.client = httpx.Client(timeout=timeout, headers={'User-Agent': user_agent})
        self.cache = {}

    def adm4(self, latitude, longitude):
        # ~11 m grid: repeat lookups for one device never re-hit Nominatim (policy: <= 1 req/s).
        key = (round(latitude, 4), round(longitude, 4))
        if key in self.cache:
            return self.cache[key]
        try:
            response = self.client.get(self.url, params={
                'lat': latitude, 'lon': longitude, 'format': 'jsonv2', 'zoom': 18, 'addressdetails': 1})
            response.raise_for_status()
            address = response.json().get('address')
            if not isinstance(address, dict) or address.get('country_code') != 'id':
                raise LocationError('Coordinates are not inside Indonesia')
        except (httpx.HTTPError, ValueError, AttributeError) as exc:
            raise ConnectionError(f'Reverse geocoding unavailable: {exc}') from exc
        code = self.index.resolve(address)
        if len(self.cache) >= 1024:
            self.cache.clear()
        self.cache[key] = code
        return code

    def close(self):
        self.client.close()
