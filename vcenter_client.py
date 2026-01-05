"""vCenter API client for connecting to and interacting with vCenter Server."""

import atexit
import ssl
from typing import Any, Optional

from pyVim import connect
from pyVim.connect import SmartConnect, Disconnect
from pyVmomi import vim, vmodl

from .config import Config
from .exceptions import VCenterConnectionError, ClusterNotFoundError


class VCenterClient:
    """
    Client for interacting with vCenter Server.

    Manages connection lifecycle and provides methods for common operations.
    """

    def __init__(self, config: Config):
        """
        Initialize vCenter client.

        Args:
            config: Configuration object with vCenter connection details
        """
        self.config = config
        self._si: Optional[vim.ServiceInstance] = None
        self._content: Optional[vim.ServiceContent] = None

    @property
    def si(self) -> vim.ServiceInstance:
        """Get ServiceInstance, connecting if necessary."""
        if self._si is None:
            self.connect()
        return self._si

    @property
    def content(self) -> vim.ServiceContent:
        """Get ServiceContent for API operations."""
        if self._content is None:
            self._content = self.si.RetrieveContent()
        return self._content

    def connect(self) -> None:
        """
        Connect to vCenter Server.

        Raises:
            VCenterConnectionError: If connection fails
        """
        try:
            # Create SSL context
            ssl_context = None
            if not self.config.vcenter_ssl_verify:
                ssl_context = ssl.create_default_context()
                ssl_context.check_hostname = False
                ssl_context.verify_mode = ssl.CERT_NONE

            # Connect to vCenter
            self._si = SmartConnect(
                host=self.config.vcenter_host,
                user=self.config.vcenter_username,
                pwd=self.config.vcenter_password,
                port=self.config.vcenter_port,
                sslContext=ssl_context,
            )

            # Register disconnect on exit
            atexit.register(Disconnect, self._si)

        except vim.fault.InvalidLogin as e:
            raise VCenterConnectionError(f"Invalid credentials for vCenter: {e.msg}")
        except Exception as e:
            raise VCenterConnectionError(f"Failed to connect to vCenter {self.config.vcenter_host}: {e}")

    def disconnect(self) -> None:
        """Disconnect from vCenter Server."""
        if self._si:
            try:
                Disconnect(self._si)
            except Exception:
                pass  # Ignore errors on disconnect
            finally:
                self._si = None
                self._content = None

    def get_obj(self, vimtype: list, name: str) -> Optional[vim.ManagedObject]:
        """
        Get a vSphere managed object by name.

        Args:
            vimtype: List of vim types to search (e.g., [vim.ClusterComputeResource])
            name: Name of the object to find

        Returns:
            Managed object or None if not found
        """
        container = self.content.viewManager.CreateContainerView(
            self.content.rootFolder, vimtype, True
        )
        try:
            for obj in container.view:
                if obj.name == name:
                    return obj
        finally:
            container.Destroy()
        return None

    def get_obj_by_moid(self, vimtype: list, moid: str) -> Optional[vim.ManagedObject]:
        """
        Get a vSphere managed object by Managed Object ID.

        Args:
            vimtype: List of vim types to search
            moid: Managed Object ID

        Returns:
            Managed object or None if not found
        """
        container = self.content.viewManager.CreateContainerView(
            self.content.rootFolder, vimtype, True
        )
        try:
            for obj in container.view:
                if obj._moId == moid:
                    return obj
        finally:
            container.Destroy()
        return None

    def get_all_objects(self, vimtype: list) -> list:
        """
        Get all vSphere managed objects of specified type(s).

        Args:
            vimtype: List of vim types to retrieve

        Returns:
            List of managed objects
        """
        container = self.content.viewManager.CreateContainerView(
            self.content.rootFolder, vimtype, True
        )
        try:
            return list(container.view)
        finally:
            container.Destroy()

    def get_cluster(self, cluster_name: str) -> vim.ClusterComputeResource:
        """
        Get a cluster by name.

        Args:
            cluster_name: Name of the cluster

        Returns:
            Cluster object

        Raises:
            ClusterNotFoundError: If cluster is not found
        """
        cluster = self.get_obj([vim.ClusterComputeResource], cluster_name)
        if cluster is None:
            raise ClusterNotFoundError(f"Cluster '{cluster_name}' not found in vCenter")
        return cluster

    def get_cluster_by_moid(self, moid: str) -> Optional[vim.ClusterComputeResource]:
        """
        Get a cluster by Managed Object ID.

        Args:
            moid: Managed Object ID

        Returns:
            Cluster object or None
        """
        return self.get_obj_by_moid([vim.ClusterComputeResource], moid)

    def get_all_clusters(self) -> list[vim.ClusterComputeResource]:
        """
        Get all clusters in vCenter.

        Returns:
            List of cluster objects
        """
        return self.get_all_objects([vim.ClusterComputeResource])

    def get_host(self, host_name: str) -> Optional[vim.HostSystem]:
        """
        Get a host by name.

        Args:
            host_name: Name of the ESXi host

        Returns:
            Host object or None
        """
        return self.get_obj([vim.HostSystem], host_name)

    def get_host_by_moid(self, moid: str) -> Optional[vim.HostSystem]:
        """
        Get a host by Managed Object ID.

        Args:
            moid: Managed Object ID

        Returns:
            Host object or None
        """
        return self.get_obj_by_moid([vim.HostSystem], moid)

    def get_vm(self, vm_name: str) -> Optional[vim.VirtualMachine]:
        """
        Get a VM by name.

        Args:
            vm_name: Name of the virtual machine

        Returns:
            VM object or None
        """
        return self.get_obj([vim.VirtualMachine], vm_name)

    def get_vm_by_moid(self, moid: str) -> Optional[vim.VirtualMachine]:
        """
        Get a VM by Managed Object ID.

        Args:
            moid: Managed Object ID

        Returns:
            VM object or None
        """
        return self.get_obj_by_moid([vim.VirtualMachine], moid)

    def get_datastore(self, ds_name: str) -> Optional[vim.Datastore]:
        """
        Get a datastore by name.

        Args:
            ds_name: Name of the datastore

        Returns:
            Datastore object or None
        """
        return self.get_obj([vim.Datastore], ds_name)

    def wait_for_task(self, task: vim.Task, timeout: int = 3600) -> Any:
        """
        Wait for a vCenter task to complete.

        Args:
            task: vCenter task object
            timeout: Maximum time to wait in seconds

        Returns:
            Task result

        Raises:
            Exception: If task fails or times out
        """
        import time
        start_time = time.time()

        while True:
            if task.info.state == vim.TaskInfo.State.success:
                return task.info.result

            if task.info.state == vim.TaskInfo.State.error:
                error = task.info.error
                if hasattr(error, 'msg'):
                    raise Exception(f"Task failed: {error.msg}")
                raise Exception(f"Task failed: {error}")

            if time.time() - start_time > timeout:
                try:
                    task.CancelTask()
                except Exception:
                    pass
                raise Exception(f"Task timed out after {timeout} seconds")

            time.sleep(2)

    def get_vcenter_version(self) -> str:
        """Get vCenter Server version."""
        return self.content.about.version

    def get_vcenter_build(self) -> str:
        """Get vCenter Server build number."""
        return self.content.about.build

    def test_connection(self) -> dict:
        """
        Test vCenter connection and return server info.

        Returns:
            Dictionary with vCenter info
        """
        about = self.content.about
        return {
            "name": about.name,
            "version": about.version,
            "build": about.build,
            "os_type": about.osType,
            "api_version": about.apiVersion,
        }

    def __enter__(self) -> "VCenterClient":
        self.connect()
        return self

    def __exit__(self, exc_type, exc_val, exc_tb) -> None:
        self.disconnect()

    def __repr__(self) -> str:
        status = "connected" if self._si else "disconnected"
        return f"VCenterClient({self.config.vcenter_host}, {status})"
