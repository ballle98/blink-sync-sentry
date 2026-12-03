# blink-sync-sentry

Monitor Blink Sync Module local storage and automatically clean up old video clips on the USB drive attached to your sync module.

Built on top of [blinkpy](https://github.com/fronzbot/blinkpy).

> **⚠ Safety first** — The default mode is **dry-run**. No clips are deleted
> unless you pass `--force`. Only *local-storage* clips on the sync module are
> ever touched; cloud clips are never modified.

---

## Features

- **List** sync modules and their local-storage status.
- **Inspect** clip inventory (count, total size, oldest/newest).
- **Clean** clips by age (`--retention-days`) or total size (`--max-usage-gb`).
- **Watch** (daemon) mode — run periodically to keep storage within bounds,
  or `--once` for cron / systemd timers.
- **Full-drive guard** — warns when the drive is nearly full but the manifest
  has no clips to delete; optional auto-purge with `watch.purge_when_full`.
- **Archive** clips locally before deletion (`--archive-dir`) and prune old
  archived files (`--archive-retention-days`).
- **Dry-run** by default; `--force` required to actually delete.
- **JSON output** (`--json`) for scripting; meaningful exit codes.
- Optional **rich** pretty-printing (install with `pip install blink-sync-sentry[rich]`).

## Installation

Requires **Python 3.11+**. A virtual environment is recommended, since many
distros block system-wide installs (PEP 668).

This project is not on PyPI yet, so install it straight from GitHub:

```bash
python3 -m venv .venv
source .venv/bin/activate

# Latest main
pip install "blink-sync-sentry @ git+https://github.com/ballle98/blink-sync-sentry.git"

# Or pin a release tag
pip install "blink-sync-sentry @ git+https://github.com/ballle98/blink-sync-sentry.git@v0.5.0"

# With optional rich output
pip install "blink-sync-sentry[rich] @ git+https://github.com/ballle98/blink-sync-sentry.git"

# Development (editable, adds pytest + ruff)
git clone https://github.com/ballle98/blink-sync-sentry.git
cd blink-sync-sentry
pip install -e '.[dev]'
```

The `blink-sync-sentry` command is then available inside the activated
environment. To use it without activating, call `.venv/bin/blink-sync-sentry`
directly (e.g. in a systemd unit). If you'd rather not manage a venv,
`pipx install "git+https://github.com/ballle98/blink-sync-sentry.git"` works
well for CLI tools.

If you use a blinkpy fork (for example, to test an unmerged patch), install
that fork first; `blink-sync-sentry` only requires `blinkpy>=0.22.0`:

```bash
pip install --force-reinstall --no-deps \
  "git+https://github.com/ballle98/blinkpy.git@local-storage-status"
```

## Configuration

### Credentials

Credentials come from environment variables — **never put them in config files**.

**Single account:**

```bash
export BLINK_USERNAME="you@example.com"
export BLINK_PASSWORD="your-password"
```

**Multi-account** — prefix env vars with `BLINK_<ACCOUNT_NAME>_`:

```bash
export BLINK_HOME_USERNAME="home@example.com"
export BLINK_HOME_PASSWORD="home-password"
export BLINK_OFFICE_USERNAME="office@example.com"
export BLINK_OFFICE_PASSWORD="office-password"
```

On first run, you will be prompted for a 2FA PIN (sent to your email). After
successful authentication, a token file is saved so subsequent runs (including
daemon mode) don't need interactive login.

### Config file

Copy the example config and edit:

```bash
mkdir -p ~/.config/blink-sync-sentry
cp examples/config.yaml ~/.config/blink-sync-sentry/config.yaml
```

Or specify a custom path: `--config /path/to/config.yaml`.

See [`examples/config.yaml`](examples/config.yaml) for all options.

### Single-account config (simplest)

```yaml
sync_module_name: MySyncModule
retention:
  retention_days: 14
watch:
  interval_minutes: 60
```

### Multi-account config

Manage sync modules across multiple Blink accounts. Each account gets its own
credentials, token file, and sync module list. Per-account `retention` and
`archive_dir` override the global defaults.

```yaml
# Global defaults
retention:
  retention_days: 30
archive_dir: /mnt/nas/blink-archive

accounts:
  - name: home
    token_file: ~/.config/blink-sync-sentry/token_home.json
    sync_module_names:
      - FrontYard
      - BackYard
    retention:
      retention_days: 7
    archive_dir: /mnt/nas/blink-home

  - name: office
    token_file: ~/.config/blink-sync-sentry/token_office.json
    sync_module_names:
      - Lobby
    retention:
      max_usage_gb: 2.0
```

### Key settings

| Setting | Default | Description |
|---|---|---|
| `retention.retention_days` | — | Delete clips older than N days |
| `retention.max_usage_gb` | — | Delete oldest clips until usage ≤ X GB |
| `watch.interval_minutes` | `60` | Minutes between daemon cleanup cycles |
| `watch.purge_when_full` | `false` | Purge the drive when it is ≥90% full and retention has nothing left to delete |
| `archive_dir` | — | Download clips here before deleting |
| `archive_retention_days` | — | Delete archived `.mp4` files older than N days (0 disables) |
| `token_file` | `~/.config/blink-sync-sentry/token.json` | Auth token path |
| `request_delay_seconds` | `2.0` | Rate-limit delay between API calls |
| `accounts[].name` | `default` | Account label (used in output and env var prefix) |
| `accounts[].sync_module_names` | all | Sync modules to manage for this account |

## Usage

### List sync modules

```bash
# All accounts
blink-sync-sentry list
blink-sync-sentry list --json

# Single account only
blink-sync-sentry list --account home
```

### Show clip inventory

```bash
blink-sync-sentry status
blink-sync-sentry status --sync-module "My Sync Module"
blink-sync-sentry status --account office
```

The output includes the drive usage reported by the sync module itself
(`Drive: 97% used (reported by sync module)`), which comes from the
module's own `local_storage/status` endpoint rather than an estimate from
the clip list. This matters when the module reports the drive as full
while the manifest lists zero clips: that state is warned about explicitly,
because the files are occupying space but are not visible to the API. In
that case, clear storage from the Blink app (Clips → Edit → Delete all).

`--storage-capacity` adds a second, manifest-based estimate; if it
disagrees sharply with the reported percentage, the drive holds files the
manifest does not list.

blinkpy reports each clip's `size` as **KiB**, even though it is documented
only as a file size. This was confirmed by downloading clips: a manifest
`size` of `328` produced a 335,857-byte MP4. `blink-sync-sentry` converts
that value to bytes before computing totals or applying `--max-usage-gb`.
In `--json` dry-run output, `size` is bytes and `size_kib` is the original
reported value.

### Clean old clips (dry-run)

```bash
# See what would be deleted (default: dry-run)
blink-sync-sentry clean --retention-days 14

# By size threshold
blink-sync-sentry clean --max-usage-gb 4.0

# Both policies (union: delete if EITHER matches)
blink-sync-sentry clean --retention-days 14 --max-usage-gb 4.0
```

### Clean old clips (actually delete)

```bash
blink-sync-sentry clean --retention-days 14 --force
```

After deleting, the manifest is re-read to confirm the clips are really
gone. This exists because the delete endpoint returns HTTP 200 even when
nothing was removed (blinkpy #970), so a successful response alone is not
proof. blinkpy's manifest cache is append-only — it never drops clips that
left the module — so the deleted IDs are removed from the cache before
each refresh and only counted as still present if the module itself lists
them again. This is retried a few times to absorb the delay before the
module rebuilds its manifest. Any clip still listed after the last attempt
is reported under `still_present_ids` in `--json` output, printed as a
warning, and makes the run exit with code 1. If the manifest refresh
itself fails, verification is skipped rather than reported as a failure.

### Archive before deleting

```bash
blink-sync-sentry clean --retention-days 14 --force --archive-dir /mnt/nas/blink-archive
```

### Purge all clips (irreversible)

```bash
# Dry run — makes no changes
blink-sync-sentry clean --purge-all

# Actually clear the drive
blink-sync-sentry clean --purge-all --force

# Archive every clip first (aborts the purge if any archive fails)
blink-sync-sentry clean --purge-all --force --archive-dir /mnt/nas/blink-archive
```

This uses the Blink app's own `DELETE .../local_storage` route. It is the
only way to clear a drive that is full while the manifest lists no clips,
which is why it needs **both** `--purge-all` and `--force`. There is no
undo, so keep `--archive-dir` unless the clips are worthless.

Success is not inferred from the HTTP response: the tool compares
`usb_storage_used` before and after and exits `1` if it did not drop. If the
status endpoint is unavailable, it checks that a fresh manifest is empty
instead. Neither check passed means the purge is reported as unverified.

### Watch (daemon) mode

```bash
blink-sync-sentry watch --retention-days 14 --max-usage-gb 4.0 --force
blink-sync-sentry watch --interval-minutes 30 --max-usage-gb 8.0 --force
```

Daemon mode requires `--force` and a pre-existing token file (run an
interactive session first to complete 2FA).

Each cycle verifies the previous cycle's deletions against the manifest it
already fetched — no extra requests. Any clip that is still listed is
logged at ERROR level and retried on the next cycle.

Each cycle also reads the module's reported drive usage. If the drive is
nearly full (≥90%, or flagged full) and the retention policy has nothing left
to delete — the "97% full but 0 clips" case, usually caused by files missing
from the manifest — the daemon logs an ERROR once and suggests
`clean --purge-all --force`. To have it clear the drive automatically instead,
opt in explicitly:

```yaml
watch:
  purge_when_full: true
```

This purges **every** clip, including recent ones, and ignores the retention
policy. It is off by default; use `--purge-when-full` to enable it for a
single run.

#### Archive retention

If `archive_dir` is set, `archive_retention_days` prunes archived `.mp4`
files older than N days after each clean or watch cycle. Only `.mp4` files
directly inside the archive directory are deleted; subdirectories and other
files are left alone.

#### Cron / systemd timer

`watch --once` runs a single cycle and exits, which is simpler than a
long-running daemon for a monthly schedule:

```bash
# crontab: 03:00 on the first of every month
0 3 1 * * /usr/local/bin/blink-sync-sentry watch --once --max-usage-gb 4.0 --force --no-prompt
```

Exit code `0` means every target succeeded; `1` means at least one target
failed (auth, API error, failed deletion, or an unverified purge), so make
sure your scheduler alerts on it.

#### systemd example

If you installed into a virtual environment, replace
`/usr/local/bin/blink-sync-sentry` below with the venv path, for example
`/home/you/.venv/bin/blink-sync-sentry`.

For a single account:

```ini
[Unit]
Description=Blink Sync Sentry - local storage monitor
After=network-online.target

[Service]
Type=simple
ExecStart=/usr/local/bin/blink-sync-sentry watch --max-usage-gb 4.0 --force --no-prompt
Environment=BLINK_USERNAME=you@example.com
Environment=BLINK_PASSWORD=your-password
Restart=on-failure
RestartSec=60

[Install]
WantedBy=multi-user.target
```

For multi-account (watches all accounts defined in config):

```ini
[Service]
ExecStart=/usr/local/bin/blink-sync-sentry watch --force --no-prompt
Environment=BLINK_HOME_USERNAME=home@example.com
Environment=BLINK_HOME_PASSWORD=home-password
Environment=BLINK_OFFICE_USERNAME=office@example.com
Environment=BLINK_OFFICE_PASSWORD=office-password
```

## Exit codes

| Code | Meaning |
|---|---|
| `0` | Success |
| `1` | Error (auth failure, API error, failed or unverified deletion, etc.) |
| `2` | Dry-run — clips would have been deleted |

## Non-interactive mode

Pass `--no-prompt` to skip 2FA prompts. If 2FA is required and no valid token
file exists, the tool exits with code 1 and prints instructions for running an
interactive session first.

## Development

```bash
pip install -e '.[dev]'
pytest
```

## License

MIT