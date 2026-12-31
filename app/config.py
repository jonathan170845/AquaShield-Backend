from typing import Literal
from pydantic import Field, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file='.env', extra='ignore')
    database_url: str = 'sqlite:///./aquashield.db'
    auth_mode: Literal['firebase', 'development'] = 'firebase'
    dev_api_token: str = ''
    firebase_enabled: bool = False
    firebase_credentials_path: str = 'secrets/service-account.json'
    firebase_database_url: str = ''
    mqtt_enabled: bool = False
    mqtt_host: str = 'mqtt.bifriends.my.id'
    mqtt_port: int = 1883
    mqtt_username: str = ''
    mqtt_password: str = ''
    mqtt_tls: bool = False
    mqtt_transport: Literal['tcp', 'websockets'] = 'tcp'
    mqtt_websocket_path: str = '/mqtt'
    command_timeout_seconds: int = Field(default=10, ge=1)
    offline_after_seconds: int = Field(default=60, ge=20)
    weather_cache_seconds: int = Field(default=600, ge=60)
    # BMKG replies 301 from api.bmkg.go.id/publik/prakiraan-cuaca?adm4=... to this URL (checked 2026-12-30).
    bmkg_forecast_url: str = 'https://www.bmkg.go.id/publik/cuaca/{adm4}'
    bmkg_default_adm4: str = Field(default='31.73.07.1001', pattern=r'^\d{2}\.\d{2}\.\d{2}\.\d{4}$')
    # BMKG refreshes twice a day; 30 minutes keeps data current and requests far below 60/min.
    bmkg_cache_seconds: int = Field(default=1800, ge=60)
    # Max distance between requested coordinates and the matched kelurahan's BMKG centre.
    bmkg_max_match_km: float = Field(default=50, gt=0)
    nominatim_url: str = 'https://nominatim.openstreetmap.org/reverse'
    nominatim_user_agent: str = 'AquaShield-Backend/1.0 (set NOMINATIM_USER_AGENT with a contact)'
    # AI assessment, monitoring only: it never sends commands to the device.
    ai_enabled: bool = False
    ai_interval_seconds: int = Field(default=900, ge=60)
    cors_origins: list[str] = []

    @model_validator(mode='after')
    def validate_development(self):
        if self.auth_mode == 'development' and len(self.dev_api_token) < 24:
            raise ValueError('Development mode requires DEV_API_TOKEN of at least 24 characters')
        if self.firebase_enabled and not self.firebase_database_url:
            raise ValueError('FIREBASE_DATABASE_URL is required for mirroring')
        return self
