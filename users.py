"""User accounts: validation, creation, first-run Authority."""
import os
import re
import secrets
import string

from werkzeug.security import generate_password_hash

import db

USERNAME_RE = re.compile(r"^[a-z0-9._-]{4,30}$")
EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")


def random_password(n=12):
    alphabet = string.ascii_letters + string.digits
    while True:
        pw = "".join(secrets.choice(alphabet) for _ in range(n))
        if password_errors(pw) == []:
            return pw


def password_errors(pw):
    errs = []
    if len(pw) < 8:
        errs.append("Password must be at least 8 characters long.")
    if not re.search(r"[A-Za-z]", pw) or not re.search(r"\d", pw):
        errs.append("Password must contain at least one letter and one number.")
    return errs


def username_taken(username, exclude_id=None):
    """Usernames are unique across ALL accounts (coordinators and Authority)."""
    row = db.query("SELECT id FROM users WHERE username=%s AND id<>%s",
                   (username, exclude_id or 0), one=True)
    return row is not None


def clean_profile(form, exclude_id=None):
    """Validate name / email / phone / username. Returns (clean_dict, [errors])."""
    name = " ".join(form.get("name", "").split())
    email = form.get("email", "").strip().lower()
    phone = re.sub(r"\D", "", form.get("phone", ""))[-10:]
    username = form.get("username", "").strip().lower()
    errs = []
    if len(name) < 2:
        errs.append("Please enter the full name.")
    if not EMAIL_RE.match(email):
        errs.append("Please enter a valid email address.")
    if len(phone) != 10:
        errs.append("Phone number must be 10 digits.")
    if not USERNAME_RE.match(username):
        errs.append("Username must be 4-30 characters: letters, numbers, dot, underscore or hyphen.")
    elif username_taken(username, exclude_id):
        errs.append(f"The username '{username}' is already taken. Please choose another one.")
    return dict(name=name, email=email, phone=phone, username=username), errs


def create_user(role, data, password, must_change=True):
    uid, _ = db.execute(
        "INSERT INTO users (role, name, email, phone, username, password_hash, must_change_password) "
        "VALUES (%s,%s,%s,%s,%s,%s,%s)",
        (role, data["name"], data["email"], data["phone"], data["username"],
         generate_password_hash(password), 1 if must_change else 0))
    return uid


def update_profile(uid, data):
    db.execute("UPDATE users SET name=%s, email=%s, phone=%s, username=%s WHERE id=%s",
               (data["name"], data["email"], data["phone"], data["username"], uid))


def set_password(uid, password, must_change=False):
    db.execute("UPDATE users SET password_hash=%s, must_change_password=%s WHERE id=%s",
               (generate_password_hash(password), 1 if must_change else 0, uid))


def bootstrap_superadmin():
    """On the very first run create the Authority from .env (or a random password)."""
    if db.query("SELECT id FROM users WHERE role='superadmin' LIMIT 1", one=True):
        return
    username = (os.getenv("SUPERADMIN_USERNAME") or "authority").strip().lower()
    pw = (os.getenv("SUPERADMIN_PASSWORD") or "").strip()
    generated = bool(password_errors(pw))
    if generated:
        pw = random_password()
    data = dict(name=os.getenv("SUPERADMIN_NAME", "Authority"),
                email=os.getenv("SUPERADMIN_EMAIL", "admin@example.com").strip().lower(),
                phone=re.sub(r"\D", "", os.getenv("SUPERADMIN_PHONE", "0000000000"))[-10:] or "0000000000",
                username=username)
    create_user("superadmin", data, pw, must_change=generated)
    print("\n" + "-" * 62)
    print(" First run: Authority account created")
    print(f"   Username : {username}")
    if generated:
        print(f"   Password : {pw}   (temporary - you must change it at first login)")
        print("   Tip: set SUPERADMIN_PASSWORD in .env (min 8 chars, letters+numbers) to choose your own.")
    else:
        print("   Password : the SUPERADMIN_PASSWORD from your .env file")
    print("-" * 62 + "\n")
