"""SQLite database schema and initialization for vCenter Reboot Manager."""

import sqlite3
from pathlib import Path
from typing import Optional


# Schema version for migrations
SCHEMA_VERSION = 2

# SQL statements for creating tables
CREATE_TABLES_SQL = """
-- Jobs table - main job tracking
CREATE TABLE IF NOT EXISTS jobs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    job_name TEXT UNIQUE NOT NULL,
    status TEXT NOT NULL DEFAULT 'pending',
    vcenter_host TEXT NOT NULL,
    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
    updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
    started_at TIMESTAMP,
    completed_at TIMESTAMP,
    error_message TEXT,
    metadata JSON
);

-- Job clusters - clusters associated with a job
CREATE TABLE IF NOT EXISTS job_clusters (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    job_id INTEGER NOT NULL,
    cluster_name TEXT NOT NULL,
    cluster_moid TEXT,
    cluster_type TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'pending',
    started_at TIMESTAMP,
    completed_at TIMESTAMP,
    error_message TEXT,
    metadata JSON,
    FOREIGN KEY (job_id) REFERENCES jobs(id) ON DELETE CASCADE
);

-- Job hosts - individual host status within clusters
CREATE TABLE IF NOT EXISTS job_hosts (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    job_cluster_id INTEGER NOT NULL,
    host_name TEXT NOT NULL,
    host_moid TEXT NOT NULL,
    sequence_order INTEGER NOT NULL,
    status TEXT NOT NULL DEFAULT 'pending',
    started_at TIMESTAMP,
    completed_at TIMESTAMP,
    error_message TEXT,
    retry_count INTEGER DEFAULT 0,
    metadata JSON,
    FOREIGN KEY (job_cluster_id) REFERENCES job_clusters(id) ON DELETE CASCADE
);

-- VM migrations - tracking for non-vSAN clusters
CREATE TABLE IF NOT EXISTS job_vm_migrations (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    job_host_id INTEGER NOT NULL,
    vm_name TEXT NOT NULL,
    vm_moid TEXT NOT NULL,
    source_host TEXT NOT NULL,
    target_host TEXT,
    migration_type TEXT NOT NULL,
    migration_reason TEXT NOT NULL DEFAULT 'evacuation',
    status TEXT NOT NULL DEFAULT 'pending',
    started_at TIMESTAMP,
    completed_at TIMESTAMP,
    error_message TEXT,
    FOREIGN KEY (job_host_id) REFERENCES job_hosts(id) ON DELETE CASCADE
);

-- Job events - audit log for all operations
CREATE TABLE IF NOT EXISTS job_events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    job_id INTEGER NOT NULL,
    event_type TEXT NOT NULL,
    entity_type TEXT,
    entity_id INTEGER,
    message TEXT NOT NULL,
    severity TEXT NOT NULL DEFAULT 'info',
    timestamp TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
    metadata JSON,
    FOREIGN KEY (job_id) REFERENCES jobs(id) ON DELETE CASCADE
);

-- Schema version tracking
CREATE TABLE IF NOT EXISTS schema_version (
    version INTEGER PRIMARY KEY,
    applied_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
);

-- Indexes for common queries
CREATE INDEX IF NOT EXISTS idx_jobs_status ON jobs(status);
CREATE INDEX IF NOT EXISTS idx_jobs_created_at ON jobs(created_at);
CREATE INDEX IF NOT EXISTS idx_job_clusters_job_id ON job_clusters(job_id);
CREATE INDEX IF NOT EXISTS idx_job_clusters_status ON job_clusters(status);
CREATE INDEX IF NOT EXISTS idx_job_hosts_cluster_id ON job_hosts(job_cluster_id);
CREATE INDEX IF NOT EXISTS idx_job_hosts_status ON job_hosts(status);
CREATE INDEX IF NOT EXISTS idx_job_hosts_sequence ON job_hosts(job_cluster_id, sequence_order);
CREATE INDEX IF NOT EXISTS idx_job_vm_migrations_host_id ON job_vm_migrations(job_host_id);
CREATE INDEX IF NOT EXISTS idx_job_events_job_id ON job_events(job_id);
CREATE INDEX IF NOT EXISTS idx_job_events_timestamp ON job_events(timestamp);
"""

# Triggers for automatic updated_at
CREATE_TRIGGERS_SQL = """
-- Trigger to update jobs.updated_at on any update
CREATE TRIGGER IF NOT EXISTS jobs_updated_at
    AFTER UPDATE ON jobs
    FOR EACH ROW
BEGIN
    UPDATE jobs SET updated_at = CURRENT_TIMESTAMP WHERE id = OLD.id;
END;
"""

# Schema migrations - keyed by target version
SCHEMA_MIGRATIONS = {
    2: """
-- Migration v1 -> v2: Add migration_reason column to job_vm_migrations
ALTER TABLE job_vm_migrations ADD COLUMN migration_reason TEXT NOT NULL DEFAULT 'evacuation';
""",
}


# Status enums as string constants
class JobStatus:
    """Valid job status values."""
    PENDING = "pending"
    IN_PROGRESS = "in_progress"
    COMPLETED = "completed"
    FAILED = "failed"
    PAUSED = "paused"
    CANCELLED = "cancelled"

    ALL = (PENDING, IN_PROGRESS, COMPLETED, FAILED, PAUSED, CANCELLED)
    INCOMPLETE = (PENDING, IN_PROGRESS, PAUSED)


class ClusterStatus:
    """Valid cluster status values."""
    PENDING = "pending"
    IN_PROGRESS = "in_progress"
    COMPLETED = "completed"
    FAILED = "failed"
    SKIPPED = "skipped"

    ALL = (PENDING, IN_PROGRESS, COMPLETED, FAILED, SKIPPED)


class HostStatus:
    """Valid host status values."""
    PENDING = "pending"
    EVACUATING_VMS = "evacuating_vms"
    SHUTTING_DOWN_VMS = "shutting_down_vms"  # Single-host cluster: shutting down VMs
    ENTERING_MAINTENANCE = "entering_maintenance"
    IN_MAINTENANCE = "in_maintenance"
    REBOOTING = "rebooting"
    WAITING_REBOOT = "waiting_reboot"
    EXITING_MAINTENANCE = "exiting_maintenance"
    VERIFYING = "verifying"
    POWERING_ON_VMS = "powering_on_vms"  # Single-host cluster: powering on VMs after reboot
    COMPLETED = "completed"
    FAILED = "failed"
    SKIPPED = "skipped"

    ALL = (
        PENDING, EVACUATING_VMS, SHUTTING_DOWN_VMS, ENTERING_MAINTENANCE,
        IN_MAINTENANCE, REBOOTING, WAITING_REBOOT, EXITING_MAINTENANCE,
        VERIFYING, POWERING_ON_VMS, COMPLETED, FAILED, SKIPPED
    )
    INCOMPLETE = (
        PENDING, EVACUATING_VMS, SHUTTING_DOWN_VMS, ENTERING_MAINTENANCE,
        IN_MAINTENANCE, REBOOTING, WAITING_REBOOT, EXITING_MAINTENANCE,
        VERIFYING, POWERING_ON_VMS
    )


class MigrationStatus:
    """Valid VM migration status values."""
    PENDING = "pending"
    IN_PROGRESS = "in_progress"
    COMPLETED = "completed"
    FAILED = "failed"

    ALL = (PENDING, IN_PROGRESS, COMPLETED, FAILED)


class MigrationType:
    """Valid migration type values."""
    VMOTION = "vmotion"
    STORAGE_VMOTION = "storage_vmotion"
    COLD_MIGRATE = "cold_migrate"

    ALL = (VMOTION, STORAGE_VMOTION, COLD_MIGRATE)


class MigrationReason:
    """VM migration reason constants."""
    EVACUATION = "evacuation"           # VM moved to allow host maintenance
    REDISTRIBUTION = "redistribution"   # VM moved to balance cluster load

    ALL = (EVACUATION, REDISTRIBUTION)


class ClusterType:
    """Valid cluster type values."""
    VSAN = "vsan"
    NON_VSAN = "non_vsan"

    ALL = (VSAN, NON_VSAN)


class EventSeverity:
    """Valid event severity values."""
    DEBUG = "debug"
    INFO = "info"
    WARNING = "warning"
    ERROR = "error"
    CRITICAL = "critical"

    ALL = (DEBUG, INFO, WARNING, ERROR, CRITICAL)


def get_connection(db_path: Path) -> sqlite3.Connection:
    """
    Get a database connection with proper settings.

    Args:
        db_path: Path to SQLite database file

    Returns:
        SQLite connection with row factory and foreign keys enabled
    """
    # Ensure parent directory exists
    db_path.parent.mkdir(parents=True, exist_ok=True)

    # check_same_thread=False allows connection to be used across threads
    # WAL mode provides safe concurrent access
    conn = sqlite3.connect(str(db_path), timeout=30.0, check_same_thread=False)
    conn.row_factory = sqlite3.Row  # Enable dict-like access
    conn.execute("PRAGMA foreign_keys = ON")  # Enable foreign key constraints
    conn.execute("PRAGMA journal_mode = WAL")  # Write-ahead logging for concurrency

    return conn


def init_db(db_path: Path) -> sqlite3.Connection:
    """
    Initialize the database schema.

    Creates all tables if they don't exist and applies any pending migrations.

    Args:
        db_path: Path to SQLite database file

    Returns:
        SQLite connection
    """
    conn = get_connection(db_path)

    # Create tables
    conn.executescript(CREATE_TABLES_SQL)
    conn.executescript(CREATE_TRIGGERS_SQL)

    # Check current schema version
    cursor = conn.execute("SELECT version FROM schema_version ORDER BY version DESC LIMIT 1")
    row = cursor.fetchone()

    if row is None:
        # New database - record current schema version
        conn.execute("INSERT INTO schema_version (version) VALUES (?)", (SCHEMA_VERSION,))
    else:
        # Existing database - apply migrations if needed
        current_version = row["version"]
        if current_version < SCHEMA_VERSION:
            _apply_migrations(conn, current_version, SCHEMA_VERSION)

    conn.commit()
    return conn


def _apply_migrations(conn: sqlite3.Connection, from_version: int, to_version: int) -> None:
    """
    Apply schema migrations from one version to another.

    Args:
        conn: Database connection
        from_version: Current schema version
        to_version: Target schema version
    """
    for version in range(from_version + 1, to_version + 1):
        if version in SCHEMA_MIGRATIONS:
            try:
                conn.executescript(SCHEMA_MIGRATIONS[version])
                conn.execute("INSERT INTO schema_version (version) VALUES (?)", (version,))
                conn.commit()
            except sqlite3.OperationalError as e:
                # Column might already exist if migration was partially applied
                if "duplicate column name" not in str(e).lower():
                    raise


def get_schema_version(conn: sqlite3.Connection) -> int:
    """Get the current schema version from the database."""
    cursor = conn.execute("SELECT version FROM schema_version ORDER BY version DESC LIMIT 1")
    row = cursor.fetchone()
    return row["version"] if row else 0
