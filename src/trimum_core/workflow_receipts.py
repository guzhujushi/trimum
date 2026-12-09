"""Durable claims for caller-keyed manual workflow invocations."""

from contextlib import closing
import hashlib
import json
import os
from pathlib import Path
import sqlite3


def claim(path: Path, request_id: str, parameters: dict) -> str | None:
    """Return the original result, or commit an exclusive pre-execution claim."""
    canonical = json.dumps(parameters, ensure_ascii=False, sort_keys=True, allow_nan=False,
                           separators=(",", ":")).encode()
    fingerprint = hashlib.sha256(canonical).hexdigest()
    path.parent.mkdir(parents=True, exist_ok=True)
    os.close(os.open(path, os.O_CREAT | os.O_WRONLY, 0o600))
    with closing(sqlite3.connect(path)) as db, db:
        db.execute("CREATE TABLE IF NOT EXISTS receipts "
                   "(request_id TEXT PRIMARY KEY, fingerprint TEXT NOT NULL, result TEXT)")
        inserted = db.execute(
            "INSERT INTO receipts(request_id, fingerprint) VALUES (?, ?) "
            "ON CONFLICT(request_id) DO NOTHING", (request_id, fingerprint),
        )
        if inserted.rowcount:
            return None
        original, result = db.execute(
            "SELECT fingerprint, result FROM receipts WHERE request_id=?", (request_id,)
        ).fetchone()
        if original != fingerprint:
            raise ValueError("request_id already belongs to different workflow parameters")
        if result is None:
            raise ValueError("request_id has an unresolved execution; manual reconciliation required")
        return result


def settle(path: Path, request_id: str, result: str) -> None:
    with closing(sqlite3.connect(path)) as db, db:
        updated = db.execute("UPDATE receipts SET result=? WHERE request_id=? AND result IS NULL",
                             (result, request_id))
        if updated.rowcount != 1:
            raise RuntimeError("workflow execution receipt missing or already settled")
