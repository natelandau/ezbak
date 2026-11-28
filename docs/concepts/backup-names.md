---
icon: lucide/tag
---

# Backup names

Every backup set has a name. The name identifies the set in the logs and groups
its files. ezbak adds a timestamp to each file, so each backup is unique.

## The filename format

A backup file is named `{name}-{timestamp}.tgz`:

```
my-documents-20241215T143022Z.tgz
database-backup-20241215T020000Z.tgz
```

The timestamp uses the format `YYYYMMDDTHHMMSSZ`: a four-digit year, a two-digit
month and day, the letter `T`, then two-digit hours, minutes, and seconds. The
final `Z` marks the time as UTC. The `list` command prints this exact timestamp
for each backup. You can pass it directly to a point-in-time restore.

## The name groups a backup set

ezbak matches backups by name, so several backup sets can share one storage
location without a collision. A prune or a restore for `my-documents` never
touches the files named for `database-backup`.

```mermaid
graph TD
  S["/backups"]
  S --> A["my-documents-20241215T143022Z.tgz"]
  S --> B["my-documents-20241216T143022Z.tgz"]
  S --> C["database-backup-20241215T020000Z.tgz"]
  A -.set.- B
```

Set the same `name` on each cooperating task, so they operate on one set. In the
[orchestration pattern](../orchestration/index.md), the sidecar, post-stop, and
pre-start tasks share a name. The pre-start restore then finds the backups the
other two wrote.

## Timestamps and the timezone

The timestamp records the moment ezbak created the backup, in UTC. A clock change
for daylight saving time cannot give a later backup an earlier name. A pre-start
restore always gets the backup that ezbak created last.

Backups that older ezbak releases created have no `Z`, for example
`my-documents-20241215T143022.tgz`. That timestamp is the local time in the
timezone of the host that created the backup. ezbak reads these names in the
configured timezone and orders them with UTC names by the moment that each
backup was created. If a storage location holds names of both forms, the newest
backup is still the backup that was created last.

The configured timezone controls these items:

- The calendar periods for retention, such as the day or the week that a backup
  belongs to.
- A restore date without a `Z`.
- Backup names without a `Z`.

In a container, set the timezone with the `TZ` environment variable. To override
the system timezone, set the `tz` option (`EZBAK_TZ`) instead. If neither is set,
ezbak uses the system timezone of the host. The cron schedule always follows the
system timezone. See
[Environment variables](../reference/environment-variables.md).

!!! note "A name without a Z in the repeated hour"

    When the clock falls back, one local hour occurs two times. A name without a
    `Z` in that hour can refer to either occurrence. ezbak reads it as the first
    occurrence.

!!! tip "Duplicate names get a unique suffix"

    When two backups produce the same filename, ezbak adds a short unique suffix.
    One backup never overwrites the other, so a name collision cannot lose a
    backup.
