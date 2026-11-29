"""Passwords, signed tokens, roles and permissions. The active organization comes from the signed token (set by the server
after checking membership), never from a value the browser merely claims."""
import hashlib
import hmac
import os
import socket
import io
import re
import zipfile
from pathlib import Path
from datetime import datetime, timedelta, timezone

import jwt
from fastapi import Depends, Header, HTTPException

from . import config
from .config import AUTH_SECRET, TOKEN_HOURS
from .db import Membership, Organization, User, session

ROLES = ["owner", "admin", "analyst", "viewer"]
PERMS = {
    "owner": {"view", "chat", "export", "research", "reports:create", "data:upload", "data:approve", "rules:manage", "users:manage", "audit:read",
              "decisions:propose", "decisions:decide", "metrics:edit", "workspace:edit", "policy:edit"},
    "admin": {"view", "chat", "export", "research", "reports:create", "data:upload", "data:approve", "rules:manage", "users:manage", "audit:read",
              "decisions:propose", "decisions:decide", "metrics:edit", "workspace:edit", "policy:edit"},
    "analyst": {"view", "chat", "export", "research", "reports:create", "data:upload", "decisions:propose"},
    "viewer": {"view", "chat"},
}


def hash_password(pw, iters=200_000):
    salt = os.urandom(16)
    h = hashlib.pbkdf2_hmac("sha256", pw.encode(), salt, iters)
    return f"pbkdf2${iters}${salt.hex()}${h.hex()}"


def verify_password(pw, stored):
    try:
        _, iters, salt, h = stored.split("$")
        return hmac.compare_digest(hashlib.pbkdf2_hmac("sha256", pw.encode(), bytes.fromhex(salt), int(iters)).hex(), h)
    except Exception:
        return False


def make_token(user_id, org_id=None):
    exp = datetime.now(timezone.utc) + timedelta(hours=TOKEN_HOURS)
    return jwt.encode({"sub": str(user_id), "org": org_id, "exp": exp}, AUTH_SECRET, algorithm="HS256")


def make_action_token(user_id, action, hours=1):
    exp = datetime.now(timezone.utc) + timedelta(hours=hours)
    return jwt.encode({"sub": str(user_id), "action": action, "exp": exp}, AUTH_SECRET, algorithm="HS256")


def verify_action_token(token, action):
    claims = jwt.decode(token, AUTH_SECRET, algorithms=["HS256"])
    if claims.get("action") != action:
        raise jwt.InvalidTokenError("Wrong verification action.")
    return int(claims["sub"])


def scan_upload(filename, data):
    """Fast local content checks plus optional ClamAV INSTREAM scanning."""
    name = filename.lower()
    dangerous = {
        ".exe", ".com", ".bat", ".cmd", ".scr", ".vbs", ".js", ".jse",
        ".msi", ".dll", ".ps1", ".hta", ".py", ".pyw", ".pyc", ".pyo", ".pyd",
    }
    if Path(name).suffix in dangerous:
        raise HTTPException(400, "Executable and script uploads are not allowed. CSV and XLSX files are accepted.")
    if data.startswith(b"#!") and b"python" in data[:256].lower():
        raise HTTPException(400, "Executable and script uploads are not allowed. CSV and XLSX files are accepted.")
    if data.startswith(b"MZ") or data.startswith(b"\x7fELF") or data.startswith(b"%PDF%-"):
        if not data.startswith(b"%PDF%-"):
            raise HTTPException(400, "Executable file content is not allowed.")
    if name.endswith(".zip") or name.endswith(".xlsx") or name.endswith(".docx"):
        try:
            with zipfile.ZipFile(io.BytesIO(data)) as z:
                bad = [n.lower() for n in z.namelist() if Path(n).suffix in dangerous or n.lower().endswith(".lnk")]
                if bad:
                    raise HTTPException(400, "The archive contains executable or shortcut content.")
        except zipfile.BadZipFile:
            pass
    if config.CLAMAV_HOST:
        try:
            with socket.create_connection((config.CLAMAV_HOST, config.CLAMAV_PORT), timeout=5) as sock:
                sock.sendall(b"zINSTREAM\0")
                sock.sendall(len(data).to_bytes(4, "big") + data)
                sock.sendall(b"\0\0\0\0")
                response = b""
                while True:
                    chunk = sock.recv(4096)
                    if not chunk:
                        break
                    response += chunk
                if re.search(rb": (?!OK\b)", response):
                    raise HTTPException(400, "The uploaded file failed malware scanning.")
        except (OSError, socket.timeout):
            raise HTTPException(503, "Malware scanning is unavailable.")
    return None


class Ctx:
    def __init__(self, db, user, org, member):
        self.db, self.user, self.org, self.member = db, user, org, member
        self.role = member.role if member else None

    def can(self, perm):
        return perm in PERMS.get(self.role or "", set())

    def need(self, perm):
        if not self.can(perm):
            raise HTTPException(403, f"Your role ({self.role}) is not allowed to do this ({perm}).")

    def engine_user(self):
        scope = ({"column": self.member.row_scope_column, "value": self.member.row_scope_value}
                 if self.member and self.member.row_scope_column and self.member.row_scope_value else None)
        return {"id": f"u{self.user.id}", "role": self.role, "row_scope": scope, "name": self.user.name,
                "preferences": dict(self.member.prefs_json or {})}


def _decode(authorization):
    if not authorization or not authorization.lower().startswith("bearer "):
        raise HTTPException(401, "Please sign in.")
    try:
        return jwt.decode(authorization[7:], AUTH_SECRET, algorithms=["HS256"])
    except jwt.ExpiredSignatureError:
        raise HTTPException(401, "Your session has expired. Please sign in again.")
    except Exception:
        raise HTTPException(401, "Invalid sign-in token.")


def get_db():
    db = session()
    try:
        yield db
    finally:
        db.close()


def user_only(authorization: str = Header(None), db=Depends(get_db)):
    claims = _decode(authorization)
    user = db.get(User, int(claims["sub"]))
    if not user:
        raise HTTPException(401, "Unknown user.")
    return user, claims


def ctx(authorization: str = Header(None), db=Depends(get_db)):
    """Every tenant request goes through here: signed token -> user -> membership in the signed organization."""
    claims = _decode(authorization)
    if not claims.get("org"):
        raise HTTPException(401, "Please choose a workspace.")
    uid = int(claims["sub"])
    oid = int(claims["org"])
    row = (
        db.query(User, Membership, Organization)
        .join(Membership, Membership.user_id == User.id)
        .join(Organization, Organization.id == Membership.org_id)
        .filter(User.id == uid, Membership.org_id == oid, Membership.status == "active")
        .first()
    )
    if not row:
        user = db.get(User, uid)
        if not user:
            raise HTTPException(401, "Please choose a workspace.")
        raise HTTPException(403, "You are not a member of this workspace.")
    user, member, org = row
    return Ctx(db, user, org, member)
