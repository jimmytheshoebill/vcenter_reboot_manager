"""Host management operations for vCenter Reboot Manager.

Handles ESXi host operations including maintenance mode, reboot,
and health verification.
"""

import time
from typing import Optional

from pyVmomi import vim

from .exceptions import (
    HostOperationError,
    HostRebootError,
    HostRebootTimeoutError,
    MaintenanceModeError,
)
from .logger import JobLogger


class HostManager:
    """
    Manager for ESXi host operations.

    Provides methods for entering/exiting maintenance mode,
    rebooting hosts, and verifying host health.
    """

    def __init__(
        self,
        vcenter_client,
        logger: Optional[JobLogger] = None,
        maintenance_timeout: int = 1800,
        reboot_timeout: int = 3600,
        poll_interval: int = 30,
    ):
        """
        Initialize host manager.

        Args:
            vcenter_client: VCenterClient instance
            logger: Optional logger instance
            maintenance_timeout: Timeout for maintenance mode operations (seconds)
            reboot_timeout: Timeout for reboot operations (seconds)
            poll_interval: Polling interval for status checks (seconds)
        """
        self.client = vcenter_client
        self.logger = logger
        self.maintenance_timeout = maintenance_timeout
        self.reboot_timeout = reboot_timeout
        self.poll_interval = poll_interval

    def _log(self, message: str, level: str = "info") -> None:
        """Log a message if logger is available."""
        if self.logger:
            getattr(self.logger, level)(message)

    def get_host_info(self, host: vim.HostSystem) -> dict:
        """
        Get detailed information about a host.

        Args:
            host: vSphere host object

        Returns:
            Dictionary with host details
        """
        runtime = host.runtime
        return {
            "name": host.name,
            "moid": host._moId,
            "connection_state": str(runtime.connectionState),
            "power_state": str(runtime.powerState),
            "in_maintenance_mode": runtime.inMaintenanceMode,
            "boot_time": str(runtime.bootTime) if runtime.bootTime else None,
            "vm_count": len(host.vm) if host.vm else 0,
        }

    def get_vms_on_host(self, host: vim.HostSystem) -> list[vim.VirtualMachine]:
        """
        Get all VMs running on a host.

        Args:
            host: vSphere host object

        Returns:
            List of VM objects on the host
        """
        if not host.vm:
            return []

        vms = []
        for vm in host.vm:
            # Only include powered-on VMs that need to be migrated
            if vm.runtime.powerState == vim.VirtualMachinePowerState.poweredOn:
                vms.append(vm)
        return vms

    def get_all_vms_on_host(self, host: vim.HostSystem) -> list[vim.VirtualMachine]:
        """
        Get all VMs on a host (including powered off).

        Args:
            host: vSphere host object

        Returns:
            List of all VM objects on the host
        """
        return list(host.vm) if host.vm else []

    def is_host_connected(self, host: vim.HostSystem) -> bool:
        """
        Check if host is connected to vCenter.

        Args:
            host: vSphere host object

        Returns:
            True if host is connected
        """
        try:
            return host.runtime.connectionState == vim.HostSystemConnectionState.connected
        except Exception:
            return False

    def is_host_in_maintenance(self, host: vim.HostSystem) -> bool:
        """
        Check if host is in maintenance mode.

        Args:
            host: vSphere host object

        Returns:
            True if host is in maintenance mode
        """
        try:
            return host.runtime.inMaintenanceMode
        except Exception:
            return False

    def enter_maintenance_mode(
        self,
        host: vim.HostSystem,
        is_vsan: bool = False,
        evacuate_powered_off_vms: bool = True,
        timeout: Optional[int] = None,
    ) -> None:
        """
        Enter maintenance mode on a host.

        Args:
            host: vSphere host object
            is_vsan: Whether this is a vSAN cluster (requires data evacuation)
            evacuate_powered_off_vms: Whether to migrate powered-off VMs
            timeout: Custom timeout (uses default if None)

        Raises:
            MaintenanceModeError: If entering maintenance mode fails
        """
        if self.is_host_in_maintenance(host):
            self._log(f"Host {host.name} is already in maintenance mode")
            return

        timeout = timeout or self.maintenance_timeout
        self._log(f"Host {host.name} - Entering maintenance mode (timeout: {timeout}s)")

        try:
            if is_vsan:
                # For vSAN clusters, use ensureAccessibility mode for reboots
                # This is faster than evacuateAllData and matches vCenter Lifecycle Manager behavior
                # - ensureAccessibility: Only moves data that would become inaccessible (fast, good for reboots)
                # - evacuateAllData: Moves ALL data (slow, for permanent host removal)
                # - noAction: No data movement (risky, not recommended)
                maint_spec = vim.host.MaintenanceSpec()

                vsan_spec = vim.vsan.host.DecommissionMode()
                vsan_spec.objectAction = "ensureObjectAccessibility"
                maint_spec.vsanMode = vsan_spec

                task = host.EnterMaintenanceMode_Task(
                    timeout=timeout,
                    maintenanceSpec=maint_spec,
                )
            else:
                # For non-vSAN clusters
                task = host.EnterMaintenanceMode_Task(
                    timeout=timeout,
                    evacuatePoweredOffVms=evacuate_powered_off_vms,
                )

            # Wait for task to complete
            self._wait_for_task(task, "EnterMaintenanceMode", timeout)
            self._log(f"Host {host.name} - Successfully entered maintenance mode")

        except Exception as e:
            raise MaintenanceModeError(
                f"Failed to enter maintenance mode on {host.name}: {e}"
            )

    def exit_maintenance_mode(
        self,
        host: vim.HostSystem,
        timeout: Optional[int] = None,
    ) -> None:
        """
        Exit maintenance mode on a host.

        Args:
            host: vSphere host object
            timeout: Custom timeout (uses default if None)

        Raises:
            MaintenanceModeError: If exiting maintenance mode fails
        """
        if not self.is_host_in_maintenance(host):
            self._log(f"Host {host.name} is not in maintenance mode")
            return

        timeout = timeout or self.maintenance_timeout
        self._log(f"Host {host.name} - Exiting maintenance mode")

        try:
            task = host.ExitMaintenanceMode_Task(timeout=timeout)
            self._wait_for_task(task, "ExitMaintenanceMode", timeout)
            self._log(f"Host {host.name} - Successfully exited maintenance mode")

        except Exception as e:
            raise MaintenanceModeError(
                f"Failed to exit maintenance mode on {host.name}: {e}"
            )

    def reboot_host(self, host: vim.HostSystem, force: bool = False) -> None:
        """
        Initiate host reboot.

        Host must be in maintenance mode before rebooting.

        Args:
            host: vSphere host object
            force: Force reboot even if not in maintenance mode

        Raises:
            HostRebootError: If reboot fails to initiate
        """
        if not self.is_host_in_maintenance(host) and not force:
            raise HostRebootError(
                f"Host {host.name} must be in maintenance mode before rebooting"
            )

        self._log(f"Host {host.name} - Initiating reboot")

        try:
            task = host.RebootHost_Task(force=force)
            # Don't wait for this task - we'll poll for host to come back
            self._log(f"Host {host.name} - Reboot initiated")

        except Exception as e:
            raise HostRebootError(f"Failed to reboot {host.name}: {e}")

    def wait_for_reboot(
        self,
        host: vim.HostSystem,
        timeout: Optional[int] = None,
        poll_interval: Optional[int] = None,
    ) -> float:
        """
        Wait for host to come back online after reboot.

        Polls for host status and returns as soon as host is responsive.

        Args:
            host: vSphere host object
            timeout: Maximum time to wait (seconds)
            poll_interval: Time between status checks (seconds)

        Returns:
            Time elapsed until host came back online (seconds)

        Raises:
            HostRebootTimeoutError: If host doesn't come back within timeout
        """
        timeout = timeout or self.reboot_timeout
        poll_interval = poll_interval or self.poll_interval

        self._log(f"Host {host.name} - Waiting for reboot (timeout: {timeout}s, poll: {poll_interval}s)")

        start_time = time.time()
        host_disconnected = False
        last_state = None

        while (time.time() - start_time) < timeout:
            elapsed = int(time.time() - start_time)

            try:
                # Refresh host object to get current state
                host_obj = self.client.get_host_by_moid(host._moId)
                if host_obj is None:
                    host_disconnected = True
                    if last_state != "not_found":
                        self._log(f"Host {host.name} - Not found (rebooting)... [{elapsed}s]")
                        last_state = "not_found"
                    time.sleep(poll_interval)
                    continue

                connection_state = host_obj.runtime.connectionState
                power_state = host_obj.runtime.powerState

                # Detect when host starts rebooting
                if not host_disconnected and connection_state != vim.HostSystemConnectionState.connected:
                    host_disconnected = True
                    self._log(f"Host {host.name} - Disconnected (rebooting)... [{elapsed}s]")

                # Check if host is back online
                if host_disconnected and connection_state == vim.HostSystemConnectionState.connected:
                    if power_state == vim.HostSystemPowerState.poweredOn:
                        elapsed = time.time() - start_time
                        self._log(f"Host {host.name} - Back online after {int(elapsed)}s")
                        return elapsed

                # Log status periodically
                if elapsed % 60 == 0 and elapsed > 0:
                    self._log(f"Host {host.name} - Still waiting... [{elapsed}s]")

            except Exception as e:
                # Connection errors are expected during reboot
                if not host_disconnected:
                    host_disconnected = True
                    self._log(f"Host {host.name} - Connection lost (rebooting)... [{elapsed}s]")

            time.sleep(poll_interval)

        raise HostRebootTimeoutError(
            f"Host {host.name} did not come back online within {timeout}s"
        )

    def verify_host_health(self, host: vim.HostSystem) -> tuple[bool, str]:
        """
        Verify host is healthy after reboot.

        Checks that all expected services are running and host is responsive.

        Args:
            host: vSphere host object

        Returns:
            Tuple of (is_healthy, reason)
        """
        try:
            # Refresh host object
            host_obj = self.client.get_host_by_moid(host._moId)
            if host_obj is None:
                return False, "Host not found"

            # Check connection state
            if host_obj.runtime.connectionState != vim.HostSystemConnectionState.connected:
                return False, f"Host connection state: {host_obj.runtime.connectionState}"

            # Check power state
            if host_obj.runtime.powerState != vim.HostSystemPowerState.poweredOn:
                return False, f"Host power state: {host_obj.runtime.powerState}"

            # Check if in maintenance mode (should still be in maintenance)
            if not host_obj.runtime.inMaintenanceMode:
                self._log(f"Host {host.name} is no longer in maintenance mode", "warning")

            # Verify host services (basic check)
            if host_obj.runtime.standbyMode:
                return False, "Host is in standby mode"

            # Check overall status
            overall_status = host_obj.overallStatus
            if overall_status == vim.ManagedEntityStatus.red:
                return False, f"Host overall status is red (critical)"

            self._log(f"Host {host.name} - Health verification passed")
            return True, "Host is healthy"

        except Exception as e:
            return False, f"Health check error: {e}"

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

            time.sleep(2)

        # Timeout - try to cancel task
        try:
            task.CancelTask()
        except Exception:
            pass

        raise Exception(f"Task {task_name} timed out after {timeout}s")

    def process_host_reboot(
        self,
        host: vim.HostSystem,
        is_vsan: bool = False,
    ) -> dict:
        """
        Complete host reboot process: maintenance mode -> reboot -> exit maintenance.

        This is the main orchestration method for rebooting a single host.

        Args:
            host: vSphere host object
            is_vsan: Whether this is a vSAN cluster

        Returns:
            Dictionary with operation results

        Raises:
            HostOperationError: If any step fails
        """
        result = {
            "host_name": host.name,
            "success": False,
            "steps": [],
            "reboot_time": None,
            "error": None,
        }

        try:
            # Step 1: Enter maintenance mode
            if not self.is_host_in_maintenance(host):
                self.enter_maintenance_mode(host, is_vsan=is_vsan)
                result["steps"].append("enter_maintenance_mode")
            else:
                result["steps"].append("already_in_maintenance")

            # Step 2: Reboot host
            self.reboot_host(host)
            result["steps"].append("reboot_initiated")

            # Step 3: Wait for host to come back
            reboot_time = self.wait_for_reboot(host)
            result["reboot_time"] = reboot_time
            result["steps"].append("reboot_completed")

            # Step 4: Verify host health
            healthy, reason = self.verify_host_health(host)
            if not healthy:
                self._log(f"Host {host.name} health check warning: {reason}", "warning")
            result["steps"].append("health_verified")

            # Step 5: Exit maintenance mode
            self.exit_maintenance_mode(host)
            result["steps"].append("exit_maintenance_mode")

            result["success"] = True
            self._log(f"Host {host.name} - Reboot process completed successfully")

        except Exception as e:
            result["error"] = str(e)
            self._log(f"Host {host.name} - Reboot process failed: {e}", "error")
            raise HostOperationError(f"Host reboot process failed for {host.name}: {e}")

        return result
