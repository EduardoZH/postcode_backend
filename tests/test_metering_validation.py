"""Unit tests for B09 period months and equipment validity boundaries."""

from __future__ import annotations

from datetime import date

from app.metering import DEFAULT_TARIFF_BAND, equipment_active, month_key, month_start


def test_month_start_normalizes_to_the_first_day() -> None:
    assert month_start(date(2023, 1, 15)) == date(2023, 1, 1)
    assert month_start(date(2023, 1, 1)) == date(2023, 1, 1)
    assert month_start(date(2023, 12, 31)) == date(2023, 12, 1)


def test_month_key_serializes_to_the_contract_month() -> None:
    assert month_key(date(2023, 1, 1)) == "2023-01"
    assert month_key(date(2023, 12, 31)) == "2023-12"


def test_equipment_validity_boundaries() -> None:
    assert equipment_active(date(2020, 1, 1), None, date(2026, 11, 28)) is True
    assert equipment_active(date(2020, 1, 1), date(2021, 1, 1), date(2020, 1, 1)) is True
    assert equipment_active(date(2020, 1, 1), date(2021, 1, 1), date(2021, 1, 1)) is True
    assert equipment_active(date(2020, 1, 1), date(2021, 1, 1), date(2021, 1, 2)) is False
    assert equipment_active(date(2020, 1, 1), None, date(2019, 12, 31)) is False


def test_default_tariff_band_is_the_csv_base_band() -> None:
    assert DEFAULT_TARIFF_BAND == "default"
