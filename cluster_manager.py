"""Cluster management operations for vCenter Reboot Manager.

Handles cluster type detection (vSAN vs non-vSAN), shared storage detection,
and cluster-level operations.
"""

from typing import Optional
from pyVmomi import vim

from .db.models import ClusterType
from .exceptions import VSANHealthError
from .logger import JobLogger


class ClusterManager:
    """
    Manager for cluster-level operations.

    Provides methods for detecting cluster types, checking health,
    and managing cluster-level resources.
    """

    def __init__(self, logger: Optional[JobLogger] = None):
        """
        Initialize cluster manager.

        Args:
            logger: Optional logger instance
        """
        self.logger = logger

    def _log(self, message: str, level: str = "info") -> None:
        """Log a message if logger is available."""
        if self.logger:
            getattr(self.logger, level)(message)

    def is_vsan_cluster(self, cluster: vim.ClusterComputeResource) -> bool:
        """
        Check if a cluster has vSAN enabled.

        Args:
            cluster: vSphere cluster object

        Returns:
            True if vSAN is enabled, False otherwise
        """
        try:
            config = cluster.configurationEx
            if hasattr(config, "vsanConfigInfo") and config.vsanConfigInfo:
                return config.vsanConfigInfo.enabled
        except Exception as e:
            self._log(f"Error checking vSAN status for cluster {cluster.name}: {e}", "warning")
        return False

    def get_cluster_type(self, cluster: vim.ClusterComputeResource) -> str:
        """
        Determine the cluster type.

        Args:
            cluster: vSphere cluster object

        Returns:
            ClusterType.VSAN or ClusterType.NON_VSAN
        """
        if self.is_vsan_cluster(cluster):
            return ClusterType.VSAN
        return ClusterType.NON_VSAN

    def has_shared_storage(self, cluster: vim.ClusterComputeResource) -> bool:
        """
        Check if cluster has shared storage accessible by multiple hosts.

        This is used to determine whether vMotion (shared storage) or
        storage vMotion (no shared storage) should be used.

        Args:
            cluster: vSphere cluster object

        Returns:
            True if shared storage exists, False otherwise
        """
        # Map datastore names to list of hosts that can access them
        datastore_hosts: dict[str, list[str]] = {}

        for host in cluster.host:
            if host.runtime.connectionState != "connected":
                continue

            for ds in host.datastore:
                ds_name = ds.name
                if ds_name not in datastore_hosts:
                    datastore_hosts[ds_name] = []
                datastore_hosts[ds_name].append(host.name)

        # Check if any datastore is accessible by more than one host
        for ds_name, hosts in datastore_hosts.items():
            if len(hosts) > 1:
                self._log(f"Found shared datastore: {ds_name} (accessible by {len(hosts)} hosts)")
                return True

        self._log("No shared storage found in cluster")
        return False

    def get_shared_datastores(self, cluster: vim.ClusterComputeResource) -> list[vim.Datastore]:
        """
        Get list of shared datastores in the cluster.

        Args:
            cluster: vSphere cluster object

        Returns:
            List of shared datastore objects
        """
        datastore_hosts: dict[str, tuple[vim.Datastore, list]] = {}

        for host in cluster.host:
            if host.runtime.connectionState != "connected":
                continue

            for ds in host.datastore:
                ds_name = ds.name
                if ds_name not in datastore_hosts:
                    datastore_hosts[ds_name] = (ds, [])
                datastore_hosts[ds_name][1].append(host)

        # Return datastores accessible by multiple hosts
        shared = []
        for ds_name, (ds, hosts) in datastore_hosts.items():
            if len(hosts) > 1:
                shared.append(ds)

        return shared

    def get_hosts_in_cluster(self, cluster: vim.ClusterComputeResource) -> list[vim.HostSystem]:
        """
        Get all hosts in a cluster.

        Args:
            cluster: vSphere cluster object

        Returns:
            List of host objects
        """
        return list(cluster.host) if cluster.host else []

    def get_connected_hosts(self, cluster: vim.ClusterComputeResource) -> list[vim.HostSystem]:
        """
        Get all connected hosts in a cluster.

        Args:
            cluster: vSphere cluster object

        Returns:
            List of connected host objects
        """
        hosts = []
        for host in cluster.host:
            if host.runtime.connectionState == "connected":
                hosts.append(host)
        return hosts

    def get_cluster_info(self, cluster: vim.ClusterComputeResource) -> dict:
        """
        Get detailed information about a cluster.

        Args:
            cluster: vSphere cluster object

        Returns:
            Dictionary with cluster details
        """
        hosts = self.get_hosts_in_cluster(cluster)
        connected_hosts = self.get_connected_hosts(cluster)

        # Count VMs
        vm_count = 0
        for host in hosts:
            if host.vm:
                vm_count += len(host.vm)

        info = {
            "name": cluster.name,
            "moid": cluster._moId,
            "type": self.get_cluster_type(cluster),
            "host_count": len(hosts),
            "connected_host_count": len(connected_hosts),
            "vm_count": vm_count,
            "has_shared_storage": self.has_shared_storage(cluster),
        }

        # Add DRS info if available
        if hasattr(cluster.configuration, "drsConfig"):
            drs = cluster.configuration.drsConfig
            info["drs_enabled"] = drs.enabled
            info["drs_automation_level"] = str(drs.defaultVmBehavior) if drs.enabled else None

        # Add HA info if available
        if hasattr(cluster.configuration, "dasConfig"):
            ha = cluster.configuration.dasConfig
            info["ha_enabled"] = ha.enabled

        return info

    def check_vsan_health(self, cluster: vim.ClusterComputeResource) -> dict:
        """
        Check vSAN cluster health.

        Args:
            cluster: vSphere cluster object

        Returns:
            Dictionary with health status

        Raises:
            VSANHealthError: If vSAN health check fails
        """
        if not self.is_vsan_cluster(cluster):
            return {"vsan_enabled": False}

        try:
            # Basic vSAN health check via cluster status
            vsan_config = cluster.configurationEx.vsanConfigInfo

            health = {
                "vsan_enabled": True,
                "default_config": vsan_config.defaultConfig if vsan_config else None,
            }

            # Check host contribution to vSAN
            hosts_in_vsan = 0
            for host in cluster.host:
                if host.runtime.connectionState == "connected":
                    try:
                        vsan_system = host.configManager.vsanSystem
                        if vsan_system and vsan_system.config:
                            if vsan_system.config.enabled:
                                hosts_in_vsan += 1
                    except Exception:
                        pass

            health["hosts_in_vsan"] = hosts_in_vsan
            health["total_hosts"] = len(self.get_connected_hosts(cluster))

            return health

        except Exception as e:
            raise VSANHealthError(f"Failed to check vSAN health: {e}")

    def is_cluster_healthy(self, cluster: vim.ClusterComputeResource) -> tuple[bool, str]:
        """
        Check if cluster is in a healthy state for maintenance operations.

        Args:
            cluster: vSphere cluster object

        Returns:
            Tuple of (is_healthy, reason)
        """
        connected_hosts = self.get_connected_hosts(cluster)

        # Need at least 2 connected hosts for rolling reboot
        if len(connected_hosts) < 2:
            return False, f"Only {len(connected_hosts)} connected hosts (need at least 2)"

        # Check if any hosts are already in maintenance mode
        maintenance_count = 0
        for host in connected_hosts:
            if host.runtime.inMaintenanceMode:
                maintenance_count += 1

        # If too many hosts already in maintenance, wait
        if maintenance_count >= len(connected_hosts) - 1:
            return False, f"{maintenance_count} hosts already in maintenance mode"

        # For vSAN clusters, verify vSAN is healthy
        if self.is_vsan_cluster(cluster):
            try:
                health = self.check_vsan_health(cluster)
                if health.get("hosts_in_vsan", 0) < 2:
                    return False, "Less than 2 hosts contributing to vSAN"
            except VSANHealthError as e:
                return False, f"vSAN health check failed: {e}"

        return True, "Cluster is healthy"

    def get_drs_automation_level(
        self, cluster: vim.ClusterComputeResource
    ) -> Optional[str]:
        """
        Get the DRS automation level for a cluster.

        Args:
            cluster: vSphere cluster object

        Returns:
            DRS automation level string or None if DRS is disabled
        """
        try:
            drs_config = cluster.configuration.drsConfig
            if drs_config.enabled:
                return str(drs_config.defaultVmBehavior)
        except Exception:
            pass
        return None

    def is_drs_enabled(self, cluster: vim.ClusterComputeResource) -> bool:
        """
        Check if DRS is enabled for a cluster.

        Args:
            cluster: vSphere cluster object

        Returns:
            True if DRS is enabled
        """
        try:
            return cluster.configuration.drsConfig.enabled
        except Exception:
            return False

    def is_ha_enabled(self, cluster: vim.ClusterComputeResource) -> bool:
        """
        Check if HA is enabled for a cluster.

        Args:
            cluster: vSphere cluster object

        Returns:
            True if HA is enabled
        """
        try:
            return cluster.configuration.dasConfig.enabled
        except Exception:
            return False
