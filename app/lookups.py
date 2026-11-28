"""Operation-specific registry and personnel choices."""

from fastapi import APIRouter, Depends, Query
from sqlalchemy import text
from sqlalchemy.orm import Session

from app.access import (
    _contexts,
    cookie_context,
    get_db,
    office_scope_predicate,
    session_business_date,
)
from app.branches import (
    CLOSE_BRANCH,
    MERGE_BRANCH,
    PATCH_BRANCH,
    _decode_cursor,
    _encode_cursor,
    _err,
    _parse_limit,
)

router = APIRouter(prefix="/api/v1")

_ROLE_KINDS = {
    "E": {"branch"},
    "M": {"organization"},
    "Z": {"zone"},
    "R": {"region", "network"},
    "A": {"network"},
}
_CATALOG = {
    "branch": "SELECT office_id AS id, code AS label FROM offices",
    "organization": "SELECT id, name AS label FROM organizations",
    "zone": "SELECT id, name AS label FROM service_zones",
    "region": "SELECT region_code::text AS id, name AS label FROM regions",
    "network": "SELECT id, label FROM access_scopes WHERE kind = 'network'",
}
_ADMIN_SCOPES = {"POST /users", "POST /users/{id}/assignment-requests"}
_BRANCH_CHOICES = {
    PATCH_BRANCH: {"M", "R"},
    CLOSE_BRANCH: {"R"},
    MERGE_BRANCH: {"R"},
    "POST /branches/{id}/passport-requests": {"M", "Z"},
}
_SUBSTITUTION = "POST /substitutions"
_TOKEN = "POST /integration-tokens"
_CURRENT_ASSIGNMENT = """
    a.status = 'active' AND a.valid_from <= :today
    AND (a.valid_until IS NULL OR a.valid_until >= :today)
"""


def _page(db: Session, query: str, params: dict, q: str | None, limit: str, cursor: str | None):
    size = _parse_limit(limit)
    after = _decode_cursor(cursor)
    items = [
        dict(row)
        for row in db.execute(
            text(f"""
                SELECT * FROM ({query}) choices
                WHERE (CAST(:after AS text) IS NULL OR id > :after)
                  AND (CAST(:q AS text) IS NULL OR label ILIKE :q OR id ILIKE :q)
                ORDER BY id LIMIT :size
            """),
            {**params, "after": after, "q": f"%{q}%" if q else None, "size": size + 1},
        ).mappings()
    ]
    return {
        "items": items[:size],
        "next_cursor": _encode_cursor(items[size - 1]["id"]) if len(items) > size else None,
    }


@router.get("/lookups/scopes")
def get_lookups_scopes(
    kind: str = Query(""),
    for_action: str = Query(""),
    role: str | None = Query(None),
    q: str | None = Query(None),
    limit: str = Query("50"),
    cursor: str | None = Query(None),
    db: Session = Depends(get_db),
    context: dict = Depends(cookie_context),
):
    if kind not in _CATALOG or (role is not None and kind not in _ROLE_KINDS.get(role, set())):
        raise _err(400, "BAD_REQUEST")
    caller = context["role"]
    query = _CATALOG[kind]
    params = {}
    if for_action == "PUT /session/context":
        contexts = _contexts(db, context["actor_id"], demo=context["demo"])
        scopes = {
            (entry["scope_id"], entry["label"])
            for entry in contexts
            if entry["scope_kind"] == kind and (role is None or entry["role"] == role)
        }
        ids, labels = zip(*sorted(scopes), strict=True) if scopes else ((), ())
        query = (
            "SELECT * FROM unnest(CAST(:ids AS text[]), CAST(:labels AS text[])) AS s(id, label)"
        )
        params = {"ids": list(ids), "labels": list(labels)}
    elif for_action in _ADMIN_SCOPES:
        if caller != "A":
            raise _err(403, "FORBIDDEN")
        if kind == "branch":
            query += " WHERE status = 'active'"
    elif for_action == "POST /branches":
        if kind not in {"region", "organization", "zone"} or role is not None:
            raise _err(400, "BAD_REQUEST")
        if caller != "R":
            raise _err(403, "FORBIDDEN")
        if kind == "region" and context["scope_kind"] == "region":
            query += " WHERE region_code = :region"
            params["region"] = int(context["scope_id"])
    elif for_action in _BRANCH_CHOICES:
        if kind != "branch" or role is not None:
            raise _err(400, "BAD_REQUEST")
        if caller not in _BRANCH_CHOICES[for_action]:
            raise _err(403, "FORBIDDEN")
        predicate, params = office_scope_predicate(context)
        query = f"""
            SELECT o.office_id AS id, o.code AS label FROM offices o
            WHERE {predicate} AND o.status = 'active'
              AND (CAST(:search AS text) IS NULL OR o.code ILIKE :search OR o.address ILIKE :search
                   OR o.office_id ILIKE :search)
        """
        params["search"] = f"%{q}%" if q else None
        q = None
    else:
        raise _err(400, "BAD_REQUEST")
    return _page(db, query, params, q, limit, cursor)


def _require_active_branch(db: Session, context: dict, branch_id: str) -> None:
    predicate, params = office_scope_predicate(context)
    if (
        db.scalar(
            text(
                f"SELECT 1 FROM offices o WHERE {predicate} "
                "AND o.office_id = :branch AND o.status = 'active'"
            ),
            {**params, "branch": branch_id},
        )
        is None
    ):
        raise _err(403, "SCOPE_FORBIDDEN")


@router.get("/lookups/people")
def get_lookups_people(
    for_action: str = Query(""),
    branch_id: str | None = Query(None),
    q: str | None = Query(None),
    limit: str = Query("50"),
    cursor: str | None = Query(None),
    db: Session = Depends(get_db),
    context: dict = Depends(cookie_context),
):
    if branch_id is not None and not branch_id.strip():
        raise _err(400, "BAD_REQUEST")
    caller = context["role"]
    params = {"today": session_business_date(context["demo"])}
    # The access schema has no position field yet. Keep the required string empty.
    query = f"""
        SELECT DISTINCT u.id, u.full_name AS label, ''::text AS position
        FROM users u JOIN assignments a ON a.user_id = u.id
        WHERE u.status = 'active' AND {_CURRENT_ASSIGNMENT}
    """
    if for_action == PATCH_BRANCH:
        if branch_id is None:
            raise _err(400, "BAD_REQUEST")
        if caller not in {"M", "R"}:
            raise _err(403, "FORBIDDEN")
        _require_active_branch(db, context, branch_id)
        query += " AND a.role = 'E' AND a.scope_id = :branch"
        params["branch"] = branch_id
    elif for_action == _SUBSTITUTION:
        if context["delegation"]:
            raise _err(403, "FORBIDDEN")
        if branch_id is not None and caller not in {"E", "M"}:
            raise _err(400, "BAD_REQUEST")
        if branch_id is not None:
            _require_active_branch(db, context, branch_id)
        if caller == "M" and branch_id is not None:
            query += """
                AND a.role = 'E' AND a.scope_id = :scope AND u.id <> :actor
                AND EXISTS (
                    SELECT 1 FROM office_responsibles r
                    WHERE r.office_id = :scope AND r.user_id <> u.id
                )
            """
            params.update(scope=branch_id, actor=context["actor_id"])
        else:
            query += """
                AND a.role = :role AND a.scope_kind = :kind AND a.scope_id = :scope
                AND u.id <> :actor
            """
            params.update(
                role=caller,
                kind=context["scope_kind"],
                scope=context["scope_id"],
                actor=context["actor_id"],
            )
    elif for_action == _TOKEN:
        if caller != "A":
            raise _err(403, "FORBIDDEN")
        query += """
            AND a.role IN ('E', 'M', 'Z', 'R') AND EXISTS (
                SELECT 1 FROM offices o
                WHERE o.status = 'active'
                  AND ((a.scope_kind = 'branch' AND o.office_id = a.scope_id)
                    OR (a.scope_kind = 'organization' AND o.organization_id = a.scope_id)
                    OR (a.scope_kind = 'zone' AND o.zone_id = a.scope_id)
                    OR (a.scope_kind = 'region' AND o.region_code::text = a.scope_id)
                    OR a.scope_kind = 'network')
        """
        if branch_id is not None:
            query += " AND o.office_id = :branch"
            params["branch"] = branch_id
        query += ")"
    else:
        raise _err(400, "BAD_REQUEST")
    return _page(db, query, params, q, limit, cursor)
