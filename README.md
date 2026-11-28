# Plex Migrator

Automated Plex Media Server migration between any two machines over SSH — with a zero-dependency Web UI and CLI.

## Features

- **Automatic Plex Discovery over SSH**: Detects native Linux (`systemd`), Docker / Podman (`linuxserver/plex`, `plexinc/pms-docker`), macOS (including `com.plexapp.plexmediaserver.plist`), Synology DSM 6/7, and Snap installations.
- **Zero-Disk Relay Streaming & Direct Server-to-Server Modes**:
  - **Relay Stream (default)**: Streams compressed `tar` (`zstd` / `gzip`) directly from Source → Local memory pipe → Target over SSH. Works even when Source and Target cannot reach each other directly due to NAT or firewalls, without touching local disk.
  - **Direct `rsync` / `tar+ssh`**: Fast LAN server-to-server transfer using an automatically provisioned and cleaned-up ephemeral `ed25519` SSH keypair.
- **Database & Identity Safety**:
  - Cleanly stops Plex on Source & Target and checkpoints SQLite WAL (`PRAGMA wal_checkpoint(TRUNCATE)`).
  - Transfers into a fresh staging directory next to the target data dir, then swaps it in. The previous target data dir is kept whole at `<data dir>.pm-backup-<timestamp>` (removed after a healthy start only if you turn backup off).
  - Rolls back on failure: restores the previous target data and restarts the Plex servers it stopped.
- **Fail-safes (the source always comes back)**:
  - **Ctrl+C, SIGTERM, SIGHUP** (closed terminal, `kill`, shutdown) roll back exactly like an error does; a second Ctrl+C cannot interrupt the rollback. Stopping the Web UI cancels running migrations and waits for their rollback.
  - **Recovery journal**: every state change is written to `~/.local/state/plex-migrator/<job>.json` (mode 600, never passwords; override with `PLEX_MIGRATOR_STATE_DIR`). After a crash or a killed process: `./plex-migrate jobs` lists unfinished migrations, `./plex-migrate rollback <job>` finishes the rollback.
  - **Dead man's switch on each host**: before anything is stopped, a small detached shell loop is armed on source and target (`/tmp/pm-wd-<job>-<role>`, a transient systemd unit when available). The tool sends a heartbeat every 30 s. If heartbeats stop for `--failsafe-minutes` (default 15: tool crashed, laptop asleep, network gone), the target puts its previous data back and the source starts Plex again, on their own. It is disarmed right before Plex starts on the target, so it can never bring a cloned source back next to a running target. `--failsafe-minutes 0` turns it off.
  - **Unreachable source**: restarting it is retried; if it still fails, its failsafe stays armed and restores it once it is reachable for itself, and the log tells you to run `plex-migrate rollback <job>`.
  - **Cancel during rsync / tar**: remote transfer processes are tagged (`pm-run-<job>`), cancellable, and killed on both hosts during a rollback.
  - **Target fails after its start**: the target must answer on `:32400/identity` (with the same `machineIdentifier` when cloning) within `--health-timeout` seconds (default 300). If not, it is stopped, the previous target data is put back and the source is restarted. If the target cannot be stopped, the cloned source deliberately stays down and you are told what to do. `--keep-unhealthy-target` restores the old warn-only behaviour.
  - **Switch back to the source after a completed migration** (fallback): `./plex-migrate switch-back <job>` or the *Switch back to source* button in the Web UI. It stops Plex on the target and confirms it is down (if not, the source is not touched), turns the target's autostart off, turns the source's autostart back on, starts Plex there and checks that the source answers with its own `machineIdentifier`. The target's data is left in place; changes made there since the migration are not copied back. `./plex-migrate jobs --all` lists the job ids.
  - All target restores run one idempotent script that decides from a job marker file (`.plex-migrator-job`) in the data dir: it never deletes your data (a failed copy is moved to `<data dir>.pm-failed-<job>`) and never touches directories of another job.
  - Supports **Clone Identity** (preserves `MachineIdentifier` & `PlexOnlineToken` for seamless client migration) or **Fresh Server Identity**.
  - Optionally disables `autoEmptyTrash` on first boot to protect library metadata if media mounts are still being verified.
  - Automatically runs `PRAGMA integrity_check` and fixes target `UID:GID` ownership.
- **Seamless for your users**:
  - Refuses to migrate to an older Plex version than the source (an older Plex cannot reliably open a newer database).
  - Optionally recreates the source's NFS/SMB media mounts from `/etc/fstab` on the target (you tick which ones; each is test-mounted first, `/etc/fstab` is backed up, lines get `nofail`), so library paths stay identical. Preview with `./plex-migrate mounts --source ... --target ...`, apply with `--apply-mount /mnt/media`.
  - Docker target: checks before any downtime that every library folder is mapped into the Plex container. With `--docker-add-mounts` (or the Web UI checkbox) it adds them to the container's `docker compose` file at the same path (`/mnt/x:/mnt/x:ro,rslave`, so later NFS automounts show up too), validates the result with `docker compose config`, keeps the original as `<file>.pm-backup-<job>`, and recreates the container with `docker compose up -d --no-deps <service>` at the start. Rollback, the failsafe and switch-back put the original file back. A `docker run` container gets the exact `-v` options to add.
  - Folders that move later (`--later /mnt/data2/tv`, repeatable, or the Web UI field): not checked and not mapped into a container; their items stay in Plex as unavailable, and automatic trash emptying is kept off so Plex does not remove them. The end of the run says how to add them back (same path: mount it and add the bind mount; another path: add the new folder in Plex, scan, then remove the old one). A media folder that does not exist on the target host is never bound into a container (Docker would create an empty folder); the tool asks you to copy/mount it or mark it as moving later.
  - The dry run does not stop at the first problem: it goes through every step and lists all problems at the end.
  - New Docker Plex on a target without Plex (`--docker-create`, or the Web UI checkbox): creates a docker compose project in `/opt/plex` (`--docker-dir`) with `plexinc/pms-docker` pinned to the source's exact Plex version, `network_mode: host`, `PLEX_UID`/`PLEX_GID` of the source's Plex user, the library folders bound read-only at the same path, and `/dev/dri` when the source uses hardware transcoding and the target has a GPU device. No claim token is needed with a cloned identity. The dry run shows the full compose file and a confirmation code; a live run only proceeds with that code (`--docker-confirm`, the Web UI confirm button) or after you answer yes in the CLI. Docker is only installed when allowed (`--docker-install`). The image is pulled before anything is stopped; the container is created when Plex starts at the end. A rollback removes it again (`docker compose down`; the files stay), and switch-back stops it and turns its autostart off.
  - The dry run test-mounts each NFS/SMB share read-only in a temporary folder on the target, so an export that does not allow the target's IP shows up before any downtime.
  - Before starting Plex on the target, checks every library folder and a sample of media files exist and are readable by the Plex user; otherwise it rolls back.
  - Disables Plex autostart on a cloned source, so a reboot can never bring back a second server with the same identity.
- **Automatic Media Path Remapping**: Inspects `library_sections` & `section_locations` in `com.plexapp.plugins.library.db` and rewrites path prefixes (`section_locations`, `directories`, `media_parts`) if your media folders live at different paths on the new server — with optional media file copying too.

## Quick Start

Requires Python 3.9+ and standard OpenSSH (`ssh`). No `pip install` needed.

### Launch the Web UI

```bash
./plex-migrate
```

Or:

```bash
python3 -m plex_migrator ui --port 8765
```

This opens `http://127.0.0.1:8765` in your browser. The API only accepts calls that carry a random per-run token embedded in that page, so other websites cannot drive it. Point it to your Source and Target SSH hosts (or pick directly from `~/.ssh/config`), click **Inspect Both Servers**, review any path remapping, and click **Start Automatic Migration** (or **Dry Run** first!).

### CLI Usage

Inspect a remote Plex server:

```bash
./plex-migrate discover user@old-plex --sudo
```

Run a dry-run migration via CLI:

```bash
./plex-migrate migrate \
  --source user@old-plex \
  --target user@new-plex \
  --sudo \
  --remap /mnt/media=/data/media \
  --dry-run
```

Run tests:

```bash
python3 -m unittest discover -s tests -v
```
