import math
from datetime import datetime, timedelta, timezone


NTP_SYNCED_THRESHOLD_MS = 1_672_531_200_000
MAX_FUTURE_TIMESTAMP_DRIFT_MS = 5 * 60 * 1000

# The configured forecast location (Palmerah, Jakarta Barat) is always WIB with no
# daylight-saving changes, so attaching this fixed offset never alters the wall-clock
# time BMKG reported; it only makes the UTC offset explicit as ISO-8601 requires.
JAKARTA_OFFSET = timezone(timedelta(hours=7))


def event_timestamp(timestamp, received_ms):
    if (timestamp is not None
            and NTP_SYNCED_THRESHOLD_MS <= timestamp <= received_ms + MAX_FUTURE_TIMESTAMP_DRIFT_MS):
        return timestamp, 'device'
    return received_ms, 'server'


def flood_status(water_detected, level_cm, settings):
    if level_cm >= settings['criticalCm']:
        return 'CRITICAL'
    if level_cm >= settings['dangerCm']:
        return 'DANGER'
    if water_detected or level_cm >= settings['warningCm']:
        return 'WARNING'
    return 'SAFE'


def normalize_telemetry(payload, weather, timestamp, timestamp_source, received_ms, settings):
    """Prepare the single telemetry representation used by SQL, REST, and Firebase."""
    return {
        **payload,
        **weather,
        # These are firmware placeholders until their physical sensors are installed.
        'temperatureC': None if payload['temperatureC'] == -1 else payload['temperatureC'],
        'voltage': None if payload['voltage'] == 0 else payload['voltage'],
        'infraredStatus': None if payload['infraredStatus'] == 'CLEAR' else payload['infraredStatus'],
        'timestamp': timestamp,
        'timestampSource': timestamp_source,
        'receivedAt': received_ms,
        'floodStatus': flood_status(payload['waterDetected'], payload['waterLevelCm'], settings),
    }


def device_view(d):
    return {'deviceId': d.id, 'region': d.region, 'name': d.name,
            'ownerUid': d.owner_uid, 'latitude': d.latitude, 'longitude': d.longitude,
            'settings': d.settings, 'isOnline': d.is_online,
            'lastSeenAt': d.last_seen_ms, 'latest': d.latest}


def command_view(c):
    return {**c.payload, 'deviceId': c.device_id, 'status': c.status,
            'createdAt': c.created_ms, 'completedAt': c.completed_ms, 'message': c.message}


def epoch_ms_to_jakarta_iso(ms):
    return datetime.fromtimestamp(ms / 1000, tz=timezone.utc).astimezone(JAKARTA_OFFSET).isoformat()


def bmkg_entry_datetime(entry):
    """Normalize one BMKG forecast entry's timestamp to ISO-8601 with an explicit offset.

    Prefers `local_datetime` (already Jakarta wall-clock time from BMKG). Falls back to
    converting `datetime` (UTC) if `local_datetime` is missing or unparseable. Returns
    None, never a fabricated time, when neither field can be parsed.
    """
    local = entry.get('local_datetime')
    if isinstance(local, str):
        try:
            return datetime.strptime(local, '%Y-%m-%d %H:%M:%S').replace(tzinfo=JAKARTA_OFFSET).isoformat()
        except ValueError:
            pass
    utc = entry.get('datetime')
    if isinstance(utc, str):
        try:
            parsed = datetime.strptime(utc, '%Y-%m-%dT%H:%M:%SZ').replace(tzinfo=timezone.utc)
            return parsed.astimezone(JAKARTA_OFFSET).isoformat()
        except ValueError:
            pass
    return None


def bmkg_forecast_entry(entry):
    """Map one raw BMKG forecast entry into AquaShield's documented forecast item.

    Entries without a usable timestamp are dropped. Any other missing/optional BMKG
    field is passed through as null rather than guessed or interpolated.
    """
    when = bmkg_entry_datetime(entry)
    if when is None:
        return None
    return {
        'datetime': when,
        'temperatureC': entry.get('t'),
        'humidityPercent': entry.get('hu'),
        'weatherCode': entry.get('weather'),
        'weatherDescription': entry.get('weather_desc'),
        'windSpeed': entry.get('ws'),
        'windDirection': entry.get('wd'),
        'cloudCoveragePercent': entry.get('tcc'),
        'visibility': entry.get('vs_text'),
    }


def bmkg_location(lokasi):
    return {
        'province': lokasi.get('provinsi'),
        'city': lokasi.get('kotkab'),
        'district': lokasi.get('kecamatan'),
        'village': lokasi.get('desa'),
        'adm4': lokasi.get('adm4'),
        'latitude': lokasi.get('lat'),
        'longitude': lokasi.get('lon'),
    }


def normalize_bmkg_response(body, adm4_code):
    """Validate and normalize a raw BMKG `prakiraan-cuaca` response for one ADM4 code.

    Raises ValueError if the response is not shaped as expected or holds no forecast
    data for the configured location, so the caller can fall back to its cache instead
    of caching a bad response.
    """
    if not isinstance(body, dict):
        raise ValueError('BMKG response was not a JSON object')
    match = next((item for item in body.get('data') or []
                  if isinstance(item, dict) and (item.get('lokasi') or {}).get('adm4') == adm4_code), None)
    if match is None:
        raise ValueError(f'BMKG response had no data for adm4={adm4_code}')
    entries = []
    for group in match.get('cuaca') or []:
        for item in group if isinstance(group, list) else [group]:
            mapped = bmkg_forecast_entry(item)
            if mapped is not None:
                entries.append(mapped)
    if not entries:
        raise ValueError('BMKG response had no usable forecast entries')
    return bmkg_location(match['lokasi']), entries


def distance_km(lat1, lon1, lat2, lon2):
    p1, p2 = math.radians(lat1), math.radians(lat2)
    a = (math.sin((p2 - p1) / 2) ** 2
         + math.cos(p1) * math.cos(p2) * math.sin(math.radians(lon2 - lon1) / 2) ** 2)
    return 6371.0088 * 2 * math.asin(math.sqrt(a))