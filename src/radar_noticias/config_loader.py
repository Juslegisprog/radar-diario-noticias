"""Carregamento de configuração e utilitários de janela temporal (America/Sao_Paulo)."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

import yaml


PROJECT_ROOT = Path(__file__).resolve().parents[2]
DEFAULT_CONFIG_PATH = PROJECT_ROOT / "config" / "topics.yaml"
BRT = ZoneInfo("America/Sao_Paulo")


@dataclass(frozen=True)
class TimeWindow:
    start: datetime
    end: datetime

    @property
    def report_date_str(self) -> str:
        return self.end.strftime("%d/%m/%Y")

    @property
    def file_date_slug(self) -> str:
        return self.end.strftime("%d-%m-%Y")

    @property
    def iso_date(self) -> str:
        return self.end.strftime("%Y-%m-%d")

    @property
    def start_display(self) -> str:
        return self.start.strftime("%d/%m/%Y às %H:%M (BRT)")

    @property
    def end_display(self) -> str:
        return self.end.strftime("%d/%m/%Y às %H:%M (BRT)")


def load_config(config_path: Path | None = None) -> dict[str, Any]:
    path = config_path or DEFAULT_CONFIG_PATH
    with path.open("r", encoding="utf-8") as f:
        data = yaml.safe_load(f)
    if not data or "blocks" not in data or len(data["blocks"]) != 9:
        raise ValueError("Configuração inválida: são obrigatórios exatamente 9 blocos temáticos.")
    return data


def compute_report_window(
    reference_dt: datetime | None = None,
    report_hour: int = 19,
    report_minute: int = 15,
    window_hours: int = 48,
    tz_name: str = "America/Sao_Paulo",
) -> TimeWindow:
    """Calcula a janela exata de 48h encerrando às 19h15 do dia de referência (BRT)."""
    tz = ZoneInfo(tz_name)
    now = reference_dt.astimezone(tz) if reference_dt else datetime.now(tz)
    window_end = now.replace(hour=report_hour, minute=report_minute, second=0, microsecond=0)
    window_start = window_end - timedelta(hours=window_hours)
    return TimeWindow(start=window_start, end=window_end)
