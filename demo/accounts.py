"""Create the demo's published logins and keys. Refuses to run anywhere else."""

from app.auth import hash_key
from app.config import settings
from app.database import SessionLocal
from app.models.api_key import ApiKey
from app.models.user import User
from app.security import hash_password

if settings.environment != "demo":
    raise SystemExit("These credentials are public; refusing to create them outside the demo")

with SessionLocal() as db:
    if db.query(User).count() == 0:
        for role in ("viewer", "operator", "approver", "admin"):
            db.add(User(username=role, password_hash=hash_password(f"demo-{role}"), role=role))
        db.add(
            ApiKey(
                name="poller",
                key_hash=hash_key("nwk_demo_poller"),
                scopes="metrics:write sot:sync",
            )
        )
        db.add(
            ApiKey(
                name="demo-setup",
                key_hash=hash_key("nwk_demo_setup"),
                scopes="devices:write jobs:run backups:read",
            )
        )
        db.commit()
