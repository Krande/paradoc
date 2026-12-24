"""Database manager for handling table and plot data storage."""

from __future__ import annotations

import json
import sqlite3
from contextlib import contextmanager
from pathlib import Path
from typing import Callable, List, Optional

from .models import (
    PlotData,
    TableCell,
    TableColumn,
    TableData,
    TableFilterConfig,
    TableSortConfig,
    ThreeDData,
)

# Where the rows of a key are: {table: its key column}, by the table that lists the keys.
_ROWS = {
    "tables": {
        "tables": "key",
        "table_columns": "table_key",
        "table_cells": "table_key",
        "table_sort_config": "table_key",
        "table_filter_config": "table_key",
    },
    "plots": {"plots": "key"},
    "three_d": {"three_d": "key"},
}


class DbManager:
    """Manages SQLite database for tables and plots."""

    def __init__(
        self,
        db_path: str | Path = "paradoc_data.db",
        on_create: Optional[Callable[[sqlite3.Connection], None]] = None,
    ):
        """
        Initialize database manager.

        Args:
            db_path: Path to SQLite database file
            on_create: Called with the connection when the file did not exist and is created
        """
        self.db_path = Path(db_path)
        self._on_create = on_create
        self.connection: Optional[sqlite3.Connection] = None
        self._initialized = False
        # See `registering`.
        self._origin: Optional[str] = None
        self._registered: set[tuple[str, str, str]] = set()

    def _init_db(self):
        """Initialize database schema. Only called when data is written."""
        if self._initialized:
            return

        created = not self.db_path.exists()
        self.connection = sqlite3.connect(str(self.db_path))
        self.connection.row_factory = sqlite3.Row
        if created and self._on_create is not None:
            self._on_create(self.connection)

        cursor = self.connection.cursor()

        # Tables schema
        cursor.execute(
            """
            CREATE TABLE IF NOT EXISTS tables (
                key TEXT PRIMARY KEY,
                caption TEXT NOT NULL,
                show_index_default INTEGER DEFAULT 1,
                metadata TEXT DEFAULT '{}',
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            )
        """
        )

        cursor.execute(
            """
            CREATE TABLE IF NOT EXISTS table_columns (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                table_key TEXT NOT NULL,
                name TEXT NOT NULL,
                data_type TEXT DEFAULT 'string',
                FOREIGN KEY (table_key) REFERENCES tables(key) ON DELETE CASCADE,
                UNIQUE(table_key, name)
            )
        """
        )

        cursor.execute(
            """
            CREATE TABLE IF NOT EXISTS table_cells (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                table_key TEXT NOT NULL,
                row_index INTEGER NOT NULL,
                column_name TEXT NOT NULL,
                value TEXT,
                FOREIGN KEY (table_key) REFERENCES tables(key) ON DELETE CASCADE,
                UNIQUE(table_key, row_index, column_name)
            )
        """
        )

        cursor.execute(
            """
            CREATE TABLE IF NOT EXISTS table_sort_config (
                table_key TEXT PRIMARY KEY,
                column_name TEXT NOT NULL,
                ascending INTEGER DEFAULT 1,
                FOREIGN KEY (table_key) REFERENCES tables(key) ON DELETE CASCADE
            )
        """
        )

        cursor.execute(
            """
            CREATE TABLE IF NOT EXISTS table_filter_config (
                table_key TEXT PRIMARY KEY,
                column_name TEXT NOT NULL,
                pattern TEXT NOT NULL,
                is_regex INTEGER DEFAULT 1,
                FOREIGN KEY (table_key) REFERENCES tables(key) ON DELETE CASCADE
            )
        """
        )

        # Plots schema (placeholder for future)
        cursor.execute(
            """
            CREATE TABLE IF NOT EXISTS plots (
                key TEXT PRIMARY KEY,
                plot_type TEXT NOT NULL,
                data TEXT NOT NULL,
                caption TEXT NOT NULL,
                width INTEGER,
                height INTEGER,
                custom_function_name TEXT,
                metadata TEXT DEFAULT '{}',
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            )
        """
        )

        # 3D figure assets — index only; bytes live on disk under glb_path.
        cursor.execute(
            """
            CREATE TABLE IF NOT EXISTS three_d (
                key TEXT PRIMARY KEY,
                glb_path TEXT NOT NULL,
                format TEXT NOT NULL DEFAULT 'glb',
                camera_pos TEXT NOT NULL,
                caption TEXT NOT NULL DEFAULT '',
                sha256 TEXT NOT NULL,
                size INTEGER NOT NULL,
                source_type TEXT NOT NULL,
                metadata TEXT DEFAULT '{}',
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            )
        """
        )

        self.connection.commit()
        self._initialized = True

    def _ensure_connection(self):
        """Ensure database connection exists for read operations."""
        if self.connection is None and self.db_path.exists():
            # Read connections are cached per bundle by the DocStores, and
            # paradoc-serve runs its sync handlers in a threadpool, so the
            # same connection is used from several threads (and from the
            # event loop by the async 3D-blob handler). Python's bundled
            # SQLite is built serialized (sqlite3.threadsafety == 3), so
            # sharing it is safe; the default same-thread check would raise
            # ProgrammingError on a later request served by another thread.
            self.connection = sqlite3.connect(str(self.db_path), check_same_thread=False)
            self.connection.row_factory = sqlite3.Row
            self._initialized = True

    @contextmanager
    def registering(self, origin: str):
        """Note the rows added inside the block as registered by ``origin``.

        Such rows last only as long as ``origin`` registers them again in each build
        (`drop_unregistered`). Rows added outside of a block stay until they are deleted.
        """
        self._origin = origin
        try:
            yield
        finally:
            self._origin = None

    def drop_unregistered(self, origin: str, source_db: Optional[Path] = None) -> None:
        """Delete the rows ``origin`` registered earlier and has not registered again since the last call.

        A row of ``source_db`` that the deleted one had replaced is put back.
        """
        registered = {(kind, key) for by, kind, key in self._registered if by == origin}
        self._registered = {row for row in self._registered if row[0] != origin}
        self._ensure_connection()
        if self.connection is None or not self._has("registered_rows"):
            return
        rows = self.connection.execute("SELECT kind, key FROM registered_rows WHERE origin = ?", (origin,)).fetchall()
        stale = [(kind, key) for kind, key in rows if (kind, key) not in registered]
        if not stale:
            return
        for kind, key in stale:
            self._delete(kind, key)
        if source_db is not None and Path(source_db).is_file():
            with DbManager(source_db) as source:
                source._ensure_connection()
                for kind, key in stale:
                    get, add = {
                        "tables": (source.get_table, self.add_table),
                        "plots": (source.get_plot, self.add_plot),
                        "three_d": (source.get_three_d, self.add_three_d),
                    }[kind]
                    row = get(key) if source._has(kind) else None
                    if row is not None:
                        add(row)

    def forget_registered(self) -> None:
        """Make every row one that stays, whatever registered it."""
        self._ensure_connection()
        if self.connection is not None and self._has("registered_rows"):
            self.connection.execute("DELETE FROM registered_rows")
            self.connection.commit()

    def _has(self, table: str) -> bool:
        found = self.connection.execute("SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ?", (table,))
        return found.fetchone() is not None

    def _note_origin(self, cursor: sqlite3.Cursor, kind: str, key: str) -> None:
        """Note who registers the row being added; one added by anything else is no longer the origin's."""
        if self._origin is not None:
            cursor.execute(
                "CREATE TABLE IF NOT EXISTS registered_rows (kind TEXT, key TEXT, origin TEXT, PRIMARY KEY (kind, key))"
            )
            cursor.execute("INSERT OR REPLACE INTO registered_rows VALUES (?, ?, ?)", (kind, key, self._origin))
            self._registered.add((self._origin, kind, key))
        elif self._has("registered_rows"):
            cursor.execute("DELETE FROM registered_rows WHERE kind = ? AND key = ?", (kind, key))

    def _delete(self, kind: str, key: str) -> None:
        cursor = self.connection.cursor()
        for table, column in _ROWS[kind].items():
            cursor.execute(f"DELETE FROM {table} WHERE {column} = ?", (key,))
        if self._has("registered_rows"):
            cursor.execute("DELETE FROM registered_rows WHERE kind = ? AND key = ?", (kind, key))
        self.connection.commit()

    def add_table(self, table_data: TableData) -> None:
        """
        Add or update a table in the database.

        Args:
            table_data: TableData model instance
        """
        # Initialize database if not already done
        self._init_db()

        cursor = self.connection.cursor()

        # Insert or update main table record
        cursor.execute(
            """
            INSERT OR REPLACE INTO tables (key, caption, show_index_default, metadata, updated_at)
            VALUES (?, ?, ?, ?, CURRENT_TIMESTAMP)
        """,
            (
                table_data.key,
                table_data.caption,
                1 if table_data.show_index_default else 0,
                json.dumps(table_data.metadata),
            ),
        )

        self._note_origin(cursor, "tables", table_data.key)

        # Delete what an earlier table of this key left: columns, cells, sort and filter
        for table, column in _ROWS["tables"].items():
            if table != "tables":
                cursor.execute(f"DELETE FROM {table} WHERE {column} = ?", (table_data.key,))

        # Insert columns
        for column in table_data.columns:
            cursor.execute(
                """
                INSERT INTO table_columns (table_key, name, data_type)
                VALUES (?, ?, ?)
            """,
                (table_data.key, column.name, column.data_type),
            )

        # Insert cells
        for cell in table_data.cells:
            cursor.execute(
                """
                INSERT INTO table_cells (table_key, row_index, column_name, value)
                VALUES (?, ?, ?, ?)
            """,
                (table_data.key, cell.row_index, cell.column_name, str(cell.value)),
            )

        # Handle sort config
        if table_data.default_sort:
            cursor.execute(
                """
                INSERT OR REPLACE INTO table_sort_config (table_key, column_name, ascending)
                VALUES (?, ?, ?)
            """,
                (table_data.key, table_data.default_sort.column_name, 1 if table_data.default_sort.ascending else 0),
            )

        # Handle filter config
        if table_data.default_filter:
            cursor.execute(
                """
                INSERT OR REPLACE INTO table_filter_config (table_key, column_name, pattern, is_regex)
                VALUES (?, ?, ?, ?)
            """,
                (
                    table_data.key,
                    table_data.default_filter.column_name,
                    table_data.default_filter.pattern,
                    1 if table_data.default_filter.is_regex else 0,
                ),
            )

        self.connection.commit()

    def get_table(self, key: str) -> Optional[TableData]:
        """
        Retrieve table data by key.

        Args:
            key: Table key (without __ markers)

        Returns:
            TableData instance or None if not found
        """
        # Ensure connection exists for reading
        self._ensure_connection()

        if self.connection is None:
            return None

        cursor = self.connection.cursor()

        # Get main table record
        cursor.execute("SELECT * FROM tables WHERE key = ?", (key,))
        row = cursor.fetchone()

        if not row:
            return None

        # Get columns, in the order they were written. Without the ORDER BY, SQLite answers from
        # the UNIQUE(table_key, name) index and hands the columns back alphabetically.
        cursor.execute("SELECT name, data_type FROM table_columns WHERE table_key = ? ORDER BY id", (key,))
        columns = [TableColumn(name=r["name"], data_type=r["data_type"]) for r in cursor.fetchall()]

        # Get cells, each row's in column order
        cursor.execute(
            """
            SELECT c.row_index, c.column_name, c.value
            FROM table_cells AS c
            LEFT JOIN table_columns AS col
              ON col.table_key = c.table_key AND col.name = c.column_name
            WHERE c.table_key = ?
            ORDER BY c.row_index, col.id, c.column_name
        """,
            (key,),
        )
        cells = [
            TableCell(row_index=r["row_index"], column_name=r["column_name"], value=r["value"])
            for r in cursor.fetchall()
        ]

        # Get sort config
        cursor.execute("SELECT * FROM table_sort_config WHERE table_key = ?", (key,))
        sort_row = cursor.fetchone()
        default_sort = None
        if sort_row:
            default_sort = TableSortConfig(column_name=sort_row["column_name"], ascending=bool(sort_row["ascending"]))

        # Get filter config
        cursor.execute("SELECT * FROM table_filter_config WHERE table_key = ?", (key,))
        filter_row = cursor.fetchone()
        default_filter = None
        if filter_row:
            default_filter = TableFilterConfig(
                column_name=filter_row["column_name"],
                pattern=filter_row["pattern"],
                is_regex=bool(filter_row["is_regex"]),
            )

        return TableData(
            key=row["key"],
            caption=row["caption"],
            columns=columns,
            cells=cells,
            default_sort=default_sort,
            default_filter=default_filter,
            show_index_default=bool(row["show_index_default"]),
            metadata=json.loads(row["metadata"]),
        )

    def list_tables(self) -> List[str]:
        """List all table keys in the database."""
        # Ensure connection exists for reading
        self._ensure_connection()

        if self.connection is None:
            return []

        cursor = self.connection.cursor()
        cursor.execute("SELECT key FROM tables ORDER BY key")
        return [row["key"] for row in cursor.fetchall()]

    def delete_table(self, key: str) -> None:
        """Delete a table and all associated data."""
        # Initialize database if not already done (in case we're deleting from existing DB)
        self._ensure_connection()

        if self.connection is None:
            return

        self._delete("tables", key)

    def add_plot(self, plot_data: PlotData) -> None:
        """
        Add or update a plot in the database.

        Args:
            plot_data: PlotData model instance
        """
        # Initialize database if not already done
        self._init_db()

        cursor = self.connection.cursor()
        cursor.execute(
            """
            INSERT OR REPLACE INTO plots (key, plot_type, data, caption, width, height, custom_function_name, metadata, updated_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, CURRENT_TIMESTAMP)
        """,
            (
                plot_data.key,
                plot_data.plot_type,
                json.dumps(plot_data.data),
                plot_data.caption,
                plot_data.width,
                plot_data.height,
                plot_data.custom_function_name,
                json.dumps(plot_data.metadata),
            ),
        )
        self._note_origin(cursor, "plots", plot_data.key)
        self.connection.commit()

    def get_plot(self, key: str) -> Optional[PlotData]:
        """
        Retrieve plot data by key.

        Args:
            key: Plot key (without __ markers)

        Returns:
            PlotData instance or None if not found
        """
        # Ensure connection exists for reading
        self._ensure_connection()

        if self.connection is None:
            return None

        cursor = self.connection.cursor()
        cursor.execute("SELECT * FROM plots WHERE key = ?", (key,))
        row = cursor.fetchone()

        if not row:
            return None

        return PlotData(
            key=row["key"],
            plot_type=row["plot_type"],
            data=json.loads(row["data"]),
            caption=row["caption"],
            width=row["width"],
            height=row["height"],
            custom_function_name=row["custom_function_name"],
            metadata=json.loads(row["metadata"]),
        )

    def get_plot_with_timestamp(self, key: str) -> Optional[tuple[PlotData, float]]:
        """
        Retrieve plot data by key along with its last updated timestamp.

        Args:
            key: Plot key (without __ markers)

        Returns:
            Tuple of (PlotData, timestamp) or None if not found.
            Timestamp is a Unix timestamp (seconds since epoch).
        """
        # Ensure connection exists for reading
        self._ensure_connection()

        if self.connection is None:
            return None

        cursor = self.connection.cursor()
        cursor.execute("SELECT * FROM plots WHERE key = ?", (key,))
        row = cursor.fetchone()

        if not row:
            return None

        plot_data = PlotData(
            key=row["key"],
            plot_type=row["plot_type"],
            data=json.loads(row["data"]),
            caption=row["caption"],
            width=row["width"],
            height=row["height"],
            custom_function_name=row["custom_function_name"],
            metadata=json.loads(row["metadata"]),
        )

        # Parse the timestamp - SQLite stores it as a string in ISO format
        # Convert to Unix timestamp (float)
        import datetime

        updated_at_str = row["updated_at"]
        try:
            # SQLite CURRENT_TIMESTAMP format: 'YYYY-MM-DD HH:MM:SS'
            dt = datetime.datetime.strptime(updated_at_str, "%Y-%m-%d %H:%M:%S")
            timestamp = dt.timestamp()
        except Exception:
            # Fallback to current time if parsing fails
            timestamp = datetime.datetime.now().timestamp()

        return plot_data, timestamp

    def list_plots(self) -> List[str]:
        """List all plot keys in the database."""
        # Ensure connection exists for reading
        self._ensure_connection()

        if self.connection is None:
            return []

        cursor = self.connection.cursor()
        cursor.execute("SELECT key FROM plots ORDER BY key")
        return [row["key"] for row in cursor.fetchall()]

    def delete_plot(self, key: str) -> None:
        """Delete a plot."""
        # Ensure connection exists
        self._ensure_connection()

        if self.connection is None:
            return

        self._delete("plots", key)

    # ---------------- 3D figure assets ----------------

    def add_three_d(self, three_d: ThreeDData) -> None:
        """Add or update a 3D figure index row."""
        self._init_db()
        cursor = self.connection.cursor()
        cursor.execute(
            """
            INSERT OR REPLACE INTO three_d
              (key, glb_path, format, camera_pos, caption, sha256, size, source_type, metadata, updated_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, CURRENT_TIMESTAMP)
            """,
            (
                three_d.key,
                three_d.glb_path,
                three_d.format,
                three_d.camera_pos,
                three_d.caption,
                three_d.sha256,
                three_d.size,
                three_d.source_type,
                json.dumps(three_d.metadata),
            ),
        )
        self._note_origin(cursor, "three_d", three_d.key)
        self.connection.commit()

    def get_three_d(self, key: str) -> Optional[ThreeDData]:
        """Look up a 3D figure index row by key."""
        self._ensure_connection()
        if self.connection is None:
            return None
        cursor = self.connection.cursor()
        cursor.execute("SELECT * FROM three_d WHERE key = ?", (key,))
        row = cursor.fetchone()
        if not row:
            return None
        return ThreeDData(
            key=row["key"],
            glb_path=row["glb_path"],
            format=row["format"],
            camera_pos=row["camera_pos"],
            caption=row["caption"],
            sha256=row["sha256"],
            size=row["size"],
            source_type=row["source_type"],
            metadata=json.loads(row["metadata"]),
        )

    def list_three_d(self) -> List[str]:
        """All 3D keys, sorted."""
        self._ensure_connection()
        if self.connection is None:
            return []
        cursor = self.connection.cursor()
        cursor.execute("SELECT key FROM three_d ORDER BY key")
        return [row["key"] for row in cursor.fetchall()]

    def delete_three_d(self, key: str) -> None:
        self._ensure_connection()
        if self.connection is None:
            return
        self._delete("three_d", key)

    def close(self):
        """Close database connection."""
        if self.connection:
            self.connection.close()
            self.connection = None
            self._initialized = False

    def __enter__(self):
        """Context manager entry."""
        return self

    def __exit__(self, exc_type, exc_val, exc_tb):
        """Context manager exit."""
        self.close()
