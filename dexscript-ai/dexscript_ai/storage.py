"""Local SQLite storage for projects and recent activity."""
from __future__ import annotations

import sqlite3
from pathlib import Path
from platformdirs import user_data_dir
