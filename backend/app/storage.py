"""Where files live. Each organization gets its own folder and its own analytics database file, so one company's
data physically cannot be reached through another company's connection.

On ephemeral serverless hosts (CLOUD_PERSISTENCE=True / VERCEL=1), /tmp/nexora_data acts strictly as a
local read cache while Neon PostgreSQL (`tenant_artifacts` table) is the authoritative persistent store."""
import hashlib
import os
import re
import sqlite3
import tempfile
import threading
import uuid
import zlib
from datetime import datetime, timezone
from pathlib import Path

from .config import CLOUD_PERSISTENCE, DATA_DIR

_org_locks: dict[int, threading.Lock] = {}
_locks_guard = threading.Lock()


def _lock_for(org_id: int) -> threading.Lock:
    with _locks_guard:
        if org_id not in _org_locks:
            _org_locks[org_id] = threading.RLock()
        return _org_locks[org_id]


def storage_name(org_id, storage_key=None):
    return storage_key or f"org_{int(org_id)}"


def tenant_dir(org_id, storage_key=None):
    p = DATA_DIR / "tenants" / storage_name(org_id, storage_key)
    for sub in ("uploads", "reports"):
        (p / sub).mkdir(parents=True, exist_ok=True)
    return p


def analytics_db(org_id, storage_key=None):
    return tenant_dir(org_id, storage_key) / "analytics.db"


def _atomic_write(target: Path, data: bytes):
    target.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=".tmp_", dir=str(target.parent))
    try:
        with os.fdopen(fd, "wb") as fh:
            fh.write(data)
        if target.exists():
            try:
                target.chmod(0o644)
            except OSError:
                pass
        os.replace(tmp_name, target)
    except Exception:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise


class ArtifactConflictError(RuntimeError):
    pass


def push_artifact(org_id: int, artifact_key: str, raw_bytes: bytes, expected_version: int = None):
    """Persist a versioned, zlib-compressed artifact in Neon PostgreSQL with SHA-256 deduplication and optimistic concurrency."""
    from .db import TenantArtifact, session

    digest = hashlib.sha256(raw_bytes).hexdigest()
    payload = zlib.compress(raw_bytes, level=6)
    with _lock_for(int(org_id)):
        db = session()
        try:
            row = db.query(TenantArtifact).filter_by(org_id=int(org_id), artifact_key=artifact_key).first()
            if expected_version is not None:
                cur_v = int(row.version) if row else 0
                if cur_v != int(expected_version):
                    raise ArtifactConflictError(f"Stale artifact write rejected for org={org_id} key={artifact_key}: expected v{expected_version}, found v{cur_v}")
            if row and row.sha256 == digest:
                return row.version, row.sha256, False
            now_dt = datetime.now(timezone.utc)
            if row:
                next_v = int(row.version) + 1
                updated = (
                    db.query(TenantArtifact)
                    .filter_by(org_id=int(org_id), artifact_key=artifact_key, version=int(row.version))
                    .update({
                        "version": next_v,
                        "sha256": digest,
                        "compressed": True,
                        "size_bytes": len(raw_bytes),
                        "data": payload,
                        "updated_at": now_dt,
                    })
                )
                if updated == 0:
                    db.rollback()
                    raise ArtifactConflictError(f"Concurrent artifact update conflict for org={org_id} key={artifact_key}")
                db.commit()
                return next_v, digest, True
            else:
                row = TenantArtifact(
                    org_id=int(org_id),
                    artifact_key=artifact_key,
                    version=1,
                    sha256=digest,
                    compressed=True,
                    size_bytes=len(raw_bytes),
                    data=payload,
                    updated_at=now_dt,
                )
                db.add(row)
                db.commit()
                return row.version, row.sha256, True
        finally:
            db.close()


def _sqlite_ok(path: Path) -> bool:
    if not path.exists() or path.stat().st_size == 0:
        return False
    con = None
    try:
        con = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
        res = con.execute("PRAGMA quick_check").fetchone()
        return bool(res and res[0] == "ok")
    except Exception:
        return False
    finally:
        if con is not None:
            try:
                con.close()
            except Exception:
                pass


_verified_artifacts = {}


def ensure_artifact(org_id: int, artifact_key: str, target_path: Path, verify_sqlite: bool = False) -> Path:
    """Ensure `target_path` matches the authoritative version in Neon PostgreSQL, recovering from cold starts or corruption."""
    if not CLOUD_PERSISTENCE:
        return target_path
    from .db import TenantArtifact, session

    cache_k = (int(org_id), artifact_key, str(target_path))
    with _lock_for(int(org_id)):
        from .workspace import current_db
        shared_db = current_db()
        db = shared_db if shared_db is not None else session()
        try:
            meta_row = (
                db.query(TenantArtifact.version, TenantArtifact.sha256)
                .filter_by(org_id=int(org_id), artifact_key=artifact_key)
                .first()
            )
            if not meta_row:
                return target_path
            expected_tag = f"{meta_row.version}:{meta_row.sha256}"
            ver_file = target_path.with_suffix(target_path.suffix + ".ver")
            cached_tag = ver_file.read_text(encoding="utf-8").strip() if ver_file.exists() else ""
            if cached_tag == expected_tag and target_path.exists():
                st = target_path.stat()
                sig = (expected_tag, st.st_size, st.st_mtime_ns)
                if _verified_artifacts.get(cache_k) == sig or not verify_sqlite or _sqlite_ok(target_path):
                    _verified_artifacts[cache_k] = sig
                    return target_path
            data_row = (
                db.query(TenantArtifact.data, TenantArtifact.compressed, TenantArtifact.sha256)
                .filter_by(org_id=int(org_id), artifact_key=artifact_key)
                .first()
            )
            if not data_row:
                return target_path
            raw = zlib.decompress(data_row.data) if data_row.compressed else data_row.data
            if hashlib.sha256(raw).hexdigest() != data_row.sha256:
                raise RuntimeError(f"Artifact integrity check failed for org={org_id} key={artifact_key}")
            _atomic_write(target_path, raw)
            if verify_sqlite and not _sqlite_ok(target_path):
                raise RuntimeError(f"Restored SQLite artifact failed quick_check for org={org_id}")
            ver_file.write_text(expected_tag, encoding="utf-8")
            st = target_path.stat()
            _verified_artifacts[cache_k] = (expected_tag, st.st_size, st.st_mtime_ns)
            return target_path
        finally:
            if shared_db is None:
                db.close()


def ensure_analytics_db(org_id: int, storage_key=None) -> Path:
    p = analytics_db(org_id, storage_key)
    return ensure_artifact(org_id, "analytics.db", p, verify_sqlite=True)


def sync_analytics_db(org_id: int, storage_key=None):
    """Snapshot the tenant's SQLite analytics.db safely and persist it to Neon PostgreSQL when CLOUD_PERSISTENCE is enabled."""
    if not CLOUD_PERSISTENCE:
        return None
    p = analytics_db(org_id, storage_key)
    if not p.exists():
        return None
    with _lock_for(int(org_id)):
        fd, tmp_snap = tempfile.mkstemp(prefix=".snap_", suffix=".db", dir=str(p.parent))
        os.close(fd)
        try:
            src = sqlite3.connect(str(p))
            dst = sqlite3.connect(tmp_snap)
            src.backup(dst)
            dst.close()
            src.close()
            raw = Path(tmp_snap).read_bytes()
        finally:
            try:
                os.unlink(tmp_snap)
            except OSError:
                pass
        ver, digest, changed = push_artifact(org_id, "analytics.db", raw)
        ver_file = p.with_suffix(p.suffix + ".ver")
        ver_file.write_text(f"{ver}:{digest}", encoding="utf-8")
        return {"version": ver, "sha256": digest, "changed": changed, "raw_bytes": len(raw)}


def ensure_upload(org_id: int, stored_path: str, storage_key=None) -> Path:
    p = Path(stored_path)
    if not CLOUD_PERSISTENCE:
        return p
    local_target = tenant_dir(org_id, storage_key) / "uploads" / p.name
    return ensure_artifact(org_id, f"uploads/{p.name}", local_target, verify_sqlite=False)


def save_upload(org_id, filename, data: bytes, storage_key=None):
    safe = re.sub(r"[^A-Za-z0-9._-]+", "_", Path(filename).name)[:120] or "upload"
    path = tenant_dir(org_id, storage_key) / "uploads" / f"{uuid.uuid4().hex[:10]}_{safe}"
    path.write_bytes(data)
    try:
        path.chmod(0o444)   # the original upload is never modified
    except OSError:
        pass
    digest = hashlib.sha256(data).hexdigest()
    if CLOUD_PERSISTENCE:
        push_artifact(org_id, f"uploads/{path.name}", data)
    return path, digest


def report_path(org_id, name, storage_key=None):
    return tenant_dir(org_id, storage_key) / "reports" / re.sub(r"[^A-Za-z0-9._-]+", "_", name)


def save_report_file(org_id: int, filename: str, data: bytes, storage_key=None) -> Path:
    path = report_path(org_id, filename, storage_key)
    _atomic_write(path, data)
    if CLOUD_PERSISTENCE:
        ver, digest, _ = push_artifact(org_id, f"reports/{path.name}", data)
        path.with_suffix(path.suffix + ".ver").write_text(f"{ver}:{digest}", encoding="utf-8")
    return path


def ensure_report_file(org_id: int, filename: str, storage_key=None) -> Path:
    target = report_path(org_id, filename, storage_key)
    if not CLOUD_PERSISTENCE:
        return target
    return ensure_artifact(org_id, f"reports/{target.name}", target, verify_sqlite=False)


def inside_tenant(org_id, path, storage_key=None):
    try:
        Path(path).resolve().relative_to(tenant_dir(org_id, storage_key).resolve())
        return True
    except ValueError:
        return False


def artifact_stats(org_id: int = None) -> dict:
    """Return compressed and uncompressed artifact storage stats from Neon PostgreSQL."""
    from .db import TenantArtifact, session

    db = session()
    try:
        q = db.query(TenantArtifact)
        if org_id is not None:
            q = q.filter_by(org_id=int(org_id))
        rows = q.all()
        return {
            "count": len(rows),
            "raw_bytes": sum(int(r.size_bytes or 0) for r in rows),
            "compressed_bytes": sum(len(r.data or b"") for r in rows),
            "items": [
                {
                    "org_id": r.org_id,
                    "artifact_key": r.artifact_key,
                    "version": r.version,
                    "raw_bytes": r.size_bytes,
                    "compressed_bytes": len(r.data or b""),
                    "sha256": r.sha256[:12],
                    "updated_at": r.updated_at.isoformat() if r.updated_at else None,
                }
                for r in rows
            ],
        }
    finally:
        db.close()
