"""Logging setup for vCenter Reboot Manager.

Provides dual output logging:
- Console: Live colored output for monitoring
- File: Detailed timestamped logs for later review
"""

import logging
import sys
from logging.handlers import RotatingFileHandler
from pathlib import Path
from typing import Optional


# ANSI color codes for console output
class Colors:
    """ANSI color codes for terminal output."""
    RESET = "\033[0m"
    RED = "\033[31m"
    GREEN = "\033[32m"
    YELLOW = "\033[33m"
    BLUE = "\033[34m"
    MAGENTA = "\033[35m"
    CYAN = "\033[36m"
    WHITE = "\033[37m"
    BOLD = "\033[1m"


class ColoredFormatter(logging.Formatter):
    """Custom formatter that adds colors to console output based on log level."""

    LEVEL_COLORS = {
        logging.DEBUG: Colors.CYAN,
        logging.INFO: Colors.GREEN,
        logging.WARNING: Colors.YELLOW,
        logging.ERROR: Colors.RED,
        logging.CRITICAL: Colors.BOLD + Colors.RED,
    }

    def __init__(self, fmt: Optional[str] = None, datefmt: Optional[str] = None):
        super().__init__(fmt or "%(asctime)s | %(levelname)-8s | %(message)s", datefmt)

    def format(self, record: logging.LogRecord) -> str:
        # Get the color for this level
        color = self.LEVEL_COLORS.get(record.levelno, Colors.WHITE)

        # Create a copy of the record to avoid modifying the original
        colored_record = logging.LogRecord(
            name=record.name,
            level=record.levelno,
            pathname=record.pathname,
            lineno=record.lineno,
            msg=record.msg,
            args=record.args,
            exc_info=record.exc_info,
        )

        # Colorize the level name
        colored_record.levelname = f"{color}{record.levelname}{Colors.RESET}"

        # Format and return
        return super().format(colored_record)


class JobLogger:
    """Logger wrapper for job-specific logging with cluster context."""

    def __init__(self, logger: logging.Logger, cluster_name: Optional[str] = None):
        self._logger = logger
        self._cluster_name = cluster_name

    def _format_message(self, message: str) -> str:
        """Format message with optional cluster prefix."""
        if self._cluster_name:
            return f"[{self._cluster_name}] {message}"
        return message

    def with_cluster(self, cluster_name: str) -> "JobLogger":
        """Create a new logger with cluster context."""
        return JobLogger(self._logger, cluster_name)

    def debug(self, message: str, *args, **kwargs) -> None:
        """Log debug message."""
        self._logger.debug(self._format_message(message), *args, **kwargs)

    def info(self, message: str, *args, **kwargs) -> None:
        """Log info message."""
        self._logger.info(self._format_message(message), *args, **kwargs)

    def warning(self, message: str, *args, **kwargs) -> None:
        """Log warning message."""
        self._logger.warning(self._format_message(message), *args, **kwargs)

    def error(self, message: str, *args, **kwargs) -> None:
        """Log error message."""
        self._logger.error(self._format_message(message), *args, **kwargs)

    def critical(self, message: str, *args, **kwargs) -> None:
        """Log critical message."""
        self._logger.critical(self._format_message(message), *args, **kwargs)

    def exception(self, message: str, *args, **kwargs) -> None:
        """Log exception with traceback."""
        self._logger.exception(self._format_message(message), *args, **kwargs)


def setup_logging(
    job_name: str,
    log_dir: Path,
    log_level: str = "INFO",
    max_bytes: int = 50 * 1024 * 1024,  # 50MB
    backup_count: int = 5,
    console_enabled: bool = True,
) -> JobLogger:
    """
    Configure dual console + file logging for a job.

    Args:
        job_name: Name of the job (used for log file naming)
        log_dir: Directory to store log files
        log_level: Minimum log level for file output (DEBUG, INFO, WARNING, ERROR)
        max_bytes: Maximum size of log file before rotation
        backup_count: Number of backup log files to keep
        console_enabled: Whether to output to console

    Returns:
        JobLogger instance for the job
    """
    # Ensure log directory exists
    log_dir.mkdir(parents=True, exist_ok=True)

    # Create logger
    logger = logging.getLogger(f"vcenter_reboot.{job_name}")
    logger.setLevel(logging.DEBUG)  # Capture all levels, handlers will filter

    # Remove any existing handlers to avoid duplicates on resume
    logger.handlers.clear()

    # File handler - detailed logs for review
    log_file = log_dir / f"{job_name}.log"
    file_handler = RotatingFileHandler(
        log_file,
        maxBytes=max_bytes,
        backupCount=backup_count,
        encoding="utf-8",
    )
    file_handler.setLevel(getattr(logging, log_level.upper(), logging.INFO))
    file_handler.setFormatter(
        logging.Formatter(
            "%(asctime)s.%(msecs)03d | %(levelname)-8s | %(message)s",
            datefmt="%Y-%m-%d %H:%M:%S",
        )
    )
    logger.addHandler(file_handler)

    # Console handler - live output with colors
    if console_enabled:
        console_handler = logging.StreamHandler(sys.stdout)
        console_handler.setLevel(logging.INFO)
        console_handler.setFormatter(
            ColoredFormatter(
                "%(asctime)s | %(levelname)-8s | %(message)s",
                datefmt="%H:%M:%S",
            )
        )
        logger.addHandler(console_handler)

    return JobLogger(logger)


def get_logger(job_name: str) -> JobLogger:
    """
    Get an existing logger for a job.

    Args:
        job_name: Name of the job

    Returns:
        JobLogger instance for the job
    """
    logger = logging.getLogger(f"vcenter_reboot.{job_name}")
    return JobLogger(logger)


def log_separator(logger: JobLogger, title: str = "", char: str = "=", width: int = 60) -> None:
    """
    Log a visual separator line.

    Args:
        logger: JobLogger instance
        title: Optional title to center in the separator
        char: Character to use for the separator line
        width: Total width of the separator
    """
    if title:
        padding = (width - len(title) - 2) // 2
        line = f"{char * padding} {title} {char * padding}"
        # Ensure exact width
        if len(line) < width:
            line += char * (width - len(line))
    else:
        line = char * width

    logger.info(line)


def log_host_status(
    logger: JobLogger,
    host_name: str,
    status: str,
    details: Optional[str] = None,
) -> None:
    """
    Log a standardized host status message.

    Args:
        logger: JobLogger instance
        host_name: Name of the ESXi host
        status: Current status/action
        details: Optional additional details
    """
    message = f"Host {host_name} - {status}"
    if details:
        message += f" ({details})"
    logger.info(message)


def log_vm_migration(
    logger: JobLogger,
    vm_name: str,
    source_host: str,
    target_host: str,
    migration_type: str,
    status: str,
) -> None:
    """
    Log a standardized VM migration message.

    Args:
        logger: JobLogger instance
        vm_name: Name of the VM
        source_host: Source ESXi host
        target_host: Target ESXi host
        migration_type: Type of migration (vMotion, storage vMotion)
        status: Migration status
    """
    logger.info(
        f"VM {vm_name} - {migration_type} from {source_host} to {target_host}: {status}"
    )


def log_error_details(
    logger: JobLogger,
    error: Exception,
    context: str = "",
) -> None:
    """
    Log detailed error information.

    Args:
        logger: JobLogger instance
        error: The exception that occurred
        context: Optional context about what was happening when error occurred
    """
    log_separator(logger, "ERROR DETAILS", char="-")
    if context:
        logger.error(f"Context: {context}")
    logger.error(f"Error Type: {type(error).__name__}")
    logger.error(f"Error Message: {str(error)}")
    logger.exception("Full Traceback:")
    log_separator(logger, char="-")
