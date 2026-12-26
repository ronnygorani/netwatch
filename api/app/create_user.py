"""Create a user account. Solves the bootstrap problem: the first admin cannot
be created through an endpoint that requires an admin.

Usage:
    docker compose exec api python -m app.create_user <username> <role>

Asks for the password, or reads it from stdin when piped. It is never an argument,
because those end up in shell history and process listings.
"""

import getpass
import sys
from typing import get_args

from pydantic import ValidationError

from app import audit
from app.database import SessionLocal
from app.models.user import User
from app.schemas.user import Role, UserCreate
from app.security import hash_password


def read_password() -> str:
    if not sys.stdin.isatty():
        return sys.stdin.readline().rstrip("\r\n")
    password = getpass.getpass("Password (at least 8 characters): ")
    if getpass.getpass("Again: ") != password:
        raise SystemExit("The passwords do not match")
    return password


def main() -> None:
    if len(sys.argv) != 3:
        raise SystemExit(
            f"Usage: python -m app.create_user <username> <role>\n"
            f"Roles: {', '.join(get_args(Role))}"
        )
    username, role = sys.argv[1:]
    try:
        new = UserCreate(username=username, password=read_password(), role=role)
    except ValidationError as exc:
        # Not the exception itself, which would print the password.
        raise SystemExit(
            "\n".join(f"{e['loc'][0]}: {e['msg']}" for e in exc.errors(include_input=False))
        ) from None

    with SessionLocal() as db:
        if db.query(User).filter(User.username == new.username).first():
            raise SystemExit(f"User '{new.username}' already exists")
        db.add(
            User(username=new.username, password_hash=hash_password(new.password), role=new.role)
        )
        audit.record(
            db,
            actor="command-line",
            actor_type="service",
            action="user.create",
            resource=f"users/{new.username}",
            detail={"role": new.role},
        )
        db.commit()
    print(f"Created user '{new.username}' with role '{new.role}'.")


if __name__ == "__main__":
    main()
