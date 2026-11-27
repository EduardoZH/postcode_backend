"""Create one initial account from an operator shell, never via HTTP."""

from __future__ import annotations

import argparse
import os
import secrets

from argon2 import PasswordHasher
from sqlalchemy import create_engine, text

from app.access import valid_region_id


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--name", required=True)
    parser.add_argument("--email", required=True)
    parser.add_argument("--role", required=True, choices=("E", "M", "Z", "R", "A"))
    parser.add_argument(
        "--scope-kind",
        required=True,
        choices=("branch", "organization", "zone", "region", "network"),
    )
    parser.add_argument("--scope-id", required=True)
    parser.add_argument("--scope-label", required=True)
    args = parser.parse_args()
    if args.scope_kind == "region" and not valid_region_id(args.scope_id):
        parser.error("--scope-id must be a positive PostgreSQL integer for a region")
    url = os.getenv("MIGRATION_DATABASE_URL")
    if not url:
        parser.error("MIGRATION_DATABASE_URL must point to a local development database")
    # Password entry is deliberately not echoed or accepted as a command-line argument.
    from getpass import getpass

    password = getpass("Initial password: ")
    if len(password) < 12:
        parser.error("initial password must contain at least 12 characters")
    email = args.email.strip()
    normalized = email.lower()
    engine = create_engine(url, pool_pre_ping=True)
    user_id = "usr_" + secrets.token_urlsafe(12)
    assignment_id = "asg_" + secrets.token_urlsafe(12)
    try:
        with engine.begin() as connection:
            connection.execute(
                text(
                    "INSERT INTO access_scopes(kind,id,label) VALUES (:kind,:id,:label) "
                    "ON CONFLICT(kind,id) DO NOTHING"
                ),
                {"kind": args.scope_kind, "id": args.scope_id, "label": args.scope_label},
            )
            connection.execute(
                text(
                    "INSERT INTO users(id,full_name,work_email,normalized_email,"
                    "password_hash,status) "
                    "VALUES (:id,:name,:email,:normalized,:hash,'active')"
                ),
                {
                    "id": user_id,
                    "name": args.name.strip(),
                    "email": email,
                    "normalized": normalized,
                    "hash": PasswordHasher().hash(password),
                },
            )
            connection.execute(
                text(
                    "INSERT INTO assignments(id,user_id,role,scope_kind,scope_id) "
                    "VALUES (:id,:user,:role,:kind,:scope)"
                ),
                {
                    "id": assignment_id,
                    "user": user_id,
                    "role": args.role,
                    "kind": args.scope_kind,
                    "scope": args.scope_id,
                },
            )
        print(f"Created user {user_id} with assignment {assignment_id}; password not displayed.")
    finally:
        engine.dispose()


if __name__ == "__main__":
    main()
