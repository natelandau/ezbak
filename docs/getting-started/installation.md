---
icon: lucide/download
---

# Installation

ezbak ships as three things from one codebase: a Docker container, a Python
package, and a command-line tool. Install the one that matches how you plan to
run it. The container is the primary interface. The package and the CLI are for
scripting, local tests, and one-off backups.

The package and the CLI require Python 3.11 or higher. The container bundles
its own runtime.

A restore needs a Python release that includes the fixes for CVE-2025-4517,
CVE-2025-4330, and CVE-2025-4138. These fixes close bypasses of the `tarfile`
extraction filter that ezbak uses to keep archive files inside the restore path.
The minimum releases are:

| Python line | Minimum release for a restore |
| --- | --- |
| 3.11 | 3.11.13 |
| 3.12 | 3.12.11 |
| 3.13 | 3.13.4 |
| 3.14 and later | all releases |

On an earlier release, a restore that has a backup to extract fails with
`ConfigurationError` and names the release it needs. Backups run on any
supported release, and so does a restore that has no backup to extract.

## Docker container

Pull the image from the GitHub Container Registry. This is the interface to use
in an orchestrated deployment.

```bash
docker pull ghcr.io/natelandau/ezbak:latest
```

The container reads its configuration from environment variables. To run it, see
[Running in Docker](../guides/docker.md).

## Python package

Install the package to drive ezbak from your own code.

=== "uv"

    ```bash
    uv add ezbak
    ```

=== "pip"

    ```bash
    pip install ezbak
    ```

See [Using the Python library](../guides/python.md).

## Command-line tool

Install the CLI on its own to run backups from a shell.

=== "uv"

    ```bash
    uv tool install ezbak
    ```

=== "pip"

    ```bash
    python -m pip install --user ezbak
    ```

Make sure that the CLI runs:

```bash
ezbak --help
```

See [Using the CLI](../guides/cli.md).

## Next step

Read the [quickstart](quickstart.md) for the shortest path to a first backup.
