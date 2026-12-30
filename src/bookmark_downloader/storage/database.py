"""SQLite state management for X Bookmark Downloader."""

import sqlite3
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Dict, List, Optional

SCHEMA_VERSION = 2


@dataclass
class ProcessingStats:
    total_processed: int
    total_failed: int
    total_quarantined: int
    total_media_downloaded: int
    last_run_at: Optional[str]


_SQL_SCHEMA_VERSION = """
CREATE TABLE IF NOT EXISTS schema_version (
    version INTEGER NOT NULL
);
"""

_SQL_BOOKMARKS = """
CREATE TABLE IF NOT EXISTS bookmarks (
    tweet_id TEXT PRIMARY KEY,
    author_username TEXT,
    author_id TEXT,
    post_text TEXT,
    downloaded_at TIMESTAMP,
    status TEXT CHECK(status IN ('success', 'failed', 'quarantined')),
    media_count INT DEFAULT 0,
    folder_path TEXT,
    removed_from_bookmarks BOOLEAN DEFAULT FALSE,
    last_error TEXT,
    retry_count INT DEFAULT 0,
    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
    updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
);
"""

_SQL_MEDIA_FILES = """
CREATE TABLE IF NOT EXISTS media_files (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    tweet_id TEXT NOT NULL,
    file_path TEXT NOT NULL,
    media_type TEXT CHECK(media_type IN ('photo', 'video', 'animated_gif')),
    file_size INT,
    downloaded_at TIMESTAMP,
    FOREIGN KEY (tweet_id) REFERENCES bookmarks(tweet_id)
);
"""

_SQL_QUOTED_POSTS = """
CREATE TABLE IF NOT EXISTS quoted_posts (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    parent_tweet_id TEXT NOT NULL,
    quoted_tweet_id TEXT NOT NULL,
    symlink_path TEXT,
    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
    FOREIGN KEY (parent_tweet_id) REFERENCES bookmarks(tweet_id)
);
"""

_SQL_PROCESSING_HISTORY = """
CREATE TABLE IF NOT EXISTS processing_history (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    tweet_id TEXT NOT NULL,
    action TEXT CHECK(action IN ('processed', 'skipped', 'failed', 'retried', 'quarantined')),
    timestamp TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
    details TEXT
);
"""

_SQL_APP_STATE = """
CREATE TABLE IF NOT EXISTS app_state (
    key TEXT PRIMARY KEY,
    value TEXT
);
"""


class Database:
    def __init__(self, db_path: Path) -> None:
        db_path.parent.mkdir(parents=True, exist_ok=True)
        self._conn = sqlite3.connect(str(db_path), check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        self._ensure_schema()

    def _ensure_schema(self) -> None:
        self._conn.execute(_SQL_SCHEMA_VERSION)
        cursor = self._conn.execute("SELECT version FROM schema_version")
        row = cursor.fetchone()
        current_version = row["version"] if row else 0
        if current_version < SCHEMA_VERSION:
            self._run_migrations(current_version)
        self._conn.commit()

    def _run_migrations(self, from_version: int) -> None:
        if from_version < 1:
            self._conn.execute(_SQL_BOOKMARKS)
            self._conn.execute(_SQL_MEDIA_FILES)
            self._conn.execute(_SQL_QUOTED_POSTS)
            self._conn.execute(_SQL_PROCESSING_HISTORY)
        if from_version < 2:
            self._conn.execute(_SQL_APP_STATE)
        self._conn.execute("DELETE FROM schema_version")
        self._conn.execute(
            "INSERT INTO schema_version (version) VALUES (?)", (SCHEMA_VERSION,)
        )

    def _bookmark_exists(self, tweet_id: str) -> bool:
        cursor = self._conn.execute(
            "SELECT 1 FROM bookmarks WHERE tweet_id = ?", (tweet_id,)
        )
        return cursor.fetchone() is not None

    def _get_bookmark(self, tweet_id: str) -> Optional[Dict]:
        cursor = self._conn.execute(
            "SELECT * FROM bookmarks WHERE tweet_id = ?", (tweet_id,)
        )
        row = cursor.fetchone()
        return dict(row) if row else None

    def _upsert_bookmark(self, tweet_id: str, **kwargs) -> None:
        now = datetime.utcnow().isoformat()
        kwargs["updated_at"] = now
        if not self._bookmark_exists(tweet_id):
            kwargs["tweet_id"] = tweet_id
            kwargs.setdefault("author_username", None)
            kwargs.setdefault("author_id", None)
            kwargs["created_at"] = now
            cols = ", ".join(kwargs.keys())
            placeholders = ", ".join("?" for _ in kwargs)
            self._conn.execute(
                f"INSERT INTO bookmarks ({cols}) VALUES ({placeholders})",
                list(kwargs.values()),
            )
        else:
            # Never overwrite identity fields on update
            for field in ("tweet_id", "author_username", "author_id", "created_at"):
                kwargs.pop(field, None)
            setters = ", ".join(f"{k} = ?" for k in kwargs)
            self._conn.execute(
                f"UPDATE bookmarks SET {setters} WHERE tweet_id = ?",
                list(kwargs.values()) + [tweet_id],
            )
        self._conn.commit()

    def _log_history(
        self, tweet_id: str, action: str, details: Optional[str] = None
    ) -> None:
        self._conn.execute(
            "INSERT INTO processing_history (tweet_id, action, details) VALUES (?, ?, ?)",
            (tweet_id, action, details),
        )
        self._conn.commit()

    def close(self) -> None:
        self._conn.close()


class StateManager:
    def __init__(self, config) -> None:
        self._db = Database(config.get_database_path())

    def close(self) -> None:
        self._db.close()

    def is_already_processed(self, tweet_id: str) -> bool:
        bookmark = self._db._get_bookmark(tweet_id)
        return bookmark is not None and bookmark["status"] == "success"

    def is_known(self, tweet_id: str) -> bool:
        """True once a post was handled, whether it was saved or quarantined."""
        return self._db._bookmark_exists(tweet_id)

    def get_saved(self, tweet_id: str) -> Optional[Dict]:
        """The record of a successfully saved post, or None."""
        row = self._db._get_bookmark(tweet_id)
        return row if row and row["status"] == "success" else None

    def mark_removed(self, tweet_id: str) -> None:
        self._db._upsert_bookmark(tweet_id, removed_from_bookmarks=True)

    def get_app_state(self, key: str) -> Optional[str]:
        row = self._db._conn.execute(
            "SELECT value FROM app_state WHERE key = ?", (key,)
        ).fetchone()
        return row["value"] if row else None

    def set_app_state(self, key: str, value: str) -> None:
        self._db._conn.execute(
            "INSERT OR REPLACE INTO app_state (key, value) VALUES (?, ?)", (key, value)
        )
        self._db._conn.commit()

    def mark_processed(
        self,
        tweet_id: str,
        status: str,
        file_paths: List[str],
        media_count: int = 0,
        author_username: Optional[str] = None,
        author_id: Optional[str] = None,
    ) -> None:
        now = datetime.utcnow().isoformat()
        kwargs: Dict[str, Any] = {
            "status": status,
            "media_count": media_count,
            "folder_path": str(file_paths[0]) if file_paths else None,
            "downloaded_at": now,
        }
        if author_username is not None:
            kwargs["author_username"] = author_username
        if author_id is not None:
            kwargs["author_id"] = author_id
        self._db._upsert_bookmark(tweet_id, **kwargs)
        self._db._log_history(tweet_id, "processed", f"media_count={media_count}")

    def record_media_file(
        self,
        tweet_id: str,
        file_path: str,
        media_type: str,
        file_size: int = 0,
    ) -> None:
        now = datetime.utcnow().isoformat()
        self._db._conn.execute(
            """INSERT INTO media_files
                   (tweet_id, file_path, media_type, file_size, downloaded_at)
               VALUES (?, ?, ?, ?, ?)""",
            (tweet_id, file_path, media_type, file_size, now),
        )
        self._db._conn.commit()

    def mark_failed(
        self, tweet_id: str, error: str, retry_count: int = 0
    ) -> None:
        self._db._upsert_bookmark(
            tweet_id,
            status="failed",
            last_error=error,
            retry_count=retry_count,
        )
        self._db._log_history(tweet_id, "failed", error)

    def mark_quarantined(
        self,
        tweet_id: str,
        error: str,
        retry_count: int = 0,
    ) -> None:
        self._db._upsert_bookmark(
            tweet_id,
            status="quarantined",
            last_error=error,
            retry_count=retry_count,
        )
        self._db._log_history(tweet_id, "quarantined", error)

    def get_quarantined_bookmarks(
        self, limit: int = 100, max_retries: Optional[int] = None
    ) -> List[Dict]:
        cursor = self._db._conn.execute(
            """SELECT * FROM bookmarks
               WHERE status = 'quarantined' AND (? IS NULL OR retry_count < ?)
               ORDER BY updated_at ASC
               LIMIT ?""",
            (max_retries, max_retries, limit),
        )
        return [dict(row) for row in cursor.fetchall()]

    def update_status(
        self,
        tweet_id: str,
        status: str,
        error: Optional[str] = None,
    ) -> None:
        kwargs: Dict = {"status": status}
        if error is not None:
            kwargs["last_error"] = error
        self._db._upsert_bookmark(tweet_id, **kwargs)

    def get_failed_bookmarks(self, limit: int = 100) -> List[Dict]:
        cursor = self._db._conn.execute(
            """SELECT * FROM bookmarks
               WHERE status = 'failed'
               ORDER BY updated_at DESC
               LIMIT ?""",
            (limit,),
        )
        return [dict(row) for row in cursor.fetchall()]

    def get_processing_stats(self) -> ProcessingStats:
        cursor = self._db._conn.execute(
            """SELECT
                   SUM(CASE WHEN status = 'success'     THEN 1 ELSE 0 END) AS total_processed,
                   SUM(CASE WHEN status = 'failed'      THEN 1 ELSE 0 END) AS total_failed,
                   SUM(CASE WHEN status = 'quarantined' THEN 1 ELSE 0 END) AS total_quarantined,
                   MAX(downloaded_at)                                       AS last_run_at
               FROM bookmarks"""
        )
        row = cursor.fetchone()
        media_cursor = self._db._conn.execute(
            "SELECT COUNT(*) AS cnt FROM media_files"
        )
        media_row = media_cursor.fetchone()
        return ProcessingStats(
            total_processed=row["total_processed"] or 0,
            total_failed=row["total_failed"] or 0,
            total_quarantined=row["total_quarantined"] or 0,
            total_media_downloaded=media_row["cnt"],
            last_run_at=row["last_run_at"],
        )

    def clear_old_entries(self, days: int = 90) -> int:
        cutoff = (datetime.utcnow() - timedelta(days=days)).isoformat()
        cursor = self._db._conn.execute(
            "DELETE FROM bookmarks WHERE updated_at < ? AND status = 'success'",
            (cutoff,),
        )
        self._db._conn.commit()
        return cursor.rowcount
