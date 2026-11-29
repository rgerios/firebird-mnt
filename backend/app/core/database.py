import json
import os
import re
import sqlite3
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional

try:
    import psycopg
    from psycopg.rows import dict_row
except ImportError:
    psycopg = None  # type: ignore
    dict_row = None  # type: ignore

from app.core.security import hash_password

BASE_DIR = Path(__file__).resolve().parent.parent.parent
DATA_DIR = BASE_DIR / "data"
LOGS_DIR = DATA_DIR / "logs"
DB_PATH = DATA_DIR / "inframgnt.db"
DATABASE_URL = os.environ.get("DATABASE_URL", "").strip()
IS_POSTGRES = DATABASE_URL.startswith("postgresql")


class _PgCursorWrapper:
    """Thin wrapper around psycopg cursor providing sqlite3-compatible `?` placeholders and `lastrowid`."""

    def __init__(self, cur: Any) -> None:
        self._cur = cur
        self.lastrowid: Optional[int] = None

    def execute(self, sql: str, params: Any = None) -> "_PgCursorWrapper":
        pg_sql = sql.replace("?", "%s")
        is_insert = bool(re.match(r"^\s*INSERT\s+INTO\s+", pg_sql, re.IGNORECASE))
        has_returning = "RETURNING" in pg_sql.upper()
        if is_insert and not has_returning:
            pg_sql = pg_sql.rstrip().rstrip(";") + " RETURNING id"

        if params is not None:
            self._cur.execute(pg_sql, params)
        else:
            self._cur.execute(pg_sql)

        if is_insert and not has_returning:
            row = self._cur.fetchone()
            self.lastrowid = row["id"] if row and "id" in row else None
        return self

    def fetchone(self) -> Any:
        return self._cur.fetchone()

    def fetchall(self) -> Any:
        return self._cur.fetchall()


class _PgConnWrapper:
    def __init__(self, conn: Any) -> None:
        self._conn = conn

    def cursor(self) -> _PgCursorWrapper:
        return _PgCursorWrapper(self._conn.cursor())

    def commit(self) -> None:
        self._conn.commit()

    def rollback(self) -> None:
        self._conn.rollback()

    def close(self) -> None:
        self._conn.close()


def ensure_dirs() -> None:
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    LOGS_DIR.mkdir(parents=True, exist_ok=True)


@contextmanager
def get_db():
    ensure_dirs()
    if IS_POSTGRES:
        if psycopg is None:
            raise RuntimeError("psycopg[binary] não instalado para conexão PostgreSQL.")
        conn: Any = _PgConnWrapper(psycopg.connect(DATABASE_URL, row_factory=dict_row))
    else:
        conn = sqlite3.connect(str(DB_PATH), check_same_thread=False)
        conn.row_factory = sqlite3.Row
    try:
        yield conn
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def now_iso() -> str:
    return datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds")


def init_db() -> None:
    ensure_dirs()
    with get_db() as conn:
        cursor = conn.cursor()
        pk = "SERIAL PRIMARY KEY" if IS_POSTGRES else "INTEGER PRIMARY KEY AUTOINCREMENT"

        # Users table for Authentication & Access Control
        cursor.execute(
            f"""
            CREATE TABLE IF NOT EXISTS users (
                id {pk},
                username TEXT NOT NULL UNIQUE,
                full_name TEXT NOT NULL,
                role TEXT NOT NULL DEFAULT 'admin',
                password_hash TEXT NOT NULL,
                is_active INTEGER NOT NULL DEFAULT 1,
                last_login_at TEXT DEFAULT NULL,
                created_at TEXT NOT NULL
            )
            """
        )

        cursor.execute(
            f"""
            CREATE TABLE IF NOT EXISTS hosts (
                id {pk},
                name TEXT NOT NULL,
                role TEXT NOT NULL DEFAULT 'production',
                hostname TEXT NOT NULL,
                port INTEGER NOT NULL DEFAULT 22,
                username TEXT NOT NULL DEFAULT 'root',
                auth_type TEXT NOT NULL DEFAULT 'key',
                secret TEXT DEFAULT '',
                fb_user TEXT NOT NULL DEFAULT 'SYSDBA',
                fb_password TEXT NOT NULL DEFAULT 'masterkey',
                default_db_path TEXT NOT NULL DEFAULT '/dados/producao.fdb',
                default_backup_dir TEXT NOT NULL DEFAULT '/backups',
                is_simulated INTEGER NOT NULL DEFAULT 1,
                last_status TEXT NOT NULL DEFAULT 'unknown',
                last_latency_ms REAL DEFAULT NULL,
                firebird_service_status TEXT NOT NULL DEFAULT 'unknown',
                firebird_version TEXT DEFAULT 'Firebird 3.0',
                last_checked_at TEXT DEFAULT NULL,
                created_at TEXT NOT NULL
            )
            """
        )

        cursor.execute(
            f"""
            CREATE TABLE IF NOT EXISTS executions (
                id {pk},
                job_type TEXT NOT NULL,
                job_title TEXT NOT NULL,
                source_host_id INTEGER,
                target_host_id INTEGER,
                source_host_name TEXT,
                target_host_name TEXT,
                parameters_json TEXT NOT NULL DEFAULT '{{}}',
                command_preview TEXT DEFAULT '',
                status TEXT NOT NULL DEFAULT 'running',
                started_at TEXT NOT NULL,
                finished_at TEXT DEFAULT NULL,
                duration_seconds REAL DEFAULT NULL,
                log_file_path TEXT DEFAULT NULL,
                summary TEXT DEFAULT '',
                artifact_file TEXT DEFAULT ''
            )
            """
        )

        if IS_POSTGRES:
            cursor.execute("ALTER TABLE executions ADD COLUMN IF NOT EXISTS artifact_file TEXT DEFAULT ''")
        else:
            cursor.execute("PRAGMA table_info(executions)")
            existing_cols = {row["name"] for row in cursor.fetchall()}
            if "artifact_file" not in existing_cols:
                cursor.execute("ALTER TABLE executions ADD COLUMN artifact_file TEXT DEFAULT ''")

        cursor.execute(
            f"""
            CREATE TABLE IF NOT EXISTS schedules (
                id {pk},
                name TEXT NOT NULL,
                cron_expr TEXT NOT NULL DEFAULT '0 22 * * *',
                prod_host_id INTEGER NOT NULL,
                test_host_id INTEGER NOT NULL,
                compression TEXT NOT NULL DEFAULT 'zstd',
                compression_location TEXT NOT NULL DEFAULT 'source',
                no_gc INTEGER NOT NULL DEFAULT 1,
                run_restore INTEGER NOT NULL DEFAULT 1,
                run_gfix INTEGER NOT NULL DEFAULT 1,
                retention_days INTEGER NOT NULL DEFAULT 7,
                webhook_url TEXT DEFAULT '',
                enabled INTEGER NOT NULL DEFAULT 1,
                last_run_at TEXT DEFAULT NULL,
                created_at TEXT NOT NULL
            )
            """
        )

        if IS_POSTGRES:
            cursor.execute("ALTER TABLE schedules ADD COLUMN IF NOT EXISTS compression_location TEXT NOT NULL DEFAULT 'source'")
            cursor.execute("ALTER TABLE schedules ADD COLUMN IF NOT EXISTS run_restore INTEGER NOT NULL DEFAULT 1")
        else:
            cursor.execute("PRAGMA table_info(schedules)")
            sched_cols = {row["name"] for row in cursor.fetchall()}
            if "compression_location" not in sched_cols:
                cursor.execute("ALTER TABLE schedules ADD COLUMN compression_location TEXT NOT NULL DEFAULT 'source'")
            if "run_restore" not in sched_cols:
                cursor.execute("ALTER TABLE schedules ADD COLUMN run_restore INTEGER NOT NULL DEFAULT 1")

        # Time-series telemetry history table for Temporal Charts (TV NOC Wallboard)
        cursor.execute(
            f"""
            CREATE TABLE IF NOT EXISTS telemetry_samples (
                id {pk},
                host_id INTEGER NOT NULL,
                sampled_at TEXT NOT NULL,
                time_label TEXT NOT NULL,
                firebird_rss_mb REAL NOT NULL,
                cpu_load_pct REAL NOT NULL,
                active_connections INTEGER NOT NULL,
                disk_io_mbps REAL NOT NULL,
                transaction_gap INTEGER NOT NULL,
                sweep_gap INTEGER NOT NULL,
                latency_ms REAL NOT NULL
            )
            """
        )

        # Daily 24h Database Intelligence Reports table (HTML + Structured Metrics)
        cursor.execute(
            f"""
            CREATE TABLE IF NOT EXISTS daily_reports (
                id {pk},
                host_id INTEGER NOT NULL,
                host_name TEXT NOT NULL,
                report_date TEXT NOT NULL,
                period_label TEXT NOT NULL,
                firebird_version TEXT NOT NULL,
                records_added_24h INTEGER NOT NULL,
                records_removed_24h INTEGER NOT NULL,
                net_growth_24h INTEGER NOT NULL,
                size_delta_mb_24h REAL NOT NULL,
                top_growing_table TEXT NOT NULL,
                top_growing_count INTEGER NOT NULL,
                summary_json TEXT NOT NULL,
                html_file_path TEXT NOT NULL,
                created_at TEXT NOT NULL
            )
            """
        )

        # Table Snapshots table for tracking exact record counts and computing real daily deltas
        cursor.execute(
            """
            CREATE TABLE IF NOT EXISTS table_snapshots (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                host_id INTEGER NOT NULL,
                table_name TEXT NOT NULL,
                record_count INTEGER NOT NULL,
                source TEXT NOT NULL DEFAULT 'mon_tables',
                sampled_at TEXT NOT NULL
            )
            """
        )
        cursor.execute(
            "CREATE INDEX IF NOT EXISTS idx_tbl_snapshots ON table_snapshots(host_id, table_name, sampled_at)"
        )

        # Seed default Admin User if empty
        cursor.execute("SELECT COUNT(*) as count FROM users")
        u_row = cursor.fetchone()
        if u_row and u_row["count"] == 0:
            default_admin_user = os.environ.get("INFRAMGNT_ADMIN_USER", "admin")
            default_admin_pass = os.environ.get("INFRAMGNT_ADMIN_PASSWORD", "Venosan@2026")
            ts = now_iso()
            cursor.execute(
                """
                INSERT INTO users (username, full_name, role, password_hash, is_active, created_at)
                VALUES (?, ?, 'admin', ?, 1, ?)
                """,
                (
                    default_admin_user,
                    "Administrador Firebird Command Center",
                    hash_password(default_admin_pass),
                    ts,
                ),
            )

        # Always ensure the read-only TV Wallboard user `firebird-ro` exists
        cursor.execute("SELECT id FROM users WHERE username = 'firebird-ro'")
        if not cursor.fetchone():
            ro_pass = os.environ.get("INFRAMGNT_RO_PASSWORD", "VenosanRO@2026")
            ts = now_iso()
            cursor.execute(
                """
                INSERT INTO users (username, full_name, role, password_hash, is_active, created_at)
                VALUES ('firebird-ro', 'Painel TV NOC (Somente Leitura)', 'readonly', ?, 1, ?)
                """,
                (hash_password(ro_pass), ts),
            )

        # Clean up any legacy simulated hosts and fake demo reports on startup
        cursor.execute("SELECT id FROM hosts WHERE is_simulated = 1")
        sim_ids = [r["id"] for r in cursor.fetchall()]
        if sim_ids:
            placeholders = ",".join("?" for _ in sim_ids)
            cursor.execute(f"DELETE FROM telemetry_samples WHERE host_id IN ({placeholders})", sim_ids)
            cursor.execute(f"DELETE FROM table_snapshots WHERE host_id IN ({placeholders})", sim_ids)
            cursor.execute(f"DELETE FROM daily_reports WHERE host_id IN ({placeholders})", sim_ids)
            cursor.execute(
                f"DELETE FROM schedules WHERE prod_host_id IN ({placeholders}) OR test_host_id IN ({placeholders})",
                sim_ids + sim_ids,
            )
            cursor.execute(f"DELETE FROM hosts WHERE id IN ({placeholders})", sim_ids)
        cursor.execute("DELETE FROM daily_reports WHERE summary_json LIKE '%MOVIMENTO_ESTOQUE%'")


def dict_from_row(row: Optional[sqlite3.Row]) -> Optional[Dict[str, Any]]:
    if row is None:
        return None
    d = dict(row)
    for bool_col in ("is_simulated", "no_gc", "run_restore", "run_gfix", "enabled", "is_active"):
        if bool_col in d:
            d[bool_col] = bool(d[bool_col])
    return d
