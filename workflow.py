"""Main workflow orchestration for vCenter Reboot Manager.

Coordinates the rolling reboot process across clusters with state persistence,
parallel cluster processing, and resume capability.
"""

import time
import traceback
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime
from pathlib import Path
from typing import Optional

from pyVmomi import vim

from .cluster_manager import ClusterManager
from .config import Config
from .db.models import ClusterStatus, ClusterType, HostStatus, JobStatus, EventSeverity
from .db.state_manager import StateManager
from .exceptions import (
    HostOperationError,
    JobError,
    JobNotFoundError,
    VCenterRebootError,
)
from .host_manager import HostManager
from .logger import (
    JobLogger,
    log_error_details,
    log_separator,
    setup_logging,
)
from .vcenter_client import VCenterClient
from .vm_manager import VMManager


class RebootWorkflow:
    """
    Orchestrates the rolling reboot workflow.

    Manages the complete lifecycle of a reboot job including:
    - Job creation and initialization
    - Parallel cluster processing
    - Host-by-host reboot with state tracking
    - Job resumption from any point
    """

    def __init__(self, config: Config):
        """
        Initialize reboot workflow.

        Args:
            config: Configuration object
        """
        self.config = config
        self.state_manager: Optional[StateManager] = None
        self.vcenter_client: Optional[VCenterClient] = None
        self.logger: Optional[JobLogger] = None
        self.cluster_manager: Optional[ClusterManager] = None
        self.host_manager: Optional[HostManager] = None
        self.vm_manager: Optional[VMManager] = None

    def _init_managers(self, job_name: str) -> None:
        """Initialize all manager instances."""
        # Set up logging
        self.logger = setup_logging(
            job_name=job_name,
            log_dir=self.config.log_directory,
            log_level=self.config.log_level,
            max_bytes=self.config.log_max_size_bytes,
            backup_count=self.config.log_backup_count,
        )

        # Initialize state manager
        self.state_manager = StateManager(self.config.database_path)

        # Initialize vCenter client
        self.vcenter_client = VCenterClient(self.config)

        # Initialize operation managers
        self.cluster_manager = ClusterManager(logger=self.logger)
        self.host_manager = HostManager(
            vcenter_client=self.vcenter_client,
            logger=self.logger,
            maintenance_timeout=self.config.maintenance_timeout,
            reboot_timeout=self.config.reboot_timeout,
            poll_interval=self.config.poll_interval,
        )
        self.vm_manager = VMManager(
            vcenter_client=self.vcenter_client,
            logger=self.logger,
            migration_timeout=self.config.vm_migration_timeout,
        )

    def generate_job_name(self) -> str:
        """Generate a unique job name based on current timestamp."""
        timestamp = datetime.now().strftime("%Y-%m-%d_%H%M%S")
        return f"reboot_job_{timestamp}"

    def create_job(
        self,
        cluster_names: list[str],
        job_name: Optional[str] = None,
        dry_run: bool = False,
    ) -> dict:
        """
        Create a new reboot job.

        Args:
            cluster_names: List of cluster names to process
            job_name: Optional custom job name
            dry_run: If True, only validate without creating job

        Returns:
            Dictionary with job details

        Raises:
            JobError: If job creation fails
        """
        job_name = job_name or self.generate_job_name()
        self._init_managers(job_name)

        log_separator(self.logger, "NEW JOB")
        self.logger.info(f"Job Name: {job_name}")
        self.logger.info(f"vCenter: {self.config.vcenter_host}")
        self.logger.info(f"Clusters: {', '.join(cluster_names)}")

        try:
            # Connect to vCenter
            self.logger.info("Connecting to vCenter...")
            self.vcenter_client.connect()

            vcenter_info = self.vcenter_client.test_connection()
            self.logger.info(f"Connected to {vcenter_info['name']} v{vcenter_info['version']}")

            # Validate clusters and gather info
            clusters_info = []
            for cluster_name in cluster_names:
                self.logger.info(f"Validating cluster: {cluster_name}")
                cluster = self.vcenter_client.get_cluster(cluster_name)
                cluster_info = self.cluster_manager.get_cluster_info(cluster)

                # Check cluster health
                is_healthy, reason = self.cluster_manager.is_cluster_healthy(cluster)
                if not is_healthy:
                    self.logger.warning(f"Cluster {cluster_name} health warning: {reason}")

                cluster_info["hosts"] = []
                for host in self.cluster_manager.get_hosts_in_cluster(cluster):
                    host_info = self.host_manager.get_host_info(host)
                    cluster_info["hosts"].append(host_info)

                clusters_info.append(cluster_info)
                self.logger.info(
                    f"  Type: {cluster_info['type']}, "
                    f"Hosts: {cluster_info['host_count']}, "
                    f"VMs: {cluster_info['vm_count']}"
                )

            if dry_run:
                self.logger.info("Dry run - job not created")
                return {
                    "job_name": job_name,
                    "dry_run": True,
                    "clusters": clusters_info,
                }

            # Create job in database
            job_id = self.state_manager.create_job(
                job_name=job_name,
                vcenter_host=self.config.vcenter_host,
                metadata={"dry_run": False, "cluster_names": cluster_names},
            )

            # Add clusters and hosts to job
            for cluster_info in clusters_info:
                cluster_id = self.state_manager.add_cluster(
                    job_id=job_id,
                    cluster_name=cluster_info["name"],
                    cluster_type=cluster_info["type"],
                    cluster_moid=cluster_info["moid"],
                    metadata={
                        "has_shared_storage": cluster_info.get("has_shared_storage"),
                        "drs_enabled": cluster_info.get("drs_enabled"),
                        "ha_enabled": cluster_info.get("ha_enabled"),
                    },
                )

                for seq, host_info in enumerate(cluster_info["hosts"]):
                    self.state_manager.add_host(
                        cluster_id=cluster_id,
                        host_name=host_info["name"],
                        host_moid=host_info["moid"],
                        sequence_order=seq,
                        metadata={
                            "initial_vm_count": host_info.get("vm_count"),
                        },
                    )

            # Log event
            self.state_manager.add_event(
                job_id=job_id,
                event_type="job_created",
                message=f"Job created with {len(clusters_info)} clusters",
                severity=EventSeverity.INFO,
            )

            self.logger.info(f"Job '{job_name}' created successfully")
            log_separator(self.logger)

            return {
                "job_name": job_name,
                "job_id": job_id,
                "clusters": clusters_info,
            }

        except Exception as e:
            self.logger.error(f"Failed to create job: {e}")
            raise JobError(f"Failed to create job: {e}")

    def run_job(
        self,
        job_name: Optional[str] = None,
        max_parallel_clusters: int = 4,
        dry_run: bool = False,
        allow_single_host: bool = True,
    ) -> dict:
        """
        Run or resume a reboot job.

        If job_name is provided, resumes that specific job.
        If job_name is None, resumes the most recent incomplete job.

        Args:
            job_name: Optional job name to resume
            max_parallel_clusters: Maximum clusters to process in parallel
            dry_run: If True, simulate workflow without modifying DB or vCenter
            allow_single_host: If True, process single-host clusters without prompting.
                             If False, prompt for confirmation before processing.

        Returns:
            Dictionary with job results

        Raises:
            JobNotFoundError: If specified job not found
            JobError: If job execution fails
        """
        # Find the job to run
        if job_name:
            job = self._get_job_by_name(job_name)
        else:
            job = self._get_latest_incomplete_job()

        job_name = job["job_name"]
        job_id = job["id"]

        self._init_managers(job_name)

        log_separator(self.logger, "RUNNING JOB" + (" (DRY RUN)" if dry_run else ""))
        self.logger.info(f"Job: {job_name}")
        self.logger.info(f"Status: {job['status']}")
        if dry_run:
            self.logger.info("[DRY-RUN] No database or vCenter changes will be made")

        try:
            # Connect to vCenter
            self.logger.info("Connecting to vCenter...")
            self.vcenter_client.connect()

            # Update job status
            if dry_run:
                self.logger.info("[DRY-RUN] WOULD update job status → in_progress")
            else:
                self.state_manager.update_job_status(job_id, JobStatus.IN_PROGRESS)
                self.state_manager.add_event(
                    job_id=job_id,
                    event_type="job_started",
                    message="Job execution started",
                    severity=EventSeverity.INFO,
                )

            # Get clusters to process
            clusters = self.state_manager.get_clusters_for_job(job_id)
            pending_clusters = [
                c for c in clusters
                if c["status"] in (ClusterStatus.PENDING, ClusterStatus.IN_PROGRESS)
            ]

            self.logger.info(f"Processing {len(pending_clusters)} clusters...")

            # Process clusters
            if len(pending_clusters) == 0:
                # No pending clusters - all already completed or skipped
                self.logger.info("No pending clusters to process")
            elif len(pending_clusters) == 1:
                # Single cluster - process directly
                self._process_cluster(
                    pending_clusters[0],
                    dry_run=dry_run,
                    allow_single_host=allow_single_host,
                )
            else:
                # Multiple clusters - process in parallel
                self._process_clusters_parallel(
                    pending_clusters,
                    max_parallel_clusters,
                    dry_run=dry_run,
                    allow_single_host=allow_single_host,
                )

            # Check final status
            if dry_run:
                # In dry run, get summary from what we would have processed
                summary = self.state_manager.get_job_summary(job_id)
                self.logger.info("[DRY-RUN] WOULD update job status → completed")
            else:
                summary = self.state_manager.get_job_summary(job_id)
                failed_clusters = summary["clusters"]["by_status"].get(ClusterStatus.FAILED, 0)

                if failed_clusters > 0:
                    self.state_manager.update_job_status(
                        job_id, JobStatus.FAILED,
                        error_message=f"{failed_clusters} cluster(s) failed"
                    )
                    self.logger.error(f"Job completed with {failed_clusters} failed cluster(s)")
                else:
                    self.state_manager.update_job_status(job_id, JobStatus.COMPLETED)
                    self.logger.info("Job completed successfully")

            log_separator(self.logger)

            return {
                "job_name": job_name,
                "status": JobStatus.COMPLETED if dry_run else (JobStatus.COMPLETED if failed_clusters == 0 else JobStatus.FAILED),
                "summary": summary,
            }

        except Exception as e:
            log_error_details(self.logger, e, "Job execution")
            if not dry_run:
                self.state_manager.update_job_status(
                    job_id, JobStatus.FAILED, error_message=str(e)
                )
                self.state_manager.add_event(
                    job_id=job_id,
                    event_type="job_failed",
                    message=str(e),
                    severity=EventSeverity.ERROR,
                )
            raise

        finally:
            if self.vcenter_client:
                self.vcenter_client.disconnect()

    def _get_job_by_name(self, job_name: str) -> dict:
        """Get job by name, initializing state manager if needed."""
        if self.state_manager is None:
            self.state_manager = StateManager(self.config.database_path)

        job = self.state_manager.get_job(job_name=job_name)
        if job is None:
            raise JobNotFoundError(f"Job '{job_name}' not found")
        return job

    def _get_latest_incomplete_job(self) -> dict:
        """Get the most recent incomplete job."""
        if self.state_manager is None:
            self.state_manager = StateManager(self.config.database_path)

        job = self.state_manager.get_latest_incomplete_job()
        if job is None:
            raise JobNotFoundError("No incomplete jobs found")
        return job

    def _process_clusters_parallel(
        self,
        clusters: list[dict],
        max_workers: int,
        dry_run: bool = False,
        allow_single_host: bool = True,
    ) -> None:
        """Process multiple clusters in parallel."""
        max_workers = min(max_workers, len(clusters))
        self.logger.info(f"Processing clusters in parallel (max workers: {max_workers})")

        with ThreadPoolExecutor(max_workers=max_workers) as executor:
            future_to_cluster = {
                executor.submit(
                    self._process_cluster,
                    cluster,
                    dry_run=dry_run,
                    allow_single_host=allow_single_host,
                ): cluster
                for cluster in clusters
            }

            for future in as_completed(future_to_cluster):
                cluster = future_to_cluster[future]
                try:
                    future.result()
                    self.logger.info(f"Cluster {cluster['cluster_name']} completed")
                except Exception as e:
                    self.logger.error(f"Cluster {cluster['cluster_name']} failed: {e}")
                    # Continue with other clusters

    def _process_cluster(
        self,
        cluster_record: dict,
        dry_run: bool = False,
        allow_single_host: bool = True,
    ) -> None:
        """
        Process a single cluster - reboot all hosts sequentially.

        Args:
            cluster_record: Cluster record from database
            dry_run: If True, simulate without modifying DB or vCenter
            allow_single_host: If True, process single-host clusters without prompting
        """
        cluster_id = cluster_record["id"]
        cluster_name = cluster_record["cluster_name"]
        cluster_type = cluster_record["cluster_type"]
        is_vsan = cluster_type == ClusterType.VSAN

        # Create cluster-specific logger
        cluster_logger = self.logger.with_cluster(cluster_name)

        log_separator(cluster_logger, f"CLUSTER: {cluster_name}")
        cluster_logger.info(f"Type: {cluster_type}")

        try:
            # Update cluster status
            if dry_run:
                cluster_logger.info(f"[DRY-RUN] WOULD update cluster status → in_progress")
            else:
                self.state_manager.update_cluster_status(cluster_id, ClusterStatus.IN_PROGRESS)

            # Get vSphere cluster object
            cluster = self.vcenter_client.get_cluster(cluster_name)

            # Get hosts to process
            hosts = self.state_manager.get_hosts_for_cluster(cluster_id)

            # Check for single-host cluster
            active_hosts = [h for h in hosts if h["status"] != HostStatus.SKIPPED]
            is_single_host = len(active_hosts) == 1

            # For single-host non-vSAN clusters, handle confirmation
            if is_single_host and not is_vsan and not dry_run:
                cluster_logger.info("Single-host cluster detected")
                if not allow_single_host:
                    # Need interactive confirmation
                    if not self._confirm_single_host_cluster(cluster, active_hosts[0], cluster_logger):
                        cluster_logger.info("Single-host cluster processing cancelled by user")
                        self.state_manager.update_cluster_status(cluster_id, ClusterStatus.SKIPPED)
                        return

            for host_record in hosts:
                if host_record["status"] == HostStatus.COMPLETED:
                    cluster_logger.info(f"Host {host_record['host_name']} already completed, skipping")
                    continue

                if host_record["status"] == HostStatus.SKIPPED:
                    continue

                try:
                    self._process_host(
                        host_record,
                        cluster,
                        is_vsan,
                        cluster_logger,
                        dry_run=dry_run,
                        is_single_host=is_single_host,
                    )
                except Exception as e:
                    # Stop processing this cluster on first host failure
                    cluster_logger.error(f"Host {host_record['host_name']} failed: {e}")
                    if not dry_run:
                        self.state_manager.update_cluster_status(
                            cluster_id, ClusterStatus.FAILED, error_message=str(e)
                        )
                    raise

            # Post-reboot VM redistribution for non-vSAN clusters
            if not is_vsan and self.config.redistribution_enabled:
                self._redistribute_cluster_vms(
                    cluster, cluster_record, cluster_logger, dry_run=dry_run
                )

            # Mark cluster completed
            if dry_run:
                cluster_logger.info(f"[DRY-RUN] WOULD update cluster status → completed")
            else:
                self.state_manager.update_cluster_status(cluster_id, ClusterStatus.COMPLETED)
            cluster_logger.info(f"Cluster {cluster_name} completed successfully")

        except Exception as e:
            cluster_logger.error(f"Cluster {cluster_name} failed: {e}")
            if not dry_run and cluster_record["status"] != ClusterStatus.FAILED:
                self.state_manager.update_cluster_status(
                    cluster_id, ClusterStatus.FAILED, error_message=str(e)
                )
            raise

    def _process_host(
        self,
        host_record: dict,
        cluster: vim.ClusterComputeResource,
        is_vsan: bool,
        logger: JobLogger,
        dry_run: bool = False,
        is_single_host: bool = False,
    ) -> None:
        """
        Process a single host - evacuate VMs, reboot, restore.

        Args:
            host_record: Host record from database
            cluster: vSphere cluster object
            is_vsan: Whether this is a vSAN cluster
            logger: Logger instance
            dry_run: If True, simulate without modifying DB or vCenter
            is_single_host: If True, this is a single-host cluster (shutdown VMs instead of evacuating)
        """
        host_id = host_record["id"]
        host_name = host_record["host_name"]
        host_moid = host_record["host_moid"]

        log_separator(logger, f"HOST: {host_name}", char="-")

        try:
            # Get vSphere host object
            host = self.vcenter_client.get_host_by_moid(host_moid)
            if host is None:
                raise HostOperationError(f"Host {host_name} not found in vCenter")

            # Step 1: For non-vSAN clusters, handle VMs
            if not is_vsan:
                if is_single_host:
                    # SINGLE-HOST: Shutdown VMs instead of evacuating
                    if dry_run:
                        logger.info(f"[DRY-RUN] WOULD update host status → shutting_down_vms")
                        vm_count = self.vm_manager.get_vms_count_on_host(host)
                        logger.info(f"[DRY-RUN] WOULD shut down {vm_count} VMs on {host_name}")
                    else:
                        self.state_manager.update_host_status(host_id, HostStatus.SHUTTING_DOWN_VMS)
                        logger.info(f"Host {host_name} - Shutting down VMs (single-host cluster)")

                        shutdown_result = self.vm_manager.shutdown_all_vms(
                            host, timeout_per_vm=self.config.vm_shutdown_timeout
                        )

                        if shutdown_result["failed_count"] > 0:
                            raise HostOperationError(
                                f"Failed to shut down {shutdown_result['failed_count']} VMs on {host_name}"
                            )

                        # Store powered-on VM list for later restart
                        self.state_manager.update_host_metadata(host_id, {
                            "powered_on_vms": shutdown_result["powered_on_vms"]
                        })
                else:
                    # MULTI-HOST: Evacuate VMs
                    if dry_run:
                        logger.info(f"[DRY-RUN] WOULD update host status → evacuating_vms")
                        vm_count = self.vm_manager.get_vms_count_on_host(host)
                        logger.info(f"[DRY-RUN] WOULD evacuate {vm_count} VMs from {host_name}")
                    else:
                        self.state_manager.update_host_status(host_id, HostStatus.EVACUATING_VMS)
                        logger.info(f"Host {host_name} - Evacuating VMs")

                        evacuation = self.vm_manager.evacuate_host(host, cluster)

                        if evacuation["failed"] > 0:
                            raise HostOperationError(
                                f"Failed to evacuate {evacuation['failed']} VMs from {host_name}"
                            )

                        # Wait for all VMs to be gone
                        if not self.vm_manager.wait_for_no_vms(host, timeout=300):
                            raise HostOperationError(
                                f"VMs still present on {host_name} after evacuation"
                            )

            # Step 2: Enter maintenance mode
            if dry_run:
                logger.info(f"[DRY-RUN] WOULD update host status → entering_maintenance")
                maint_mode = "vSAN data evacuation" if is_vsan else "standard"
                logger.info(f"[DRY-RUN] WOULD enter maintenance mode ({maint_mode})")
                logger.info(f"[DRY-RUN] WOULD update host status → in_maintenance")
            else:
                self.state_manager.update_host_status(host_id, HostStatus.ENTERING_MAINTENANCE)
                logger.info(f"Host {host_name} - Entering maintenance mode")
                self.host_manager.enter_maintenance_mode(host, is_vsan=is_vsan)
                self.state_manager.update_host_status(host_id, HostStatus.IN_MAINTENANCE)

            # Step 3: Reboot host
            if dry_run:
                logger.info(f"[DRY-RUN] WOULD update host status → rebooting")
                logger.info(f"[DRY-RUN] WOULD reboot host")
            else:
                self.state_manager.update_host_status(host_id, HostStatus.REBOOTING)
                logger.info(f"Host {host_name} - Initiating reboot")
                self.host_manager.reboot_host(host)

            # Step 4: Wait for host to come back
            if dry_run:
                logger.info(f"[DRY-RUN] WOULD update host status → waiting_reboot")
                logger.info(f"[DRY-RUN] WOULD wait for reboot (timeout: {self.config.reboot_timeout}s)")
            else:
                self.state_manager.update_host_status(host_id, HostStatus.WAITING_REBOOT)
                logger.info(f"Host {host_name} - Waiting for reboot completion")
                reboot_time = self.host_manager.wait_for_reboot(host)

                # Store reboot time in metadata
                self.state_manager.update_host_metadata(host_id, {"reboot_duration_seconds": reboot_time})

            # Step 5: Verify host health
            if dry_run:
                logger.info(f"[DRY-RUN] WOULD update host status → verifying")
                logger.info(f"[DRY-RUN] WOULD verify host health")
            else:
                self.state_manager.update_host_status(host_id, HostStatus.VERIFYING)
                logger.info(f"Host {host_name} - Verifying health")

                # Refresh host object
                host = self.vcenter_client.get_host_by_moid(host_moid)
                is_healthy, reason = self.host_manager.verify_host_health(host)

                if not is_healthy:
                    logger.warning(f"Host {host_name} health warning: {reason}")

            # Step 6: Exit maintenance mode
            if dry_run:
                logger.info(f"[DRY-RUN] WOULD update host status → exiting_maintenance")
                logger.info(f"[DRY-RUN] WOULD exit maintenance mode")
            else:
                self.state_manager.update_host_status(host_id, HostStatus.EXITING_MAINTENANCE)
                logger.info(f"Host {host_name} - Exiting maintenance mode")
                self.host_manager.exit_maintenance_mode(host)

            # Step 7: Power on VMs for single-host clusters
            if not is_vsan and is_single_host:
                if dry_run:
                    logger.info(f"[DRY-RUN] WOULD update host status → powering_on_vms")
                    logger.info(f"[DRY-RUN] WOULD power on previously running VMs")
                else:
                    self.state_manager.update_host_status(host_id, HostStatus.POWERING_ON_VMS)
                    logger.info(f"Host {host_name} - Powering on VMs")

                    # Get stored VM list from metadata
                    host_record_updated = self.state_manager.get_host(host_id)
                    metadata = host_record_updated.get("metadata") or {}
                    powered_on_vms = metadata.get("powered_on_vms", [])

                    if powered_on_vms:
                        power_result = self.vm_manager.power_on_vms(
                            powered_on_vms, timeout_per_vm=self.config.vm_power_on_timeout
                        )

                        if power_result["failed"] > 0:
                            logger.warning(
                                f"Failed to power on {power_result['failed']} VMs - "
                                "manual intervention may be required"
                            )
                        logger.info(
                            f"Powered on {power_result['powered_on']}/{power_result['total']} VMs"
                        )
                    else:
                        logger.info("No VMs to power on")

            # Mark host completed
            if dry_run:
                logger.info(f"[DRY-RUN] WOULD update host status → completed")
            else:
                self.state_manager.update_host_status(host_id, HostStatus.COMPLETED)
            logger.info(f"Host {host_name} - {'Would complete' if dry_run else 'Reboot completed'} successfully")

        except Exception as e:
            logger.error(f"Host {host_name} - Failed: {e}")
            if not dry_run:
                self.state_manager.update_host_status(
                    host_id, HostStatus.FAILED, error_message=str(e)
                )

                # Increment retry count
                retry_count = self.state_manager.increment_host_retry(host_id)
                max_retries = self.config.max_retry_attempts

                if retry_count < max_retries:
                    logger.warning(
                        f"Host {host_name} - Retry {retry_count}/{max_retries} will be attempted on resume"
                    )

            raise

    def _confirm_single_host_cluster(
        self,
        cluster: vim.ClusterComputeResource,
        host_record: dict,
        logger: JobLogger,
    ) -> bool:
        """
        Prompt user to confirm single-host cluster processing.

        For single-host clusters, VMs cannot be migrated and must be shut down.
        This method displays a warning and asks for confirmation.

        Args:
            cluster: vSphere cluster object
            host_record: Host record from database
            logger: Logger instance

        Returns:
            True if user confirms, False otherwise
        """
        host = self.vcenter_client.get_host_by_moid(host_record["host_moid"])
        vms = self.vm_manager.get_powered_on_vms(host)

        print(f"\n{'='*60}")
        print("WARNING: Single-host cluster detected!")
        print(f"{'='*60}")
        print(f"Cluster: {cluster.name}")
        print(f"Host: {host.name}")
        print("\nVMs cannot be migrated - they must be shut down during reboot.")

        if vms:
            print(f"\nVMs that will be shut down ({len(vms)}):")
            for vm in vms:
                print(f"  - {vm.name}")
        else:
            print("\nNo powered-on VMs on this host.")

        print("\nTo skip this prompt, use: --allow-single-host (default)")
        print(f"{'='*60}")

        try:
            response = input("\nDo you want to proceed? (yes/no): ").strip().lower()
            confirmed = response == "yes"
            if confirmed:
                logger.info("User confirmed single-host cluster processing")
            else:
                logger.info("User declined single-host cluster processing")
            return confirmed
        except (EOFError, KeyboardInterrupt):
            logger.info("Single-host confirmation interrupted")
            return False

    def _redistribute_cluster_vms(
        self,
        cluster: vim.ClusterComputeResource,
        cluster_record: dict,
        logger: JobLogger,
        dry_run: bool = False,
    ) -> None:
        """
        Redistribute VMs across hosts to balance storage consumption.

        Only runs for non-vSAN clusters after all hosts have rebooted.

        Args:
            cluster: vSphere cluster object
            cluster_record: Cluster record from database
            logger: Logger instance
            dry_run: If True, simulate without modifying anything
        """
        log_separator(logger, "VM REDISTRIBUTION", char="-")

        try:
            # Get all hosts in the cluster from vCenter
            hosts = []
            for host in cluster.host:
                if host.runtime.connectionState == vim.HostSystemConnectionState.connected:
                    if not host.runtime.inMaintenanceMode:
                        hosts.append(host)

            if len(hosts) < 2:
                logger.info("Redistribution skipped: fewer than 2 available hosts")
                return

            # Calculate redistribution plan
            skip_large_vms_bytes = self.config.redistribution_skip_large_vms_gb * 1024 * 1024 * 1024

            plan = self.vm_manager.calculate_redistribution_plan(
                hosts=hosts,
                balance_threshold=self.config.redistribution_threshold,
                max_migrations=self.config.redistribution_max_migrations,
                skip_vms_larger_than_bytes=skip_large_vms_bytes,
            )

            if not plan:
                logger.info("No redistribution needed - storage already balanced")
                return

            if dry_run:
                logger.info(f"[DRY-RUN] WOULD migrate {len(plan)} VMs for redistribution:")
                for i, migration in enumerate(plan, 1):
                    vm = migration["vm"]
                    source = migration["source_host"]
                    target = migration["target_host"]
                    size = self.vm_manager._format_bytes(migration["vm_size"])
                    logger.info(f"  {i}. {vm.name} ({size}): {source.name} → {target.name}")
                logger.info("[DRY-RUN] Redistribution skipped (dry-run mode)")
            else:
                # Execute redistribution
                result = self.vm_manager.redistribute_vms(
                    cluster=cluster,
                    plan=plan,
                    dry_run=False,
                    timeout_per_vm=self.config.vm_migration_timeout,
                )

                # Log final distribution
                logger.info("Final storage distribution:")
                for host in hosts:
                    storage = self.vm_manager.get_host_storage_consumption(host)
                    logger.info(f"  {host.name}: {self.vm_manager._format_bytes(storage)}")

                if result["failed"] > 0:
                    logger.warning(
                        f"Redistribution completed with {result['failed']} failed migrations"
                    )

        except Exception as e:
            # Redistribution failure should not fail the cluster
            logger.warning(f"Redistribution failed (non-critical): {e}")

    def get_job_status(self, job_name: str) -> dict:
        """
        Get detailed status of a job.

        Args:
            job_name: Job name

        Returns:
            Dictionary with job status and progress
        """
        if self.state_manager is None:
            self.state_manager = StateManager(self.config.database_path)

        job = self.state_manager.get_job(job_name=job_name)
        if job is None:
            raise JobNotFoundError(f"Job '{job_name}' not found")

        clusters = self.state_manager.get_clusters_for_job(job["id"])
        summary = self.state_manager.get_job_summary(job["id"])

        cluster_details = []
        for cluster in clusters:
            hosts = self.state_manager.get_hosts_for_cluster(cluster["id"])
            cluster_details.append({
                "name": cluster["cluster_name"],
                "type": cluster["cluster_type"],
                "status": cluster["status"],
                "hosts": hosts,
            })

        return {
            "job": job,
            "clusters": cluster_details,
            "summary": summary,
        }

    def cancel_job(self, job_name: str) -> dict:
        """
        Cancel a running or pending job.

        Args:
            job_name: Job name

        Returns:
            Dictionary with cancellation result
        """
        if self.state_manager is None:
            self.state_manager = StateManager(self.config.database_path)

        job = self.state_manager.get_job(job_name=job_name)
        if job is None:
            raise JobNotFoundError(f"Job '{job_name}' not found")

        if job["status"] in (JobStatus.COMPLETED, JobStatus.CANCELLED):
            return {
                "job_name": job_name,
                "cancelled": False,
                "reason": f"Job is already {job['status']}",
            }

        self.state_manager.update_job_status(
            job["id"], JobStatus.CANCELLED, error_message="Cancelled by user"
        )
        self.state_manager.add_event(
            job_id=job["id"],
            event_type="job_cancelled",
            message="Job cancelled by user",
            severity=EventSeverity.WARNING,
        )

        return {
            "job_name": job_name,
            "cancelled": True,
        }

    def list_jobs(
        self,
        status: Optional[str] = None,
        limit: int = 20,
    ) -> list[dict]:
        """
        List jobs with optional status filter.

        Args:
            status: Filter by job status
            limit: Maximum jobs to return

        Returns:
            List of job records with summaries
        """
        if self.state_manager is None:
            self.state_manager = StateManager(self.config.database_path)

        jobs = self.state_manager.list_jobs(status=status, limit=limit)

        # Add summary to each job
        for job in jobs:
            summary = self.state_manager.get_job_summary(job["id"])
            job["summary"] = summary

        return jobs
