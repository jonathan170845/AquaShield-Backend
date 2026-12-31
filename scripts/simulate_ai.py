"""Local demo: write 24 h of simulated telemetry for two devices, then run the AI assessment.

Simulated values only, never measurements. Works on a local SQLite database, not on MySQL.
Run from the repository root: python -m scripts.simulate_ai
"""
import json
from unittest.mock import Mock
import numpy as np
from sqlalchemy import delete
from app.config import Settings
from app.models import Assessment, Device, Telemetry, database, now_ms
from app.service import Service

cfg = Settings()
if not cfg.database_url.startswith('sqlite'):
    raise SystemExit('Refusing to run: DATABASE_URL is not SQLite')
engine, sessions = database(cfg.database_url)
weather = Mock()
svc = Service(sessions, cfg, Mock(connected=False), weather, Mock(enabled=False))
minutes = np.arange(-24 * 60, 1, 5)
CASES = {   # level in cm and rain in mm/hour at each minute
    'sim-calm': (np.full(len(minutes), 3.0), np.zeros(len(minutes))),
    'sim-rise': (np.interp(minutes, [-1440, -60, 0], [3, 3, 17]), np.where(minutes > -90, 12.0, 0.0)),
}
end = now_ms()
for device_id, (levels, rain) in CASES.items():
    with sessions() as db:
        for table in (Telemetry, Assessment):
            db.execute(delete(table).where(table.device_id == device_id))
        if db.get(Device, device_id) is None:
            db.add(Device(id=device_id, region='local', name='Simulation', owner_uid='local-admin',
                          latitude=-6.2, longitude=106.8))
        db.commit()
    for m, level, r in zip(minutes, levels, rain):
        t = end + int(m) * 60_000
        weather.rainfall.return_value = {'rainfallMmHr': float(r), 'rainfallSource': 'simulation', 'rainfallObservedAt': t}
        svc.ingest(f'iot/local/{device_id}/telemetry', json.dumps({
            'deviceId': device_id, 'waterLevelCm': float(level), 'waterDetected': False, 'flowRateLMin': 0,
            'rssiDbm': -50, 'doorAngle': 0, 'timestamp': t}), received=t)
    print(json.dumps(svc.ai.assess(device_id), indent=2))
engine.dispose()
