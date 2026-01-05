"""VM management operations for vCenter Reboot Manager.

Handles VM migration operations including vMotion and storage vMotion,
with auto-detection of the appropriate migration type based on storage.
"""

import time
from typing import Optional

from pyVmomi import vim

from .db.models import MigrationType
from .exceptions import VMotionError, StorageVMotionError, VMOperationError
from .logger import JobLogger


class VMManager:
    """
    Manager for VM migration operations.

    Provides methods for migrating VMs using vMotion or storage vMotion,
    with automatic detection of the appropriate method.
    """

    def __init__(
        self,
        vcenter_client,
        logger: Optional[JobLogger] = None,
        migration_timeout: int = 900,
    ):
        """
        Initialize VM manager.

        Args:
            vcenter_client: VCenterClient instance
            logger: Optional logger instance
            migration_timeout: Timeout for migration operations (seconds)
        """
        self.client = vcenter_client
        self.logger = logger
        self.migration_timeout = migration_timeout

    def _log(self, message: str, level: str = "info") -> None:
        """Log a message if logger is available."""
        if self.logger:
            getattr(self.logger, level)(message)

    def get_vm_info(self, vm: vim.VirtualMachine) -> dict:
        """
        Get detailed information about a VM.

        Args:
            vm: vSphere VM object

        Returns:
            Dictionary with VM details
        """
        config = vm.config
        runtime = vm.runtime

        return {
            "name": vm.name,
            "moid": vm._moId,
            "power_state": str(runtime.powerState),
            "host": runtime.host.name if runtime.host else None,
            "num_cpu": config.hardware.numCPU if config else None,
            "memory_mb": config.hardware.memoryMB if config else None,
            "guest_os": config.guestFullName if config else None,
        }

    def can_vmotion(
        self,
        vm: vim.VirtualMachine,
        source_host: vim.HostSystem,
        target_host: vim.HostSystem,
    ) -> tuple[bool, str]:
        """
        Check if a VM can be migrated via vMotion (live migration).

        This checks if there is shared storage between source and target hosts.

        Args:
            vm: VM to migrate
            source_host: Current host
            target_host: Target host

        Returns:
            Tuple of (can_vmotion, reason)
        """
        # Get datastores accessible by both hosts
        source_datastores = set(ds.name for ds in source_host.datastore)
        target_datastores = set(ds.name for ds in target_host.datastore)
        shared_datastores = source_datastores & target_datastores

        if not shared_datastores:
            return False, "No shared datastores between source and target hosts"

        # Check if VM's datastore is in the shared set
        vm_datastores = set()
        if vm.datastore:
            for ds in vm.datastore:
                vm_datastores.add(ds.name)

        if not vm_datastores & shared_datastores:
            return False, "VM datastores not accessible from target host"

        return True, "vMotion is possible"

    def select_target_host(
        self,
        cluster: vim.ClusterComputeResource,
        exclude_host: vim.HostSystem,
        vm: Optional[vim.VirtualMachine] = None,
    ) -> Optional[vim.HostSystem]:
        """
        Select a target host for VM migration using balanced distribution.

        Instead of always picking "most free RAM", distributes VMs across
        eligible hosts while ensuring each host can accommodate the VM's
        storage requirements.

        Args:
            cluster: vSphere cluster object
            exclude_host: Host to exclude (source host)
            vm: Optional VM being migrated (for storage-aware selection)

        Returns:
            Target host object or None if no suitable host found
        """
        eligible_hosts = []

        for host in cluster.host:
            # Skip excluded host
            if host._moId == exclude_host._moId:
                continue

            # Skip disconnected or maintenance mode hosts
            if host.runtime.connectionState != vim.HostSystemConnectionState.connected:
                continue
            if host.runtime.inMaintenanceMode:
                continue

            # Check if host can accept the VM (if specified)
            if vm and not self._host_can_accept_vm(host, vm):
                continue

            eligible_hosts.append(host)

        if not eligible_hosts:
            return None

        # Sort by current storage consumption (ascending - least loaded first)
        eligible_hosts.sort(key=lambda h: self.get_host_storage_consumption(h))

        # Return the least loaded host
        return eligible_hosts[0]

    def _host_can_accept_vm(
        self,
        host: vim.HostSystem,
        vm: vim.VirtualMachine,
    ) -> bool:
        """
        Check if a host has sufficient resources to accept a VM.

        Verifies that at least one datastore on the host has enough
        free space for the VM's storage (with 15% buffer).

        Args:
            host: Target host to check
            vm: VM to be migrated

        Returns:
            True if host can accept the VM
        """
        vm_size = self.get_vm_storage_size(vm)

        # Check if any datastore on host has enough space
        for ds in host.datastore:
            try:
                if not ds.summary.accessible:
                    continue
                # Require 15% buffer for evacuation (more conservative)
                if ds.summary.freeSpace >= vm_size * 1.15:
                    return True
            except Exception:
                continue
        return False

    def select_target_datastore(
        self,
        target_host: vim.HostSystem,
        vm: vim.VirtualMachine,
    ) -> Optional[vim.Datastore]:
        """
        Select a target datastore for storage vMotion.

        Selects the datastore with the most free space that can accommodate the VM.

        Args:
            target_host: Target host for migration
            vm: VM being migrated

        Returns:
            Target datastore object or None if no suitable datastore found
        """
        # Calculate VM storage size
        vm_storage_needed = 0
        if vm.storage and vm.storage.perDatastoreUsage:
            for usage in vm.storage.perDatastoreUsage:
                vm_storage_needed += usage.committed + usage.uncommitted

        best_datastore = None
        best_free_space = 0

        for ds in target_host.datastore:
            try:
                # Skip inaccessible datastores
                if not ds.summary.accessible:
                    continue

                free_space = ds.summary.freeSpace

                # Ensure enough space (with 10% buffer)
                if free_space < vm_storage_needed * 1.1:
                    continue

                if free_space > best_free_space:
                    best_free_space = free_space
                    best_datastore = ds
            except Exception:
                continue

        return best_datastore

    def migrate_vm(
        self,
        vm: vim.VirtualMachine,
        target_host: vim.HostSystem,
        use_storage_vmotion: bool = False,
        target_datastore: Optional[vim.Datastore] = None,
        timeout: Optional[int] = None,
    ) -> dict:
        """
        Migrate a VM to a target host.

        Args:
            vm: VM to migrate
            target_host: Target host for migration
            use_storage_vmotion: Whether to use storage vMotion
            target_datastore: Target datastore (required for storage vMotion)
            timeout: Custom timeout (uses default if None)

        Returns:
            Dictionary with migration results

        Raises:
            VMotionError: If vMotion fails
            StorageVMotionError: If storage vMotion fails
        """
        timeout = timeout or self.migration_timeout
        source_host = vm.runtime.host

        migration_type = MigrationType.STORAGE_VMOTION if use_storage_vmotion else MigrationType.VMOTION

        self._log(
            f"VM {vm.name} - Starting {migration_type} from {source_host.name} to {target_host.name}"
        )

        result = {
            "vm_name": vm.name,
            "source_host": source_host.name,
            "target_host": target_host.name,
            "migration_type": migration_type,
            "success": False,
            "error": None,
            "duration": None,
        }

        try:
            start_time = time.time()

            # Build relocate spec
            relocate_spec = vim.vm.RelocateSpec()
            relocate_spec.host = target_host

            # Get resource pool from target host's cluster
            if target_host.parent and hasattr(target_host.parent, "resourcePool"):
                relocate_spec.pool = target_host.parent.resourcePool

            if use_storage_vmotion:
                if target_datastore is None:
                    target_datastore = self.select_target_datastore(target_host, vm)
                    if target_datastore is None:
                        raise StorageVMotionError(
                            f"No suitable datastore found on {target_host.name}"
                        )

                relocate_spec.datastore = target_datastore
                result["target_datastore"] = target_datastore.name
                self._log(f"VM {vm.name} - Using datastore: {target_datastore.name}")

            # Use high priority for powered-on VMs to ensure faster migration
            if vm.runtime.powerState == vim.VirtualMachinePowerState.poweredOn:
                relocate_spec.priority = vim.VirtualMachine.MovePriority.highPriority

            # Execute migration
            task = vm.RelocateVM_Task(spec=relocate_spec)
            self._wait_for_task(task, f"Migrate {vm.name}", timeout)

            duration = time.time() - start_time
            result["success"] = True
            result["duration"] = round(duration, 2)

            self._log(
                f"VM {vm.name} - Migration completed in {int(duration)}s"
            )

        except Exception as e:
            result["error"] = str(e)
            self._log(f"VM {vm.name} - Migration failed: {e}", "error")

            if use_storage_vmotion:
                raise StorageVMotionError(f"Storage vMotion failed for {vm.name}: {e}")
            else:
                raise VMotionError(f"vMotion failed for {vm.name}: {e}")

        return result

    def migrate_vm_auto(
        self,
        vm: vim.VirtualMachine,
        cluster: vim.ClusterComputeResource,
        source_host: vim.HostSystem,
        timeout: Optional[int] = None,
    ) -> dict:
        """
        Migrate a VM using the appropriate method (auto-detect).

        Automatically determines whether to use vMotion or storage vMotion
        based on shared storage availability.

        Args:
            vm: VM to migrate
            cluster: Cluster containing the VM
            source_host: Current host of the VM
            timeout: Custom timeout

        Returns:
            Dictionary with migration results

        Raises:
            VMOperationError: If migration fails
        """
        # Select target host (pass VM for storage-aware selection)
        target_host = self.select_target_host(cluster, source_host, vm=vm)
        if target_host is None:
            raise VMOperationError(f"No suitable target host found for VM {vm.name}")

        # Check if vMotion is possible
        can_vmotion, reason = self.can_vmotion(vm, source_host, target_host)

        if can_vmotion:
            self._log(f"VM {vm.name} - Using vMotion (shared storage available)")
            return self.migrate_vm(
                vm, target_host, use_storage_vmotion=False, timeout=timeout
            )
        else:
            self._log(f"VM {vm.name} - Using storage vMotion ({reason})")
            return self.migrate_vm(
                vm, target_host, use_storage_vmotion=True, timeout=timeout
            )

    def evacuate_host(
        self,
        host: vim.HostSystem,
        cluster: vim.ClusterComputeResource,
        timeout_per_vm: Optional[int] = None,
    ) -> dict:
        """
        Evacuate all VMs from a host.

        Migrates all powered-on VMs to other hosts in the cluster.

        Args:
            host: Host to evacuate
            cluster: Cluster containing the host
            timeout_per_vm: Timeout per VM migration

        Returns:
            Dictionary with evacuation results
        """
        self._log(f"Host {host.name} - Starting VM evacuation")

        result = {
            "host_name": host.name,
            "total_vms": 0,
            "migrated": 0,
            "failed": 0,
            "skipped": 0,
            "migrations": [],
            "errors": [],
        }

        # Get powered-on VMs
        vms = []
        if host.vm:
            for vm in host.vm:
                if vm.runtime.powerState == vim.VirtualMachinePowerState.poweredOn:
                    vms.append(vm)

        result["total_vms"] = len(vms)

        if not vms:
            self._log(f"Host {host.name} - No VMs to evacuate")
            return result

        self._log(f"Host {host.name} - {len(vms)} VMs to evacuate")

        for vm in vms:
            try:
                migration_result = self.migrate_vm_auto(
                    vm, cluster, host, timeout=timeout_per_vm
                )
                result["migrations"].append(migration_result)
                result["migrated"] += 1

            except Exception as e:
                self._log(f"VM {vm.name} - Failed to migrate: {e}", "error")
                result["failed"] += 1
                result["errors"].append({
                    "vm_name": vm.name,
                    "error": str(e),
                })

        self._log(
            f"Host {host.name} - Evacuation complete: "
            f"{result['migrated']} migrated, {result['failed']} failed"
        )

        return result

    def _wait_for_task(
        self,
        task: vim.Task,
        task_name: str,
        timeout: int,
    ) -> None:
        """
        Wait for a vCenter task to complete.

        Args:
            task: vCenter task object
            task_name: Name of the task for logging
            timeout: Maximum time to wait

        Raises:
            Exception: If task fails or times out
        """
        start_time = time.time()

        while (time.time() - start_time) < timeout:
            if task.info.state == vim.TaskInfo.State.success:
                return

            if task.info.state == vim.TaskInfo.State.error:
                error = task.info.error
                error_msg = error.msg if hasattr(error, 'msg') else str(error)
                raise Exception(f"Task {task_name} failed: {error_msg}")

            # Log progress for long tasks
            if task.info.progress is not None:
                elapsed = int(time.time() - start_time)
                if elapsed > 0 and elapsed % 30 == 0:
                    self._log(f"{task_name} - {task.info.progress}% complete")

            time.sleep(2)

        # Timeout - try to cancel task
        try:
            task.CancelTask()
        except Exception:
            pass

        raise Exception(f"Task {task_name} timed out after {timeout}s")

    # ==================== Storage Calculation Methods ====================

    def get_vm_storage_size(self, vm: vim.VirtualMachine) -> int:
        """
        Get the total storage size of a VM in bytes.

        Calculates the sum of committed storage across all datastores.

        Args:
            vm: vSphere VM object

        Returns:
            Total storage size in bytes
        """
        total_storage = 0
        try:
            if vm.storage and vm.storage.perDatastoreUsage:
                for usage in vm.storage.perDatastoreUsage:
                    total_storage += usage.committed
        except Exception:
            # Fallback: estimate from config if storage info unavailable
            if vm.config and vm.config.hardware:
                # Rough estimate based on provisioned disk space
                for device in vm.config.hardware.device:
                    if hasattr(device, 'capacityInBytes'):
                        total_storage += device.capacityInBytes
        return total_storage

    def get_host_storage_consumption(self, host: vim.HostSystem) -> int:
        """
        Calculate total storage consumed by powered-on VMs on a host.

        Args:
            host: vSphere host object

        Returns:
            Total storage consumption in bytes
        """
        total_storage = 0
        if host.vm:
            for vm in host.vm:
                try:
                    if vm.runtime.powerState == vim.VirtualMachinePowerState.poweredOn:
                        total_storage += self.get_vm_storage_size(vm)
                except Exception:
                    continue
        return total_storage

    def get_vms_count_on_host(self, host: vim.HostSystem) -> int:
        """
        Get count of powered-on VMs on a host.

        Args:
            host: vSphere host object

        Returns:
            Number of powered-on VMs
        """
        count = 0
        if host.vm:
            for vm in host.vm:
                if vm.runtime.powerState == vim.VirtualMachinePowerState.poweredOn:
                    count += 1
        return count

    def wait_for_no_vms(
        self,
        host: vim.HostSystem,
        timeout: int = 300,
        poll_interval: int = 10,
    ) -> bool:
        """
        Wait until there are no powered-on VMs on a host.

        Args:
            host: vSphere host object
            timeout: Maximum time to wait
            poll_interval: Time between checks

        Returns:
            True if no VMs remain, False if timeout
        """
        start_time = time.time()

        while (time.time() - start_time) < timeout:
            vm_count = self.get_vms_count_on_host(host)
            if vm_count == 0:
                self._log(f"Host {host.name} - All VMs evacuated")
                return True

            elapsed = int(time.time() - start_time)
            self._log(f"Host {host.name} - {vm_count} VMs remaining [{elapsed}s]")
            time.sleep(poll_interval)

        return False

    # ==================== Post-Reboot VM Redistribution ====================

    def get_powered_on_vms_sorted_by_size(
        self,
        host: vim.HostSystem,
    ) -> list[vim.VirtualMachine]:
        """
        Get powered-on VMs on a host, sorted by storage size (smallest first).

        Args:
            host: vSphere host object

        Returns:
            List of VMs sorted by storage size (ascending)
        """
        vms = []
        if host.vm:
            for vm in host.vm:
                try:
                    if vm.runtime.powerState == vim.VirtualMachinePowerState.poweredOn:
                        vms.append(vm)
                except Exception:
                    continue

        # Sort by storage size (smallest first for fine-grained balancing)
        vms.sort(key=lambda v: self.get_vm_storage_size(v))
        return vms

    def calculate_redistribution_plan(
        self,
        hosts: list[vim.HostSystem],
        balance_threshold: float = 0.10,
        max_migrations: int = 20,
        skip_vms_larger_than_bytes: int = 500 * 1024 * 1024 * 1024,
    ) -> list[dict]:
        """
        Calculate which VMs to move to balance storage across hosts.

        Uses storage consumption as the balancing metric. Only generates
        migrations for hosts that deviate more than the threshold from
        the average.

        Args:
            hosts: List of hosts in the cluster
            balance_threshold: Deviation threshold (0.10 = 10%)
            max_migrations: Maximum number of migrations to plan
            skip_vms_larger_than_bytes: Skip VMs larger than this size

        Returns:
            List of migration plans: {"vm": vm, "source_host": host, "target_host": host, "vm_size": bytes}
        """
        if len(hosts) < 2:
            self._log("Redistribution skipped: fewer than 2 hosts")
            return []

        # Step 1: Calculate current storage per host
        host_storage = {}
        host_vms = {}
        host_by_name = {}

        for host in hosts:
            host_storage[host.name] = self.get_host_storage_consumption(host)
            host_vms[host.name] = self.get_powered_on_vms_sorted_by_size(host)
            host_by_name[host.name] = host

        total_storage = sum(host_storage.values())
        if total_storage == 0:
            self._log("Redistribution skipped: no VMs to balance")
            return []

        target_per_host = total_storage / len(hosts)

        # Log current distribution
        self._log("Current storage distribution:")
        for host_name, storage in sorted(host_storage.items()):
            pct = (storage / total_storage * 100) if total_storage > 0 else 0
            self._log(f"  {host_name}: {self._format_bytes(storage)} ({pct:.1f}%)")
        self._log(f"Target per host: ~{self._format_bytes(target_per_host)} (±{balance_threshold*100:.0f}%)")

        # Step 2: Identify overloaded and underloaded hosts
        overloaded = []
        underloaded = []

        for host_name, storage in host_storage.items():
            if storage > target_per_host * (1 + balance_threshold):
                overloaded.append((host_name, storage))
            elif storage < target_per_host * (1 - balance_threshold):
                underloaded.append((host_name, storage))

        if not overloaded or not underloaded:
            self._log("Redistribution skipped: storage already balanced")
            return []

        # Step 3: Generate migration plan
        migrations = []

        for over_host_name, over_storage in sorted(overloaded, key=lambda x: -x[1]):
            excess = over_storage - target_per_host
            vms = host_vms[over_host_name]

            for vm in vms:
                if len(migrations) >= max_migrations:
                    self._log(f"Migration limit reached ({max_migrations})")
                    break

                if excess <= 0:
                    break

                vm_size = self.get_vm_storage_size(vm)

                # Skip very large VMs
                if vm_size > skip_vms_larger_than_bytes:
                    self._log(f"Skipping large VM {vm.name} ({self._format_bytes(vm_size)})")
                    continue

                # Find best underloaded target
                for i, (under_host_name, under_storage) in enumerate(underloaded):
                    headroom = target_per_host - under_storage

                    # Check if target can accept this VM (allow 20% flexibility)
                    if vm_size <= headroom * 1.2:
                        target_host = host_by_name[under_host_name]

                        # Verify target has datastore space
                        if self._host_can_accept_vm(target_host, vm):
                            migrations.append({
                                "vm": vm,
                                "source_host": host_by_name[over_host_name],
                                "target_host": target_host,
                                "vm_size": vm_size,
                            })
                            excess -= vm_size
                            # Update underloaded tracking
                            underloaded[i] = (under_host_name, under_storage + vm_size)
                            break

            if len(migrations) >= max_migrations:
                break

        return migrations

    def redistribute_vms(
        self,
        cluster: vim.ClusterComputeResource,
        plan: list[dict],
        dry_run: bool = False,
        timeout_per_vm: Optional[int] = None,
    ) -> dict:
        """
        Execute a redistribution plan by migrating VMs.

        Args:
            cluster: vSphere cluster object
            plan: List of migration plans from calculate_redistribution_plan()
            dry_run: If True, only log what would happen
            timeout_per_vm: Timeout per VM migration

        Returns:
            Dictionary with redistribution results
        """
        result = {
            "total_planned": len(plan),
            "migrated": 0,
            "failed": 0,
            "skipped": 0,
            "migrations": [],
            "errors": [],
        }

        if not plan:
            self._log("No migrations to execute")
            return result

        self._log(f"Redistribution plan: {len(plan)} VMs to migrate")

        for i, migration in enumerate(plan, 1):
            vm = migration["vm"]
            source_host = migration["source_host"]
            target_host = migration["target_host"]
            vm_size = migration["vm_size"]

            self._log(
                f"  {i}. {vm.name} ({self._format_bytes(vm_size)}): "
                f"{source_host.name} → {target_host.name}"
            )

            if dry_run:
                result["skipped"] += 1
                continue

            try:
                # Determine migration type
                can_vmotion, _ = self.can_vmotion(vm, source_host, target_host)

                migration_result = self.migrate_vm(
                    vm,
                    target_host,
                    use_storage_vmotion=not can_vmotion,
                    timeout=timeout_per_vm,
                )
                result["migrations"].append(migration_result)
                result["migrated"] += 1

            except Exception as e:
                self._log(f"Migration failed for {vm.name}: {e}", "error")
                result["failed"] += 1
                result["errors"].append({
                    "vm_name": vm.name,
                    "error": str(e),
                })
                # Continue with remaining migrations

        if dry_run:
            self._log("[DRY-RUN] Redistribution skipped (dry-run mode)")
        else:
            self._log(
                f"Redistribution complete: {result['migrated']} migrated, "
                f"{result['failed']} failed"
            )

        return result

    def _format_bytes(self, bytes_value: int) -> str:
        """Format bytes as human-readable string."""
        for unit in ['B', 'KB', 'MB', 'GB', 'TB']:
            if abs(bytes_value) < 1024.0:
                return f"{bytes_value:.1f} {unit}"
            bytes_value /= 1024.0
        return f"{bytes_value:.1f} PB"

    # ==================== Single-Host Cluster VM Operations ====================

    def get_powered_on_vms(self, host: vim.HostSystem) -> list[vim.VirtualMachine]:
        """
        Get list of powered-on VMs on a host.

        Args:
            host: vSphere host object

        Returns:
            List of powered-on VM objects
        """
        vms = []
        if host.vm:
            for vm in host.vm:
                try:
                    if vm.runtime.powerState == vim.VirtualMachinePowerState.poweredOn:
                        vms.append(vm)
                except Exception:
                    continue
        return vms

    def shutdown_vm(
        self,
        vm: vim.VirtualMachine,
        timeout: int = 300,
        dry_run: bool = False,
    ) -> dict:
        """
        Gracefully shut down a VM using VMware Tools.

        Sends a guest OS shutdown signal via VMware Tools. Requires
        VMware Tools to be installed and running on the guest.

        Args:
            vm: VM to shut down
            timeout: Maximum time to wait for shutdown (seconds)
            dry_run: If True, only log what would happen

        Returns:
            Dictionary with shutdown result

        Raises:
            VMOperationError: If shutdown fails or times out
        """
        result = {
            "vm_name": vm.name,
            "vm_moid": vm._moId,
            "success": False,
            "error": None,
            "duration": None,
        }

        # Check if already powered off
        if vm.runtime.powerState == vim.VirtualMachinePowerState.poweredOff:
            self._log(f"VM {vm.name} - Already powered off")
            result["success"] = True
            return result

        if dry_run:
            self._log(f"[DRY-RUN] WOULD shut down VM {vm.name}")
            result["success"] = True
            return result

        # Check if VMware Tools is running
        tools_status = vm.guest.toolsRunningStatus
        if tools_status != "guestToolsRunning":
            raise VMOperationError(
                f"VMware Tools not running on {vm.name} (status: {tools_status}). "
                "Cannot perform graceful shutdown."
            )

        self._log(f"VM {vm.name} - Initiating guest shutdown")
        start_time = time.time()

        # Send shutdown command
        try:
            vm.ShutdownGuest()
        except Exception as e:
            raise VMOperationError(f"Failed to initiate shutdown for {vm.name}: {e}")

        # Wait for VM to power off
        while (time.time() - start_time) < timeout:
            try:
                if vm.runtime.powerState == vim.VirtualMachinePowerState.poweredOff:
                    duration = time.time() - start_time
                    result["success"] = True
                    result["duration"] = round(duration, 2)
                    self._log(f"VM {vm.name} - Shutdown complete in {int(duration)}s")
                    return result
            except Exception:
                pass
            time.sleep(5)

        raise VMOperationError(f"VM {vm.name} shutdown timed out after {timeout}s")

    def power_on_vm(
        self,
        vm: vim.VirtualMachine,
        timeout: int = 180,
        dry_run: bool = False,
    ) -> dict:
        """
        Power on a VM.

        Args:
            vm: VM to power on
            timeout: Maximum time to wait for power-on (seconds)
            dry_run: If True, only log what would happen

        Returns:
            Dictionary with power-on result

        Raises:
            VMOperationError: If power-on fails
        """
        result = {
            "vm_name": vm.name,
            "vm_moid": vm._moId,
            "success": False,
            "error": None,
            "duration": None,
        }

        # Check if already powered on
        if vm.runtime.powerState == vim.VirtualMachinePowerState.poweredOn:
            self._log(f"VM {vm.name} - Already powered on")
            result["success"] = True
            return result

        if dry_run:
            self._log(f"[DRY-RUN] WOULD power on VM {vm.name}")
            result["success"] = True
            return result

        self._log(f"VM {vm.name} - Powering on")
        start_time = time.time()

        try:
            task = vm.PowerOnVM_Task()
            self._wait_for_task(task, f"PowerOn {vm.name}", timeout)

            duration = time.time() - start_time
            result["success"] = True
            result["duration"] = round(duration, 2)
            self._log(f"VM {vm.name} - Powered on in {int(duration)}s")

        except Exception as e:
            raise VMOperationError(f"Failed to power on {vm.name}: {e}")

        return result

    def shutdown_all_vms(
        self,
        host: vim.HostSystem,
        timeout_per_vm: int = 300,
        dry_run: bool = False,
    ) -> dict:
        """
        Shut down all powered-on VMs on a host.

        Used for single-host clusters where VM migration is not possible.
        Records which VMs were powered on for later restart.

        Args:
            host: Host to shut down VMs on
            timeout_per_vm: Timeout per VM shutdown
            dry_run: If True, only log what would happen

        Returns:
            Dictionary with results including list of VMs that were powered on
        """
        result = {
            "host_name": host.name,
            "powered_on_vms": [],  # VMs that were on (for later restart)
            "shutdown_count": 0,
            "failed_count": 0,
            "skipped_count": 0,
            "errors": [],
        }

        vms = self.get_powered_on_vms(host)
        if not vms:
            self._log(f"Host {host.name} - No powered-on VMs to shut down")
            return result

        self._log(f"Host {host.name} - Shutting down {len(vms)} VMs")

        for vm in vms:
            # Record VM info before shutdown (for later restart)
            result["powered_on_vms"].append({
                "name": vm.name,
                "moid": vm._moId,
            })

            if dry_run:
                self._log(f"[DRY-RUN] WOULD shut down VM {vm.name}")
                result["shutdown_count"] += 1
                continue

            try:
                self.shutdown_vm(vm, timeout_per_vm, dry_run=False)
                result["shutdown_count"] += 1
            except VMOperationError as e:
                self._log(f"VM {vm.name} - Shutdown failed: {e}", "warning")
                result["failed_count"] += 1
                result["errors"].append({"vm_name": vm.name, "error": str(e)})
                # Continue with other VMs - don't fail entire operation

        if dry_run:
            self._log(f"[DRY-RUN] WOULD shut down {len(vms)} VMs total")
        else:
            self._log(
                f"Host {host.name} - VM shutdown complete: "
                f"{result['shutdown_count']} shut down, {result['failed_count']} failed"
            )

        return result

    def power_on_vms(
        self,
        vm_info_list: list[dict],
        timeout_per_vm: int = 180,
        dry_run: bool = False,
    ) -> dict:
        """
        Power on a list of VMs.

        Used after single-host cluster reboot to restore previously
        running VMs.

        Args:
            vm_info_list: List of {"name": ..., "moid": ...} from previous shutdown
            timeout_per_vm: Timeout per VM power-on
            dry_run: If True, only log what would happen

        Returns:
            Dictionary with power-on results
        """
        result = {
            "total": len(vm_info_list),
            "powered_on": 0,
            "failed": 0,
            "not_found": 0,
            "errors": [],
        }

        if not vm_info_list:
            self._log("No VMs to power on")
            return result

        self._log(f"Powering on {len(vm_info_list)} VMs")

        for vm_info in vm_info_list:
            vm_name = vm_info.get("name", "Unknown")
            vm_moid = vm_info.get("moid")

            if dry_run:
                self._log(f"[DRY-RUN] WOULD power on VM {vm_name}")
                result["powered_on"] += 1
                continue

            # Find VM by moid
            vm = self.client.get_vm_by_moid(vm_moid)
            if vm is None:
                self._log(f"VM {vm_name} not found (moid: {vm_moid})", "warning")
                result["not_found"] += 1
                result["errors"].append({
                    "vm_name": vm_name,
                    "error": "VM not found after reboot"
                })
                continue

            try:
                self.power_on_vm(vm, timeout_per_vm, dry_run=False)
                result["powered_on"] += 1
            except VMOperationError as e:
                self._log(f"VM {vm_name} - Power on failed: {e}", "warning")
                result["failed"] += 1
                result["errors"].append({"vm_name": vm_name, "error": str(e)})
                # Continue with remaining VMs

        if dry_run:
            self._log(f"[DRY-RUN] WOULD power on {len(vm_info_list)} VMs total")
        else:
            self._log(
                f"VM power-on complete: {result['powered_on']} powered on, "
                f"{result['failed']} failed, {result['not_found']} not found"
            )

        return result
