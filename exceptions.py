"""Custom exceptions for vCenter Reboot Manager."""


class VCenterRebootError(Exception):
    """Base exception for all vCenter reboot manager errors."""
    pass


class VCenterConnectionError(VCenterRebootError):
    """Failed to connect to vCenter server."""
    pass


class ClusterNotFoundError(VCenterRebootError):
    """Specified cluster was not found in vCenter."""
    pass


class HostOperationError(VCenterRebootError):
    """Error during host operation (maintenance mode, reboot, etc.)."""
    pass


class MaintenanceModeError(HostOperationError):
    """Failed to enter or exit maintenance mode."""
    pass


class HostRebootError(HostOperationError):
    """Failed to reboot host or host didn't come back online."""
    pass


class HostRebootTimeoutError(HostRebootError):
    """Host did not come back online within the timeout period."""
    pass


class VMOperationError(VCenterRebootError):
    """Error during VM operation (vMotion, storage vMotion)."""
    pass


class VMotionError(VMOperationError):
    """Failed to vMotion a VM."""
    pass


class StorageVMotionError(VMOperationError):
    """Failed to storage vMotion a VM."""
    pass


class JobError(VCenterRebootError):
    """Error related to job management."""
    pass


class JobNotFoundError(JobError):
    """Specified job was not found in the database."""
    pass


class JobAlreadyExistsError(JobError):
    """A job with the specified name already exists."""
    pass


class JobResumeError(JobError):
    """Failed to resume a job."""
    pass


class ConfigurationError(VCenterRebootError):
    """Error in configuration file."""
    pass


class VSANError(VCenterRebootError):
    """Error related to vSAN operations."""
    pass


class VSANHealthError(VSANError):
    """vSAN health check failed."""
    pass
