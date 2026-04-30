"""
database.py
DatabaseManager: criação do banco SQLite, registro de metadados,
controle de duplicatas e persistência de estado para retomada.
"""

import sqlite3
import logging
from pathlib import Path
from datetime import datetime
from typing import Optional


class DatabaseManager:
    def __init__(self, db_path: str = "./data/library.db"):
        Path(db_path).parent.mkdir(parents=True, exist_ok=True)
        self.db_path = db_path
        self.logger = logging.getLogger("scraper")
        self._init_db()

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self.db_path)
        conn.row_factory = sqlite3.Row
        return conn

    def _init_db(self) -> None:
        with self._connect() as conn:
            conn.executescript("""
                CREATE TABLE IF NOT EXISTS files (
                    id          INTEGER PRIMARY KEY AUTOINCREMENT,
                    md5         TEXT UNIQUE,
                    title       TEXT,
                    author      TEXT,
                    year        TEXT,
                    publisher   TEXT,
                    language    TEXT,
                    extension   TEXT,
                    filesize    TEXT,
                    source_url  TEXT,
                    final_url   TEXT,
                    local_path  TEXT,
                    status      TEXT,
                    created_at  TEXT,
                    updated_at  TEXT
                );

                CREATE TABLE IF NOT EXISTS logs (
                    id          INTEGER PRIMARY KEY AUTOINCREMENT,
                    timestamp   TEXT,
                    level       TEXT,
                    step        TEXT,
                    url         TEXT,
                    message     TEXT
                );
            """)
        self.logger.debug("[DB] Banco inicializado: %s", self.db_path)

    # ------------------------------------------------------------------
    # Controle de duplicatas
    # ------------------------------------------------------------------

    def exists(self, md5: str) -> bool:
        with self._connect() as conn:
            row = conn.execute(
                "SELECT status FROM files WHERE md5 = ?", (md5,)
            ).fetchone()
        return row is not None

    def is_downloaded(self, md5: str) -> bool:
        with self._connect() as conn:
            row = conn.execute(
                "SELECT status FROM files WHERE md5 = ? AND status = 'downloaded'",
                (md5,)
            ).fetchone()
        return row is not None

    # ------------------------------------------------------------------
    # Upsert de registro
    # ------------------------------------------------------------------

    def upsert(self, record: dict) -> None:
        now = datetime.utcnow().isoformat()
        md5 = record.get("md5", "")

        with self._connect() as conn:
            existing = conn.execute(
                "SELECT id FROM files WHERE md5 = ?", (md5,)
            ).fetchone()

            if existing:
                conn.execute("""
                    UPDATE files SET
                        title      = COALESCE(:title, title),
                        author     = COALESCE(:author, author),
                        year       = COALESCE(:year, year),
                        publisher  = COALESCE(:publisher, publisher),
                        language   = COALESCE(:language, language),
                        extension  = COALESCE(:extension, extension),
                        filesize   = COALESCE(:filesize, filesize),
                        source_url = COALESCE(:source_url, source_url),
                        final_url  = COALESCE(:final_url, final_url),
                        local_path = COALESCE(:local_path, local_path),
                        status     = :status,
                        updated_at = :updated_at
                    WHERE md5 = :md5
                """, {**record, "updated_at": now})
            else:
                conn.execute("""
                    INSERT INTO files (
                        md5, title, author, year, publisher, language,
                        extension, filesize, source_url, final_url,
                        local_path, status, created_at, updated_at
                    ) VALUES (
                        :md5, :title, :author, :year, :publisher, :language,
                        :extension, :filesize, :source_url, :final_url,
                        :local_path, :status, :created_at, :updated_at
                    )
                """, {**record, "created_at": now, "updated_at": now})

    # ------------------------------------------------------------------
    # Retomada de execução interrompida
    # ------------------------------------------------------------------

    def get_pending(self) -> list[dict]:
        """Retorna registros ainda não concluídos (para retomada)."""
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT * FROM files WHERE status != 'downloaded'"
            ).fetchall()
        return [dict(r) for r in rows]

    def set_status(self, md5: str, status: str, **kwargs) -> None:
        now = datetime.utcnow().isoformat()
        updates = {"status": status, "updated_at": now, "md5": md5}
        updates.update(kwargs)

        fields = ", ".join(
            f"{k} = :{k}" for k in updates if k not in ("md5", "updated_at")
        )
        query = f"UPDATE files SET {fields}, updated_at = :updated_at WHERE md5 = :md5"
        with self._connect() as conn:
            conn.execute(query, updates)

    # ------------------------------------------------------------------
    # Log estruturado no banco
    # ------------------------------------------------------------------

    def log_event(self, level: str, step: str, message: str, url: str = "") -> None:
        now = datetime.utcnow().isoformat()
        with self._connect() as conn:
            conn.execute(
                "INSERT INTO logs (timestamp, level, step, url, message) VALUES (?,?,?,?,?)",
                (now, level, step, url, message)
            )

    # ------------------------------------------------------------------
    # Exportação para pandas (utilitário)
    # ------------------------------------------------------------------

    def to_dataframe(self):
        import pandas as pd
        with self._connect() as conn:
            return pd.read_sql_query("SELECT * FROM files", conn)
