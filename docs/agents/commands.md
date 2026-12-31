# Commands

`tartci` is a bash dispatcher at the repository root. On an installed host it
is `~/.local/bin/tartci`, a shim into the installed support generation. Every
command below is listed in the dispatcher's header comment.

Effect column: **read** changes nothing; **plan** reads and prints what it
would do; **write** changes host state.

## Inspect (read)

| command | effect | notes |
|---|---|---|
| `tartci doctor` | read | prerequisites, stores, Shipyard GitHub auth |
| `tartci doctor fleet [--json] [--no-census]` | read | executed generation, drain capability, runner census across repo and org scopes. Exit 0 healthy, 1 problem, 2 undetermined. Reason codes are in `scripts/fleet_reasons.json` |
| `tartci doctor --reap --json` | read | stale owned VM, overlay and runner residue. Exit 0 healthy, 1 stale or wedged, 2 unreadable |
| `tartci doctor build-disagreement [--json]` | read | cross-host compile or link disagreement (cache poisoning). Off by default |
| `tartci version [--json]` | read | the commit this copy runs: an installed generation's support manifest, or a checkout's HEAD (and whether it has uncommitted changes). Exit 1 when neither says |
| `tartci status --json` | read | providers, capacity, role, janitor install state |
| `tartci host-profile [--json]` | read | derived role and budget (`PULP_BUILD_JOBS`, `PULP_BUILD_MEM_BUDGET_MB`) |
| `tartci host-profile --delivery [--json]` | read | how code reaches each lane, and staleness |
| `tartci governor show\|explain\|fleet\|keys` | read | the per-host governor config |
| `tartci leases status` | read | host lease store |
| `tartci leases stats` | read | host lease store (`events.jsonl`) |
| `tartci run --anywhere -- CMD...` | write | choose m1, m3 or m5 by lease headroom, create an exact-commit remote worktree, and run under `leased-build` |
| `tartci place --class CLASS --config FILE -- CMD...` | write | choose the first eligible host in the class order and run under its existing `leased-build` lease |
| `tartci pool status [--json] [--require-ready] [--require-serving]` | read | admission state and participation |
| `tartci pool status --usage [--range 24h] [--json]` | read | slot occupancy, idle-with-demand, discards, per-phase VM time |
| `tartci fleet capacity --repo OWNER/REPO --target LABEL [--profile ABS] [--json]` | read | embedded-evidence, profile-bound observation receipt (`auth_method=untrusted_local`); unknown state fails closed |
| `tartci pool log --status` | read | bounded history of pool status |
| `tartci observe macos [--json] [--no-guest] [--runner NAME]` | read | live macOS VM jobs. Exit 0 trustworthy, 3 coverage shortfall (`BLIND:` or `UNKNOWN:`) |
| `tartci profile list\|show\|explain\|plan` | read | routing profiles in `profiles/` |
| `tartci runtime summary\|recent\|export` | read | runtime records when `TARTCI_RUNTIME_MEASURE=1` |
| `tartci metrics report\|dashboard [file]` | read | build metrics table or HTML |
| `tartci timings` | read | per-job `timing.tsv` summary |
| `tartci goldens list`, `tartci goldens doctor` | read | canonical golden, drift, receipts |
| `tartci ccache scan` | read | counts suspect direct-mode manifests |
| `tartci hooks print` | read | prints agent hook settings; never writes them |
| `tartci launchd status` | read | serve LaunchAgent state |
| `tartci fleet-macos tool-freshness [--json]` | read | Shipyard and pulp CLI versus latest release |
| `tartci doctor runner-age [--json]` | read | Actions runner each golden's VMs run: warn when two minor versions behind, fail when refused by GitHub; exit 1 on fail |
| `tartci update --status [--json]` | read | one line: installed commit, skew, the live update step and how long it has run, last result |
| `tartci update --wait [--json] [--timeout S]` | read | silent until this host's running update ends, then one line; exit 0 succeeded, 3 refused, 4 failed, 124 timed out. Run it in the background to be woken |
| `tartci update [--yes]` | apply | update this host (same engine as `fleet-macos self-update --apply`): asks y/N on a terminal, never applies without one unless `--yes`; prints one line and keeps the full output in `~/.tartci/state/self-update/last-update-output.log` |
| `tartci fleet-macos self-update --plan` | plan | default mode; steps 1 to 4 of the update, read-only |
| `tartci pool <on\|drain\|off> --plan` | plan | prints the transition, writes nothing |
| `tartci launchd reload <label> --dry-run` | plan | prints the plan or `REFUSE` (exit 0 or 3) |
| `tartci reclaim`, `tartci image-prune`, `tartci retention` | plan | without `--fix` / `--apply` |

## Change host state (write)

| command | effect | refuses when |
|---|---|---|
| `tartci setup` | installs Tart (requires macOS 15 or later for a fresh install), QEMU, sshpass, jq, gh; creates stores under `TARTCI_HOME`; derives the host role; installs the disk reclaimer and support agents | Homebrew missing |
| `tartci pool drain` | writes participation 0 and pool state `draining`; disables restart of receipt-owned runner agents; the running job finishes | capacity floor (last host serving a required label); a persistent Actions runner without an authoritative idle receipt (exits nonzero, stays pending) |
| `tartci pool undrain` | exact inverse of a drain: re-enables the agents and reopens admission; also resets the runner breaker (`scripts/runner_breaker.py`), and succeeds when only the breaker is holding the host | pool is not `draining` and the runner breaker holds nothing |
| `tartci pool off [--now]` | closes admission and boots out owned agents immediately | capacity floor; a lane is mid-job (exit 12) unless `--now` |
| `tartci host mode [auto\|home\|away]` | writes `~/.tartci/state/host-mode`; lanes apply it on their next poll (`away`: every lane takes only jobs queued at least the overflow age, default 1200 s) | an unknown mode (exit 2); `away` on a Mac with no internal battery whose profile has neither `[host] mobile = true` nor `overflow = true` (exit 3) |
| `tartci host quiet on --until <ISO\|duration> --reason TEXT` | atomically refuses new non-gate build leases, with or without a `--class`, until the deadline; VM leases continue | invalid deadline or empty reason |
| `tartci host quiet off` | ends the host quiet window | |
| `tartci host quiet status [--json]` | reads the current quiet window, expiring it at its deadline | |
| `tartci pool on` | restores exactly the services the fleet profile receipt names | receipt rejected |
| `tartci pool repair-lock` | removes an orphaned pool transition lock | admission open, owner alive, or a runner or VM is active (exit 5) |
| `tartci launchd reload <label>` | full bootout and bootstrap; re-reads the plist | the lane is mid-job (exit 3) unless `--allow-mid-job` |
| `tartci launchd heal` | heals a wedged serve LaunchAgent | |
| `tartci governor set K=V`, `unset K` | edits `~/.config/tartci/governor.toml` | |
| `tartci leases acquire\|release\|heartbeat\|reap` | edits the lease store | |
| `tartci serve <os> [--once\|--loop]` | runs the serving loop: boots a VM per matching queued job | lease denied, pool not admitting, JIT denial receipt present |
| `tartci up <os>` | one build and test in a throwaway clone, then discards it | |
| `tartci prepare linux\|macos`, `tartci windows golden` | bakes a golden image | |
| `tartci goldens sync --to HOST\|--from HOST` | copies the Windows golden between hosts, verifies, repoints | |
| `tartci tart-image-sync` | resumable, checksum-verified Tart image transfer | |
| `tartci doctor --reap --fix` | deletes owned stale residue (see invariants) | |
| `tartci reclaim --fix`, `image-prune --apply`, `retention --apply` | deletes idle build dirs, unreferenced images, old state | |
| `tartci reclaim --on-lease-denial --fix` | evicts gate ccache entries unused for 14 days and deletes OCI cache images nothing references (the step a lane runs by itself on a disk-refused lease); never a local VM, worktree or checkout | cooldown (30 min per host), another lane running it, a VM running or leased (ccache only), a `tart pull`/`clone` running (OCI only) |
| `tartci ccache quarantine`, `ccache reset` | moves suspect manifests aside; resets a cache | reset: a VM runs or holds a lease (exit 3) |
| `tartci held stop\|delete\|expire\|inspect NAME` | manages failed gate VMs kept for debugging | inspect: no free slot |
| `tartci fleet-macos install CONFIG` | installs generated fleet lanes | |
| `tartci fleet-macos self-update --apply` | updates this host to main's tartci: drain, wait, off, install, on, verify; restores on failure | another host is draining, updating or unreadable (defers) |
| `tartci gate-slot2 install [--apply]` | installs a second managed gate lane; without `--apply` it is a dry run; `pool on` activates it | pool admission is open, or its agent is loaded (exit 3) |

A lease command that cannot get the store lock exits 75 with reason
`lease_lock_timeout` and names the holder. The limit is 10 s for `status` and
`heartbeat`, 30 s for writes and `--wait-secs` for `acquire` (10 s at least).
The lock is never broken: if the holder is stopped, resume it (`kill -CONT`).
Releasing a VM lease and handing one back after `guard-run` keep retrying.

## Guard

| command | effect |
|---|---|
| `tartci launchd guard --hook` | PreToolUse classifier for agent shells. Exit 2 blocks raw `launchctl kickstart\|bootout\|unload\|remove\|kill\|disable\|stop` against a tartci lane or `actions.runner.*` service, and broad process kills. `TARTCI_ALLOW_RAW_LAUNCHCTL=1` written in the command is the audited escape |
