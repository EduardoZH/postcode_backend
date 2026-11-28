"""G2 demo — electricity, water and heat channels, readings and control tariffs.

The command is idempotent and writes only the configured demo database. A single
transaction inserts the missing catalogue entries, meters, readings, the demo
employee of branch 1202 and the control tariffs; existing rows are never overwritten.
Run it explicitly with the migration role:

    DEMO_MODE=true MIGRATION_DATABASE_URL=... DEMO_MIGRATION_DATABASE_URL=... \
        python -m scripts.seed_demo_water_heat

The business date of the demo stand is 2026-11-26. Water and heat readings stop on
2026-11-25, so November stays incomplete until 2026-11-30. The electricity channel of
1202 intentionally has no October closing reading: the incomplete-month scenario of
that branch is preserved.
"""

from __future__ import annotations

import json
import os
from datetime import date
from decimal import Decimal
from typing import Any

from sqlalchemy import Connection, create_engine, text

from app.db import demo_database_urls, demo_enabled

BUSINESS_DATE = date(2026, 11, 26)
SEED_LOCK = 81720261126
VALID_FROM = date(2026, 9, 30)
NEXT_SERVICE = date(2027, 9, 1)

# office_id -> postal code used in the demo serials
DEMO_OFFICES = (("1201", "101000"), ("1202", "105064"))

WATER = {
    "code": "water",
    "name": "Водоснабжение",
    "unit": "m3",
    "values": (
        ("100", "2026-09-30", "commission", True),
        ("110", "2026-10-31", "demo", False),
        ("118", "2026-11-25", "demo", False),
    ),
    "price": "42.50",
}
HEAT = {
    "code": "heat",
    "name": "Тепло",
    "unit": "Gcal",
    "values": (
        ("20", "2026-09-30", "commission", True),
        ("22", "2026-10-31", "demo", False),
        ("25", "2026-11-25", "demo", False),
    ),
    "price": "2180",
}
METER_KIND = {"code": "meter", "name": "Счётчик"}

# A created electricity channel keeps kWh visible in the journal. Branch 1202 keeps
# the pre-existing missing October closing reading.
ELECTRICITY_VALUES = {
    "1201": (("1000", "2026-09-30", "commission", True), ("1120", "2026-10-31", "demo", False)),
    "1202": (("1000", "2026-09-30", "commission", True), ("1050", "2026-10-15", "demo", False)),
}


class SeedError(RuntimeError):
    """An existing demo key cannot be reused without changing its meaning."""


def _scalar(connection: Connection, sql: Any, params: dict[str, Any] | None = None) -> Any:
    statement = sql if not isinstance(sql, str) else text(sql)
    return connection.execute(statement, params or {}).scalar()


def _rows(connection: Connection, sql: Any, params: dict[str, Any] | None = None):
    statement = sql if not isinstance(sql, str) else text(sql)
    return connection.execute(statement, params or {}).mappings().all()


def _ensure_dictionary(
    connection: Connection,
    *,
    dictionary: str,
    code: str,
    name: str,
    unit: str | None = None,
    bands: list[str] | None = None,
    stats: dict[str, Any],
) -> tuple[str, str | None]:
    """Return (id, chosen tariff band) for a catalogue entry, creating it if absent."""
    existing = (
        connection.execute(
            text("""
            SELECT id, dictionary, code, name, unit, tariff_bands, archived
            FROM dictionary_items WHERE dictionary = :dictionary AND code = :code
        """),
            {"dictionary": dictionary, "code": code},
        )
        .mappings()
        .first()
    )
    if existing is not None:
        if existing["archived"]:
            raise SeedError(
                f"{dictionary} entry {existing['id']!r} (code {code!r}) is archived; "
                "the demo stands needs an active entry"
            )
        if dictionary == "resource":
            if existing["unit"] != unit:
                raise SeedError(
                    f"resource {existing['id']!r} (code {code!r}) has unit "
                    f"{existing['unit']!r}, expected {unit!r}"
                )
            existing_bands = existing["tariff_bands"] or []
            if not existing_bands:
                raise SeedError(f"resource {existing['id']!r} (code {code!r}) has no tariff bands")
            chosen = "Основной" if "Основной" in existing_bands else existing_bands[0]
            if chosen != "Основной":
                stats["warnings"].append(
                    f"resource {existing['id']!r} uses tariff band {chosen!r} instead of 'Основной'"
                )
            return existing["id"], chosen
        return existing["id"], None

    by_id = _scalar(connection, "SELECT 1 FROM dictionary_items WHERE id = :id", {"id": code})
    if by_id is not None:
        raise SeedError(f"dictionary item id {code!r} is already used by another catalogue entry")
    connection.execute(
        text("""
            INSERT INTO dictionary_items(
              id, dictionary, code, name, unit, tariff_bands, archived, sort_order)
            VALUES (:id, :dictionary, :code, :name, :unit, CAST(:bands AS jsonb), false, 20)
        """),
        {
            "id": code,
            "dictionary": dictionary,
            "code": code,
            "name": name,
            "unit": unit,
            "bands": json.dumps(bands) if bands is not None else None,
        },
    )
    stats["inserted"].append(f"{dictionary}:{code}")
    return code, (bands[0] if bands else None)


def _ensure_branch_employee(connection: Connection, office_id: str, stats: dict[str, Any]) -> str:
    """An active synthetic E employee of the branch owns the seeded history."""
    existing = _scalar(
        connection,
        """
        SELECT u.id
        FROM users u
        JOIN assignments a ON a.user_id = u.id
        WHERE u.synthetic AND u.status = 'active'
          AND a.status = 'active' AND a.role = 'E' AND a.scope_kind = 'branch'
          AND a.scope_id = :office
          AND a.valid_from <= :business_date
          AND (a.valid_until IS NULL OR a.valid_until >= :business_date)
        ORDER BY u.id LIMIT 1
        """,
        {"office": office_id, "business_date": BUSINESS_DATE},
    )
    if existing is not None:
        return existing

    user_id = f"demo_e_{office_id}"
    user = (
        connection.execute(
            text("SELECT id, synthetic, status FROM users WHERE id = :id"), {"id": user_id}
        )
        .mappings()
        .first()
    )
    if user is not None:
        if not user["synthetic"] or user["status"] != "active":
            raise SeedError(
                f"demo employee {user_id!r} already exists as a non-synthetic or "
                f"{user['status']} user"
            )
        raise SeedError(
            f"demo employee {user_id!r} has no valid E assignment for branch {office_id} "
            f"on {BUSINESS_DATE}"
        )

    email = f"{user_id}@example.invalid"
    if _scalar(
        connection, text("SELECT 1 FROM users WHERE normalized_email = :email"), {"email": email}
    ):
        raise SeedError(f"demo employee email {email!r} is already used by another user")
    connection.execute(
        text("""
            INSERT INTO access_scopes(kind, id, label) VALUES ('branch', :office, :label)
            ON CONFLICT (kind, id) DO NOTHING
        """),
        {"office": office_id, "label": f"ОПС {office_id}"},
    )
    connection.execute(
        text("""
            INSERT INTO users(id, full_name, work_email, normalized_email, status, synthetic)
            VALUES (:id, :name, :email, :email, 'active', true)
        """),
        {
            "id": user_id,
            "name": f"Синтетический сотрудник ОПС {office_id}",
            "email": email,
        },
    )
    connection.execute(
        text("""
            INSERT INTO assignments(id, user_id, role, scope_kind, scope_id, status, valid_from)
            VALUES (:id, :user, 'E', 'branch', :office, 'active', DATE '2020-01-01')
        """),
        {"id": f"a_{user_id}", "user": user_id, "office": office_id},
    )
    stats["inserted"].append(f"employee:{user_id}")
    return user_id


def _ensure_meter(
    connection: Connection,
    *,
    office_id: str,
    resource_code: str,
    resource_id: str,
    unit: str,
    band: str,
    kind_id: str,
    serial: str,
    initial: str,
    stats: dict[str, Any],
) -> tuple[str, bool]:
    """Reuse an active channel by (office, resource) or create a deterministic one."""
    existing = (
        connection.execute(
            text("""
            SELECT m.meter_id, m.unit, m.tariff_band, m.serial
            FROM meters m JOIN equipment e ON e.id = m.meter_id
            WHERE m.office_id = :office AND m.resource = :resource AND e.valid_to IS NULL
            ORDER BY e.valid_from, m.meter_id LIMIT 1
        """),
            {"office": office_id, "resource": resource_id},
        )
        .mappings()
        .first()
    )
    if existing is not None:
        channel = f"branch {office_id}, meter {existing['meter_id']!r}"
        stats["reused"].append(f"meter:{existing['meter_id']}")
        if existing["unit"] != unit:
            raise SeedError(f"{channel} has unit {existing['unit']!r}, expected {unit!r}")
        if existing["tariff_band"] != band:
            bands = _scalar(
                connection,
                "SELECT tariff_bands FROM dictionary_items WHERE id = :id",
                {"id": resource_id},
            )
            if existing["tariff_band"] not in bands:
                raise SeedError(f"{channel} has unknown tariff band {existing['tariff_band']!r}")
            stats["warnings"].append(
                f"{channel} keeps tariff band {existing['tariff_band']!r} instead of {band!r}"
            )
        return existing["meter_id"], False

    meter_id = f"g2demo-{resource_code}-{office_id}"
    occupied = (
        connection.execute(
            text("SELECT office_id, kind, valid_to FROM equipment WHERE id = :id"),
            {"id": meter_id},
        )
        .mappings()
        .first()
    )
    if occupied is not None:
        raise SeedError(
            f"branch {office_id}, meter {meter_id!r} is already used by office "
            f"{occupied['office_id']!r} (kind {occupied['kind']!r})"
        )
    connection.execute(
        text("""
            INSERT INTO equipment(
              id, office_id, kind, serial, valid_from, next_service_date, version)
            VALUES (:id, :office, :kind, :serial, :valid_from, :next_service, 1)
        """),
        {
            "id": meter_id,
            "office": office_id,
            "kind": kind_id,
            "serial": serial,
            "valid_from": VALID_FROM,
            "next_service": NEXT_SERVICE,
        },
    )
    connection.execute(
        text("""
            INSERT INTO meters(
              meter_id, office_id, resource, unit, serial, installed_at,
              initial_value, tariff_band)
            VALUES (:id, :office, :resource, :unit, :serial, :installed,
                    CAST(:initial AS numeric), :band)
        """),
        {
            "id": meter_id,
            "office": office_id,
            "resource": resource_id,
            "unit": unit,
            "serial": serial,
            "installed": VALID_FROM,
            "initial": initial,
            "band": band,
        },
    )
    stats["inserted"].append(f"meter:{meter_id}")
    return meter_id, True


def _ensure_reading(
    connection: Connection,
    *,
    meter_id: str,
    office_id: str,
    resource_code: str,
    author_id: str,
    day: str,
    value: Decimal,
    source: str,
    baseline: bool,
    stats: dict[str, Any],
) -> None:
    reading_date = date.fromisoformat(day)
    channel = f"branch {office_id}, meter {meter_id!r}"
    active = (
        connection.execute(
            text("""
            SELECT id, value, source, is_baseline
            FROM readings
            WHERE meter_id = :meter AND reading_date = :day AND status = 'active'
        """),
            {"meter": meter_id, "day": reading_date},
        )
        .mappings()
        .first()
    )
    if active is not None:
        if active["is_baseline"] != baseline:
            raise SeedError(f"{channel} has an incompatible baseline on {day}")
        stats["reused"].append(f"reading:{active['id']}")
        if active["value"] != value or active["source"] != source:
            stats["warnings"].append(
                f"reading {active['id']!r} on {day} keeps its current value/source/type "
                f"(expected {value} {source} baseline={baseline})"
            )
        return
    previous, following, next_value = connection.execute(
        text("""
            SELECT previous.value, following.reading_date, following.value
            FROM meters m
            LEFT JOIN LATERAL (
                SELECT value FROM readings
                WHERE meter_id = m.meter_id AND status = 'active' AND reading_date < :day
                ORDER BY reading_date DESC LIMIT 1
            ) previous ON true
            LEFT JOIN LATERAL (
                SELECT reading_date, value FROM readings
                WHERE meter_id = m.meter_id AND status = 'active' AND reading_date > :day
                ORDER BY reading_date LIMIT 1
            ) following ON true
            WHERE m.meter_id = :meter
        """),
        {"meter": meter_id, "day": reading_date},
    ).one()
    months = {reading_date.replace(day=1)}
    if following is not None:
        months.add(following.replace(day=1))
    closed = _scalar(
        connection,
        """
        SELECT min(month) FROM reading_periods
        WHERE office_id = :office AND month = ANY(:months) AND status = 'closed'
        """,
        {"office": office_id, "months": sorted(months)},
    )
    if closed is not None:
        raise SeedError(f"{channel}: period {closed:%Y-%m} is closed")
    if (
        _scalar(
            connection,
            "SELECT 1 FROM readings WHERE meter_id = :meter AND reading_date = :day LIMIT 1",
            {"meter": meter_id, "day": reading_date},
        )
        is not None
    ):
        raise SeedError(f"{channel} on {day} has only superseded history")
    if (previous is not None and value < previous) or (
        next_value is not None and value > next_value
    ):
        raise SeedError(
            f"{channel} on {day}: demo value {value} conflicts with adjacent readings "
            f"({previous}, {next_value})"
        )

    reading_id = f"g2demo-{resource_code}-{office_id}-{reading_date:%Y%m%d}"
    logical_id = f"g2demo-log-{resource_code}-{office_id}-{reading_date:%Y%m%d}"
    occupied = _scalar(
        connection,
        "SELECT 1 FROM readings WHERE id = :id OR reading_id = :logical LIMIT 1",
        {"id": reading_id, "logical": logical_id},
    )
    if occupied is not None:
        raise SeedError(f"{channel}: demo reading key for {day} is already used")
    connection.execute(
        text("""
            INSERT INTO readings(
              id, reading_id, revision_no, meter_id, reading_date, value, source,
              status, author_id, is_baseline, is_final)
            VALUES (:id, :logical, 1, :meter, :day, CAST(:value AS numeric), :source,
              'active', :author, :baseline, false)
        """),
        {
            "id": reading_id,
            "logical": logical_id,
            "meter": meter_id,
            "day": reading_date,
            "value": value,
            "source": source,
            "author": author_id,
            "baseline": baseline,
        },
    )
    stats["inserted"].append(f"reading:{reading_id}")


def _seed_series(
    connection: Connection,
    *,
    office_id: str,
    meter_id: str,
    resource_code: str,
    author_id: str,
    values: tuple[tuple[str, str, str, bool], ...],
    created: bool,
    stats: dict[str, Any],
) -> str:
    installed, valid_from, initial, band = connection.execute(
        text("""
            SELECT m.installed_at, e.valid_from, m.initial_value, m.tariff_band
            FROM meters m JOIN equipment e ON e.id = m.meter_id
            WHERE m.meter_id = :meter
        """),
        {"meter": meter_id},
    ).one()
    first_valid_day = max(installed, valid_from)
    channel = f"branch {office_id}, meter {meter_id!r}"
    if not created:
        history = _rows(
            connection,
            """
            SELECT id, reading_date, value, is_baseline, is_final FROM readings
            WHERE meter_id = :meter AND status = 'active' ORDER BY reading_date
            """,
            {"meter": meter_id},
        )
        if (
            not history
            or not history[0]["is_baseline"]
            or history[0]["reading_date"] < first_valid_day
            or history[0]["value"] != initial
            or initial < 0
        ):
            raise SeedError(f"{channel} has no compatible active commissioning reading")
        previous = initial
        for row in history:
            if row["is_final"]:
                raise SeedError(f"{channel} has a final reading on {row['reading_date']}")
            if row["value"] < previous:
                raise SeedError(f"{channel} has decreasing history on {row['reading_date']}")
            previous = row["value"]
        stats["reused"].append(f"reading:{history[0]['id']}")
        first_valid_day = history[0]["reading_date"]

    # Keep the fixture's cumulative offsets relative to the actual opening value.
    fixture_initial = Decimal(values[0][0])
    for value, day, source, baseline in values if created else values[1:]:
        if date.fromisoformat(day) < first_valid_day:
            raise SeedError(f"{channel} was not installed or active on {day}")
        _ensure_reading(
            connection,
            meter_id=meter_id,
            office_id=office_id,
            resource_code=resource_code,
            author_id=author_id,
            day=day,
            value=initial + (Decimal(value) - fixture_initial),
            source=source,
            baseline=baseline,
            stats=stats,
        )
    return band


def _ensure_tariff(
    connection: Connection,
    *,
    region_code: int,
    resource_id: str,
    unit: str,
    band: str,
    default_band: str,
    price: str,
    stats: dict[str, Any],
) -> None:
    valid_from = date(2025, 1, 1)
    existing = (
        connection.execute(
            text("""
            SELECT id, price, unit FROM tariffs
            WHERE region_code = :region AND resource = :resource
              AND tariff_band = :band AND valid_from = :valid_from
        """),
            {
                "region": region_code,
                "resource": resource_id,
                "band": band,
                "valid_from": valid_from,
            },
        )
        .mappings()
        .first()
    )
    if existing is not None:
        stats["reused"].append(f"tariff:{existing['id']}")
        if Decimal(existing["price"]) != Decimal(price) or existing["unit"] != unit:
            stats["warnings"].append(
                f"existing tariff {existing['id']!r} for {resource_id} region "
                f"{region_code} keeps price {existing['price']} {existing['unit']} "
                f"instead of {price} {unit}"
            )
        return
    tariff_id = f"g2demo-tariff-{resource_id}-{region_code}"
    if band != default_band:
        tariff_id += f"-{band}"
    occupied = _scalar(connection, text("SELECT 1 FROM tariffs WHERE id = :id"), {"id": tariff_id})
    if occupied is not None:
        raise SeedError(f"tariff id {tariff_id!r} is already used by a different version")
    connection.execute(
        text("""
            INSERT INTO tariffs(
              id, region_code, resource, price, unit, valid_from, reason, tariff_band)
            VALUES (:id, :region, :resource, CAST(:price AS numeric), :unit, :valid_from,
                    'Демонстрационный тариф', :band)
        """),
        {
            "id": tariff_id,
            "region": region_code,
            "resource": resource_id,
            "price": price,
            "unit": unit,
            "valid_from": valid_from,
            "band": band,
        },
    )
    stats["inserted"].append(f"tariff:{tariff_id}")


def _find_electricity_resource(connection: Connection):
    """Reuse an existing electricity resource under any stable server id."""
    return (
        connection.execute(
            text("""
            SELECT id, code, unit, tariff_bands
            FROM dictionary_items
            WHERE dictionary = 'resource' AND archived = false
              AND (
                lower(code) IN ('electricity', 'electric', 'electro', 'power')
                OR lower(unit) IN ('kwh', 'квт·ч', 'квт-ч')
              )
            ORDER BY (lower(code) = 'electricity') DESC, id
            LIMIT 1
        """)
        )
        .mappings()
        .first()
    )


def _effective_price(connection: Connection, region: int, resource: str, band: str, day: date):
    return _scalar(
        connection,
        text("""
            SELECT price FROM tariffs
            WHERE region_code = :region AND resource = :resource AND tariff_band = :band
              AND valid_from <= :day
            ORDER BY valid_from DESC LIMIT 1
        """),
        {"region": region, "resource": resource, "band": band, "day": day},
    )


def seed(connection: Connection) -> dict[str, Any]:
    """Apply the whole demo fixture in the caller's transaction."""
    stats: dict[str, Any] = {"inserted": [], "reused": [], "warnings": []}
    connection.execute(text("SELECT pg_advisory_xact_lock(:key)"), {"key": SEED_LOCK})

    # Reading commands and period closure serialize on these same office rows.
    offices = {
        row["office_id"]: dict(row)
        for row in _rows(
            connection,
            text("""
                SELECT office_id, status, region_code
                FROM offices WHERE office_id = ANY(:offices) ORDER BY office_id
                FOR UPDATE
            """),
            {"offices": [office for office, _ in DEMO_OFFICES]},
        )
    }
    missing = {office for office, _ in DEMO_OFFICES} - set(offices)
    if missing:
        raise SeedError(
            "demo registry is missing offices "
            + ", ".join(sorted(missing))
            + "; run scripts.seed_demo first"
        )

    kind_id, _ = _ensure_dictionary(
        connection,
        dictionary="equipment",
        code=METER_KIND["code"],
        name=METER_KIND["name"],
        stats=stats,
    )
    resources: dict[str, tuple[str, str, str]] = {}
    for spec in (WATER, HEAT):
        resource_id, band = _ensure_dictionary(
            connection,
            dictionary="resource",
            code=spec["code"],
            name=spec["name"],
            unit=spec["unit"],
            bands=["Основной"],
            stats=stats,
        )
        assert band is not None
        resources[spec["code"]] = (resource_id, spec["unit"], band)

    electricity = _find_electricity_resource(connection)
    if electricity is not None:
        electricity_id = electricity["id"]
        electricity_unit = electricity["unit"]
        bands = electricity["tariff_bands"] or []
        if not bands:
            raise SeedError(f"electricity resource {electricity_id!r} has no tariff bands")
        electricity_band = "Основной" if "Основной" in bands else bands[0]
        if electricity_band != "Основной":
            stats["warnings"].append(
                f"electricity resource {electricity_id!r} uses tariff band "
                f"{electricity_band!r} instead of 'Основной'"
            )
        stats["reused"].append(f"resource:{electricity_id}")
    else:
        electricity_id, electricity_band = _ensure_dictionary(
            connection,
            dictionary="resource",
            code="electricity",
            name="Электроэнергия",
            unit="kWh",
            bands=["Основной"],
            stats=stats,
        )
        assert electricity_band is not None
        electricity_unit = _scalar(
            connection,
            text("SELECT unit FROM dictionary_items WHERE id = :id"),
            {"id": electricity_id},
        )

    authors: dict[str, str] = {}
    for office_id, _postal in DEMO_OFFICES:
        office = offices[office_id]
        if office["status"] not in {"active", "closed"}:
            stats["warnings"].append(
                f"office {office_id} has status {office['status']!r}; its demo channels are skipped"
            )
            continue
        authors[office_id] = _ensure_branch_employee(connection, office_id, stats)

    used_bands: set[tuple[int, str, str]] = set()
    for office_id, postal in DEMO_OFFICES:
        if office_id not in authors:
            continue
        office = offices[office_id]
        values = _rows(
            connection,
            text("""
                SELECT m.meter_id, m.resource, m.unit, m.tariff_band
                FROM meters m JOIN equipment e ON e.id = m.meter_id
                WHERE m.office_id = :office AND e.valid_to IS NULL
            """),
            {"office": office_id},
        )
        electricity = next((row for row in values if row["resource"] == electricity_id), None)
        if electricity is None:
            electricity_meter, created = _ensure_meter(
                connection,
                office_id=office_id,
                resource_code="electricity",
                resource_id=electricity_id,
                unit=electricity_unit,
                band=electricity_band,
                kind_id=kind_id,
                serial=f"ЭЛ-{postal}",
                initial="1000",
                stats=stats,
            )
        else:
            electricity_meter = electricity["meter_id"]
            created = False
            stats["reused"].append(f"meter:{electricity_meter}")
        if created or electricity_meter == f"g2demo-electricity-{office_id}":
            _seed_series(
                connection,
                meter_id=electricity_meter,
                office_id=office_id,
                resource_code="electricity",
                author_id=authors[office_id],
                values=ELECTRICITY_VALUES[office_id],
                created=created,
                stats=stats,
            )

        for code, spec in (("water", WATER), ("heat", HEAT)):
            resource_id, unit, band = resources[code]
            meter_id, created = _ensure_meter(
                connection,
                office_id=office_id,
                resource_code=code,
                resource_id=resource_id,
                unit=unit,
                band=band,
                kind_id=kind_id,
                serial=f"{'ВД' if code == 'water' else 'ТЕП'}-{postal}",
                initial=spec["values"][0][0],
                stats=stats,
            )
            channel_band = _seed_series(
                connection,
                meter_id=meter_id,
                office_id=office_id,
                resource_code=code,
                author_id=authors[office_id],
                values=spec["values"],
                created=created,
                stats=stats,
            )
            used_bands.add((office["region_code"], code, channel_band))

    specs = {"water": WATER, "heat": HEAT}
    for region, code, band in sorted(used_bands):
        resource_id, unit, default_band = resources[code]
        price = specs[code]["price"]
        _ensure_tariff(
            connection,
            region_code=region,
            resource_id=resource_id,
            unit=unit,
            band=band,
            default_band=default_band,
            price=price,
            stats=stats,
        )
        for day in (date(2026, 10, 31), date(2026, 11, 25)):
            effective = _effective_price(connection, region, resource_id, band, day)
            if effective is not None and effective != Decimal(price):
                stats["warnings"].append(
                    f"effective {code} tariff for region {region} band {band!r} on {day} is "
                    f"{effective}, control sum uses {price}"
                )

    stats["counts"] = {}
    for office_id, _postal in DEMO_OFFICES:
        stats["counts"][office_id] = {
            row["resource"]: row["n"]
            for row in _rows(
                connection,
                text("""
                    SELECT m.resource, count(*) AS n
                    FROM meters m JOIN equipment e ON e.id = m.meter_id
                    WHERE m.office_id = :office AND e.valid_to IS NULL
                    GROUP BY m.resource ORDER BY m.resource
                """),
                {"office": office_id},
            )
        }
    return stats


def main() -> None:
    if not demo_enabled():
        raise SystemExit("DEMO_MODE=true is required to seed demo data")
    try:
        primary, demo = demo_database_urls(
            os.getenv("MIGRATION_DATABASE_URL", ""),
            os.getenv("DEMO_MIGRATION_DATABASE_URL", ""),
        )
    except ValueError as exc:
        raise SystemExit(str(exc)) from None
    primary_engine = create_engine(primary)
    demo_engine = create_engine(demo)
    try:
        with primary_engine.connect() as connection:
            if connection.scalar(text("SELECT current_database()")) != primary.database:
                raise SystemExit("Unexpected primary database")
        with demo_engine.begin() as connection:
            if connection.scalar(text("SELECT current_database()")) != demo.database:
                raise SeedError("Unexpected demo database")
            stats = seed(connection)
        print("G2-DEMO seed: " + json.dumps(stats, ensure_ascii=False, default=str))
    except SeedError as exc:
        raise SystemExit(f"G2-DEMO seed rejected: {exc}") from None
    finally:
        demo_engine.dispose()
        primary_engine.dispose()


if __name__ == "__main__":
    main()
