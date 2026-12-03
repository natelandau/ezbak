---
icon: lucide/database
---

# Storage locations

ezbak sends each backup to the storage locations you configure. There is no
storage-type option to pick. The locations you configure decide where backups go.

## Local, S3, or both

You configure storage by naming the locations, and the backends follow.

- Set `storage_paths` to back up to one or more local directories.
- Set `aws_s3_bucket_name` to back up to S3. Add `aws_access_key` and
  `aws_secret_key` to authenticate explicitly. Omit both to use the credentials
  of the host, such as an EC2 instance profile or an EKS service account.
- Set both to write every backup to local storage and to S3 at the same time.

```mermaid
graph LR
  E["EZBak"] --> L1["local: /backups"]
  E --> L2["local: /mnt/nas/backups"]
  E --> S3["S3: my-bucket"]
```

At least one storage location is required. A `BackupConfig` with neither
`storage_paths` nor `aws_s3_bucket_name` fails validation.

## Every location gets every backup

A backup run writes the same archive to each configured location. Two local
directories plus a bucket means three copies of each backup. This is how the
[orchestration pattern](../orchestration/index.md) works. It keeps a local copy
on the host, and a shared copy in S3 that follows the job to another host.

## File permissions in local storage

A backup often holds copies of private files, such as secrets and databases. So by
default, only the user that runs ezbak can read a local backup. To let other
containers read the backups, set `backup_file_mode`:

| `backup_file_mode` | Who can read the backups | Mode of a storage directory that ezbak creates |
| --- | --- | --- |
| `0600` (default) | The user that runs ezbak | `0700` |
| `0640` | That user and the group of the file | `0750` |
| `0604` | That user and all users outside the group of the file | `0705` |
| `0644` | All users | `0755` |

The mode applies to each backup and [checksum file](checksums.md) that ezbak
writes. The umask does not change it.

If the parent directories of a storage directory do not exist, ezbak creates them
with the permissions that the umask gives. The readers must also have execute
permission on each parent directory.

!!! warning "0644 exposes the contents of a backup"

    With `0644`, every local user that can reach the storage directory can read the
    secrets and databases in your backups. If the readers can share a group, use
    `0640`.

With `0640`, the readers must be in the group of the backup files. To give new
backups the group of your readers, prepare the storage directory once. The user
that runs ezbak must own the directory:

```bash
chgrp GID /backups
chmod 2750 /backups
```

ezbak does not change the mode of a file or directory that exists. If backups or
storage directories already have an owner-only mode, change them once with `chmod`.

Each action, such as a restore or a prune, creates a missing storage directory. Set
`EZBAK_BACKUP_FILE_MODE` on every ezbak container, including the pre-start restore.
Otherwise, the restore can create the directory with mode `0700`. The CLI `create`
command does not read the variable. Use `--backup-file-mode` there. The other CLI
commands have no flag and read the variable.

A restore reads the archive as the user that runs the restore. If the mode does not
let that user read the archive, the restore fails. Run the backup and restore tasks
as the same user, or run the restore as root. Root is not sufficient on [NFS with
squash](#nfs-with-squash).

### NFS with squash

An NFS server with squash maps the users of its clients, so root on a client is not
root on the server. At mode `0600`, such a client can fail to read a backup that
another host wrote, even as root. Use `0640` with a group that all hosts belong to on
the server, or use `0644`. To change backups that exist, run `chmod` on the server.

## Symlinks in a local storage directory

ezbak never follows a symlink in a local storage directory. Other jobs or hosts
that can write to the directory cannot use a link to make ezbak read or change a
file outside it.

- ezbak skips a file with a backup name that is a symlink and logs a warning.
  The file is not in the backup list, and ezbak never restores or prunes it.
- If a backup name contains a `/`, ezbak looks for its backups in a
  subdirectory of storage. If that subdirectory is a symlink to a directory
  outside storage, ezbak skips its backups the same way.
- Each backup and [checksum file](checksums.md) is a new regular file. If a link
  has the same name, ezbak replaces the link and does not write to its target.
- If an archive becomes a symlink before a restore reads it, the restore fails.
- If a checksum file is a symlink, a special file such as a FIFO, or more than
  1 KiB, ezbak ignores it and logs a warning. The restore continues without checksum
  verification, the same as for a missing checksum file.

## When a location cannot be used

A configured location can fail for three reasons: bad S3 credentials, an
unreachable bucket, or a local directory ezbak cannot create. In each case the
run fails instead of reporting success. ezbak still writes to every location that
works, so a partial failure keeps the copies that succeeded.

[Failure behavior](failure-behavior.md) describes how that failure surfaces on
each interface and which errors it raises. For the S3 setup, see
[Back up to S3](../guides/s3.md).
