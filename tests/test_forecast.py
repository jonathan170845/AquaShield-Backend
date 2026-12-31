from unittest.mock import Mock
import httpx
import pytest
from fastapi.testclient import TestClient
from app.config import Settings
from app.domain import normalize_bmkg_response
from app.geocoding import Geocoder, LocationError, WilayahIndex
from app.integrations import BMKGForecast
from app.main import create_app, identity

ADM4 = '31.73.07.1001'


def bmkg_body(adm4=ADM4, entries=None):
    entries = entries if entries is not None else [
        {'datetime': '2026-12-30T13:00:00Z', 't': 27, 'hu': 92, 'weather': 3, 'weather_desc': 'Berawan',
         'ws': 1.2, 'wd': 'S', 'tcc': 99, 'vs_text': None, 'local_datetime': '2026-12-30 20:00:00'},
        {'datetime': '2026-12-30T16:00:00Z', 't': 26, 'local_datetime': '2026-12-30 23:00:00'}]
    return {'data': [{'lokasi': {'adm4': adm4, 'provinsi': 'DKI Jakarta', 'kotkab': 'Kota Adm. Jakarta Barat',
                                 'kecamatan': 'Pal Merah', 'desa': 'Palmerah',
                                 'lat': -6.2010387639, 'lon': 106.789488962}, 'cuaca': [entries]}]}


def test_normalization_keeps_bmkg_times_and_nulls_missing_fields():
    location, forecast = normalize_bmkg_response(bmkg_body(), ADM4)
    assert location['village'] == 'Palmerah' and location['adm4'] == ADM4
    assert forecast[0]['datetime'] == '2026-12-30T20:00:00+07:00'
    assert forecast[0]['temperatureC'] == 27 and forecast[0]['visibility'] is None
    assert forecast[1]['humidityPercent'] is None and forecast[1]['weatherDescription'] is None
    assert len(forecast) == 2  # no interpolated entries


def test_normalization_falls_back_to_utc_and_rejects_bad_data():
    body = bmkg_body(entries=[{'datetime': '2026-12-30T13:00:00Z', 't': 1}, {'t': 2}])
    assert normalize_bmkg_response(body, ADM4)[1][0]['datetime'] == '2026-12-30T20:00:00+07:00'
    assert len(normalize_bmkg_response(body, ADM4)[1]) == 1
    for bad in ([], {'data': []}, bmkg_body('99.99.99.9999'), bmkg_body(entries=[{'t': 1}])):
        with pytest.raises(ValueError):
            normalize_bmkg_response(bad, ADM4)


def forecaster(responses, ttl=60):
    f = BMKGForecast('https://bmkg.test/{adm4}', ttl)
    f.client.close()
    f.client = Mock()
    f.client.get.side_effect = responses
    return f


def ok(body):
    return Mock(json=Mock(return_value=body), raise_for_status=Mock())


def test_fresh_then_cached_on_failure_and_never_overwritten_by_bad_data():
    f = forecaster([ok(bmkg_body()), httpx.ConnectTimeout('slow'), ok({'oops': 1}), ok(bmkg_body())])
    first = f.forecast(ADM4)
    assert first['dataStatus'] == 'FRESH' and first['success'] and first['lastUpdated'].endswith('+07:00')
    assert f.forecast(ADM4)['dataStatus'] == 'FRESH' and f.client.get.call_count == 1  # TTL throttle
    f.entries[ADM4]['attempt'] -= 100
    cached = f.forecast(ADM4)
    assert cached['dataStatus'] == 'CACHED' and cached['forecast'] == first['forecast']
    f.entries[ADM4]['attempt'] -= 100
    assert f.forecast(ADM4)['dataStatus'] == 'CACHED'  # malformed response keeps last valid cache
    f.entries[ADM4]['attempt'] -= 100
    assert f.forecast(ADM4)['dataStatus'] == 'FRESH'


def test_unavailable_without_cache_and_per_location_isolation():
    f = forecaster([httpx.ConnectError('down')])
    assert f.forecast(ADM4) == {'success': False, 'dataStatus': 'UNAVAILABLE', 'source': 'BMKG',
                                'lastUpdated': None, 'location': None, 'forecast': []}


ADDRESS = {'village': 'Palmerah', 'suburb': 'Palmerah', 'city': 'Jakarta Barat', 'country_code': 'id'}


def test_wilayah_resolution():
    index = WilayahIndex()
    assert index.exists(ADM4) and not index.exists('31.73.07.9999') and not index.exists('bad')
    assert index.resolve(ADDRESS) == ADM4
    assert index.resolve({'village': 'Slipi', 'city': 'Kota Jakarta Barat'}) == '31.73.07.1002'
    with pytest.raises(LocationError):
        index.resolve({'village': 'Palmerah'})
    with pytest.raises(LocationError):
        index.resolve({'village': 'Nowhere', 'city': 'Jakarta Barat'})


def test_geocoder_caches_and_validates():
    g = Geocoder(WilayahIndex(), 'https://nominatim.test', 'test-agent')
    g.client.close()
    g.client = Mock()
    g.client.get.return_value = Mock(json=Mock(return_value={'address': ADDRESS}), raise_for_status=Mock())
    assert g.adm4(-6.20104, 106.78949) == ADM4 and g.adm4(-6.20104, 106.78949) == ADM4
    assert g.client.get.call_count == 1
    g.client.get.return_value = Mock(json=Mock(return_value={'address': {'country_code': 'sg'}}),
                                     raise_for_status=Mock())
    with pytest.raises(LocationError):
        g.adm4(1.3, 103.8)
    g.client.get.side_effect = httpx.ConnectError('offline')
    with pytest.raises(ConnectionError):
        g.adm4(-6.3, 106.9)


@pytest.fixture
def api():
    cfg = Settings(_env_file=None, auth_mode='development', dev_api_token='a-local-test-token-at-least-24')
    forecast, geocoder = Mock(), Mock()
    geocoder.index = WilayahIndex()
    geocoder.adm4.return_value = ADM4
    forecast.forecast.return_value = {'success': True, 'dataStatus': 'FRESH', 'source': 'BMKG',
        'lastUpdated': 'x', 'forecast': [], 'location': {'adm4': ADM4, 'latitude': -6.2010, 'longitude': 106.7895}}
    app = create_app(cfg, Mock(), forecast, geocoder)
    app.state.settings, app.state.forecast, app.state.geocoder = cfg, forecast, geocoder
    app.dependency_overrides[identity] = lambda: {'uid': 'u'}
    with TestClient(app) as client:  # Mock service: lifespan only starts/stops mocks
        yield client, forecast, geocoder, app


def test_endpoint_default_adm4_and_lat_lon(api):
    client, forecast, geocoder, _ = api
    assert client.get('/api/weather/forecast').json()['dataStatus'] == 'FRESH'
    forecast.forecast.assert_called_with(ADM4)
    assert client.get('/api/weather/forecast', params={'adm4': '31.73.07.1002'}).status_code == 200
    forecast.forecast.assert_called_with('31.73.07.1002')
    assert client.get('/api/weather/forecast', params={'lat': -6.2010, 'lon': 106.7895}).status_code == 200
    geocoder.adm4.assert_called_once_with(-6.2010, 106.7895)


@pytest.mark.parametrize('params', [{'lat': -6.2}, {'lon': 106.8}, {'adm4': ADM4, 'lat': -6.2, 'lon': 106.8},
                                    {'adm4': 'abc'}, {'adm4': '31.73.07.9999'}, {'lat': 91, 'lon': 0}])
def test_endpoint_rejects_bad_input(api, params):
    assert api[0].get('/api/weather/forecast', params=params).status_code == 422


def test_endpoint_errors(api):
    client, forecast, geocoder, _ = api
    geocoder.adm4.side_effect = LocationError('no match')
    assert client.get('/api/weather/forecast', params={'lat': -6.2, 'lon': 106.8}).status_code == 422
    geocoder.adm4.side_effect = ConnectionError('down')
    assert client.get('/api/weather/forecast', params={'lat': -6.2, 'lon': 106.8}).status_code == 503
    geocoder.adm4.side_effect = None
    geocoder.adm4.return_value = ADM4
    assert client.get('/api/weather/forecast', params={'lat': -7.0, 'lon': 110.0}).status_code == 422  # too far
    forecast.forecast.return_value = {'success': False, 'dataStatus': 'UNAVAILABLE', 'forecast': []}
    r = client.get('/api/weather/forecast')
    assert r.status_code == 503 and r.json()['success'] is False and r.json()['dataStatus'] == 'UNAVAILABLE'


def test_endpoint_requires_auth(api):
    client, _, _, app = api
    app.dependency_overrides.clear()
    assert client.get('/api/weather/forecast').status_code == 401
