from pathlib import Path
from unittest.mock import Mock
import numpy as np
import pytest
from sqlalchemy import select
from app.ai import Lstm, STEP_MS, assess, build_input, status_index
from app.models import Assessment, Device, Telemetry, now_ms
from tests.test_backend import ingest, system, telemetry  # noqa: F401  (system is a fixture)

END = 1_798_000_000_000


def series(levels, end=END, rain=0.0):
    n = len(levels)
    return [end - STEP_MS * (n - 1 - i) for i in range(n)], list(levels), [rain] * n


def store(svc, levels, end, rain=0.0):
    with svc.sessions() as db:
        for t, level, r in zip(*series(levels, end, rain)):
            db.add(Telemetry(device_id='gate-001', timestamp_ms=t, data={'waterLevelCm': level, 'rainfallMmHr': r}))
        db.commit()


def test_numpy_model_matches_pytorch():
    with np.load(Path(__file__).parent / 'ai_reference.npz') as ref:
        np.testing.assert_allclose(Lstm().forecast(ref['x']), ref['y'], atol=1e-5)


@pytest.mark.parametrize('score,expected', [(-1, 0), (.24, 0), (.25, 1), (.5, 2), (.99, 2), (1, 3), (1.4, 3)])
def test_status_limits(score, expected):
    assert status_index(score) == expected


def test_input_never_uses_later_readings():
    times, levels, rain = series([5.0] * 96)
    before, _ = build_input(times, levels, rain, 40, END)
    after, _ = build_input(times + [END + 1], levels + [40.0], rain + [99.0], 40, END)
    np.testing.assert_array_equal(before, after)


def test_gap_holds_last_level_and_marks_it():
    times, levels, rain = series([4.0] * 90 + [20.0] * 6)
    keep = [i for i in range(96) if not 40 <= i < 50]
    x, seen = build_input([times[i] for i in keep], [levels[i] for i in keep], [rain[i] for i in keep], 40, END)
    assert not seen[41:50].any() and seen[50]
    assert x[45, 3] == pytest.approx(.1) and x[45, 4] == 0
    assert x[45, 5] == pytest.approx(np.log1p(6 * 15 / 60))


def test_refuses_without_enough_or_fresh_data():
    model = Mock()
    assert assess(model, [], [], [], 40, END)['status'] is None
    assert assess(model, *series([5.0] * 3), 40, END)['status'] is None
    assert assess(model, *series([5.0] * 96, END - 2 * STEP_MS), 40, END)['status'] is None
    model.forecast.assert_not_called()


def test_reason_names_the_input_whose_removal_lowers_the_score_most():
    model = Mock()
    model.forecast.return_value = np.array([[.3, .6, .7, .8], [.3, .3, .3, .3], [.3, .5, .5, .5]])
    r = assess(model, *series([4.0] * 95 + [12.0], rain=8.0), 40, END)
    assert (r['currentStatus'], r['status'], r['score']) == ('WARNING', 'DANGER', .6)
    assert r['reason'] == {'factor': 'RAIN', 'scoreWithout': .3, 'statusWithout': 'WARNING'}
    assert 'Without the recent rain the forecast would be Warning.' in r['message']


@pytest.mark.parametrize('steps', [4, 8, 16])
def test_steady_rise_is_not_forecast_to_fall(steps):
    levels = [3.0] * (95 - steps) + np.linspace(3, 17, steps + 1).tolist()
    r = assess(Lstm(), *series(levels), 40, END)
    assert min(r['forecastCm']) >= 17 and r['rise30MinCm'] > 0


def test_missing_rain_is_reported():
    times, levels, _ = series([4.0] * 96)
    assert assess(Lstm(), times, levels, [None] * 96, 40, END)['rainAvailable'] is False


def test_endpoint_stores_mirrors_and_sends_no_command(system):
    svc, client, _ = system
    store(svc, np.linspace(2, 30, 96).tolist(), now_ms() - 1000)
    r = client.post('/devices/gate-001/assessments').json()
    assert r['status'] in ('SAFE', 'WARNING', 'DANGER', 'CRITICAL') and r['mode'] == 'MONITOR'
    assert client.get('/devices/gate-001/assessments').json() == [r]
    svc.firebase.write.assert_called_once_with('users/owner/assessments/gate-001', r)
    svc.mqtt.publish.assert_not_called()


def test_no_data_is_not_stored(system):
    svc, client, _ = system
    assert client.post('/devices/gate-001/assessments').json()['status'] is None
    assert client.get('/devices/gate-001/assessments').json() == []


def test_other_users_cannot_read_or_run(system):
    from app.main import identity
    _, client, app = system
    app.dependency_overrides[identity] = lambda: {'uid': 'someone-else'}
    assert client.get('/devices/gate-001/assessments').status_code == 404
    assert client.post('/devices/gate-001/assessments').status_code == 404


def test_round_covers_online_devices_and_survives_firebase_failure(system):
    svc, _, _ = system
    svc.firebase.write.side_effect = RuntimeError('down')
    store(svc, [5.0] * 96, now_ms() - 1000)
    svc.ai.run_once()
    with svc.sessions() as db:
        assert db.scalars(select(Assessment)).all() == []   # offline: skipped
    ingest(svc, 'telemetry', telemetry(waterLevelCm=5, timestamp=now_ms()))
    svc.ai.run_once()
    with svc.sessions() as db:
        assert len(db.scalars(select(Assessment)).all()) == 1
        assert db.get(Device, 'gate-001').is_online


def test_disabled_by_default(system):
    svc, _, _ = system
    svc.ai.start()
    assert not svc.ai.thread.is_alive()
