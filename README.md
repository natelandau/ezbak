[![Tests](https://github.com/natelandau/ezbak/actions/workflows/test.yml/badge.svg)](https://github.com/natelandau/ezbak/actions/workflows/test.yml) [![codecov](https://codecov.io/gh/natelandau/ezbak/graph/badge.svg?token=lR581iFOIE)](https://codecov.io/gh/natelandau/ezbak)

# ezbak

ezbak is a backup manager. It creates, prunes, and restores compressed archives of files and directories. It writes them to the local filesystem, to AWS S3, or to both. It filters files with regular expressions, prunes with count-based and time-based rules, and restores a backup from a point in time.

ezbak was written to move shared state between jobs and hosts under an orchestrator such as Nomad or Kubernetes. In that setting the Docker container is the main way to run it. A Python package and a command-line tool run the same backups from your own code or from a shell.

ezbak stays small and focused. It is not a replacement for restic, borg, or a full backup system.

## Documentation

Full documentation lives at **[natelandau.github.io/ezbak](https://natelandau.github.io/ezbak/)**:

- [Quickstart](https://natelandau.github.io/ezbak/getting-started/quickstart/): a first backup in five minutes
- [The orchestration pattern](https://natelandau.github.io/ezbak/orchestration/): backups that follow a job across hosts, with Nomad and Kubernetes examples
- [Configuration reference](https://natelandau.github.io/ezbak/reference/configuration/): every option across the library, CLI, and environment

## Install

```bash
uv add ezbak            # Python package
uv tool install ezbak   # command-line tool
docker pull ghcr.io/natelandau/ezbak:latest   # container
```

ezbak requires Python 3.11 or higher. A restore needs 3.11.13, 3.12.11, 3.13.4, or later. See [Installation](https://natelandau.github.io/ezbak/getting-started/installation/).

## Quickstart

Each interface runs the same backup. Every example below writes a
`my-backup-<timestamp>.tgz` archive to the storage location.

Python:

```python
from ezbak import ezbak

backups = ezbak(name="my-backup", source_paths=["/data"], storage_paths=["/backups"], keep_last=7)
backups.create_backup()
backups.restore_backup(restore_path="/restore")
```

Command line:

```bash
ezbak --name my-backup --storage ~/Backups create --source ~/Documents
```

Container:

```bash
docker run -it \
    -v /path/to/source:/source:ro \
    -v /path/to/backups:/backups \
    -e EZBAK_ACTION=backup \
    -e EZBAK_NAME=my-backup \
    -e EZBAK_SOURCE_PATHS=/source \
    -e EZBAK_STORAGE_PATHS=/backups \
    -e EZBAK_KEEP_LAST=7 \
    ghcr.io/natelandau/ezbak:latest
```

To list and restore backups on all three interfaces, see the [quickstart](https://natelandau.github.io/ezbak/getting-started/quickstart/).

## Contributing

See [CONTRIBUTING.md](CONTRIBUTING.md).
