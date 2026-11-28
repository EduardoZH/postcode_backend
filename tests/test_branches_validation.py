"""Unit tests for B06 branch/lookup input validation and pure helpers."""

from __future__ import annotations

import pytest
from fastapi import HTTPException
from pydantic import ValidationError

from app.branches import (
    CloseInput,
    CreateBranchInput,
    MergeInput,
    PassportInputModel,
    PatchBranchInput,
    _branch_actions,
    _decode_cursor,
    _encode_cursor,
    _parse_limit,
)


def test_passport_input_validation() -> None:
    valid = PassportInputModel(
        effective_from="2026-01-01",
        area_m2="120.50",
        floors=2,
        ceiling_height_m="3.10",
        heating_type="central",
        wall_material="brick",
        windows_type="double",
        has_weather_control=True,
    )
    assert valid.area_m2 == "120.50"

    with pytest.raises(ValidationError):
        PassportInputModel(
            effective_from="2026-01-01",
            area_m2="0",
            floors=2,
            ceiling_height_m="3.0",
            heating_type="central",
            wall_material="brick",
            windows_type="double",
            has_weather_control=False,
        )

    with pytest.raises(ValidationError):
        PassportInputModel(
            effective_from="not-a-date",
            area_m2="100",
            floors=1,
            ceiling_height_m="3.0",
            heating_type="central",
            wall_material="brick",
            windows_type="double",
            has_weather_control=False,
        )


def test_branch_input_models_forbid_blank_and_extra() -> None:
    with pytest.raises(ValidationError):
        CreateBranchInput(
            code=" ",
            address="Addr",
            region_id="77",
            zone_id="z1",
            organization_id="o1",
            type_id="standard",
            initial_passport=PassportInputModel(
                effective_from="2026-01-01",
                area_m2="100",
                floors=1,
                ceiling_height_m="3.0",
                heating_type="central",
                wall_material="brick",
                windows_type="double",
                has_weather_control=False,
            ),
            reason="init",
        )

    with pytest.raises(ValidationError):
        PatchBranchInput(reason="   ")

    with pytest.raises(ValidationError):
        PatchBranchInput(address=" ", reason="ok")

    with pytest.raises(ValidationError):
        CloseInput(reason="ok", extra_field="bad")  # type: ignore[call-arg]

    with pytest.raises(ValidationError):
        MergeInput(target_branch_id="b2", reason="")


def test_limit_cursor_and_allowed_actions() -> None:
    assert _parse_limit("10", 50) == 10
    with pytest.raises(HTTPException) as exc:
        _parse_limit("0", 50)
    assert exc.value.status_code == 400

    assert _decode_cursor(_encode_cursor("ОПС 1")) == "ОПС 1"
    with pytest.raises(HTTPException) as exc2:
        _decode_cursor("bad cursor!")
    assert exc2.value.status_code == 400

    assert _branch_actions({"status": "active"}, "R") == [
        "POST /branches/{id}/close",
        "POST /branches/{id}/merge",
        "PATCH /branches/{id}",
    ]
    assert _branch_actions({"status": "active"}, "M") == ["PATCH /branches/{id}"]
    assert _branch_actions({"status": "active"}, "E") == ["POST /readings"]
    assert _branch_actions({"status": "closed"}, "R") == []
    assert _branch_actions({"status": "closed"}, "E") == []
    assert _branch_actions({"status": "merged"}, "R") == []
    assert _branch_actions({"status": "merged"}, "E") == []
