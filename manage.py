"""Create or reset YOUR back-office login:  python manage.py create-admin you@example.com"""
import base64
import getpass
import secrets
import sys

from werkzeug.security import generate_password_hash

from legaldesk import create_app
from legaldesk.core import run


def main():
    if len(sys.argv) != 3 or sys.argv[1] != "create-admin" or "@" not in sys.argv[2]:
        sys.exit("Usage: python manage.py create-admin you@example.com")
    email = sys.argv[2].strip().lower()
    password = getpass.getpass("Choose a password (12+ characters): ")
    if len(password) < 12 or password != getpass.getpass("Repeat it: "):
        sys.exit("Passwords must match and have at least 12 characters.")
    secret = base64.b32encode(secrets.token_bytes(20)).decode()
    with create_app().app_context():
        run("INSERT INTO admins(email,pw,totp) VALUES(?,?,?) ON CONFLICT(email) DO UPDATE SET"
            " pw=excluded.pw, totp=excluded.totp, last_step=0", email, generate_password_hash(password), secret)
    print("\nAdmin saved. Add this key to Google Authenticator (or similar), 'Enter a setup key', time-based:")
    print("  " + secret)
    print("Sign in at /backoffice/login (or your ADMIN_PATH).")


if __name__ == "__main__":
    main()
