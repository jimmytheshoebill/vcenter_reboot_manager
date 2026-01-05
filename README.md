# vCenter Cluster Reboot Manager

Orchestrate rolling reboots of ESXi hosts in vCenter clusters with state persistence and job resumption.

## Setup

```bash
pip install -r requirements.txt
cp config.yaml.example config.yaml
# Edit config.yaml with your vCenter credentials
```

## Usage

```bash
# Create a new reboot job
python -m vcenter_reboot_manager new --config config.yaml --clusters cluster1,cluster2

# Resume an interrupted job
python -m vcenter_reboot_manager resume --config config.yaml

# List all jobs
python -m vcenter_reboot_manager list

# Show job status
python -m vcenter_reboot_manager status --job-name <name>
```

## Features

- Rolling reboots with automatic VM migration (vSAN and non-vSAN)
- SQLite state persistence for job resumption
- Parallel cluster processing
- Dry-run mode for validation
