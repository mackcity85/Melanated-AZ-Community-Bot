"""Local SQLite storage for DexScript AI projects."""
from __future__ import annotations

import os
import sqlite3
from pathlib import Path


def data_directory() -> Path:
    root = os.environ.get("LOCALAPPDATA")
    base = Path(root) if root else Path.home() / "AppData" / "Local"
    folder = base / "DexScript AI"
    folder.mkdir(parents=True, exist_ok=True)
    return folder


class ProjectStore:
    def __init__(self, database: Path | None = None):
        self.database = database or (data_directory() / "dexscript.db")
        self.database.parent.mkdir(parents=True, exist_ok=True)
        with self._connect() as connection:
            connection.execute("""
                CREATE TABLE IF NOT EXISTS projects (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    name TEXT NOT NULL,
                    kind TEXT NOT NULL,
                    content TEXT NOT NULL,
                    updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
                )
            """)

    def _connect(self):
        connection = sqlite3.connect(self.database)
        connection.row_factory = sqlite3.Row
        return connection

    def save(self, name: str, kind: str, content: str) -> int:
        with self._connect() as connection:
            cursor = connection.execute(
                "INSERT INTO projects(name, kind, content) VALUES (?, ?, ?)",
                (name.strip() or "Untitled", kind, content),
            )
            return int(cursor.lastrowid)

    def list_projects(self) -> list[dict]:
        with self._connect() as connection:
            rows = connection.execute(
                "SELECT id, name, kind, updated_at FROM projects ORDER BY updated_at DESC, id DESC"
            ).fetchall()
            return [dict(row) for row in rows]

    def get(self, project_id: int) -> dict | None:
        with self._connect() as connection:
            row = connection.execute(
                "SELECT id, name, kind, content, updated_at FROM projects WHERE id = ?",
                (project_id,),
            ).fetchone()
            return dict(row) if row else None
