from decimal import Decimal, ROUND_DOWN
from os import getenv
from pathlib import Path
from typing import Literal

from pydantic import Field, SecretStr
from pydantic_settings import BaseSettings, SettingsConfigDict

POSITION_LIMIT = 5
SCHEDULE_SECONDS = 900
SCHEDULE_NAME = "paper-trading"
PILOT_CAPITAL = Decimal("100000")
TARGET_PERCENT = Decimal("2")


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=Path(__file__).resolve().parents[2] / ".env",
        env_file_encoding="utf-8-sig",
    )

    trading_mode: Literal["paper"] = "paper"
    trading_capital_ngn: Decimal = Field(default=Decimal("0"), ge=0, decimal_places=2, max_digits=18)
    dip_percent: Decimal = Field(default=Decimal("2"), gt=0, lt=100)
    recovery_percent: Decimal = Field(default=Decimal("0.5"), gt=0, lt=100)
    lookback_minutes: int = Field(default=60, ge=2)
    lookback_poll_seconds: int = Field(default=60, ge=1, le=60)
    paper_fee_percent: Decimal = Field(default=Decimal("0.25"), ge=0, lt=100, decimal_places=4)
    max_spread_percent: Decimal = Field(default=Decimal("2"), gt=0, lt=100)
    max_quote_age_seconds: int = Field(default=20, ge=1, le=60)
    google_client_id: str = ""
    google_client_secret: SecretStr = SecretStr("")
    session_secret: SecretStr = SecretStr("")
    cron_secret: SecretStr = SecretStr("")
    database_url: SecretStr = SecretStr("")
    quidax_live_verified_key_sha256: SecretStr = SecretStr("")
    live_order_timeout_minutes: int = Field(default=30, ge=15, le=1440)
    quidax_live_fee_percent: Decimal | None = Field(default=None, ge=0, lt=100, decimal_places=6)
    quidax_credential_key: SecretStr = SecretStr("")
    quidax_api_key: SecretStr = SecretStr("")
    frontend_origin: str = "http://localhost:5173"

    @property
    def scheduled(self) -> bool:
        return getenv("VERCEL") == "1" or bool(self.cron_secret.get_secret_value())

    @property
    def schedule_enabled(self) -> bool:
        return self.scheduled and getenv("VERCEL_ENV", "production") == "production"

    @property
    def position_budget_ngn(self) -> Decimal:
        return (self.trading_capital_ngn / POSITION_LIMIT).quantize(
            Decimal("0.01"), rounding=ROUND_DOWN
        )
