"""User-preference endpoint tests using an in-memory fake store (no database, no migration)."""
from unittest.mock import Mock
import pytest
from fastapi.testclient import TestClient
from app.config import Settings
from app.main import create_app, identity

EMPTY = {'adm4': None, 'province': None, 'regency': None, 'district': None, 'village': None}
KEBON_JERUK = {'adm4': '31.73.04.1001', 'province': 'DKI JAKARTA', 'regency': 'KOTA ADM. JAKARTA BARAT',
               'district': 'KEBON JERUK', 'village': 'KEBON JERUK'}
PALMERAH = {'adm4': '31.73.07.1001', 'province': 'DKI JAKARTA', 'regency': 'KOTA ADM. JAKARTA BARAT',
            'district': 'PAL MERAH', 'village': 'PALMERAH'}


class FakeDB:
    """Stands in for a SQLAlchemy session: rows live in a dict keyed by firebase_uid."""
    def __init__(self, rows):
        self.rows = rows

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def scalar(self, statement):
        uid = next(iter(statement.compile().params.values()))  # value of `firebase_uid == :uid`
        return self.rows.get(uid)

    def add(self, row):
        self.rows[row.firebase_uid] = row

    def commit(self):
        pass


@pytest.fixture
def api():
    rows = {}
    cfg = Settings(_env_file=None, auth_mode='development', dev_api_token='a-local-test-token-at-least-24')
    svc = Mock()
    svc.sessions = lambda: FakeDB(rows)
    app = create_app(cfg, svc, Mock(), Mock())
    app.state.settings, app.state.service = cfg, svc
    current = {'uid': 'user-1'}
    app.dependency_overrides[identity] = lambda: {'uid': current['uid']}
    with TestClient(app) as client:
        yield client, rows, current, app


def test_get_returns_nulls_when_nothing_saved(api):
    client, rows, _, _ = api
    response = client.get('/user-preferences')
    assert response.status_code == 200 and response.json() == EMPTY
    assert rows == {}  # reading never creates a record


def test_put_creates_then_get_returns_it(api):
    client, rows, _, _ = api
    response = client.put('/user-preferences/location', json=KEBON_JERUK)
    assert response.status_code == 200 and response.json() == KEBON_JERUK
    assert client.get('/user-preferences').json() == KEBON_JERUK
    assert list(rows) == ['user-1']


def test_put_updates_the_same_record(api):
    client, rows, _, _ = api
    client.put('/user-preferences/location', json=KEBON_JERUK)
    first = rows['user-1']
    assert client.put('/user-preferences/location', json=PALMERAH).json() == PALMERAH
    assert rows['user-1'] is first and len(rows) == 1
    assert client.get('/user-preferences').json() == PALMERAH


def test_put_nulls_clears_location_but_keeps_record(api):
    client, rows, _, _ = api
    client.put('/user-preferences/location', json=PALMERAH)
    assert client.put('/user-preferences/location', json=EMPTY).json() == EMPTY
    assert client.get('/user-preferences').json() == EMPTY
    assert len(rows) == 1


def test_uid_comes_from_token_not_body(api):
    client, rows, _, _ = api
    response = client.put('/user-preferences/location', json={**PALMERAH, 'firebase_uid': 'victim'})
    assert response.status_code == 422  # unknown body fields are rejected
    client.put('/user-preferences/location', json=PALMERAH)
    assert list(rows) == ['user-1']


def test_preferences_are_isolated_per_user(api):
    client, rows, current, _ = api
    client.put('/user-preferences/location', json=KEBON_JERUK)
    current['uid'] = 'user-2'
    assert client.get('/user-preferences').json() == EMPTY
    client.put('/user-preferences/location', json=PALMERAH)
    assert client.get('/user-preferences').json() == PALMERAH
    current['uid'] = 'user-1'
    assert client.get('/user-preferences').json() == KEBON_JERUK
    assert set(rows) == {'user-1', 'user-2'}


def test_validation_rejects_oversized_adm4(api):
    client, _, _, _ = api
    assert client.put('/user-preferences/location', json={'adm4': 'x' * 21}).status_code == 422


def test_requires_authentication(api):
    client, _, _, app = api
    app.dependency_overrides.clear()
    assert client.get('/user-preferences').status_code == 401
    assert client.put('/user-preferences/location', json=EMPTY).status_code == 401
