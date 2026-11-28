"""B09 — shared metering queries for tariffs, periods, history and consumption views.

Consumers receive plain mappings from this module:

* ``active_tariff`` — ``{id, price, unit, valid_from, valid_to_exclusive}`` or ``None``.
  The version is effective from ``valid_from`` inclusively until the next version's
  ``valid_from`` exclusively.
* ``get_or_create_period`` — ``{id, office_id, month, status, version, closed_at,
  closed_by}``; the caller owns the transaction and performs the scope check before
  creating a public route. A closed period is returned unchanged.
* ``readings_history`` — revision rows ordered by ``meter_id, reading_date, revision_no``.
* ``v_consumption_intervals`` — one row per active reading with ``office_id``,
  ``meter_id``, ``reading_id``, ``revision_no``, ``reading_date``, ``month``,
  ``previous_value``, ``value``, ``consumption``, ``resource``, ``unit``,
  ``tariff_band``, ``region_code``, ``tariff_version_id``, ``tariff_price``,
  ``cost_rub``, ``missing_tariff``, ``area_m2``, ``city_id``, ``t_mean``,
  ``is_baseline``, ``is_final``, ``source``. Readings after the active ``final``
  reading or after ``equipment.valid_to`` are excluded; the ``final`` reading itself
  still contributes. The first synthetic reading uses ``meters.initial_value`` and an
  explicit ``baseline`` contributes zero.
* ``v_monthly_consumption`` — grouped ``office_id, resource, month, unit`` with
  ``quantity``, ``cost_rub``, ``missing_tariff``, ``missing_area``,
  ``missing_weather``, ``complete``, ``interval_count``, ``observed_through``,
  ``area_m2`` and ``avg_t_mean``. Rounded interval costs are summed row by row.
  ``cost_rub`` is the cost of the whole group and is ``NULL`` when any interval lacks
  a tariff (F08), while ``quantity`` still reports the physical sum. ``avg_t_mean``
  and ``missing_weather`` come from the office city's daily ``weather`` rows for the
  calendar month, not from interval rows: ``missing_weather`` means that some day of
  the month has no measured temperature, so it is independent of the number of
  channels and of the reading dates. ``complete`` requires a tariff, an area and a
  full daily climate series for the whole month. Consumers B17/B18 must treat an
  incomplete month as unavailable for climate-normalised figures, not as zero weather.

Tariff writes (B17) must lock the tariff key first and then affected offices in
ascending ``office_id`` order, as required by DATABASE.md.
"""

from __future__ import annotations

import uuid
from datetime import UTC, date, datetime
from typing import Any

from fastapi import HTTPException
from sqlalchemy import text
from sqlalchemy.orm import Session

DEFAULT_TARIFF_BAND = "default"

_ACTIVE_TARIFF_SQL = """
    SELECT t.id, t.price, t.unit, t.valid_from,
           (SELECT min(n.valid_from)
            FROM tariffs n
            WHERE n.region_code = t.region_code
              AND n.resource = t.resource
              AND n.tariff_band = t.tariff_band
              AND n.valid_from > t.valid_from) AS valid_to_exclusive
    FROM tariffs t
    WHERE t.region_code = :region_code
      AND t.resource = :resource
      AND t.tariff_band = :tariff_band
      AND t.valid_from <= :on_date
    ORDER BY t.valid_from DESC
    LIMIT 1
"""

_TARIFF_HISTORY_SQL = """
    SELECT t.id, t.price, t.unit, t.valid_from, t.reason,
           (SELECT min(n.valid_from)
            FROM tariffs n
            WHERE n.region_code = t.region_code
              AND n.resource = t.resource
              AND n.tariff_band = t.tariff_band
              AND n.valid_from > t.valid_from) AS valid_to_exclusive
    FROM tariffs t
    WHERE t.region_code = :region_code
      AND t.resource = :resource
      AND t.tariff_band = :tariff_band
      AND t.valid_from <= :through
    ORDER BY t.valid_from
"""

_PERIOD_SQL = """
    SELECT id, office_id, month, status, version, closed_at, closed_by
    FROM reading_periods
    WHERE office_id = :office_id AND month = :month
"""

_READING_HISTORY_SQL = """
    SELECT id, reading_id, revision_no, supersedes_id, meter_id, reading_date, value,
           source, status, author_id, photo_id, is_baseline, is_final, custom, created_at
    FROM readings
    WHERE meter_id = :meter_id
    ORDER BY reading_date, revision_no, id
"""

_REFERENCE_RESOURCE_SQL = """
    SELECT id, code, unit, tariff_bands, archived
    FROM dictionary_items
    WHERE id = :resource_id AND dictionary = 'resource'
    FOR SHARE
"""


def _err(status: int, code: str) -> HTTPException:
    return HTTPException(status, detail=code, headers={"X-Error-Code": code})


def month_start(value: date) -> date:
    """The API month is YYYY-MM; the database key is its first day."""
    return value.replace(day=1)


def effective_tariff_bands(bands: Any) -> list[str]:
    """Catalogue bands as references see them.

    A resource from B07 with a missing or empty ``tariff_bands`` list keeps the implicit
    base band ``default``. An explicit non-empty list is used as-is, so ``default`` is a
    valid channel/tariff zone only when it is present in that list. Reference checks and
    ``catalogue_reference_in_use`` share this rule.
    """
    explicit = [str(band) for band in (bands or [])]
    return explicit or [DEFAULT_TARIFF_BAND]


def month_key(value: date) -> str:
    """Serialize a stored period month back to the contract's YYYY-MM."""
    return value.isoformat()[:7]


def equipment_active(valid_from: date, valid_to: date | None, on_date: date) -> bool:
    """A channel/equipment is current from valid_from inclusively until valid_to."""
    return valid_from <= on_date and (valid_to is None or valid_to >= on_date)


def active_tariff(
    db: Session,
    *,
    region_code: int,
    resource: str,
    on_date: date,
    tariff_band: str = DEFAULT_TARIFF_BAND,
) -> dict[str, Any] | None:
    """Return the tariff version effective on a date for the exact region/resource/band."""
    row = (
        db.execute(
            text(_ACTIVE_TARIFF_SQL),
            {
                "region_code": region_code,
                "resource": resource,
                "tariff_band": tariff_band,
                "on_date": on_date,
            },
        )
        .mappings()
        .first()
    )
    return dict(row) if row is not None else None


def tariff_versions_through(
    db: Session,
    *,
    region_code: int,
    resource: str,
    through: date,
    tariff_band: str = DEFAULT_TARIFF_BAND,
) -> list[dict[str, Any]]:
    """All versions effective on or before a date, oldest first (B17 history)."""
    return [
        dict(row)
        for row in db.execute(
            text(_TARIFF_HISTORY_SQL),
            {
                "region_code": region_code,
                "resource": resource,
                "tariff_band": tariff_band,
                "through": through,
            },
        ).mappings()
    ]


def get_or_create_period(
    db: Session,
    *,
    office_id: str,
    month: date,
    now: datetime | None = None,
) -> dict[str, Any]:
    """Read or lazily create one stable period row under the caller's office lock."""
    normalized = month_start(month)
    office = db.execute(
        text("SELECT office_id FROM offices WHERE office_id = :office_id FOR UPDATE"),
        {"office_id": office_id},
    ).first()
    if office is None:
        raise _err(404, "NOT_FOUND")
    row = (
        db.execute(text(_PERIOD_SQL), {"office_id": office_id, "month": normalized})
        .mappings()
        .first()
    )
    if row is not None:
        return dict(row)
    timestamp = now or datetime.now(UTC)
    # The runtime role may insert only the lazy-creation columns; status and version
    # come from the database defaults 'open' and 1, not from the request.
    db.execute(
        text("""
            INSERT INTO reading_periods(
              id, office_id, month, created_at, updated_at)
            VALUES (:id, :office_id, :month, :now, :now)
            ON CONFLICT (office_id, month) DO NOTHING
        """),
        {
            "id": str(uuid.uuid4()),
            "office_id": office_id,
            "month": normalized,
            "now": timestamp,
        },
    )
    row = (
        db.execute(text(_PERIOD_SQL), {"office_id": office_id, "month": normalized})
        .mappings()
        .one()
    )
    return dict(row)


def readings_history(db: Session, *, meter_id: str) -> list[dict[str, Any]]:
    """All revisions of one channel, ordered by source date and revision."""
    return [
        dict(row)
        for row in db.execute(text(_READING_HISTORY_SQL), {"meter_id": meter_id}).mappings()
    ]


def lock_resource_for_reference(
    db: Session,
    *,
    resource: str,
    unit: str,
    tariff_band: str = DEFAULT_TARIFF_BAND,
) -> dict[str, Any]:
    """Serialize a new meter/tariff reference with catalogue changes.

    ``FOR SHARE`` conflicts with the exclusive lock taken by the B07 directory PATCH,
    so a unit or band change either happens before this check or observes the new
    reference afterwards. Call this before inserting a meter or tariff row.
    """
    row = db.execute(text(_REFERENCE_RESOURCE_SQL), {"resource_id": resource}).mappings().first()
    if row is None or row["archived"]:
        raise _err(422, "VALIDATION_ERROR")
    bands = effective_tariff_bands(row["tariff_bands"])
    if tariff_band not in bands or row["unit"] != unit:
        raise _err(422, "VALIDATION_ERROR")
    return dict(row)
