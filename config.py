"""Configuration management for vCenter Reboot Manager."""

import os
from pathlib import Path
from typing import Any

import yaml

from .exceptions import ConfigurationError


class Config:
    """Configuration manager for loading and accessing config values."""

    DEFAULT_CONFIG = {
        "vcenter": {
            "host": "",
            "username": "",
            "password": "",
            "port": 443,
            "ssl_verify": False,
        },
        "timeouts": {
            "reboot_wait": 3600,  # 60 minutes
            "maintenance_mode": 1800,  # 30 minutes
            "vm_migration": 1800,  # 30 minutes
            "poll_interval": 30,  # seconds
        },
        "retry": {
            "max_attempts": 3,
            "backoff_multiplier": 2,
        },
        "database": {
            "path": "./vcenter_reboot_jobs.db",
        },
        "logging": {
            "directory": "./logs",
            "level": "INFO",
            "max_size_mb": 50,
            "backup_count": 5,
        },
        "redistribution": {
            "enabled": True,
            "balance_threshold": 0.10,
            "max_migrations_per_cluster": 25,
            "skip_vms_larger_than_gb": 1000,
        },
    }

    def __init__(self, config_path: str | Path | None = None):
        """
        Initialize configuration from file.

        Args:
            config_path: Path to YAML config file. If None, uses defaults.
        """
        self._config = self._deep_copy(self.DEFAULT_CONFIG)
        self._config_path = Path(config_path) if config_path else None

        if config_path:
            self._load_from_file(config_path)

    def _deep_copy(self, obj: dict) -> dict:
        """Create a deep copy of a nested dictionary."""
        if isinstance(obj, dict):
            return {k: self._deep_copy(v) for k, v in obj.items()}
        elif isinstance(obj, list):
            return [self._deep_copy(item) for item in obj]
        return obj

    def _load_from_file(self, config_path: str | Path) -> None:
        """Load configuration from YAML file."""
        path = Path(config_path)

        if not path.exists():
            raise ConfigurationError(f"Configuration file not found: {path}")

        try:
            with open(path, "r") as f:
                file_config = yaml.safe_load(f) or {}
        except yaml.YAMLError as e:
            raise ConfigurationError(f"Invalid YAML in config file: {e}")

        # Merge file config with defaults
        self._merge_config(self._config, file_config)

        # Validate required fields
        self._validate()

    def _merge_config(self, base: dict, override: dict) -> None:
        """Recursively merge override config into base config."""
        for key, value in override.items():
            if key in base and isinstance(base[key], dict) and isinstance(value, dict):
                self._merge_config(base[key], value)
            else:
                base[key] = value

    def _validate(self) -> None:
        """Validate configuration has required fields."""
        vcenter = self._config.get("vcenter", {})

        if not vcenter.get("host"):
            raise ConfigurationError("vcenter.host is required in configuration")
        if not vcenter.get("username"):
            raise ConfigurationError("vcenter.username is required in configuration")
        if not vcenter.get("password"):
            raise ConfigurationError("vcenter.password is required in configuration")

    def get(self, key: str, default: Any = None) -> Any:
        """
        Get a configuration value using dot notation.

        Args:
            key: Configuration key (e.g., "vcenter.host" or "timeouts.reboot_wait")
            default: Default value if key not found

        Returns:
            Configuration value or default
        """
        keys = key.split(".")
        value = self._config

        for k in keys:
            if isinstance(value, dict) and k in value:
                value = value[k]
            else:
                return default

        return value

    @property
    def vcenter_host(self) -> str:
        """Get vCenter host."""
        return self.get("vcenter.host", "")

    @property
    def vcenter_username(self) -> str:
        """Get vCenter username."""
        return self.get("vcenter.username", "")

    @property
    def vcenter_password(self) -> str:
        """Get vCenter password."""
        return self.get("vcenter.password", "")

    @property
    def vcenter_port(self) -> int:
        """Get vCenter port."""
        return self.get("vcenter.port", 443)

    @property
    def vcenter_ssl_verify(self) -> bool:
        """Get vCenter SSL verification setting."""
        return self.get("vcenter.ssl_verify", False)

    @property
    def reboot_timeout(self) -> int:
        """Get reboot wait timeout in seconds."""
        return self.get("timeouts.reboot_wait", 3600)

    @property
    def maintenance_timeout(self) -> int:
        """Get maintenance mode timeout in seconds."""
        return self.get("timeouts.maintenance_mode", 1800)

    @property
    def vm_migration_timeout(self) -> int:
        """Get VM migration timeout in seconds."""
        return self.get("timeouts.vm_migration", 900)

    @property
    def vm_shutdown_timeout(self) -> int:
        """Get VM shutdown timeout in seconds (for single-host clusters)."""
        return self.get("timeouts.vm_shutdown", 300)

    @property
    def vm_power_on_timeout(self) -> int:
        """Get VM power-on timeout in seconds (for single-host clusters)."""
        return self.get("timeouts.vm_power_on", 180)

    @property
    def poll_interval(self) -> int:
        """Get polling interval in seconds."""
        return self.get("timeouts.poll_interval", 30)

    @property
    def max_retry_attempts(self) -> int:
        """Get maximum retry attempts."""
        return self.get("retry.max_attempts", 3)

    @property
    def retry_backoff_multiplier(self) -> int:
        """Get retry backoff multiplier."""
        return self.get("retry.backoff_multiplier", 2)

    @property
    def database_path(self) -> Path:
        """Get database file path."""
        db_path = self.get("database.path", "./vcenter_reboot_jobs.db")
        path = Path(db_path)

        # If relative path and config file exists, make relative to config file
        if not path.is_absolute() and self._config_path:
            path = self._config_path.parent / path

        return path

    @property
    def log_directory(self) -> Path:
        """Get log directory path."""
        log_dir = self.get("logging.directory", "./logs")
        path = Path(log_dir)

        # If relative path and config file exists, make relative to config file
        if not path.is_absolute() and self._config_path:
            path = self._config_path.parent / path

        return path

    @property
    def log_level(self) -> str:
        """Get log level."""
        return self.get("logging.level", "INFO")

    @property
    def log_max_size_bytes(self) -> int:
        """Get max log file size in bytes."""
        mb = self.get("logging.max_size_mb", 50)
        return mb * 1024 * 1024

    @property
    def log_backup_count(self) -> int:
        """Get number of log backup files to keep."""
        return self.get("logging.backup_count", 5)

    @property
    def redistribution_enabled(self) -> bool:
        """Get whether post-reboot VM redistribution is enabled."""
        return self.get("redistribution.enabled", True)

    @property
    def redistribution_threshold(self) -> float:
        """Get balance threshold for triggering redistribution (0.10 = 10%)."""
        return self.get("redistribution.balance_threshold", 0.10)

    @property
    def redistribution_max_migrations(self) -> int:
        """Get maximum migrations per cluster during redistribution."""
        return self.get("redistribution.max_migrations_per_cluster", 20)

    @property
    def redistribution_skip_large_vms_gb(self) -> int:
        """Get size threshold for skipping large VMs (in GB)."""
        return self.get("redistribution.skip_vms_larger_than_gb", 500)

    def to_dict(self) -> dict:
        """Return configuration as dictionary (with password masked)."""
        config = self._deep_copy(self._config)
        if "vcenter" in config and "password" in config["vcenter"]:
            config["vcenter"]["password"] = "********"
        return config

    def __repr__(self) -> str:
        return f"Config(path={self._config_path})"
