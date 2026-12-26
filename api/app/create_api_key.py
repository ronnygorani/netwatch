"""Mint a new API key. The raw key is printed once and never stored.

Usage:
    docker compose exec api python -m app.create_api_key <name> "<scope1 scope2 ...>"
"""

import sys

from app import audit
from app.auth import SCOPES, generate_key, hash_key
from app.database import SessionLocal
from app.models.api_key import ApiKey


def main() -> None:
    if len(sys.argv) != 3:
        raise SystemExit(
            f'Usage: python -m app.create_api_key <name> "<scope1 scope2 ...>"\n'
            f"Scopes: {', '.join(sorted(SCOPES))}"
        )
    name, scopes = sys.argv[1], sys.argv[2].split()
    if not scopes or set(scopes) - SCOPES:
        raise SystemExit(f"Scopes must be from: {', '.join(sorted(SCOPES))}")

    raw_key = generate_key()
    with SessionLocal() as db:
        if db.query(ApiKey).filter(ApiKey.name == name).first():
            raise SystemExit(f"A key named '{name}' already exists; choose another name")
        db.add(ApiKey(name=name, key_hash=hash_key(raw_key), scopes=" ".join(scopes)))
        audit.record(
            db,
            actor="command-line",
            actor_type="service",
            action="api_key.create",
            resource=f"api_keys/{name}",
            detail={"scopes": scopes},
        )
        db.commit()
    print(f"API key created for '{name}' with scopes: {' '.join(scopes)}")
    print(f"\n  {raw_key}\n")
    print("Shown once only. Store it where the service that uses it can read it.")


if __name__ == "__main__":
    main()
