import json
import logging
import math
import queue
import threading
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
import httpx
import paho.mqtt.client as mqtt
from .domain import epoch_ms_to_jakarta_iso, normalize_bmkg_response

log = logging.getLogger(__name__)


class Weather:
    def __init__(self, ttl):
        self.ttl = ttl
        self.cache = {}
        self.client = httpx.Client(timeout=5)
        self.pending = set()
        self.executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix='weather')

    def rainfall(self, latitude, longitude):
        """Never blocks MQTT ingestion: return the cached value and refresh in the background."""
        key = (latitude, longitude)
        cached = self.cache.get(key)
        age = time.monotonic() - cached[0] if cached else None
        if (age is None or age >= self.ttl) and key not in self.pending:
            self.pending.add(key)
            self.executor.submit(self.refresh, key)
        # A value one refresh old is still usable; anything older is reported as N/A.
        if age is not None and age < 2 * self.ttl:
            return cached[1]
        return self.unavailable()

    def close(self):
        self.executor.shutdown(wait=True, cancel_futures=True)
        self.client.close()

    @staticmethod
    def unavailable():
        return {'rainfallMmHr': None, 'rainfallSource': 'unavailable', 'rainfallObservedAt': None}

    def refresh(self, key):
        latitude, longitude = key
        result = self.unavailable()
        try:
            response = self.client.get('https://api.open-meteo.com/v1/forecast', params={
                'latitude': latitude, 'longitude': longitude, 'hourly': 'rain,showers',
                'past_hours': 2, 'forecast_hours': 1, 'timeformat': 'unixtime', 'timezone': 'UTC'})
            response.raise_for_status()
            hourly = response.json()['hourly']
            candidates = [i for i, t in enumerate(hourly['time']) if t <= time.time()]
            i = candidates[-1]
            observed = hourly['time'][i]
            rain = float(hourly['rain'][i]) + float(hourly['showers'][i])
            if not math.isfinite(rain) or rain < 0 or time.time() - observed > 7200:
                raise ValueError('Invalid weather data')
            result = {'rainfallMmHr': rain, 'rainfallSource': 'open-meteo-hourly-model',
                      'rainfallObservedAt': observed * 1000}
        except (httpx.HTTPError, ValueError, KeyError, IndexError, TypeError):
            log.warning('Weather unavailable; storing rainfall as N/A')
        finally:
            self.cache[key] = (time.monotonic(), result)
            self.pending.discard(key)


class BMKGForecast:
    """Fetches, validates, and caches BMKG forecasts, one cache entry per ADM4 code.

    `ttl` only throttles how often this backend polls BMKG (documented limit: 60 requests/min
    per IP); it never fabricates values between BMKG's own updates. A failed refresh never
    overwrites a previously cached valid response, which is then served as CACHED.
    """
    MAX_LOCATIONS = 256

    def __init__(self, url, ttl):
        self.url, self.ttl = url, ttl
        self.client = httpx.Client(timeout=10)
        self.lock = threading.Lock()
        self.entries = {}  # adm4 -> {'payload', 'fetched_ms', 'stale', 'attempt', 'lock'}

    def _entry(self, adm4):
        with self.lock:
            entry = self.entries.get(adm4)
            if entry is None:
                if len(self.entries) >= self.MAX_LOCATIONS:
                    self.entries.pop(next(iter(self.entries)))
                entry = self.entries[adm4] = {'payload': None, 'fetched_ms': None, 'stale': False,
                                              'attempt': None, 'lock': threading.Lock()}
            return entry

    def forecast(self, adm4):
        entry = self._entry(adm4)
        with entry['lock']:  # one BMKG request per location at a time
            now = time.monotonic()
            if entry['attempt'] is None or now - entry['attempt'] >= self.ttl:
                entry['attempt'] = now
                self._refresh(adm4, entry)
            if entry['payload'] is None:
                return {'success': False, 'dataStatus': 'UNAVAILABLE', 'source': 'BMKG',
                        'lastUpdated': None, 'location': None, 'forecast': []}
            return {'success': True, 'source': 'BMKG',
                    'dataStatus': 'CACHED' if entry['stale'] else 'FRESH',
                    'lastUpdated': epoch_ms_to_jakarta_iso(entry['fetched_ms']), **entry['payload']}

    def _refresh(self, adm4, entry):
        try:
            response = self.client.get(self.url.format(adm4=adm4))
            response.raise_for_status()
            location, entries = normalize_bmkg_response(response.json(), adm4)
            entry['payload'] = {'location': location, 'forecast': entries}
            entry['fetched_ms'] = time.time_ns() // 1_000_000
            entry['stale'] = False
        except (httpx.HTTPError, ValueError, TypeError) as exc:
            log.warning('BMKG forecast refresh failed for %s (%s); %s', adm4, exc,
                        'serving cached response' if entry['payload'] else 'no cached response available')
            entry['stale'] = True


class Firebase:
    def __init__(self, settings):
        self.enabled = settings.firebase_enabled
        self.app = None
        if self.enabled or settings.auth_mode == 'firebase':
            import firebase_admin
            from firebase_admin import credentials
            self.app = firebase_admin.initialize_app(
                credentials.Certificate(settings.firebase_credentials_path),
                {'databaseURL': settings.firebase_database_url, 'httpTimeout': 5} if self.enabled else {},
                name='aquashield-' + uuid.uuid4().hex)

    def verify(self, token):
        from firebase_admin import auth
        return auth.verify_id_token(token, app=self.app, check_revoked=True)

    def write(self, path, value):
        if self.enabled:
            from firebase_admin import db
            db.reference(path, app=self.app).set(value)

    def close(self):
        if self.app:
            import firebase_admin
            firebase_admin.delete_app(self.app)


class MQTT:
    def __init__(self, settings):
        self.settings = settings
        self.messages = queue.Queue(maxsize=10000)
        self.connected = False
        self.client = mqtt.Client(mqtt.CallbackAPIVersion.VERSION2,
                                  client_id='aquashield-backend-' + uuid.uuid4().hex[:12],
                                  transport=settings.mqtt_transport)
        if settings.mqtt_username:
            self.client.username_pw_set(settings.mqtt_username, settings.mqtt_password)
        if settings.mqtt_tls:
            self.client.tls_set()
        if settings.mqtt_transport == 'websockets':
            self.client.ws_set_options(path=settings.mqtt_websocket_path)
        self.client.on_connect = self.on_connect
        self.client.on_disconnect = self.on_disconnect
        self.client.on_message = self.on_message
        self.client.reconnect_delay_set(1, 30)

    def on_connect(self, client, userdata, flags, reason_code, properties):
        self.connected = not reason_code.is_failure
        if self.connected:
            client.subscribe([(f'iot/+/+/{channel}', 1) for channel in ('telemetry', 'ack', 'status')])

    def on_disconnect(self, client, userdata, flags, reason_code, properties):
        self.connected = False

    def on_message(self, client, userdata, message):
        if len(message.payload) > 16384:
            log.warning('Oversized MQTT payload discarded')
            return
        try:
            self.messages.put_nowait((message.topic, message.payload, message.retain,
                                      time.time_ns() // 1_000_000))
        except queue.Full:
            log.error('MQTT input queue full; message discarded')

    def start(self):
        if self.settings.mqtt_enabled:
            self.client.connect_async(self.settings.mqtt_host, self.settings.mqtt_port, 60)
            self.client.loop_start()

    def publish(self, topic, payload):
        if not self.connected:
            raise RuntimeError('MQTT is disconnected')
        result = self.client.publish(topic, json.dumps(payload), qos=1, retain=False)
        if result.rc != mqtt.MQTT_ERR_SUCCESS:
            raise RuntimeError('MQTT publish failed')

    def close(self):
        if self.settings.mqtt_enabled:
            self.client.disconnect()
            self.client.loop_stop()
