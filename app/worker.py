"""One-job PostgreSQL worker orchestration; external work runs outside a DB transaction."""

from __future__ import annotations

import uuid
from collections.abc import Callable, Mapping
from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy.orm import Session, sessionmaker

from app.commands import JobLease, claim_job, finish_job, retry_job

JobHandler = Callable[[JobLease], Mapping[str, Any]]


def process_one_job(
    session_factory: sessionmaker[Session],
    *,
    owner: uuid.UUID,
    handlers: Mapping[str, JobHandler],
    lease_for: timedelta = timedelta(minutes=2),
    retry_after: timedelta = timedelta(seconds=30),
    now: datetime | None = None,
) -> bool:
    """Commit the claim before calling the handler, then fence its persisted result."""
    claimed_at = now or datetime.now(UTC)
    with session_factory() as session, session.begin():
        lease = claim_job(session, owner=owner, lease_for=lease_for, now=claimed_at)
    if lease is None:
        return False

    try:
        handler = handlers[lease.kind]
        result = handler(lease)
    except Exception as exc:
        # Do not persist exception text: it may contain request data or credentials.
        with session_factory() as session, session.begin():
            return retry_job(
                session,
                lease,
                failure_code=type(exc).__name__,
                retry_after=retry_after,
                now=now or datetime.now(UTC),
            )

    with session_factory() as session, session.begin():
        return finish_job(session, lease, result=result, now=now or datetime.now(UTC))
