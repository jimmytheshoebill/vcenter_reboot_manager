"""State management for vCenter Reboot Manager jobs."""

import json
import sqlite3
from datetime import datetime
from pathlib import Path
from typing import Any, Optional

from .models import (
    ClusterStatus,
    ClusterType,
    EventSeverity,
    HostStatus,
    JobStatus,
    MigrationReason,
    MigrationStatus,
    MigrationType,
    get_connection,
    init_db,
)


class StateManager:
    """
    Manages job state in SQLite database.

    Provides methods for creating, updating, and querying job state,
    with support for resuming interrupted jobs.
    """

    def __init__(self, db_path: Path):
        """
        Initialize state manager.

        Args:
            db_path: Path to SQLite database file
        """
        self.db_path = db_path
        self._conn: Optional[sqlite3.Connection] = None

    @property
    def conn(self) -> sqlite3.Connection:
        """Get database connection, initializing if needed."""
        if self._conn is None:
            self._conn = init_db(self.db_path)
        return self._conn

    def close(self) -> None:
        """Close database connection."""
        if self._conn:
            self._conn.close()
            self._conn = None

    # ==================== Job Operations ====================

    def create_job(
        self,
        job_name: str,
        vcenter_host: str,
        metadata: Optional[dict] = None,
    ) -> int:
        """
        Create a new job record.

        Args:
            job_name: Unique name for the job
            vcenter_host: vCenter server hostname
            metadata: Optional metadata dictionary

        Returns:
            Job ID
        """
        cursor = self.conn.execute(
            """
            INSERT INTO jobs (job_name, vcenter_host, status, metadata)
            VALUES (?, ?, ?, ?)
            """,
            (job_name, vcenter_host, JobStatus.PENDING, json.dumps(metadata) if metadata else None),
        )
        self.conn.commit()
        return cursor.lastrowid

    def get_job(self, job_name: Optional[str] = None, job_id: Optional[int] = None) -> Optional[dict]:
        """
        Get a job by name or ID.

        Args:
            job_name: Job name to look up
            job_id: Job ID to look up

        Returns:
            Job record as dictionary or None if not found
        """
        if job_id:
            cursor = self.conn.execute("SELECT * FROM jobs WHERE id = ?", (job_id,))
        elif job_name:
            cursor = self.conn.execute("SELECT * FROM jobs WHERE job_name = ?", (job_name,))
        else:
            return None

        row = cursor.fetchone()
        if row:
            return self._row_to_dict(row)
        return None

    def get_latest_incomplete_job(self) -> Optional[dict]:
        """
        Get the most recent incomplete job.

        Returns:
            Job record or None if no incomplete jobs exist
        """
        cursor = self.conn.execute(
            """
            SELECT * FROM jobs
            WHERE status IN (?, ?, ?)
            ORDER BY created_at DESC
            LIMIT 1
            """,
            JobStatus.INCOMPLETE,
        )
        row = cursor.fetchone()
        if row:
            return self._row_to_dict(row)
        return None

    def list_jobs(
        self,
        status: Optional[str] = None,
        limit: int = 50,
        offset: int = 0,
    ) -> list[dict]:
        """
        List jobs with optional status filter.

        Args:
            status: Filter by job status
            limit: Maximum number of jobs to return
            offset: Number of jobs to skip

        Returns:
            List of job records
        """
        if status:
            cursor = self.conn.execute(
                """
                SELECT * FROM jobs
                WHERE status = ?
                ORDER BY created_at DESC
                LIMIT ? OFFSET ?
                """,
                (status, limit, offset),
            )
        else:
            cursor = self.conn.execute(
                """
                SELECT * FROM jobs
                ORDER BY created_at DESC
                LIMIT ? OFFSET ?
                """,
                (limit, offset),
            )

        return [self._row_to_dict(row) for row in cursor.fetchall()]

    def update_job_status(
        self,
        job_id: int,
        status: str,
        error_message: Optional[str] = None,
    ) -> None:
        """Update job status."""
        now = datetime.utcnow().isoformat()

        if status == JobStatus.IN_PROGRESS:
            self.conn.execute(
                "UPDATE jobs SET status = ?, started_at = ? WHERE id = ?",
                (status, now, job_id),
            )
        elif status in (JobStatus.COMPLETED, JobStatus.FAILED, JobStatus.CANCELLED):
            self.conn.execute(
                "UPDATE jobs SET status = ?, completed_at = ?, error_message = ? WHERE id = ?",
                (status, now, error_message, job_id),
            )
        else:
            self.conn.execute(
                "UPDATE jobs SET status = ?, error_message = ? WHERE id = ?",
                (status, error_message, job_id),
            )
        self.conn.commit()

    def update_job_metadata(self, job_id: int, metadata: dict) -> None:
        """Update job metadata (merges with existing)."""
        existing = self.get_job(job_id=job_id)
        if existing:
            current_meta = existing.get("metadata") or {}
            current_meta.update(metadata)
            self.conn.execute(
                "UPDATE jobs SET metadata = ? WHERE id = ?",
                (json.dumps(current_meta), job_id),
            )
            self.conn.commit()

    # ==================== Cluster Operations ====================

    def add_cluster(
        self,
        job_id: int,
        cluster_name: str,
        cluster_type: str,
        cluster_moid: Optional[str] = None,
        metadata: Optional[dict] = None,
    ) -> int:
        """
        Add a cluster to a job.

        Args:
            job_id: Parent job ID
            cluster_name: Cluster name
            cluster_type: 'vsan' or 'non_vsan'
            cluster_moid: vSphere Managed Object ID
            metadata: Optional metadata

        Returns:
            Cluster record ID
        """
        cursor = self.conn.execute(
            """
            INSERT INTO job_clusters (job_id, cluster_name, cluster_moid, cluster_type, status, metadata)
            VALUES (?, ?, ?, ?, ?, ?)
            """,
            (
                job_id,
                cluster_name,
                cluster_moid,
                cluster_type,
                ClusterStatus.PENDING,
                json.dumps(metadata) if metadata else None,
            ),
        )
        self.conn.commit()
        return cursor.lastrowid

    def get_clusters_for_job(self, job_id: int) -> list[dict]:
        """Get all clusters for a job."""
        cursor = self.conn.execute(
            "SELECT * FROM job_clusters WHERE job_id = ? ORDER BY id",
            (job_id,),
        )
        return [self._row_to_dict(row) for row in cursor.fetchall()]

    def get_cluster(self, cluster_id: int) -> Optional[dict]:
        """Get a cluster by ID."""
        cursor = self.conn.execute("SELECT * FROM job_clusters WHERE id = ?", (cluster_id,))
        row = cursor.fetchone()
        return self._row_to_dict(row) if row else None

    def update_cluster_status(
        self,
        cluster_id: int,
        status: str,
        error_message: Optional[str] = None,
    ) -> None:
        """Update cluster status."""
        now = datetime.utcnow().isoformat()

        if status == ClusterStatus.IN_PROGRESS:
            self.conn.execute(
                "UPDATE job_clusters SET status = ?, started_at = ? WHERE id = ?",
                (status, now, cluster_id),
            )
        elif status in (ClusterStatus.COMPLETED, ClusterStatus.FAILED):
            self.conn.execute(
                "UPDATE job_clusters SET status = ?, completed_at = ?, error_message = ? WHERE id = ?",
                (status, now, error_message, cluster_id),
            )
        else:
            self.conn.execute(
                "UPDATE job_clusters SET status = ?, error_message = ? WHERE id = ?",
                (status, error_message, cluster_id),
            )
        self.conn.commit()

    # ==================== Host Operations ====================

    def add_host(
        self,
        cluster_id: int,
        host_name: str,
        host_moid: str,
        sequence_order: int,
        metadata: Optional[dict] = None,
    ) -> int:
        """
        Add a host to a cluster.

        Args:
            cluster_id: Parent cluster ID
            host_name: ESXi hostname
            host_moid: vSphere Managed Object ID
            sequence_order: Order in reboot sequence
            metadata: Optional metadata

        Returns:
            Host record ID
        """
        cursor = self.conn.execute(
            """
            INSERT INTO job_hosts (job_cluster_id, host_name, host_moid, sequence_order, status, metadata)
            VALUES (?, ?, ?, ?, ?, ?)
            """,
            (
                cluster_id,
                host_name,
                host_moid,
                sequence_order,
                HostStatus.PENDING,
                json.dumps(metadata) if metadata else None,
            ),
        )
        self.conn.commit()
        return cursor.lastrowid

    def get_hosts_for_cluster(self, cluster_id: int) -> list[dict]:
        """Get all hosts for a cluster, ordered by sequence."""
        cursor = self.conn.execute(
            "SELECT * FROM job_hosts WHERE job_cluster_id = ? ORDER BY sequence_order",
            (cluster_id,),
        )
        return [self._row_to_dict(row) for row in cursor.fetchall()]

    def get_host(self, host_id: int) -> Optional[dict]:
        """Get a host by ID."""
        cursor = self.conn.execute("SELECT * FROM job_hosts WHERE id = ?", (host_id,))
        row = cursor.fetchone()
        return self._row_to_dict(row) if row else None

    def get_next_pending_host(self, cluster_id: int) -> Optional[dict]:
        """Get the next host to process in a cluster."""
        cursor = self.conn.execute(
            """
            SELECT * FROM job_hosts
            WHERE job_cluster_id = ? AND status IN (?, ?, ?, ?, ?, ?, ?, ?)
            ORDER BY sequence_order
            LIMIT 1
            """,
            (cluster_id, *HostStatus.INCOMPLETE),
        )
        row = cursor.fetchone()
        return self._row_to_dict(row) if row else None

    def update_host_status(
        self,
        host_id: int,
        status: str,
        error_message: Optional[str] = None,
    ) -> None:
        """Update host status."""
        now = datetime.utcnow().isoformat()

        if status == HostStatus.EVACUATING_VMS:
            self.conn.execute(
                "UPDATE job_hosts SET status = ?, started_at = ? WHERE id = ?",
                (status, now, host_id),
            )
        elif status in (HostStatus.COMPLETED, HostStatus.FAILED):
            self.conn.execute(
                "UPDATE job_hosts SET status = ?, completed_at = ?, error_message = ? WHERE id = ?",
                (status, now, error_message, host_id),
            )
        else:
            self.conn.execute(
                "UPDATE job_hosts SET status = ?, error_message = ? WHERE id = ?",
                (status, error_message, host_id),
            )
        self.conn.commit()

    def increment_host_retry(self, host_id: int) -> int:
        """Increment host retry count and return new value."""
        self.conn.execute(
            "UPDATE job_hosts SET retry_count = retry_count + 1 WHERE id = ?",
            (host_id,),
        )
        self.conn.commit()

        cursor = self.conn.execute("SELECT retry_count FROM job_hosts WHERE id = ?", (host_id,))
        row = cursor.fetchone()
        return row["retry_count"] if row else 0

    def update_host_metadata(self, host_id: int, metadata: dict) -> None:
        """Update host metadata (merges with existing)."""
        existing = self.get_host(host_id)
        if existing:
            current_meta = existing.get("metadata") or {}
            current_meta.update(metadata)
            self.conn.execute(
                "UPDATE job_hosts SET metadata = ? WHERE id = ?",
                (json.dumps(current_meta), host_id),
            )
            self.conn.commit()

    # ==================== VM Migration Operations ====================

    def add_vm_migration(
        self,
        host_id: int,
        vm_name: str,
        vm_moid: str,
        source_host: str,
        migration_type: str,
        target_host: Optional[str] = None,
        migration_reason: str = MigrationReason.EVACUATION,
    ) -> int:
        """
        Add a VM migration record.

        Args:
            host_id: Parent host ID
            vm_name: VM name
            vm_moid: vSphere Managed Object ID
            source_host: Source ESXi host
            migration_type: Type of migration
            target_host: Target ESXi host
            migration_reason: Reason for migration (evacuation or redistribution)

        Returns:
            Migration record ID
        """
        cursor = self.conn.execute(
            """
            INSERT INTO job_vm_migrations
            (job_host_id, vm_name, vm_moid, source_host, target_host, migration_type, migration_reason, status)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (host_id, vm_name, vm_moid, source_host, target_host, migration_type, migration_reason, MigrationStatus.PENDING),
        )
        self.conn.commit()
        return cursor.lastrowid

    def get_migrations_for_host(self, host_id: int) -> list[dict]:
        """Get all VM migrations for a host."""
        cursor = self.conn.execute(
            "SELECT * FROM job_vm_migrations WHERE job_host_id = ? ORDER BY id",
            (host_id,),
        )
        return [self._row_to_dict(row) for row in cursor.fetchall()]

    def update_migration_status(
        self,
        migration_id: int,
        status: str,
        target_host: Optional[str] = None,
        error_message: Optional[str] = None,
    ) -> None:
        """Update VM migration status."""
        now = datetime.utcnow().isoformat()

        if status == MigrationStatus.IN_PROGRESS:
            self.conn.execute(
                "UPDATE job_vm_migrations SET status = ?, target_host = ?, started_at = ? WHERE id = ?",
                (status, target_host, now, migration_id),
            )
        elif status in (MigrationStatus.COMPLETED, MigrationStatus.FAILED):
            self.conn.execute(
                """
                UPDATE job_vm_migrations
                SET status = ?, target_host = ?, completed_at = ?, error_message = ?
                WHERE id = ?
                """,
                (status, target_host, now, error_message, migration_id),
            )
        else:
            self.conn.execute(
                "UPDATE job_vm_migrations SET status = ?, error_message = ? WHERE id = ?",
                (status, error_message, migration_id),
            )
        self.conn.commit()

    # ==================== Event Operations ====================

    def add_event(
        self,
        job_id: int,
        event_type: str,
        message: str,
        severity: str = EventSeverity.INFO,
        entity_type: Optional[str] = None,
        entity_id: Optional[int] = None,
        metadata: Optional[dict] = None,
    ) -> int:
        """
        Add an event to the audit log.

        Args:
            job_id: Parent job ID
            event_type: Type of event
            message: Event message
            severity: Event severity level
            entity_type: Type of entity (job, cluster, host, vm)
            entity_id: ID of the entity
            metadata: Optional metadata

        Returns:
            Event record ID
        """
        cursor = self.conn.execute(
            """
            INSERT INTO job_events
            (job_id, event_type, message, severity, entity_type, entity_id, metadata)
            VALUES (?, ?, ?, ?, ?, ?, ?)
            """,
            (job_id, event_type, message, severity, entity_type, entity_id, json.dumps(metadata) if metadata else None),
        )
        self.conn.commit()
        return cursor.lastrowid

    def get_events_for_job(
        self,
        job_id: int,
        severity: Optional[str] = None,
        limit: int = 100,
    ) -> list[dict]:
        """Get events for a job."""
        if severity:
            cursor = self.conn.execute(
                """
                SELECT * FROM job_events
                WHERE job_id = ? AND severity = ?
                ORDER BY timestamp DESC
                LIMIT ?
                """,
                (job_id, severity, limit),
            )
        else:
            cursor = self.conn.execute(
                """
                SELECT * FROM job_events
                WHERE job_id = ?
                ORDER BY timestamp DESC
                LIMIT ?
                """,
                (job_id, limit),
            )

        return [self._row_to_dict(row) for row in cursor.fetchall()]

    # ==================== Summary/Stats Operations ====================

    def get_job_summary(self, job_id: int) -> dict:
        """
        Get a summary of job progress.

        Returns:
            Dictionary with cluster and host counts by status
        """
        # Get cluster stats
        cluster_cursor = self.conn.execute(
            """
            SELECT status, COUNT(*) as count
            FROM job_clusters
            WHERE job_id = ?
            GROUP BY status
            """,
            (job_id,),
        )
        cluster_stats = {row["status"]: row["count"] for row in cluster_cursor.fetchall()}

        # Get host stats
        host_cursor = self.conn.execute(
            """
            SELECT jh.status, COUNT(*) as count
            FROM job_hosts jh
            JOIN job_clusters jc ON jh.job_cluster_id = jc.id
            WHERE jc.job_id = ?
            GROUP BY jh.status
            """,
            (job_id,),
        )
        host_stats = {row["status"]: row["count"] for row in host_cursor.fetchall()}

        # Get total counts
        total_clusters = sum(cluster_stats.values())
        total_hosts = sum(host_stats.values())

        return {
            "clusters": {
                "total": total_clusters,
                "by_status": cluster_stats,
            },
            "hosts": {
                "total": total_hosts,
                "by_status": host_stats,
            },
        }

    # ==================== Helper Methods ====================

    def _row_to_dict(self, row: sqlite3.Row) -> dict:
        """Convert SQLite Row to dictionary, parsing JSON fields."""
        d = dict(row)
        # Parse JSON metadata fields
        if "metadata" in d and d["metadata"]:
            try:
                d["metadata"] = json.loads(d["metadata"])
            except (json.JSONDecodeError, TypeError):
                pass
        return d

    def __enter__(self) -> "StateManager":
        return self

    def __exit__(self, exc_type, exc_val, exc_tb) -> None:
        self.close()
