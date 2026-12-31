# Where state lives

Paths are defaults. Most can be overridden by the environment variable named
beside them. `~` is the serving user's home directory.

## Code

| path | what |
|---|---|
| `~/.local/bin/tartci` | installed shim; runs the installed support generation |
| `~/.local/share/tartci-generations/` | immutable support generations, one per installed commit |
| `~/.local/bin/agent-hygiene` | wrapper for `scripts/agent-hygiene` |
| `~/.local/bin/leased-build` | wrapper for `scripts/leased-build`, the agents' core-lease wrapper (`--class check` for git/Python checks) |

A git checkout of this repository is not what a host's supervisors run.

## Configuration (`~/.config/tartci/`)

| path | what |
|---|---|
| `governor.toml` | per-host governor settings (`tartci governor set`) |
| `macos-fleet-profile.toml` | the host's fleet profile (`TARTCI_FLEET_PROFILE`) |
| `macos-fleet-install.json` | install receipt: the services `pool on` restores |
| `self-update.toml` | self-update settings (`[launcher] auto_apply = false` requires the manual launcher ack) |
| `native-build-participation` | `1` participating, `0` opted out (`TARTCI_POOL_PARTICIPATION_FILE`) |
| `pool-state` | `on`, `draining` or `off` (`TARTCI_POOL_STATE_FILE`) |
| `pool-update-linux-open` | `<epoch> <pid>` a self-update writes, for its own drain only, while its drain waits only on macOS lanes; the Linux runner admits against a draining pool while it is younger than `TARTCI_POOL_LINUX_HOLD_TTL` (300 s) and the pid is alive (`TARTCI_POOL_LINUX_HOLD_FILE`). Any pool state write removes it; safe to delete |
| `macos-vm-cap` | live macOS guest cap, clamped to 1 to 2 (`TARTCI_MACOS_CAP_FILE`) |
| `macos-vm-reservations/` | per-boot macOS slot reservations (`TARTCI_MACOS_RESV_DIR`) |

## Runtime state (`~/.tartci/`, `TARTCI_HOME`)

| path | what |
|---|---|
| `goldens/`, `bench/`, `windows/`, `iso/` | image stores created by `tartci setup` |
| `state/leases/leases.json` | host lease store (`TARTCI_LEASE_DIR`) |
| `state/leases/macos-cap.*.receipt` | Each macOS supervisor publishes its clamped startup cap with its PID and process start time. Without a valid live cap file, the governor uses the reported cap when live supervisors agree. Otherwise it uses its environment or profile. |
| `state/macos/`, `state/linux/` | per-lane state files and heartbeats; macOS JIT denial receipts (`TARTCI_STATE_DIR`) |
| `state/job-claims/` | live boot claims |
| `state/pool-log/events.jsonl` | pool status history |
| `state/incidents.jsonl` | host-wide incident lines from macOS lanes (`held_slot_released`, `delete_unproved`), one JSON object each (`TARTCI_INCIDENTS_FILE`) |
| `state/self-update/` | last attempt, waiting ticket (`waiting-aside.json` while the capacity floor refuses), `launcher-auto-apply.json` (a launcher target whose automatic apply failed and is held) |
| `state/gh-identity.json` | cached GitHub credential identity probe |
| `state/host-mode` | `tartci host mode`: `auto` (default), `home` or `away` (`TARTCI_HOST_MODE_FILE`) |
| `state/host-quiet.json` | atomic quiet-window deadline and operator reason (`TARTCI_HOST_QUIET_FILE`); expired windows are removed on read |
| `state/runner-breaker/breaker.json` | runner-unreachable breaker: `closed`, `open` or `probing`, the never-connected streak and evidence, the drain it made (`TARTCI_RUNNER_BREAKER_DIR`) |
| `state/vm-dhcp/breaker.json` | VM DHCP breaker (`admission_blocked` while its verification probe is refused by VM admission) |
| `state/leases/leases.lock`, `leases.lock.holder` | the lease store's flock and, while it is held, the holder's pid, command and start time (also `events.lock`) |
| `state/reclaim/denial-reclaim.json`, `denial-reclaim.lock` | last lease-denial reclaim (its start time is the per-host cooldown) and its single-runner lock; each run also appends `reclaim_on_lease_denial` to `state/reclaim/events.jsonl` |
| `runtime/` | runtime records when `TARTCI_RUNTIME_MEASURE=1` (`TARTCI_RUNTIME_STORE`) |

## VM images

`TART_HOME` holds Tart VMs. The macOS lanes default it to `~/VMs`. Set it
explicitly for the Linux lane, whose script default is a machine-specific
path. Lanes that share a host must share one `TART_HOME`.

## Logs and agents

| path | what |
|---|---|
| `~/Library/Logs/tartci/` | lane and support-agent logs |
| `~/Library/LaunchAgents/com.danielraffel.*.plist` | installed LaunchAgents (templates in `launchd/`) |

## Data that is not in this repository

Host addresses and the fleet's SSH table live in a separate private repository
that a few scripts read at runtime through the GitHub App CLI. This repository
holds no addresses. Treat that table as read-only.
