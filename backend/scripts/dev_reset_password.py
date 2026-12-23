"""Temporary development-only password reset script for ASCEN Engine.

Safely resets the password for a single explicitly allowed test account
using the application's existing bcrypt hashing utility and private
terminal input (getpass). Never logs or echoes passwords, hashes, or tokens.

Delete this file once the reset is complete.
"""

import argparse
import getpass
import sys
from pathlib import Path

# Ensure backend/ is importable when executed directly
BACKEND_DIR = Path(__file__).resolve().parent.parent
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

from app.core.config import get_settings
from app.database.models import User
from app.database.session import SessionLocal
from app.security.auth import hash_password

ALLOWED_EMAIL = "maithileekadam9@gmail.com"
MIN_PASSWORD_LEN = 8
MAX_PASSWORD_LEN = 128


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Development-only password reset for the authorized test account."
    )
    parser.add_argument(
        "--email",
        required=True,
        help="Email address of the account to reset.",
    )
    args = parser.parse_args()

    settings = get_settings()
    if settings.APP_ENV.strip().lower() == "production":
        print("Refusing to run: this script is disabled in production.", file=sys.stderr)
        return 1

    email = args.email.lower().strip()
    if email != ALLOWED_EMAIL:
        print(
            f"Refusing to run: this temporary script is restricted to {ALLOWED_EMAIL}.",
            file=sys.stderr,
        )
        return 1

    db = SessionLocal()
    try:
        user = db.query(User).filter(User.email == email).first()
        if not user:
            print("Account not found. No changes were made.", file=sys.stderr)
            return 1

        new_password = getpass.getpass("Enter new password (8-128 chars): ")
        confirm_password = getpass.getpass("Confirm new password: ")

        if new_password != confirm_password:
            print("Passwords do not match. No changes were made.", file=sys.stderr)
            return 1

        if len(new_password) < MIN_PASSWORD_LEN or len(new_password) > MAX_PASSWORD_LEN:
            print(
                f"Password must be between {MIN_PASSWORD_LEN} and {MAX_PASSWORD_LEN} characters. "
                "No changes were made.",
                file=sys.stderr,
            )
            return 1

        user.password_hash = hash_password(new_password)
        db.commit()
        db.refresh(user)
        print(
            f"Password updated for {user.email} at {user.updated_at.isoformat()}. "
            "No other user data was modified."
        )
        return 0
    except KeyboardInterrupt:
        db.rollback()
        print("\nCancelled. No changes were made.", file=sys.stderr)
        return 1
    except Exception:
        db.rollback()
        print("Failed to update password. No changes were saved.", file=sys.stderr)
        return 1
    finally:
        db.close()


if __name__ == "__main__":
    raise SystemExit(main())
