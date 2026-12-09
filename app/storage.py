from __future__ import annotations

import ctypes
import hmac
import json
import os
import sqlite3
from contextlib import closing, contextmanager
from datetime import datetime, timezone
from pathlib import Path
from uuid import UUID

from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from cryptography.exceptions import InvalidTag


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds")


def json_bytes(data) -> bytes:
    return json.dumps(data, ensure_ascii=False, separators=(",", ":"), sort_keys=True, allow_nan=False).encode()


def dpapi(data: bytes, *, decrypt: bool = False) -> bytes:
    if os.name != "nt":
        raise OSError("SecVerse storage requires Windows DPAPI")

    class Blob(ctypes.Structure):
        _fields_ = [("size", ctypes.c_uint32), ("data", ctypes.c_void_p)]

    crypt32 = ctypes.WinDLL("crypt32", use_last_error=True)
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.LocalFree.argtypes = [ctypes.c_void_p]
    kernel32.LocalFree.restype = ctypes.c_void_p
    function = crypt32.CryptUnprotectData if decrypt else crypt32.CryptProtectData
    function.argtypes = [ctypes.POINTER(Blob), ctypes.c_void_p if decrypt else ctypes.c_wchar_p,
                         ctypes.c_void_p, ctypes.c_void_p, ctypes.c_void_p, ctypes.c_uint32, ctypes.POINTER(Blob)]
    function.restype = ctypes.c_int
    backing = ctypes.create_string_buffer(data)
    incoming, outgoing = Blob(len(data), ctypes.addressof(backing)), Blob()
    if not function(ctypes.byref(incoming), None, None, None, None, 1, ctypes.byref(outgoing)):
        raise ctypes.WinError(ctypes.get_last_error())
    try:
        return ctypes.string_at(outgoing.data, outgoing.size)
    finally:
        kernel32.LocalFree(outgoing.data)


class Store:
    def __init__(self, root: Path):
        root.mkdir(parents=True, exist_ok=True)
        self.path = root / "secverse.sqlite3"
        with closing(self._connect()) as conn:
            conn.execute("PRAGMA journal_mode=WAL")
        with self._write() as conn:
            version = conn.execute("PRAGMA user_version").fetchone()[0]
            if version not in {0, 1}:
                raise ValueError(f"Unsupported database schema version {version}")
            conn.execute("CREATE TABLE IF NOT EXISTS metadata (name TEXT PRIMARY KEY, value BLOB NOT NULL)")
            conn.execute(
                "CREATE TABLE IF NOT EXISTS encounters (id TEXT PRIMARY KEY, revision INTEGER NOT NULL, payload BLOB NOT NULL)"
            )
            conn.execute(
                "CREATE TABLE IF NOT EXISTS audit (encounter TEXT NOT NULL REFERENCES encounters(id),"
                "revision INTEGER NOT NULL, payload BLOB NOT NULL, mac BLOB NOT NULL, PRIMARY KEY (encounter, revision))"
            )
            conn.execute("PRAGMA user_version=1")
            row = conn.execute("SELECT value FROM metadata WHERE name='data-key'").fetchone()
            if row:
                try:
                    key = dpapi(row[0], decrypt=True)
                except OSError as error:
                    raise RuntimeError("Windows could not unlock the database key under this account. Restore the original "
                                       "database and Windows account or configure a separate SecVerse data directory.") from error
                if len(key) != 32:
                    raise RuntimeError("The protected database key has an invalid length. Restore the original database.")
            else:
                if conn.execute("SELECT 1 FROM encounters LIMIT 1").fetchone():
                    raise RuntimeError("The existing database is missing its encryption key")
                key = os.urandom(32)
                conn.execute("INSERT INTO metadata VALUES ('data-key', ?)", (dpapi(key),))
        self.cipher = AESGCM(key)
        self.audit_key = hmac.digest(key, b"secverse audit key v1", "sha256")

    def _connect(self) -> sqlite3.Connection:
        connection = sqlite3.connect(self.path, timeout=10)
        connection.execute("PRAGMA foreign_keys=ON")
        connection.execute("PRAGMA synchronous=FULL")
        return connection

    @contextmanager
    def _write(self):
        with closing(self._connect()) as connection, connection:
            connection.execute("BEGIN IMMEDIATE")
            yield connection

    def _seal(self, value, aad: bytes) -> bytes:
        nonce = os.urandom(12)
        return nonce + self.cipher.encrypt(nonce, json_bytes(value), aad)

    def _open(self, payload: bytes, aad: bytes):
        try:
            return json.loads(self.cipher.decrypt(payload[:12], payload[12:], aad))
        except InvalidTag as error:
            raise ValueError("The encrypted record failed authentication. Preserve the database and restore a verified backup.") from error

    @staticmethod
    def _aad(kind: str, encounter_id: str, revision: int) -> bytes:
        return f"secverse/v1/{kind}/{UUID(encounter_id)}/{revision}".encode()

    def save(self, encounter: dict, action: str, details: dict) -> dict:
        encounter_id = encounter["id"]
        expected = encounter.get("revision", 0)
        revision = expected + 1
        written = {**encounter, "revision": revision}
        event = {"revision": revision, "action": action, "at": utc_now(), "details": details}
        payload = self._seal(written, self._aad("snapshot", encounter_id, revision))
        audit_aad = self._aad("audit", encounter_id, revision)
        record = self._seal(event, audit_aad)
        with self._write() as conn:
            last = conn.execute("SELECT revision, mac FROM audit WHERE encounter=? ORDER BY revision DESC LIMIT 1",
                                (encounter_id,)).fetchone()
            if (last[0] if last else 0) != expected:
                raise RuntimeError("Encounter changed in another session. Reload the record before retrying.")
            if last:
                changed = conn.execute("UPDATE encounters SET revision=?, payload=? WHERE id=? AND revision=?",
                                       (revision, payload, encounter_id, expected))
                if changed.rowcount != 1:
                    raise RuntimeError("Encounter snapshot and audit revisions do not match")
            else:
                if conn.execute("SELECT 1 FROM metadata WHERE name='active-encounter'").fetchone():
                    raise RuntimeError("Another encounter is already open. Restart SecVerse to recover it.")
                conn.execute("INSERT INTO encounters VALUES (?, ?, ?)", (encounter_id, revision, payload))
                conn.execute("INSERT INTO metadata VALUES ('active-encounter', ?)", (encounter_id,))
            if action == "encounter_closed":
                conn.execute("DELETE FROM metadata WHERE name='active-encounter' AND value=?", (encounter_id,))
            mac = hmac.digest(self.audit_key, (last[1] if last else bytes(32)) + audit_aad + record, "sha256")
            conn.execute("INSERT INTO audit VALUES (?, ?, ?, ?)", (encounter_id, revision, record, mac))
        return written

    def get(self, encounter_id: str) -> dict:
        with closing(self._connect()) as conn:
            row = conn.execute("SELECT revision, payload FROM encounters WHERE id=?", (encounter_id,)).fetchone()
        if not row:
            raise KeyError(encounter_id)
        return self._open(row[1], self._aad("snapshot", encounter_id, row[0]))

    def records(self) -> list[dict]:
        with closing(self._connect()) as conn:
            rows = conn.execute("SELECT id, revision, payload FROM encounters").fetchall()
        columns = ("id", "started_at", "closed_at", "status", "patient")
        records = [self._open(payload, self._aad("snapshot", record_id, revision))
                   for record_id, revision, payload in rows]
        return [{key: record.get(key) for key in columns}
                for record in sorted(records, key=lambda record: record["started_at"], reverse=True)]

    def audit(self, encounter_id: str, *, expected_revision: int | None = None) -> list[dict]:
        with closing(self._connect()) as conn:
            conn.execute("BEGIN")
            snapshot = conn.execute("SELECT revision FROM encounters WHERE id=?", (encounter_id,)).fetchone()
            rows = conn.execute("SELECT revision, payload, mac FROM audit WHERE encounter=? ORDER BY revision",
                                (encounter_id,)).fetchall()
        if not snapshot or snapshot[0] != len(rows) or (expected_revision is not None and snapshot[0] != expected_revision):
            raise ValueError("The audit length does not match the encounter revision")
        previous, result = bytes(32), []
        for expected, (revision, payload, mac) in enumerate(rows, start=1):
            aad = self._aad("audit", encounter_id, revision)
            if expected != revision or not hmac.compare_digest(
                    mac, hmac.digest(self.audit_key, previous + aad + payload, "sha256")):
                raise ValueError("The encounter audit chain failed verification")
            result.append(self._open(payload, aad))
            previous = mac
        return result

    def integrity(self) -> str:
        with closing(self._connect()) as conn:
            return conn.execute("PRAGMA quick_check").fetchone()[0]
