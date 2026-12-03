"""Named gauge scales kept in the host user's data directory across app releases."""

import math
import os
import secrets
import sqlite3
from contextlib import contextmanager
from pathlib import Path


class GaugeStore:
    def __init__(self, path=None):
        if path is None:
            if os.name == "nt":
                base = Path(os.environ.get("LOCALAPPDATA") or Path.home() / "AppData" / "Local")
            else:
                base = Path(os.environ.get("XDG_DATA_HOME") or Path.home() / ".local" / "share")
            path = base / "seemore-console" / "gauges.sqlite3"
        self.path = Path(path)
        self.connection = None

    @contextmanager
    def _transaction(self):
        try:
            if self.connection is None:
                self.path.parent.mkdir(parents=True, exist_ok=True)
                db = sqlite3.connect(self.path, check_same_thread=False)
                try:
                    db.execute("""CREATE TABLE IF NOT EXISTS gauges (
                        id TEXT PRIMARY KEY, name TEXT NOT NULL COLLATE NOCASE UNIQUE,
                        minimum REAL NOT NULL, maximum REAL NOT NULL, unit TEXT NOT NULL)""")
                except sqlite3.Error:
                    db.close()
                    raise
                db.row_factory = sqlite3.Row
                self.connection = db
            with self.connection:
                yield self.connection
        except sqlite3.IntegrityError as exc:
            raise ValueError("A saved gauge already has that name. Choose another name.") from exc
        except (sqlite3.Error, OSError) as exc:
            raise RuntimeError("Could not access saved gauges: {}.".format(exc)) from exc

    def profiles(self):
        with self._transaction() as db:
            return [dict(row) for row in db.execute("SELECT * FROM gauges ORDER BY name")]

    @staticmethod
    def _get(db, profile_id):
        if not isinstance(profile_id, str):
            raise ValueError("Choose a saved gauge.")
        row = db.execute("SELECT * FROM gauges WHERE id = ?", (profile_id,)).fetchone()
        if row is None:
            raise RuntimeError("That saved gauge no longer exists.")
        return dict(row)

    def get(self, profile_id):
        with self._transaction() as db:
            return self._get(db, profile_id)

    def save(self, profile_id, name, minimum, maximum, unit):
        if any(type(n) not in (int, float) for n in (minimum, maximum)):
            raise ValueError("Enter two numeric scale endpoints.")
        try:
            minimum, maximum = float(minimum), float(maximum)
        except OverflowError as exc:
            raise ValueError("The scale endpoints exceed the supported numeric range.") from exc
        if not math.isfinite(minimum) or not math.isfinite(maximum) or minimum == maximum:
            raise ValueError("Enter two different finite values for the left and right ends of the scale.")
        if not isinstance(unit, str) or not 1 <= len(unit.strip()) <= 24:
            raise ValueError("Enter a unit of up to 24 characters.")
        if name is not None and (not isinstance(name, str) or not 1 <= len(name.strip()) <= 80):
            raise ValueError("Enter a gauge name of up to 80 characters.")
        with self._transaction() as db:
            db.execute("BEGIN IMMEDIATE")
            if profile_id is None:
                profile_id = secrets.token_hex(12)
                if name is None:
                    number = 1
                    while db.execute("SELECT 1 FROM gauges WHERE name = ?", ("Gauge {}".format(number),)).fetchone():
                        number += 1
                    name = "Gauge {}".format(number)
                db.execute("INSERT INTO gauges (id, name, minimum, maximum, unit) VALUES (?, ?, ?, ?, ?)",
                           (profile_id, name.strip(), minimum, maximum, unit.strip()))
            else:
                existing = self._get(db, profile_id)
                db.execute("UPDATE gauges SET name = ?, minimum = ?, maximum = ?, unit = ? WHERE id = ?",
                           ((name or existing["name"]).strip(), minimum, maximum, unit.strip(), profile_id))
            return self._get(db, profile_id)

    def delete(self, profile_id):
        with self._transaction() as db:
            self._get(db, profile_id)
            db.execute("DELETE FROM gauges WHERE id = ?", (profile_id,))

    def close(self):
        if self.connection is not None:
            self.connection.close()
