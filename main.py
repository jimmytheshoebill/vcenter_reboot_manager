#!/usr/bin/env python3
"""
vCenter Cluster Reboot Manager - CLI Entry Point

A tool for orchestrating rolling reboots of ESXi hosts in vCenter clusters,
with support for both vSAN and non-vSAN clusters, state persistence via SQLite,
and job resumption capabilities.

Usage:
    python main.py new --config config.yaml --clusters cluster1,cluster2
    python main.py resume --config config.yaml [--job-name <name>]
    python main.py list [--config config.yaml]
    python main.py status --job-name <name> [--config config.yaml]
    python main.py cancel --job-name <name> --config config.yaml
"""

import argparse
import sys
from pathlib import Path
from typing import Optional

from .config import Config
from .db.models import JobStatus, HostStatus, ClusterStatus
from .exceptions import (
    ConfigurationError,
    JobError,
    JobNotFoundError,
    VCenterRebootError,
)
from .workflow import RebootWorkflow


def print_table(headers: list[str], rows: list[list[str]], min_widths: Optional[list[int]] = None) -> None:
    """Print a formatted table."""
    if not rows:
        print("No data to display.")
        return

    # Calculate column widths
    widths = [len(h) for h in headers]
    for row in rows:
        for i, cell in enumerate(row):
            if i < len(widths):
                widths[i] = max(widths[i], len(str(cell)))

    # Apply minimum widths
    if min_widths:
        for i, min_w in enumerate(min_widths):
            if i < len(widths):
                widths[i] = max(widths[i], min_w)

    # Print header
    header_line = " | ".join(h.ljust(widths[i]) for i, h in enumerate(headers))
    separator = "-+-".join("-" * widths[i] for i in range(len(headers)))

    print(header_line)
    print(separator)

    # Print rows
    for row in rows:
        row_line = " | ".join(str(cell).ljust(widths[i]) for i, cell in enumerate(row))
        print(row_line)


def get_status_symbol(status: str) -> str:
    """Get a symbol for status display."""
    symbols = {
        # Job/Cluster status
        JobStatus.PENDING: "○",
        JobStatus.IN_PROGRESS: "◐",
        JobStatus.COMPLETED: "●",
        JobStatus.FAILED: "✗",
        JobStatus.PAUSED: "⏸",
        JobStatus.CANCELLED: "⊘",
        # Host status
        HostStatus.PENDING: "○",
        HostStatus.EVACUATING_VMS: "◐",
        HostStatus.SHUTTING_DOWN_VMS: "◐",  # Single-host cluster
        HostStatus.ENTERING_MAINTENANCE: "◐",
        HostStatus.IN_MAINTENANCE: "◐",
        HostStatus.REBOOTING: "◐",
        HostStatus.WAITING_REBOOT: "◐",
        HostStatus.EXITING_MAINTENANCE: "◐",
        HostStatus.VERIFYING: "◐",
        HostStatus.POWERING_ON_VMS: "◐",  # Single-host cluster
        HostStatus.COMPLETED: "●",
        HostStatus.FAILED: "✗",
        HostStatus.SKIPPED: "⊘",
    }
    return symbols.get(status, "?")


def cmd_new(args) -> int:
    """Handle 'new' command - create a new reboot job."""
    try:
        config = Config(args.config)
        workflow = RebootWorkflow(config)

        # Parse cluster names
        cluster_names = [c.strip() for c in args.clusters.split(",")]

        result = workflow.create_job(
            cluster_names=cluster_names,
            job_name=args.job_name,
            dry_run=args.dry_run,
        )

        if args.dry_run:
            print("\n=== Dry Run Results ===")
            print(f"Job Name: {result['job_name']}")
            print(f"\nClusters ({len(result['clusters'])}):")
            for cluster in result["clusters"]:
                print(f"  - {cluster['name']} ({cluster['type']})")
                print(f"    Hosts: {cluster['host_count']}, VMs: {cluster['vm_count']}")
                print(f"    Shared Storage: {cluster.get('has_shared_storage', 'N/A')}")
            print("\n(Dry run - no job created)")
            return 0

        print(f"\nJob '{result['job_name']}' created successfully.")
        print(f"Clusters: {len(result['clusters'])}")

        total_hosts = sum(len(c.get("hosts", [])) for c in result["clusters"])
        print(f"Total hosts: {total_hosts}")

        print(f"\nTo start the job, run:")
        print(f"  python -m vcenter_reboot_manager resume --config {args.config} --job-name {result['job_name']}")

        return 0

    except ConfigurationError as e:
        print(f"Configuration error: {e}", file=sys.stderr)
        return 1
    except VCenterRebootError as e:
        print(f"Error: {e}", file=sys.stderr)
        return 1
    except Exception as e:
        print(f"Unexpected error: {e}", file=sys.stderr)
        return 1


def cmd_resume(args) -> int:
    """Handle 'resume' command - resume or start a job."""
    try:
        config = Config(args.config)
        workflow = RebootWorkflow(config)

        dry_run = getattr(args, 'dry_run', False)

        job_name = args.job_name

        if not job_name:
            # Show which job will be resumed
            try:
                job = workflow._get_latest_incomplete_job()
                action = "Simulating" if dry_run else "Resuming"
                print(f"{action} most recent incomplete job: {job['job_name']}")
                job_name = job["job_name"]
            except JobNotFoundError:
                print("No incomplete jobs found.", file=sys.stderr)
                print("Create a new job with: python -m vcenter_reboot_manager new --config <config> --clusters <clusters>")
                return 1

        if dry_run:
            print("\n" + "=" * 50)
            print("=== DRY RUN MODE - No changes will be made ===")
            print("=" * 50)

        result = workflow.run_job(
            job_name=job_name,
            max_parallel_clusters=args.parallel,
            dry_run=dry_run,
            allow_single_host=getattr(args, 'allow_single_host', True),
        )

        if dry_run:
            print(f"\n=== DRY RUN COMPLETE ===")
        else:
            print(f"\n=== Job Complete ===")
        print(f"Job: {result['job_name']}")
        print(f"Status: {result['status']}")

        summary = result["summary"]
        print(f"\nClusters: {summary['clusters']['total']}")
        for status, count in summary["clusters"]["by_status"].items():
            print(f"  {get_status_symbol(status)} {status}: {count}")

        print(f"\nHosts: {summary['hosts']['total']}")
        for status, count in summary["hosts"]["by_status"].items():
            print(f"  {get_status_symbol(status)} {status}: {count}")

        return 0 if result["status"] == JobStatus.COMPLETED else 1

    except ConfigurationError as e:
        print(f"Configuration error: {e}", file=sys.stderr)
        return 1
    except JobNotFoundError as e:
        print(f"Job not found: {e}", file=sys.stderr)
        return 1
    except VCenterRebootError as e:
        print(f"Error: {e}", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        print("\nJob interrupted by user. Job state has been saved.")
        print("Resume with: python -m vcenter_reboot_manager resume --config <config>")
        return 130
    except Exception as e:
        print(f"Unexpected error: {e}", file=sys.stderr)
        import traceback
        traceback.print_exc()
        return 1


def cmd_list(args) -> int:
    """Handle 'list' command - list all jobs."""
    try:
        # Use default config path if not specified
        config_path = args.config or Path("./config.yaml")
        if not Path(config_path).exists():
            # Create minimal config for database access
            from .db.state_manager import StateManager
            db_path = Path("./vcenter_reboot_jobs.db")
            if not db_path.exists():
                print("No jobs found. Database does not exist.")
                return 0
            state_manager = StateManager(db_path)
            jobs = state_manager.list_jobs(limit=args.limit)
            state_manager.close()
        else:
            config = Config(config_path)
            workflow = RebootWorkflow(config)
            jobs = workflow.list_jobs(limit=args.limit)

        if not jobs:
            print("No jobs found.")
            return 0

        print(f"\n=== Jobs ({len(jobs)}) ===\n")

        headers = ["Job Name", "Status", "vCenter", "Created", "Clusters", "Hosts"]
        rows = []

        for job in jobs:
            summary = job.get("summary", {})
            clusters = summary.get("clusters", {}).get("total", 0)
            hosts = summary.get("hosts", {}).get("total", 0)

            # Format created date
            created = job.get("created_at", "")[:19] if job.get("created_at") else "N/A"

            rows.append([
                job["job_name"],
                f"{get_status_symbol(job['status'])} {job['status']}",
                job.get("vcenter_host", "N/A"),
                created,
                str(clusters),
                str(hosts),
            ])

        print_table(headers, rows)

        return 0

    except Exception as e:
        print(f"Error: {e}", file=sys.stderr)
        return 1


def cmd_status(args) -> int:
    """Handle 'status' command - show detailed job status."""
    try:
        config_path = args.config or Path("./config.yaml")

        if not Path(config_path).exists():
            from .db.state_manager import StateManager
            db_path = Path("./vcenter_reboot_jobs.db")
            state_manager = StateManager(db_path)
            job = state_manager.get_job(job_name=args.job_name)
            if not job:
                print(f"Job '{args.job_name}' not found.", file=sys.stderr)
                return 1
            clusters = state_manager.get_clusters_for_job(job["id"])
            summary = state_manager.get_job_summary(job["id"])

            cluster_details = []
            for cluster in clusters:
                hosts = state_manager.get_hosts_for_cluster(cluster["id"])
                cluster_details.append({
                    "name": cluster["cluster_name"],
                    "type": cluster["cluster_type"],
                    "status": cluster["status"],
                    "hosts": hosts,
                })
            state_manager.close()
        else:
            config = Config(config_path)
            workflow = RebootWorkflow(config)
            status = workflow.get_job_status(args.job_name)
            job = status["job"]
            cluster_details = status["clusters"]
            summary = status["summary"]

        print(f"\n=== Job: {job['job_name']} ===\n")
        print(f"Status: {get_status_symbol(job['status'])} {job['status']}")
        print(f"vCenter: {job.get('vcenter_host', 'N/A')}")
        print(f"Created: {job.get('created_at', 'N/A')}")

        if job.get("started_at"):
            print(f"Started: {job['started_at']}")
        if job.get("completed_at"):
            print(f"Completed: {job['completed_at']}")
        if job.get("error_message"):
            print(f"Error: {job['error_message']}")

        print(f"\n--- Summary ---")
        print(f"Clusters: {summary['clusters']['total']}")
        print(f"Hosts: {summary['hosts']['total']}")

        for cluster in cluster_details:
            print(f"\n--- Cluster: {cluster['name']} ({cluster['type']}) ---")
            print(f"Status: {get_status_symbol(cluster['status'])} {cluster['status']}")

            if cluster.get("hosts"):
                print(f"Hosts:")
                for host in cluster["hosts"]:
                    status_sym = get_status_symbol(host["status"])
                    print(f"  {status_sym} {host['host_name']}: {host['status']}")
                    if host.get("error_message"):
                        print(f"      Error: {host['error_message']}")

        return 0

    except JobNotFoundError as e:
        print(f"Job not found: {e}", file=sys.stderr)
        return 1
    except Exception as e:
        print(f"Error: {e}", file=sys.stderr)
        return 1


def cmd_cancel(args) -> int:
    """Handle 'cancel' command - cancel a job."""
    try:
        config = Config(args.config)
        workflow = RebootWorkflow(config)

        result = workflow.cancel_job(args.job_name)

        if result["cancelled"]:
            print(f"Job '{args.job_name}' cancelled.")
        else:
            print(f"Could not cancel job: {result.get('reason', 'Unknown reason')}")

        return 0

    except JobNotFoundError as e:
        print(f"Job not found: {e}", file=sys.stderr)
        return 1
    except Exception as e:
        print(f"Error: {e}", file=sys.stderr)
        return 1


def main() -> int:
    """Main entry point."""
    parser = argparse.ArgumentParser(
        description="vCenter Cluster Reboot Manager - Orchestrate rolling reboots of ESXi hosts",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="""
Examples:
  # Create a new reboot job
  %(prog)s new --config config.yaml --clusters cluster1,cluster2

  # Resume the most recent incomplete job
  %(prog)s resume --config config.yaml

  # Resume a specific job
  %(prog)s resume --config config.yaml --job-name reboot_job_2026-01-04_143022

  # List all jobs
  %(prog)s list

  # Show detailed job status
  %(prog)s status --job-name reboot_job_2026-01-04_143022

  # Cancel a job
  %(prog)s cancel --config config.yaml --job-name reboot_job_2026-01-04_143022
        """,
    )

    subparsers = parser.add_subparsers(dest="command", help="Command to run")

    # 'new' command
    new_parser = subparsers.add_parser("new", help="Create a new reboot job")
    new_parser.add_argument(
        "--config", "-c",
        required=True,
        help="Path to configuration YAML file",
    )
    new_parser.add_argument(
        "--clusters",
        required=True,
        help="Comma-separated list of cluster names to reboot",
    )
    new_parser.add_argument(
        "--job-name",
        help="Custom job name (auto-generated if not specified)",
    )
    new_parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Validate clusters without creating job",
    )

    # 'resume' command
    resume_parser = subparsers.add_parser("resume", help="Resume or start a job")
    resume_parser.add_argument(
        "--config", "-c",
        required=True,
        help="Path to configuration YAML file",
    )
    resume_parser.add_argument(
        "--job-name",
        help="Job name to resume (resumes most recent if not specified)",
    )
    resume_parser.add_argument(
        "--parallel",
        type=int,
        default=4,
        help="Maximum clusters to process in parallel (default: 4)",
    )
    resume_parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Simulate workflow without modifying database or vCenter",
    )
    resume_parser.add_argument(
        "--no-allow-single-host",
        dest="allow_single_host",
        action="store_false",
        default=True,
        help="Require confirmation prompt for single-host clusters (default: allowed)",
    )

    # 'list' command
    list_parser = subparsers.add_parser("list", help="List all jobs")
    list_parser.add_argument(
        "--config", "-c",
        help="Path to configuration YAML file",
    )
    list_parser.add_argument(
        "--limit",
        type=int,
        default=20,
        help="Maximum number of jobs to list (default: 20)",
    )

    # 'status' command
    status_parser = subparsers.add_parser("status", help="Show detailed job status")
    status_parser.add_argument(
        "--job-name",
        required=True,
        help="Job name to show status for",
    )
    status_parser.add_argument(
        "--config", "-c",
        help="Path to configuration YAML file",
    )

    # 'cancel' command
    cancel_parser = subparsers.add_parser("cancel", help="Cancel a running job")
    cancel_parser.add_argument(
        "--config", "-c",
        required=True,
        help="Path to configuration YAML file",
    )
    cancel_parser.add_argument(
        "--job-name",
        required=True,
        help="Job name to cancel",
    )

    args = parser.parse_args()

    if not args.command:
        parser.print_help()
        return 1

    # Dispatch to command handler
    commands = {
        "new": cmd_new,
        "resume": cmd_resume,
        "list": cmd_list,
        "status": cmd_status,
        "cancel": cmd_cancel,
    }

    handler = commands.get(args.command)
    if handler:
        return handler(args)
    else:
        parser.print_help()
        return 1


if __name__ == "__main__":
    sys.exit(main())
