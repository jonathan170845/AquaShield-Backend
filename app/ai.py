"""AI flood assessment in monitoring mode: it stores and shows a status and never sends a command.

The forecast is the mean of three LSTMs (seeds 0 to 2) of the flood2stage study, run with NumPy. They
were trained on water levels at rivers, gates and pumps in and around Jakarta, not on this device, so the
output is experimental until it is checked against data from the device. Site traits are set to the training
average because they need months of local history.
"""
import logging
import threading
from pathlib import Path
import numpy as np
from sqlalchemy import select
from .models import Assessment, Device, Telemetry, now_ms

log = logging.getLogger(__name__)
WEIGHTS = Path(__file__).parent / 'data' / 'ai_lstm.npz'
MODEL = 'lstm-jakarta-mean3'
STEP_MS, STEPS, MAX_AGE_MS = 15 * 60_000, 96, 20 * 60_000   # 24 h of 15-minute steps
HORIZON = 1            # index of the 30-minute forecast (15, 30, 45, 60)
MIN_READINGS = 4       # at least one hour of data
TRAITS = 8
STATUSES = ('SAFE', 'WARNING', 'DANGER', 'CRITICAL')


def status_index(score):
    return int(np.digitize(score, (0.25, 0.5, 1 - 1e-6)))


class Lstm:
    def __init__(self, path=WEIGHTS):
        with np.load(path) as f:
            self.members = [{k[2:]: f[k] for k in f.files if k[0] == s} for s in sorted({k[0] for k in f.files})]

    def forecast(self, x):
        """x: (batch, 96, 6). Returns the scaled level 15, 30, 45 and 60 minutes ahead."""
        x = np.concatenate([x, np.zeros((*x.shape[:2], TRAITS), x.dtype)], -1)
        return np.mean([self._run(w, x) for w in self.members], 0)

    @staticmethod
    def _run(w, x):
        size = w['l.weight_hh_l0'].shape[1]
        h = c = np.zeros((len(x), size), 'f4')
        with np.errstate(over='ignore'):
            for k in range(x.shape[1]):
                g = (x[:, k] @ w['l.weight_ih_l0'].T + w['l.bias_ih_l0']
                     + h @ w['l.weight_hh_l0'].T + w['l.bias_hh_l0'])
                i, f, o = (1 / (1 + np.exp(-g[:, a * size:(a + 1) * size])) for a in (0, 1, 3))
                c = f * c + i * np.tanh(g[:, 2 * size:3 * size])
                h = o * np.tanh(c)
            z = (h - h.mean(1, keepdims=True)) / np.sqrt(h.var(1, keepdims=True) + 1e-5)
            z = z * w['k.n.weight'] + w['k.n.bias']
            z = z @ w['k.f.0.weight'].T + w['k.f.0.bias']
            z = z / (1 + np.exp(-z))
        return x[:, -1, 3:4] + (z @ w['k.f.2.weight'].T + w['k.f.2.bias']) / 10


def build_input(times, levels, rain, critical_cm, end_ms):
    """Align readings to 15-minute steps using only values at or before each step.

    Level is scaled so that 0 is dry and 1 is the critical level. Rain is mm per 15 minutes.
    """
    times = np.asarray(times, 'i8')
    grid = end_ms - STEP_MS * np.arange(STEPS - 1, -1, -1)
    at = np.searchsorted(times, grid, side='right') - 1
    age = np.where(at >= 0, grid - times[np.maximum(at, 0)], np.iinfo('i8').max)
    seen = age <= MAX_AGE_MS
    scaled = np.asarray(levels, 'f8') / critical_cm
    x = np.zeros((STEPS, 6))
    x[:, 0] = np.arange(-STEPS + 1, 1) / 96
    step_rain = np.where(seen, np.asarray(rain, 'f8')[np.maximum(at, 0)], 0)
    x[:, 1] = x[:, 2] = np.log1p(step_rain) * 2
    x[:, 3] = np.clip(np.where(at >= 0, scaled[np.maximum(at, 0)], 0), -5, 5)   # last known level
    x[:, 4] = seen
    x[:, 5] = np.log1p(np.minimum(age / 60_000, 2880) / 60)
    return x.astype('f4'), seen


def assess(model, times, levels, rain, critical_cm, end_ms):
    """rain: mm per hour, None when unavailable."""
    base = {'timestamp': end_ms, 'model': MODEL, 'mode': 'MONITOR', 'horizonMinutes': 30}
    if len(times) == 0:
        return {**base, 'status': None, 'message': 'No telemetry in the last 24 hours'}
    known = np.array([r is not None for r in rain])
    x, seen = build_input(times, levels, [(r or 0) / 4 for r in rain], critical_cm, end_ms)
    base['coveragePercent'] = round(float(seen.mean()) * 100, 1)
    base['rainAvailable'] = bool(known.any())
    if not seen[-1]:
        return {**base, 'status': None, 'message': 'Latest reading is older than 20 minutes'}
    if seen.sum() < MIN_READINGS:
        return {**base, 'status': None, 'message': 'At least one hour of readings is required'}
    no_rain, flat = x.copy(), x.copy()
    no_rain[:, 1:3] = 0
    flat[:, 3] = x[-1, 3]
    out = model.forecast(np.stack([x, no_rain, flat]))
    full, without_rain, without_history = (float(v) for v in out[:, HORIZON])
    now, ahead = status_index(x[-1, 3]), status_index(full)
    rise_cm = float(x[-1, 3] - x[-3, 3]) * critical_cm
    result = {**base, 'status': STATUSES[ahead], 'score': round(min(max(full, 0), 1), 3),
              'currentStatus': STATUSES[now], 'currentScore': round(min(max(float(x[-1, 3]), 0), 1), 3),
              'forecastCm': [round(max(float(v), 0) * critical_cm, 1) for v in out[0]],
              'rise30MinCm': round(rise_cm, 1), 'reason': None, 'message': 'No higher status expected within 30 min'}
    if ahead > now:
        name, value = min((('RAIN', without_rain), ('LEVEL_HISTORY', without_history)), key=lambda p: p[1])
        text = f'{STATUSES[ahead].capitalize()} expected within 30 min. The water changed by {rise_cm:+.1f} cm in 30 min.'
        if value < full:
            label = {'RAIN': 'the recent rain', 'LEVEL_HISTORY': 'the recent change in level'}[name]
            left = STATUSES[status_index(value)].capitalize()
            text += f' Without {label} the forecast would be {left}.'
            result['reason'] = {'factor': name, 'scoreWithout': round(min(max(value, 0), 1), 3),
                                'statusWithout': left.upper()}
        result['message'] = text
    return result


class Assessor:
    def __init__(self, service):
        self.service = service
        self.model = None
        self.load = threading.Lock()
        self.stop = threading.Event()
        self.thread = threading.Thread(target=self.run, name='ai', daemon=True)

    def assess(self, device_id, end_ms=None):
        end_ms = end_ms or now_ms()
        with self.load:
            self.model = self.model or Lstm()
        svc = self.service
        with svc.sessions() as db:
            device = db.get(Device, device_id)
            owner, critical = device.owner_uid, device.settings['criticalCm']
            start = end_ms - STEPS * STEP_MS
            query = select(Telemetry.timestamp_ms, Telemetry.data).where(Telemetry.device_id == device_id)
            earlier = db.execute(query.where(Telemetry.timestamp_ms <= start).order_by(
                Telemetry.timestamp_ms.desc(), Telemetry.id.desc()).limit(1)).all()
            rows = earlier + db.execute(query.where(
                Telemetry.timestamp_ms > start, Telemetry.timestamp_ms <= end_ms
            ).order_by(Telemetry.timestamp_ms, Telemetry.id)).all()
        result = {'deviceId': device_id, **assess(
            self.model, [t for t, _ in rows], [d['waterLevelCm'] for _, d in rows],
            [d.get('rainfallMmHr') for _, d in rows], critical, end_ms)}
        if result['status'] is None:
            return result
        with svc.lock, svc.sessions() as db:
            db.add(Assessment(device_id=device_id, timestamp_ms=end_ms, data=result))
            db.commit()
        try:
            svc.firebase.write(f'users/{owner}/assessments/{device_id}', result)
        except Exception:
            log.exception('Firebase write of the AI assessment failed for %s', device_id)
        return result

    def run_once(self):
        with self.service.sessions() as db:
            online = list(db.scalars(select(Device.id).where(Device.is_online == True)))
        for device_id in online:
            try:
                self.assess(device_id)
            except Exception:
                log.exception('AI assessment failed for %s', device_id)

    def run(self):
        while not self.stop.wait(self.service.settings.ai_interval_seconds):
            try:
                self.run_once()
            except Exception:
                log.exception('AI assessment round failed')

    def start(self):
        if self.service.settings.ai_enabled:
            self.thread.start()

    def close(self):
        self.stop.set()
        if self.thread.is_alive():
            self.thread.join()
