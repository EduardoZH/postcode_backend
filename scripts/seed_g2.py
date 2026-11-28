"""Synthetic G2 stand: one E channel in 1201 and a separate 1202 channel."""

from __future__ import annotations

import os

from sqlalchemy import create_engine, text

KIND = "g2-meter"
RESOURCE = "g2-water"
TARIFF = "g2-tariff"


def main() -> None:
    url = os.getenv("G2_DATABASE_URL") or os.getenv("DEMO_DATABASE_URL")
    if not url:
        raise SystemExit("G2_DATABASE_URL or DEMO_DATABASE_URL is required")
    engine = create_engine(url)
    try:
        with engine.begin() as db:
            db.execute(
                text("""
                    INSERT INTO dictionary_items(id, dictionary, code, name, sort_order)
                    VALUES (:kind, 'equipment', 'g2-meter', 'Счётчик G2', 1)
                    ON CONFLICT (id) DO NOTHING
                """),
                {"kind": KIND},
            )
            db.execute(
                text("""
                    INSERT INTO dictionary_items(
                      id, dictionary, code, name, unit, tariff_bands, sort_order)
                    VALUES (:resource, 'resource', 'g2-water', 'Вода G2', 'm3',
                      '["default"]'::jsonb, 1)
                    ON CONFLICT (id) DO NOTHING
                """),
                {"resource": RESOURCE},
            )
            db.execute(
                text("""
                    INSERT INTO tariffs(
                      id, region_code, resource, price, unit, valid_from, reason)
                    VALUES (:id, 77, :resource, 42.50, 'm3', DATE '2023-01-01', 'G2')
                    ON CONFLICT (id) DO NOTHING
                """),
                {"id": TARIFF, "resource": RESOURCE},
            )
            for office_id, meter_id in (("1201", "1201-water"), ("1202", "1202-water")):
                db.execute(
                    text("""
                        INSERT INTO equipment(
                          id, office_id, kind, serial, valid_from, next_service_date)
                        VALUES (:id, :office, :kind, :serial, DATE '2026-01-01',
                          DATE '2027-01-01')
                        ON CONFLICT (id) DO NOTHING
                    """),
                    {
                        "id": meter_id,
                        "office": office_id,
                        "kind": KIND,
                        "serial": f"G2{meter_id}",
                    },
                )
                db.execute(
                    text("""
                        INSERT INTO meters(
                          meter_id, office_id, resource, unit, serial, installed_at,
                          initial_value, tariff_band)
                        VALUES (:id, :office, :resource, 'm3', :serial,
                          DATE '2026-01-01', 100, 'default')
                        ON CONFLICT (meter_id) DO NOTHING
                    """),
                    {
                        "id": meter_id,
                        "office": office_id,
                        "resource": RESOURCE,
                        "serial": f"G2{meter_id}",
                    },
                )
                # Technical baseline at the start of October gives a clean T03 pair.
                db.execute(
                    text("""
                        INSERT INTO readings(
                          id, reading_id, revision_no, meter_id, reading_date, value,
                          source, status, author_id, is_baseline)
                        VALUES (:id, :logical, 1, :meter, DATE '2026-10-01', 100,
                          'commission', 'active', 'demo_e', true)
                        ON CONFLICT (id) DO NOTHING
                    """),
                    {
                        "id": f"g2-base-{meter_id}",
                        "logical": f"g2-base-log-{meter_id}",
                        "meter": meter_id,
                    },
                )
        print("Seeded G2 synthetic equipment, channels, tariff and baselines.")
    finally:
        engine.dispose()


if __name__ == "__main__":
    main()
