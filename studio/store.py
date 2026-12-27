"""Datasets, conversations, dashboards and uploads: in SQLite and a folder here, in PostgreSQL when hosted."""

from __future__ import annotations

import json
import shutil
import sqlite3
import time
import uuid
from collections.abc import Iterator
from contextlib import closing, contextmanager
from pathlib import Path

SCHEMA = """
CREATE TABLE IF NOT EXISTS datasets (id TEXT PRIMARY KEY, name TEXT, kind TEXT, profile TEXT,
                                     created DOUBLE PRECISION);
CREATE TABLE IF NOT EXISTS messages (id TEXT PRIMARY KEY, dataset_id TEXT, question TEXT, answer TEXT,
                                     steps TEXT, blocks TEXT, meta TEXT, created DOUBLE PRECISION);
CREATE TABLE IF NOT EXISTS pins (id TEXT PRIMARY KEY, dataset_id TEXT, block TEXT, created DOUBLE PRECISION);
CREATE TABLE IF NOT EXISTS owners (dataset_id TEXT PRIMARY KEY, owner TEXT);
"""


class Store:
    def __init__(self, folder: Path) -> None:
        self.folder = folder
        (folder / "files").mkdir(parents=True, exist_ok=True)
        self._path = folder / "studio.db"
        with closing(self._open()) as db:
            db.executescript(SCHEMA)

    def _open(self) -> sqlite3.Connection:
        # establish the connection with SQLlite db 
        # return a connection
        db = sqlite3.connect(self._path)
        db.row_factory = sqlite3.Row
        return db

    @contextmanager
    def _transaction(self) -> Iterator:
        with closing(self._open()) as db, db:
            yield db

    def _write(self, sql: str, *values) -> None:
        with self._transaction() as db:
            db.execute(sql, values)

    def _read(self, sql: str, *values) -> list[dict]:
        with closing(self._open()) as db:
            return [dict(row) for row in db.execute(sql, values)]

    def file(self, dataset_id: str) -> Path:
        return self.folder / "files" / dataset_id

    def add_part(self, dataset_id: str, number: int, data: bytes) -> None:
        """Parts arrive in order; part 0 starts the file again."""
        with self.file(dataset_id).open("ab" if number else "wb") as target:
            target.write(data)

    def size(self, dataset_id: str) -> int:
        path = self.file(dataset_id)
        return path.stat().st_size if path.exists() else 0

    def drop_file(self, dataset_id: str) -> None:
        self.file(dataset_id).unlink(missing_ok=True)

    # `owner` is the visitor of a hosted studio, who sees only their own datasets. None, on your own computer, is everyone.
    def add_dataset(self, dataset_id: str, name: str, kind: str, profile: dict, owner: str | None = None) -> None:
        if owner:
            self._write("INSERT INTO owners VALUES (?,?)", dataset_id, owner)
        self._write("INSERT INTO datasets VALUES (?,?,?,?,?)", dataset_id, name, kind, json.dumps(profile), time.time())

    def datasets(self, owner: str | None = None) -> list[dict]:
        mine = " WHERE id IN (SELECT dataset_id FROM owners WHERE owner=?)" if owner else ""
        found = self._read(f"SELECT id, name, profile, created FROM datasets{mine} ORDER BY created DESC",
                           *([owner] if owner else []))
        for row in found:
            profile = json.loads(row.pop("profile"))
            row.update(rows=profile["rows"], columns=len(profile["columns"]))
        return found

    def dataset(self, dataset_id: str, owner: str | None = None) -> dict | None:
        mine = " AND id IN (SELECT dataset_id FROM owners WHERE owner=?)" if owner else ""
        found = self._read(f"SELECT * FROM datasets WHERE id=?{mine}", dataset_id, *([owner] if owner else []))
        return {**found[0], "profile": json.loads(found[0]["profile"])} if found else None

    def delete_dataset(self, dataset_id: str) -> None:
        for table, column in (("pins", "dataset_id"), ("messages", "dataset_id"), ("datasets", "id"), ("owners", "dataset_id")):
            self._write(f"DELETE FROM {table} WHERE {column}=?", dataset_id)
        self.drop_file(dataset_id)

    def add_message(self, dataset_id: str, question: str, answer: str, steps: list, blocks: list, meta: dict) -> dict:
        message = {"id": uuid.uuid4().hex, "question": question, "answer": answer, "steps": steps,
                   "blocks": blocks, "meta": meta}
        self._write("INSERT INTO messages VALUES (?,?,?,?,?,?,?,?)", message["id"], dataset_id, question, answer,
                    json.dumps(steps), json.dumps(blocks), json.dumps(meta), time.time())
        return message

    def messages(self, dataset_id: str) -> list[dict]:
        found = self._read("SELECT * FROM messages WHERE dataset_id=? ORDER BY created", dataset_id)
        return [{**row, **{k: json.loads(row[k]) for k in ("steps", "blocks", "meta")}} for row in found]

    def clear_messages(self, dataset_id: str) -> None:
        self._write("DELETE FROM messages WHERE dataset_id=?", dataset_id)

    def add_pin(self, dataset_id: str, block: dict) -> dict:
        pin = {"id": uuid.uuid4().hex, "block": block}
        self._write("INSERT INTO pins VALUES (?,?,?,?)", pin["id"], dataset_id, json.dumps(block), time.time())
        return pin

    def pins(self, dataset_id: str) -> list[dict]:
        found = self._read("SELECT id, block FROM pins WHERE dataset_id=? ORDER BY created", dataset_id)
        return [{"id": row["id"], "block": json.loads(row["block"])} for row in found]

    def delete_pin(self, dataset_id: str, pin_id: str) -> None:
        self._write("DELETE FROM pins WHERE dataset_id=? AND id=?", dataset_id, pin_id)


class PostgresStore(Store):
    """The same records in PostgreSQL, uploads included: a hosted server keeps no files of its own."""

    # ponytail: calls block the event loop, as SQLite's do. Fine for one user; go async for many.
    def __init__(self, url: str) -> None:
        from psycopg.rows import dict_row
        from psycopg_pool import ConnectionPool

        # A paused server or database drops idle connections, so each is checked before use. Hosted
        # poolers share connections between clients, so statements are not prepared.
        self._pool = ConnectionPool(url, min_size=0, max_size=4, open=True, timeout=20,
                                    check=ConnectionPool.check_connection,
                                    kwargs={"row_factory": dict_row, "prepare_threshold": None})
        with self._transaction() as db:
            db.execute("SELECT pg_advisory_xact_lock(7305112)")  # two servers may start at once
            db.execute(SCHEMA + "CREATE TABLE IF NOT EXISTS parts (dataset_id TEXT, number INTEGER, data BYTEA,"
                                " created DOUBLE PRECISION, PRIMARY KEY (dataset_id, number));")

    @contextmanager
    def _transaction(self) -> Iterator:
        with self._pool.connection() as db:
            yield db

    def _write(self, sql: str, *values) -> None:
        # PostgreSQL text cannot hold a NUL character.
        super()._write(sql.replace("?", "%s"), *(v.replace("\0", "") if isinstance(v, str) else v for v in values))

    def _read(self, sql: str, *values) -> list[dict]:
        with self._transaction() as db:
            return db.execute(sql.replace("?", "%s"), values).fetchall()

    def file(self, dataset_id: str) -> Path:
        raise NotImplementedError("A hosted studio keeps no files; use read().")

    def read(self, dataset_id: str) -> bytes:
        return b"".join(row["data"] for row in self._read(
            "SELECT data FROM parts WHERE dataset_id=? ORDER BY number", dataset_id))

    def add_part(self, dataset_id: str, number: int, data: bytes) -> None:
        if number == 0:  # uploads that were never finished must not fill a small database
            self._write("DELETE FROM parts WHERE created < ? AND dataset_id NOT IN (SELECT id FROM datasets)",
                        time.time() - 3600)
            self.drop_file(dataset_id)
        self._write("INSERT INTO parts VALUES (?,?,?,?) ON CONFLICT (dataset_id, number) DO UPDATE SET data=excluded.data",
                    dataset_id, number, data, time.time())

    def size(self, dataset_id: str) -> int:
        return self._read("SELECT COALESCE(SUM(LENGTH(data)), 0) AS n FROM parts WHERE dataset_id=?", dataset_id)[0]["n"]

    def total(self) -> int:
        return self._read("SELECT COALESCE(SUM(LENGTH(data)), 0) AS n FROM parts")[0]["n"]

    def expire(self, seconds: float) -> None:
        for row in self._read("SELECT id FROM datasets WHERE created < ?", time.time() - seconds):
            self.delete_dataset(row["id"])

    def drop_file(self, dataset_id: str) -> None:
        self._write("DELETE FROM parts WHERE dataset_id=?", dataset_id)

    def close(self) -> None:
        self._pool.close()
