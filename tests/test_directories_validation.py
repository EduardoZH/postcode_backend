"""Unit tests for B07 directory and custom-field validation helpers."""

from __future__ import annotations

import pytest
from fastapi import HTTPException
from pydantic import ValidationError

from app.custom_fields import (
    CustomValueInput,
    FieldCreateInput,
    FieldPatchInput,
    clean_writer_roles,
    validate_field_value,
)
from app.directories import (
    ARCHIVE_ENTRY,
    CSV_FAMILY_TO_KEY,
    DIRECTORY_KEYS,
    PATCH_ENTRY,
    EntryInput,
    EntryPatchInput,
    can_write_entries,
    entry_actions,
    parse_bool_param,
    validate_entry_changes,
    validate_entry_fields,
)


def _status(exc_info: pytest.ExceptionInfo[HTTPException]) -> int:
    return exc_info.value.status_code


def test_directory_key_set_and_family_mapping() -> None:
    assert DIRECTORY_KEYS == ("resource", "type", "equipment", "job", "incident", "contractor")
    assert set(CSV_FAMILY_TO_KEY.values()) <= set(DIRECTORY_KEYS)
    # DATABASE.md families that already map to a public §09 key.
    assert CSV_FAMILY_TO_KEY == {
        "resources": "resource",
        "work_types": "job",
        "building_types": "type",
    }


def test_entry_family_fields_are_validated_for_each_key() -> None:
    validate_entry_fields("resource", {"name": "Тепло", "unit": "Gcal"})
    validate_entry_fields("type", {"name": "Стандартный"})
    validate_entry_fields("job", {"name": "ТО", "frequency_days": 30})
    validate_entry_fields(
        "contractor",
        {
            "name": "Подрядчик",
            "region_id": "77",
            "contact": "+7 000 000-00-00",
            "contract_ref": "ДГ-1",
        },
    )

    for key, values in (
        ("resource", {"name": "Тепло"}),
        ("resource", {"name": "Тепло", "unit": "Gcal", "frequency_days": 30}),
        ("resource", {"name": "Тепло", "unit": None}),
        ("job", {"name": "ТО"}),
        ("job", {"name": "ТО", "frequency_days": 30, "unit": "kWh"}),
        ("contractor", {"name": "П", "region_id": "77", "contact": "c"}),
        ("contractor", {"name": "П", "region_id": "77", "contact": "c", "contract_ref": " "}),
        ("type", {"name": "Тип", "unit": "kWh"}),
    ):
        with pytest.raises(HTTPException) as exc:
            validate_entry_fields(key, values)
        assert _status(exc) == 422


def test_patch_rejects_only_inapplicable_family_fields() -> None:
    validate_entry_changes("resource", {"name": "Новое имя", "unit": "m3"})
    validate_entry_changes("type", {"name": "Новое имя"})
    with pytest.raises(HTTPException) as exc:
        validate_entry_changes("type", {"unit": "m3"})
    assert _status(exc) == 422
    with pytest.raises(HTTPException) as exc:
        validate_entry_changes("resource", {"region_id": "77"})
    assert _status(exc) == 422


def test_entry_input_models_reject_blank_and_extra_fields() -> None:
    with pytest.raises(ValidationError):
        EntryInput(name=" ", unit="Gcal", reason="r")
    with pytest.raises(ValidationError):
        EntryInput(name="Тепло", unit=" ", reason="r")
    with pytest.raises(ValidationError):
        EntryInput(name="Тепло", unit="Gcal", reason="")
    with pytest.raises(ValidationError):
        EntryInput(name="Тепло", unit="Gcal", reason="r", unknown_field=1)  # type: ignore[call-arg]
    with pytest.raises(ValidationError):
        EntryInput(name="Работа", frequency_days=0, reason="r")
    with pytest.raises(ValidationError):
        EntryInput(name="Ресурс", unit="Gcal", tariff_bands=[" "], reason="r")

    assert EntryInput(
        name="Р", unit="Gcal", tariff_bands=["a", "a", "b"], reason="r"
    ).tariff_bands == [
        "a",
        "b",
    ]

    with pytest.raises(ValidationError):
        EntryPatchInput(reason=" ")
    with pytest.raises(ValidationError):
        EntryPatchInput(unit=None, reason="r")
    assert EntryPatchInput(name="Новое", reason="r").model_fields_set == {"name", "reason"}


def test_boolean_query_parameter_is_strict() -> None:
    assert parse_bool_param(None) is None
    assert parse_bool_param("true") is True
    assert parse_bool_param("false") is False
    with pytest.raises(HTTPException) as exc:
        parse_bool_param("1")
    assert _status(exc) == 400


def test_directory_rights_and_action_keys() -> None:
    admin = {"role": "A", "scope_kind": "network"}
    region_owner = {"role": "R", "scope_kind": "region", "scope_id": "77"}
    network_owner = {"role": "R", "scope_kind": "network", "scope_id": "net"}
    employee = {"role": "E", "scope_kind": "branch", "scope_id": "1201"}

    assert can_write_entries("resource", admin) is True
    assert can_write_entries("contractor", admin) is False
    assert can_write_entries("resource", region_owner) is False
    assert can_write_entries("contractor", region_owner) is True
    assert can_write_entries("contractor", network_owner) is True
    assert can_write_entries("contractor", employee) is False

    assert entry_actions("resource", admin, False) == [PATCH_ENTRY, ARCHIVE_ENTRY]
    assert entry_actions("resource", admin, True) == []
    assert entry_actions("contractor", employee, False) == []


def test_field_value_typing() -> None:
    assert validate_field_value("boolean", True) is True
    assert validate_field_value("boolean", False) is False
    assert validate_field_value("text", "") == ""
    assert validate_field_value("text", "привет") == "привет"
    assert validate_field_value("date", "2026-11-26") == "2026-11-26"
    assert validate_field_value("number", "42.50") == "42.50"
    assert validate_field_value("number", "-0.5") == "-0.5"
    assert validate_field_value("number", "0") == "0"

    for value_type, value in (
        ("boolean", 1),
        ("boolean", "true"),
        ("text", 1),
        ("text", None),
        ("date", "2026-1-1"),
        ("date", "26.11.2026"),
        ("date", "2026-02-30"),
        ("date", 20261126),
        ("number", 42.5),
        ("number", "42,50"),
        ("number", "+1"),
        ("number", "1e3"),
        ("number", "NaN"),
        ("number", "Infinity"),
        ("number", " 1"),
        ("number", None),
    ):
        with pytest.raises(HTTPException) as exc:
            validate_field_value(value_type, value)
        assert _status(exc) == 422


def test_writer_roles_and_field_models() -> None:
    assert clean_writer_roles(["Z", "E", "Z"]) == ["Z", "E"]
    for roles in ([], ["A"], ["M", "Q"]):
        with pytest.raises(ValueError):
            clean_writer_roles(roles)

    field = FieldCreateInput(
        name="Дата поверки",
        entity_type="equipment",
        value_type="date",
        writer_roles=["Z"],
        reason="r",
    )
    assert field.writer_roles == ["Z"]
    for payload in (
        {"name": " ", "entity_type": "branch", "value_type": "text", "writer_roles": ["E"]},
        {"name": "x", "entity_type": "meter", "value_type": "text", "writer_roles": ["E"]},
        {"name": "x", "entity_type": "branch", "value_type": "money", "writer_roles": ["E"]},
        {"name": "x", "entity_type": "branch", "value_type": "text", "writer_roles": []},
    ):
        with pytest.raises(ValidationError):
            FieldCreateInput(**payload, reason="r")

    with pytest.raises(ValidationError):
        FieldPatchInput(writer_roles=None, reason="r")
    with pytest.raises(ValidationError):
        FieldPatchInput(entity_type="meter", reason="r")
    assert FieldPatchInput(name="Новое", reason="r").model_fields_set == {"name", "reason"}


def test_custom_value_input_requires_a_value() -> None:
    with pytest.raises(ValidationError):
        CustomValueInput(reason="r")  # type: ignore[call-arg]
    with pytest.raises(ValidationError):
        CustomValueInput(value=True, reason=" ")
    # JSON null reaches the type check, which rejects it for every definition.
    assert CustomValueInput(value=None, reason="r").value is None
