# tartci runbook: set up a host and serve CI jobs

This guide covers a new Apple Silicon host, the VM images it needs, and the
commands that serve GitHub Actions jobs. It includes three lanes:

- macOS and Linux guests through Tart and Apple Virtualization.
- Windows guests through QEMU and Hypervisor.framework.
- Optional x86_64 smoke tests through emulation. These do not replace a native
  x86_64 check on GitHub-hosted hardware.

Start with `tartci doctor`, then `tartci setup`. Use the command that matches
what you need:

| Command | Use it for |
| --- | --- |
| `tartci prepare linux` | Build the repository's Pulp-oriented Linux golden. |
| `tartci prepare macos <subcommand>` | Inspect, resize, tag, or check a macOS golden. It does not build a complete macOS golden. |
| `tartci windows golden` | Snapshot and tag a prepared Windows QEMU VM as a golden. |
| `tartci up <os>` | Run one build directly, then remove its VM. |
| `tartci serve <os>` | Serve GitHub Actions jobs. The default is one disposable VM per job; selected macOS lanes can use warm mode. |

The sections below separate commands TartCI runs from steps that still require
manual provisioning. Where a TartCI wrapper exists, use it; the remaining
steps are manual procedures. The images stay on the host and are never
committed.

Conventions used below (no operator-specific data — substitute your own):

| Placeholder | Meaning |
|---|---|
| `$TARTCI_HOME` | This repo's checkout root |
| `<vm-store>` | Directory holding VM disks / qcow2 images (gitignored, Spotlight-excluded) |
| `~/.ssh/id_ed25519.pub` | A public key you want injected into guests (any number) |
| `<iso-store>` | Directory holding ISOs (Windows install media, virtio-win) |
| `pulp-linux` / `pulp-win` | SSH host aliases this toolkit maintains for you |

> **One fact that shapes everything: Tart is ARM-only.** Apple
> Virtualization.framework boots **ARM64 guests only** on Apple Silicon. Every VM
> here is arm64. You build arm64 natively; you reach x86_64 via cross-compile +
> emulation (Rosetta on Linux, Prism on Windows) as a *signal*, not an
> authoritative gate. GitHub-hosted x64 stays the required check.

---

## Fleet setup — assemble a pool, or add one Mac to it

Two ordered paths. Both lean on **`tartci setup`** (installs prereqs, creates
stores, auto-derives + persists this host's role, and runs the governor verify
gate — see "Onboarding a new host") and **`tartci goldens sync`** (copy goldens
between hosts instead of re-baking). GitHub is the scheduler; each Mac is a
label-matched runner, so there is no central "fleet controller" to stand up —
you onboard hosts one at a time and GitHub load-balances across them.

**Roles are auto-derived** (one per host, from cores + `hw.model`):
`dedicated-builder` (biggest/always-on box; also hosts the required macOS gate),
`dev-overflow` (a capable laptop that also does interactive dev), or `light`
(small/travel laptop). `tartci host-profile` shows the derived role + core/memory
budgets; pin only if you disagree (see "Onboarding a new host").

### A. From scratch (new pool)

1. **Pick your always-on host** — it becomes the gate anchor and will derive
   `dedicated-builder`.
2. On it: clone tartci → `tartci setup` → bake goldens per lane
   (§2 macOS, §3 Linux, §4 Windows).
3. Register its GitHub Actions runners with your lane labels; `tartci pool on`.
4. Verify governed: `tartci host-profile` (role + budgets) and
   `tartci leases status` (store answering).
5. Add every other Mac via path **B**.

### B. Add one Mac to an existing pool  ← the common case

1. **Install + onboard.** On the new Mac: clone tartci, generate its clean
   support manifest, and use the receipt-bound fleet installer to publish an
   immutable generation plus `~/.local/bin/tartci`; then run
   **`tartci setup`** — it installs prereqs, creates stores, **auto-derives +
   persists the role**, and runs the governor verify gate. A half-provisioned
   host is surfaced rather than reported clean.
2. **Reachability.** Ensure SSH and (recommended) **Tailscale** so this host and
   the pool can reach each other by stable name — needed for `goldens sync`.
3. **Get goldens without re-baking.** `tartci goldens sync --from <existing-host>`
   pulls the canonical golden(s) over the fastest link (Thunderbolt → LAN →
   Tailscale), verifies, and repoints this host's runner. (Baking per §2–§4 also
   works but is slow.)
4. **Register runners** for the lanes this host will serve, using the pool's
   label scheme (`<repo>-build` + a host-pin `<repo>-build-<tag>`); install them
   as launchd agents (or `tartci serve <os>`). GitHub then routes matching jobs
   here whenever this host is idle.
5. **Join the pool.** `tartci setup` left this host **paused** (pool state
   `draining`, participation 0): a host with no prior pool state admits nothing
   until you say so (the idea is Orchard's `--workers-start-paused`). Check
   `tartci doctor` and `tartci pool status`, then admit work with
   **`tartci pool undrain`**. A host that already has pool state (serving,
   drained or opted out) is never changed by `tartci setup`. `tartci pool on`
   (or the GUI "All lanes" toggle) also works once the fleet receipt exists.
   The first job a new host serves is its canary: watch it
   (`tartci pool status --usage`), and `tartci pool drain` puts the host back
   to paused if it fails. `tartci serve ... --once` refuses a drained host, so
   the canary job is the first one served after the undrain.
6. **Verify governed.** `tartci host-profile` shows the role + core/memory
   budgets; `tartci leases status` shows the store answering. The governor now
   bounds this host's builds + VMs automatically (core + memory admission).
The new Mac is now governed, serving its lanes, and drainable exactly like the
rest of the pool. Use `tartci pool drain` before roaming or disconnecting;
`pool off` unloads its agents immediately and remains an emergency/idle-only
operation: it refuses (exit 12) while an owned lane is mid-job or its state is
unreadable, and `--now` is the explicit kill; `pool off --plan` shows what it
would stop first. Both refuse when this host is the only one serving a required
gate label; `--allow-last-serving-host` takes that label to zero deliberately.

---

## 1. Prereqs + host setup

**Tools (scripted by `./tartci setup`; manual fallback shown):**

```bash
brew install openai/tools/tart qemu sshpass
# qemu     — Windows VM substrate (hvf accel)
# tart     — macOS + Linux VM substrate (Apple Virtualization)
# sshpass  — non-interactive first-boot SSH during provisioning
```

Tart moved from `cirruslabs/tart` to `openai/tart`; use the official
`openai/tools/tart` formula on macOS 15 or later. Its Softnet dependency
currently requires macOS 15, as does the legacy tap's current Softnet formula.
On Ventura/Sonoma, `tartci setup` preserves a working pre-existing Tart binary
but refuses a fresh formula install; upgrade that host to macOS 15 or later
before fresh onboarding or channel migration. Do not replace Tart while a VM or
provider job is running.

The Tart the fleet runs is pinned in `fleet/tart.toml`. The pin covers Tart
and its Softnet dependency (brew upgrades Softnet with Tart), each with the
sha256 the tap's formula must carry. Moving it is a reviewed commit. A host
reads the pin of the TartCI commit it is installing in that turn.

The pin is checked automatically by `.github/workflows/tart-pin-update.yml`
each day (and on manual dispatch). `scripts/tart_pin_update.py` reads the
quota-free `openai/tart` releases feed, verifies the release checksum asset
against the `openai/tools` Tart formula, verifies the matching Softnet formula,
and opens or refreshes one PR when either pin changes. It never installs Tart,
changes pool admission, or merges the PR. For a read-only local check run:

```sh
tartci fleet-macos tart-pin --json
```

The workflow deliberately keeps Homebrew as the install channel. Homebrew
provides the Tart/Softnet dependency pair and leaves the previous kegs
available for the existing drained rollback. The upstream GitHub binary is
still the source of truth for release discovery and checksum verification; a
`mise` pin would not provide those macOS package/rollback semantics. Merging a
pin PR is followed by the existing one-host-at-a-time Tart rollout: the
configured canary drains first, boots a real golden VM, publishes its verified
pin, and only then allows the other hosts after the soak window.

`tartci fleet-macos tool-freshness` and `self-update --status` report a host
whose Tart is behind the pin. That is information only, not a doctor problem,
unless the host has opted in and is past the canary gate for that pin.

A host moves to the pin only when its `~/.config/tartci/self-update.toml`
opts in. It is off by default:

```toml
[tart]
upgrade = true
canary = "m5"          # host id that goes first
soak_seconds = 14400   # how long others wait after the canary (default 4 h)
```

The canary moves first. It publishes `tart-verified.json` (version and
sha256) only after its pool came back on and verified on the new Tart.

Every other host waits until the canary's record names the pinned version and
sha256 and is `soak_seconds` old, measured on the canary's clock. While it
waits, the turn says so. It names the canary as unreachable or unknown when
it cannot read the record.

A host whose TartCI is already current takes a drained turn of its own for
Tart, one host at a time like any update. That turn reads the pin of the
installed generation; a turn installing a new commit reads that commit's pin.

A host never drains just to wait. It never drains when the installed profile
names no golden and `tart_home` to boot-check with, and it never downgrades a
Tart newer than the pin.

In the drained window, after `pool off`, self-update:

1. refuses the Tart part if a Tart VM process is left (`pgrep -f` for the
   `tart` binary running `run`). That pin then waits 24 h before it may drain
   the host again (`tart-deferred.json`). It also refuses if the tap does not
   offer exactly the
   pinned Tart and Softnet with the pinned checksums. brew runs with
   `HOMEBREW_NO_AUTO_UPDATE=1`; refresh the tap with `brew update` when it
   lags. A plan uses an answer cached for an hour per pin; the decision to
   drain for Tart and the check right before `brew upgrade` read the tap
   itself;
2. runs `brew upgrade openai/tools/tart` with `HOMEBREW_NO_INSTALL_CLEANUP=1`
   and `HOMEBREW_NO_AUTOREMOVE=1`, so the previous kegs stay installed and an
   uninstall removes nothing else. It writes `tart-rollback-pending.json`
   first;
3. checks `tart --version` and the Softnet link against the pin, and hashes
   the archives brew downloaded (`brew --cache openai/tools/tart`, and
   Softnet's when it moved; the tap ships no bottles) against the pin's
   sha256, so a release re-cut under the same version is refused;
4. clones the first lane's golden as `scratch-tart-check-<pid>`, boots it
   headless and waits up to 180 s for `tart ip`, then stops and deletes it.
   A stop or delete that fails is retried three times, 10 s apart. A clone
   still there after that fails the Tart step even after a good boot: the
   upgrade is rolled back and the pin remembered, never reported as a
   success. The clone is recorded as a scratch VM before it exists, so the
   launchd watchdog deletes a leftover within an hour; until then it may hold
   one of the host's VM slots;
5. on any failure in steps 2 to 4, removes the new kegs so the previous ones
   are linked again. With `opt` still on the new keg it runs
   `brew uninstall --ignore-dependencies` (that removes only the new keg),
   then `brew link --overwrite`, for Tart and then Softnet. It then checks
   that the previous Tart answers.

Steps 2 to 5 are recorded as `tart-upgrade`, `tart-check-cleanup` and
`tart-rollback` receipt steps.

A Tart failure that rolled back cleanly does not stop the TartCI update. The
host does not retry that pin: `~/.tartci/state/self-update/tart-failed.json`
records it, and the pin is tried again only when it moves, or after an
operator runs `rm ~/.tartci/state/self-update/tart-failed.json`.

The host is **held OFF** in three cases:

- the rollback does not bring the previous Tart back;
- the self-update is terminated (SIGTERM) during the Tart step. It does not
  start a slow brew rollback that launchd's SIGKILL could cut short;
- the next run finds `tart-rollback-pending.json` left by a run that was
  killed mid upgrade.

A held host has `~/.tartci/state/self-update/tart-broken.json`, and its pool
stays off. It alerts like any host a failed update left OFF. While it is
held:

- neither the launchd watchdog's host-off pass nor the next self-update turns
  its pool on;
- every self-update apply refuses, for the same target or a new commit, so
  nothing drains, installs or turns the pool on over a Tart that may not run.

The hold belongs to the OFF episode that wrote it (it names that record's
time in `last.json`). A hold left from an earlier episode is ignored and
removed, so it never blocks recovery of an unrelated OFF. A hold whose host
is on again with a Tart that answers and is not the failed pin is removed by
the next self-update. A hold written because the run was terminated or
killed mid upgrade records no `tart-failed.json`, so if an operator forces
the pool on while the new, unproven Tart is still linked, that hold clears
too: turning the pool on there is the operator's decision.

To bring it back:

1. `ls /opt/homebrew/Cellar/tart /opt/homebrew/Cellar/softnet` and
   `readlink /opt/homebrew/opt/tart /opt/homebrew/opt/softnet`.
2. While a Cellar still lists the failed version and its `opt` link points at
   it, run `brew uninstall --ignore-dependencies openai/tools/tart`. That
   removes only the keg `opt` points at. Then run
   `brew link --overwrite openai/tools/tart`. Do the same for
   `openai/tools/softnet`. (`brew link` alone links the highest installed
   version, which is the failed one while it is still there.)
3. Check `tart --version`.
4. `rm ~/.tartci/state/self-update/tart-broken.json`, then `tartci pool on`.

TartCI's own rollback never touches Tart. A canary that already runs the
pinned Tart boot-checks it once and then publishes it. To stop all of this on
one host, remove `[tart]` or set `upgrade = false`.

To migrate an existing host from the old tap, first prevent new
placement on that host in the scheduler and prove every runner belonging to it
reports `busy=false`. Then prove the local provider has no guest or `tart run`
process. The exact scheduler query depends on the repository and host labels;
do not substitute an empty local process list for the authoritative runner-busy
check. Only after both checks are terminal-idle may you invoke `pool off`, which
unloads LaunchAgents immediately rather than draining them:

```bash
# Both registration scopes. A repository listing omits organization-registered
# runners silently, so a repository-only census reports a smaller fleet than
# exists and its zero reads as "nothing here".
scripts/runner_census.py --repo OWNER/REPO --label pulp-build-pr-head
# Every runner for this host must report busy=false, and routing/admission for
# the host must remain disabled for the duration of the migration. A census that
# prints UNREACHABLE for a scope has not proven anything about that scope.

pgrep -fl 'tart run'                      # must print no active VM process
/opt/homebrew/bin/tart list --format json # every entry must report Running=false
tartci pool off --plan                    # what off would stop; mid-job lanes listed
tartci pool off                           # immediate unload; NOT a drain. Exit 12 =
                                          # a lane is mid-job/unreadable: re-check, do
                                          # not reach for --now during a migration

# Cache both sides before removing either installed keg. The legacy bottles are
# the offline rollback path if installation of the new channel fails.
brew fetch --force cirruslabs/cli/softnet cirruslabs/cli/tart

brew tap openai/tools
brew trust --formula openai/tools/softnet
brew trust --formula openai/tools/tart
brew fetch --force openai/tools/softnet openai/tools/tart
brew uninstall cirruslabs/cli/tart cirruslabs/cli/softnet
if ! brew install openai/tools/softnet openai/tools/tart; then
  # Remove either partially installed new keg before restoring the cached old
  # channel. `reinstall` is invalid because the legacy kegs were uninstalled.
  brew list openai/tools/tart >/dev/null 2>&1 && \
    brew uninstall openai/tools/tart || true
  brew list openai/tools/softnet >/dev/null 2>&1 && \
    brew uninstall openai/tools/softnet || true
  HOMEBREW_NO_AUTO_UPDATE=1 brew install \
    cirruslabs/cli/softnet cirruslabs/cli/tart
  exit 1
fi
/opt/homebrew/bin/tart --version

tartci doctor
# Dispatch one non-required canary job that requires the unique HOST_CANARY
# label, then drive it directly through the governed ephemeral provider while
# normal host routing remains disabled. This path owns the VM lease as well as
# clone, boot/network, shared mount, job execution, release, and discard.
TARTCI_GH_CLI=ghapp tartci serve macos --once --repo OWNER/REPO \
  --labels self-hosted,macOS,ARM64,HOST_CANARY
tartci leases status
/opt/homebrew/bin/tart list --format json # canary clone must be gone
tartci pool on
tartci pool status
```

Canary one overflow host first, then migrate remaining hosts one at a time at
natural idle boundaries. Require that one-shot workflow to finish terminal-green
and prove inventory, CoW clone, VM boot/network, shared-directory mount, discard,
governor lease accounting, and restored runner participation before advancing.
The guarded install above removes partial new
kegs and restores the prefetched legacy formulae on failure; never leave a
half-migrated host marked healthy. Remove the obsolete Cirrus tap only after
every provider host reports the intended version and completes a real ephemeral
job.

**A VM store directory, excluded from Spotlight** (large disks should never be
indexed — it wastes IO and CPU):

```bash
mkdir -p <vm-store> <iso-store>
touch <vm-store>/.metadata_never_index    # tells Spotlight to skip this tree
```

Worktree roots get the same marker automatically: each reclaim `--fix` pass
(`scripts/never_index.py`) creates `.metadata_never_index` in the fleet
profile's `[reclaim]` `worktrees_root` and `extra_worktree_roots` that exist,
never overwriting an existing marker, never through a link, and never in the
home directory, a whole volume or anything touching `~/Library`. A lane-owned
cache root is marked when its mounts are prepared
(`tartci_mark_never_index`, `providers/tart-macos/lane-cache-root.lib.sh`).

Tart keeps its own VM registry under `~/.tart` by default; point heavy disk
stores and qcow2 images at `<vm-store>` and gitignore them. **This repo ships
scripts + configs + docs only — never the multi-GB images.**

**SSH key(s).** You can inject any number of public keys; private keys are
*never* baked into a golden. Have at least one:

```bash
ls ~/.ssh/id_ed25519.pub    # or generate: ssh-keygen -t ed25519
```

Configure the set the provisioner injects via either:

- env `PULP_CI_PUBKEYS` — colon-separated pubkey *file* paths, or
- the manifest `[access].authorized_keys` list (pubkey files),
- default `~/.ssh/id_ed25519.pub`.

**Tailscale (optional but recommended).** Bake it into the Tier 0 golden and run
`tailscale up` once per golden (or headless `--authkey`). You then get a stable
MagicDNS name and can `ssh`/log-pull from anywhere without port juggling. Prefer
the MagicDNS name over the per-boot vmnet IP. Disable Tailscale SSH on persistent
operator boxes to avoid re-auth prompts.

**Secondary Apple Silicon hosts (M-series pool members).** Keep host-specific
aliases in your local SSH and Shipyard config, not in this repo. The reusable
shape is:

```bash
# Prove non-interactive SSH and the host's Tart install/store.
ssh <m-series-ssh-alias> 'hostname; sw_vers -productVersion; sysctl -n machdep.cpu.brand_string'
ssh <m-series-ssh-alias> 'TART_HOME=/Users/<you>/VMs /opt/homebrew/bin/tart list --format json'
```

Use an explicit Homebrew Tart path because non-interactive SSH may not load
Homebrew's PATH. Prefer a home-backed Tart store for launchd-operated macOS CI:
`TART_HOME=/Users/<you>/VMs` on each host, with the macOS golden copied or baked
there. In Shipyard, keep the matching operator-local capacity config outside the
committed repo config:

```toml
[host_class.secondary]
ssh = "<m-series-ssh-alias>"
cap = 2
tart_bin = "/opt/homebrew/bin/tart"
tartci_bin = "/Users/<you>/.local/bin/tartci"
tart_home = "/Users/<you>/VMs" # absolute path; no shell/tilde expansion
labels = ["self-hosted", "macos", "arm64", "<repo>-build-secondary"]
```

For TartCI's host-local watchdog and network-profile inventory probe, set
`TARTCI_TART_CLI=/opt/homebrew/bin/tart` when Tart is installed somewhere other
than the canonical Apple Silicon or Intel Homebrew locations. The built-in
resolver covers those canonical paths even under a minimal noninteractive SSH
PATH. The probe preserves an explicit `TART_HOME`; otherwise it resolves
`[host].tart_home` from the installed fleet profile. It fails closed instead of
inspecting Tart's default store when neither authority exists. An unavailable
executable/store or malformed inventory remains a typed `unavailable` result:
it blocks controller mutation without being mislabeled as a running VM.
Profile resolution requires Python 3.11+'s complete TOML parser; an older
system Python must receive explicit `TART_HOME` rather than partially parsing a
possibly torn profile.

The key invariant: the LaunchAgent, `tartci doctor`, and Shipyard capacity must
all point at the same Tart store. If one uses default `tart` state and another
uses `TART_HOME`, capacity and cleanup will disagree. `tartci doctor` (including
`doctor --reap`, which Shipyard's health probe runs) and `tartci observe` hold
that invariant for you: with no `TART_HOME` in the environment they export the
fleet profile's `[host].tart_home`, and they print `tart store: <path> (<why>)`.
An explicit `TART_HOME` that differs from the profile's wins but is printed with
a WARNING. Raw `tart` over ssh still reads `~/.tart` unless you pass the store
(see gotchas: "`ssh <host> 'tart list'` shows no gate VMs").
Shipyard's fleet health probe also shells `tartci doctor --reap --json` on each
host, so set `tartci_bin` to the same home-backed wrapper the LaunchAgent uses.
Do not diagnose installation state from raw `ssh host 'command -v tart'` output:
that command can fail solely because a stripped non-login shell omitted
`/opt/homebrew/bin`. Probe the configured absolute binary and report
`installed but unreachable from launch environment` separately from `absent`.

The launchd watchdog also runs a bounded, read-only Tart-store probe each pass.
It opens the configured `TART_HOME` directory with `O_DIRECTORY` and performs
`fstat` in a killable child process, then records the result under the internal
`TARTCI_HOME` state directory. One failed probe reports `suspect`; two consecutive failures
report `drain_required` and leave the pool unchanged by default. A drained
canary may explicitly set `TARTCI_STORE_HEALTH_DRAIN=1` to cooperatively run
`tartci pool drain`, stopping new admission while allowing active jobs to
finish. The watchdog never reboots or kills a process for this condition.
`--store-health-timeout-seconds` and
`--store-health-failure-threshold` tune the bounds for fixture testing.
The macOS runner performs the same probe before a new job claim/clone and on
each idle poll. A healthy result emits `storage_health` only when the state
turns healthy and then at most hourly; the heartbeat's `storage_health` field
is the current verdict. An unknown or timed-out result emits `yielded_storage_health`,
sets `storage_health=unknown` in the heartbeat, and makes `gate_supply` report
the lane as blocked/unknown; active guests continue to finish.

"unknown" here means any non-healthy verdict from `scripts/storage_health.py`,
the lane's own per-observer probe. It is a different program from the
watchdog's `store_health.py` that `tartci doctor` reports, and it runs inside
the lane's launchd context, so the two can disagree. Read the `reason` inside
the event's `fields.reason` (`probe_timeout`, `health_supervisor_timeout`,
`recovery_check_pending`) and the per-lane `observers` in
`~/.tartci/state/storage-health-<host>-<digest>.json`, not the doctor line. A
timed-out probe is killed together with any child it started in its own
session, so a probe stuck in `open()` is not left behind as an orphan.

`health_supervisor_timeout` means the lane's worker overran its deadline
(`--timeout` plus 2 s). When the supervisor kills and reaps that worker, the
worker was slow, not stuck on the store, so it counts as one failed probe for
that lane only: the lane refuses this poll and quarantines itself after
`failure_threshold` in a row, and the other lanes keep admitting. Only a worker
that cannot be reaped (or a probe child that cannot, `probe_timeout_unreaped`),
an unnamed observer, or a state file that cannot be locked within 1 s raises the
host-wide `.quarantine` marker that holds every lane for its own recovery
window. On m1 (2026-11-10..13) 468 reaped overruns, 84% of them while the
persistent `Shipyard-m1-01` host runner ran `cargo test`, each held all five
lanes in `recovery_check_pending` while the watchdog read the store in under a
millisecond. A host whose lanes keep logging this reason is CPU- or I/O-starved
by work outside the lease governor; look at what else runs on it.

**A store that times out from launchd but answers an interactive shell is a
wedged tccd, not a slow disk (m3, 2026-10-25 and 2026-11-11).** Every `open()`
of an external volume from a launchd job needs a Removable Volumes
authorization from sandboxd, which asks the system tccd; when tccd stops
answering, those opens block in the kernel. The watchdog's probe and every
lane's probe then time out for hours, the lanes log "store health is unknown",
and an interactive shell (whose decision is cached) opens the same directory in
microseconds. sandboxd logs the refusal only at the onset and at release
(`tcc_server_message_request_authorization(kTCCServiceSystemPolicyRemovableVolumes)
failed: ... "Failed to create Attribution Chain from message."` or `"missing
'auth_value' in reply message"`); while requests merely hang nothing is logged.

Once the watchdog's store probe has failed `--store-health-failure-threshold`
times in a row (default 2), `scripts/tcc_wedge.py` classifies the hang from
independent readings: the same bounded probe on an internal control path (the
state directory) must answer; a bounded `log show` over the whole failing
streak (10 min to 3 h) must contain a sandboxd/tccd Removable Volumes
authorization failure (lines written after a heal inside that window are
ignored, so the burst a release writes cannot justify the next heal; a heal
before the minutes the scan reads cuts nothing); and, when
`TARTCI_TCC_CONTEXT_PROBE` names a command that probes the store from a context
with TCC access (for example over `ssh localhost`, whose sshd holds Full Disk
Access), that command must exit 0. Set it per host as `[launchd_watchdog]
tcc_context_probe` in the fleet profile (launchd/README.md), which the
support-agents step renders into the watchdog plist; never edit the plist by
hand. Only every configured reading agreeing
yields `tcc_attribution_wedge` (`path: error_signature`). The one exception is a
saturated tccd (m3, 2026-11-17: tccd at 90% CPU, a storm of refusals): the
context probe waits on the same tccd and times out too, while `df -P` of the
volume root (statfs, which needs no privacy decision) answers. With the
refusal lines present that is `path: error_signature_saturated`, still
`tcc_attribution_wedge`; a volume that does not answer `df` either, or a
context probe that failed fast instead of timing out, keeps the "the volume,
not tccd, is stalled" veto. `df` answering proves the volume is mounted, not
that its I/O is healthy, so this path leans on the refusal lines.

A wedge can also log nothing at all (m3, 2026-11-13: no refusal line for
hours). For that shape the classifier takes positive readings instead of error
lines (`path: launchd_root_hang`): a fresh launchd job (`launchctl submit` of
`scripts/tcc_launchd_probe_child.py`, bounded by the store timeout and always
removed, with leftovers from a killed pass removed on the next) opens an
internal directory and then the store's volume ROOT; it must answer the
internal open and hang on the root; the internal control path must answer; and
the `TARTCI_TCC_CONTEXT_PROBE` context must answer for the same store. That
command runs under the same bound as the store probe
(`--store-health-timeout-seconds`, 10 s by default), so it must open the store
path itself (not just reach the host) within that bound: it is the reading that
tells a TCC stall from a slow volume, and a store that answers in 15 s from
every context reads as not answering here too. The launchd probe times the
root open from the job's own stamp, so a slow `launchctl submit` or job start
is `inconclusive`, never a hang. With no context probe configured this path
never classifies, and the launchd job and its log scan are skipped (the
verdict says so); set it on a host that needs the heal. A bounded `log show --info --debug` over the probe's window
counts sandboxd `tcc_send_request_authorization() IPC` lines whose thread
logs no next step within 5 s (a hint that the request did not go out, not a
proof that tccd never saw it); that count is recorded and named in the verdict
as corroboration, but neither required nor a veto, because the same wedge
logged one such request on one probe and no IPC line at all on the next.
Readings that disagree fail closed: a fresh launchd job that opens the root or
fails fast on it, or a TCC-granted context that hangs too, vetoes both paths.
`TARTCI_TCC_LAUNCHD_PROBE=0` turns the launchd probe off;
`python3 scripts/tcc_wedge.py --launchd-probe <store>` runs one now and prints
it. Otherwise the
verdict is `stalled_unclassified` (volume stalled, cause unproven) or
`host_unresponsive`, and nothing privileged runs. The verdict and its evidence
are written to `~/.tartci/state/store-health.json` (`classification`), and:

- the watchdog line reads `store-health: healthy: ... [tcc-healed]
  [tcc_attribution_wedge: heal ran, store answered in 8.1 ms]` after a
  successful heal, or `store-health: draining: timeout after 10s [report-only]
  [tcc_attribution_wedge: heal wrapper_missing]` when it could not run;
- each lane's deferral names the cause: event `tcc_attribution_wedge`
  (fields `reason`, `heal`), heartbeat phase `tcc-attribution-wedge` (blocked
  for `gate_supply`, idle for `lane_busy`), and the note `Tart store health is
  unknown — TCC attribution wedge (...; heal: <outcome>)`;
- `tartci doctor fleet` carries a `tcc_wedge` finding: `tcc_wedge_healed`,
  `tcc_wedge_unhealed` (the detail names `wrapper_missing`, `not_permitted`,
  `rate_limited`, `wrapper_rate_limited`, `timeout`, `failed`, or a restart
  after which the store still hangs), `tcc_wedge_unclassified` (the watchdog is
  draining and no fresh wedge verdict names the cause), or `tcc_wedge_none`;
- its `store_stall` finding shows the watchdog's `store-health.json` reading
  (state, failures, classification, age) beside its own probe, and names the
  context of each: the doctor's own probe runs from wherever it was started,
  usually an interactive or ssh shell that already holds an authorization.
  When the doctor's probe answers and the watchdog reads `draining`, the
  finding is `store_context_disagree` (a problem), never `store_ok`;
  `suspect` gives `store_context_suspect`, and a state file the watchdog has
  not rewritten for over two passes gives `store_watchdog_stale` (unknown),
  whatever state it last recorded.

**Most of those hangs are an unanswered privacy consent alert (m3,
2026-11-07 to 11-13).** While macOS shows a consent alert (a
CFUserNotification drawn by UserNotificationCenter) on the console, Removable
Volumes authorizations that need a decision queue behind it, and the alert has
no timeout. A new Shipyard install was the usual trigger: each one runs from a
new `~/.local/share/shipyard/auth-generations/<sha>/shipyard` path, a new
privacy identity. Every watchdog pass reads the window server's window list
(owner names only, no Screen Recording grant; `scripts/tcc_prompt.py`, bounded
child) and records whether UserNotificationCenter has a window ordered on
screen, since when (`~/.tartci/state/tcc-prompt.json`), and whether a Shipyard
generation was installed within 10 min before it. A listing with no windows at
all is `unavailable`, never "no alert". Then:

- with the alert on screen, the same pass runs the fresh launchd probe of the
  store once (it does not depend on the watchdog's own store probe, whose
  context may hold a grant and answer while ungranted jobs hang). A hang on the
  volume root while the job's internal open answers, with a configured
  `TARTCI_TCC_CONTEXT_PROBE` answering if there is one, means a store open
  waits on the alert. When the watchdog's own store probe is draining too, the
  classifier reuses that reading and names the verdict `tcc_prompt_pending`
  (`path: consent_alert`), with or without a context probe; a launchd job that
  opens the root, or fails fast on it, is not this verdict;
- the watchdog pages at once, before its other alert passes: one GitHub issue
  per alert episode, `[tartci] <host> has a macOS privacy prompt waiting: click
  Allow`, opened when the alert is up and either a store open waits on it or
  the alert followed a Shipyard install, and closed when the alert is gone
  (`TARTCI_TCC_PROMPT_ISSUE=0` keeps the WARN line and opens no issue);
- only the owner can click Allow, so the same pass, after the fallback heal
  (and not on the pass a heal ran and dropped the alert), also tells him once
  per alert episode on the fleet Discord channel ("Click
  Allow on <host>", with the issue link, or the issue title if the issue is
  not open yet), through the webhook file fleet-health and fleet-liveness use
  (`~/.config/pulp/secrets/fleet/discord-machine-room.webhook`). The host is
  the only sender. The send is recorded in
  `~/.tartci/state/tcc-prompt-notify.json` only once it succeeds, so a failed
  post is retried on the next pass; a post that reached Discord but timed out
  is sent again (at least once, not exactly once). The WARN line says
  `owner told`, or `owner NOT told: <why>` until a send succeeds. Nothing on
  this path touches /Volumes (the store volume a prompt wedge hangs): the
  webhook file, the receipt, the watchdog's program, generation and log all
  live under the home directory. `TARTCI_OWNER_NOTIFY=0`
  turns it off. On 2026-11-18 the issue alone (tartci #960) waited about 4 h
  for a click;
- the consent-alert pass owns the fallback heal: once a store open has waited
  on the alert for `PROMPT_HEAL_AFTER_S` (15 min) it runs the same scoped heal
  once per alert episode, sharing the store-health heal record as one budget
  (`~/.tartci/state/tcc-prompt-heal.json`; `TARTCI_TCC_HEAL=0` pages only).
  It drops the alert and grants nothing, so Allow at the console is the better
  ending. The store-health heal record for a `tcc_prompt_pending` verdict
  reads `paged`;
- the lane's deferral names it (event `tcc_prompt_pending`, the same blocked
  heartbeat phase as the wedge), and `tartci doctor fleet` reports
  `tcc_prompt_pending` as a problem.

`python3 scripts/tcc_prompt.py --check` prints the reading now without saving
it. Nothing in tartci answers, dismisses or changes a privacy decision.

The heal is one scoped root action and nothing broader:
`sudo -n /usr/local/sbin/tartci-heal-tcc`, a root-owned wrapper that runs
exactly `/usr/bin/killall -KILL tccd`, then `/usr/bin/killall -KILL sandboxd` when
sandboxd is running (launchd relaunches both on demand; SIGKILL because both
daemons defer SIGTERM until idle, and a wedged tccd never is; an absent sandboxd
does not fail the heal),
takes no arguments (its sudoers grant has an empty argument spec, so sudo
refuses any), runs at most once per 30 minutes (stamp in the root-only
`/var/db/tartci-heal-tcc`, plus tartci's own `last_heal` record) and at most
once per failing streak (a restart after which the store still hangs is
`heal escalated`: drain and reboot), refuses to run through a path not owned
by root alone (`wrapper_insecure`), and logs to
`/var/log/tartci-heal-tcc.log`. After a run the watchdog reprobes the store
and records the result; a store that answers again is `action: tcc-healed`.
`killall` exiting 0 only means the signal was delivered, so the watchdog also
re-reads the PIDs of tccd and sandboxd about 5 s later: if they are all the same
processes the outcome is `heal ineffective` (event `tcc_heal_ineffective` and a
`WARN tcc-heal ineffective` line), the page continues, and nothing stronger is
tried. A wider root helper is the owner's decision. An `ineffective` heal
whose installed wrapper's sha256 is a known old SIGTERM version also records
`stale_wrapper`: the live copy in `/usr/local/sbin` predates the SIGKILL change.
A wrapper whose hash is in neither list (a local edit) records
`unknown_wrapper`, a notice with the same install command, never a problem. A
repo change reaches a host only when the installer below is re-run there, and
the new file's sha256 replaces the old one in `WRAPPER_CURRENT_SHA256`
(scripts/tcc_wedge.py) in the same change; a test fails until it does.
Merging a wrapper change changes nothing on a host until
`sudo fleet/ops/install-tartci-heal-tcc.sh --apply` runs there; `tartci doctor
fleet` reports `heal_wrapper_stale` (known old version) or the notice
`heal_wrapper_unknown` until it does. It is installed by hand, once
per host, and again after each wrapper change:

```sh
fleet/ops/install-tartci-heal-tcc.sh             # plan
sudo fleet/ops/install-tartci-heal-tcc.sh --apply
```

With the wrapper absent the watchdog still classifies, records
`heal: wrapper_missing`, and the doctor reports `tcc_wedge_unhealed` naming
the install step; `TARTCI_TCC_HEAL=0` in the watchdog's environment keeps it
classify-only. Operator reads: `python3 scripts/tcc_wedge.py --state`,
`python3 scripts/tcc_wedge.py --scan-log --last-minutes 60`.

**Jobs a wedge leaves blocked are paged; prompt-prone agents are reported.**
Restarting tccd and sandboxd does not release a job already held in `open()`
on the store: on m3 (2026-11-16) com.pulp.fleet.prewall and three fleet-pass
`must-review.py` children stayed blocked for hours after the alert went away,
and a periodic job whose run never ends never starts again.

- *Stuck jobs* (`scripts/tcc_stuck_jobs.py`, every watchdog pass right after
  store health, report only). While store health names a wedge
  (`tcc_attribution_wedge`, `tcc_prompt_pending`, or a store probe that timed
  out past the failure threshold), it finds this user's loaded launchd jobs
  running longer than max(3 x StartInterval, 30 min) whose process tree has an
  argument or cwd under /Volumes (one `ps` read, one `lsof -b -w -d cwd`;
  /Volumes itself is never stat'ed). Each is logged as
  `WARN tcc-wedge stuck <label>: ...`; the episode raises one page (issue
  class `tcc_wedge_stuck_jobs`, closed when the store recovers) naming the
  labels, the pids and the one line that clears them
  (`launchctl kickstart -k gui/<uid>/<label>; kill -KILL <pids>`). It never
  restarts or signals anything, since a fleet-pass run can be legitimately busy;
  runner lanes, `actions.runner.*`, the watchdog itself and KeepAlive
  services without a StartInterval are never reported.
  `python3 scripts/tcc_stuck_jobs.py` prints the current reading.
- *Lint* (`scripts/tcc_risk_lint.py`, at most every 15 min, report only). A
  loaded LaunchAgent whose program, or the interpreter it resolves to, is under
  a Homebrew Cellar or is ad-hoc or unsigned, or whose script argument or
  WorkingDirectory is under /Volumes, and that does not run through
  TartCILauncher.app or ShipyardLauncher.app, is logged as
  `WARN tcc-risk <label>: <reason>`; each newly flagged label is a `tcc_risk`
  event, and the host carries one `tcc_risk` issue while anything is flagged.
  It never unloads anything. `python3 scripts/tcc_risk_lint.py` prints the same
  findings now. The lint judges the program launchd starts: a `/bin/bash` agent
  passes even if the script then execs a Cellar python (most tartci agents run
  the `python.pin` interpreter that way).
- *Host attestation* runs the python.org framework binary at its versioned path
  (`/Library/Frameworks/Python.framework/Versions/3.x/bin/python3.x`, Developer
  ID signed) instead of `/opt/homebrew/bin/python3`.
  `scripts/install_host_attestation.sh --print-python` shows the choice
  (`TARTCI_ATTESTATION_PYTHON` overrides it); with no framework python it falls
  back to Homebrew with a `WARN tcc-risk` line. The watchdog re-renders a loaded
  attestation plist that runs any other interpreter, once.

**Wire Shipyard's GitHub auth to the App token (do NOT skip).** After installing
Shipyard on a host, its GitHub auth must point at the GitHub-App **installation**
token — the `[github.auth]` `source = "command"` block (the
`shipyard-github-app-token` helper + App ID + private-key path) in
`~/Library/Application Support/shipyard/config.toml`. If that config is absent,
Shipyard silently falls back to the ambient `gh` token. For a personal GitHub
App with no user login, that ambient token is the **anonymous 60/hr** bucket, so
Shipyard runs unauthenticated and its menu bar shows **"updates paused"** with no
error surfaced — the exact failure seen on host `m1` (2026-07-06), which had no
`config.toml` at all and stayed paused for hours before anyone noticed.

Copy the config from an already-correct host with the supported
`shipyard auth` commands (the exported bundle is sanitized — it carries the
`token_command` + App ID + key **path**, never a secret):

```bash
# On a known-good host — emit a sanitized auth bundle (no secrets):
shipyard auth export > shipyard-auth.bundle

# On the new host — apply it globally, then confirm:
shipyard auth import shipyard-auth.bundle --scope global
shipyard auth doctor
#   github-auth: ok command helper (github-app-installation)   ← want this
#   github-auth: ... gh-cli (ambient)                          ← DEGRADED (60/hr)
```

The private key referenced by `token_command` is **not** in the bundle — it must
already exist at the referenced path on the new host (copy it out-of-band via
your own secret-transfer path; never commit it). `tartci doctor` runs
`shipyard auth doctor` for you and WARNs when the effective source is
`gh-cli (ambient)` rather than `github-app-installation`, so a degraded host is
caught the next time anyone runs `tartci doctor` on it. Hosts without Shipyard
installed stay green (the check is skipped, non-fatal).

### GitHub App runner-group access

The Mac Pro's external policy verifier uses Shipyard's App identity and needs an
organization permission that TartCI's ordinary repository polling does not:
**Self-hosted runners: Read-only**. Repository
`Actions` permission can read runs and jobs, but cannot read
`/orgs/<org>/actions/runner-groups/...`. The host-side verifier uses those organization
endpoints to fail closed unless the selected repositories, selected workflows,
and live runner membership still match the intended trust boundary.

### JIT denial receipt: self-clearing and manual cases

`jit-admission-denied.<key>` in the lane state directory has a `cause=` line.

- `cause=repository_access`: the repository-access precheck said "deny" (for
  example runner group 8 disallowing public repositories). After the owner fixes
  the group, the lane re-runs that read-only precheck at most every
  `TARTCI_JIT_DENIAL_RECHECK_SECS` (default 900) while the key is being served
  and removes the receipt itself. Look for `jit_denial_cleared` (with the
  verdict as evidence) or `jit_denial_recheck_still_denied` in the lane events.
  Set the variable to `0` to require a manual clear. The `.recheck` file next
  to the receipt holds the time of the last attempt.
- `cause=credential`, or no `cause=` line (written by an older lane): a 401, 403
  or 404 from GitHub. Repair the auth route, then clear the receipt by hand.
  The lane never retries these, with one exception: a `cause=credential`
  receipt whose `detail=` names an error file that shows a GitHub rate limit
  (older lanes filed a rate-limit 403 as a credential refusal) takes the same
  bounded recheck and clears with `jit_denial_cleared cause=credential_rate_limited`.

A GitHub rate limit (primary "API rate limit exceeded", a secondary or abuse
limit, HTTP 429, or a Retry-After) never writes a receipt. The lane logs
`jit_github_rate_limited`, writes `github-rate-limited` in the state directory,
and boots no VM until it expires: `TARTCI_GITHUB_RATE_LIMIT_BACKOFF_SECS`
(default 120), doubling per consecutive hit up to
`TARTCI_GITHUB_RATE_LIMIT_BACKOFF_MAX_SECS` (default 1800), raised to any
Retry-After. The next answered proof removes it.

### JIT registration preflight (all macOS fleet hosts)

Keep `TARTCI_GH_CLI=ghapp` for every M1, M3, and M5 lane. For runner group `1`,
TartCI uses the repository runner endpoint. Any non-default group uses the
organization JIT endpoint:

```bash
ghapp api -X POST orgs/<org>/actions/runners/generate-jitconfig \
  -f name=<unique-disposable-name> -F runner_group_id=<group-id> \
  -f 'labels[]=self-hosted' -f 'labels[]=macOS' -f 'labels[]=ARM64'
# Read .runner.id from the response, then remove the disposable registration.
ghapp api -X DELETE orgs/<org>/actions/runners/<runner-id>
```

This is an authorization probe only; it must not start a VM, dispatch a
workflow, or leave a runner record. A repository-endpoint 404 is not evidence
that the App cannot mint the organization endpoint. If the exact probe fails,
leave the lane's JIT denial fuse intact and repair the App installation or its
approved organization permission. Never fall back to ambient `gh`, a registry
credential, an image-pull token, or a project experiment token.

The M1 macOS-27 stackbench credential is GHCR-only. GHCR harnesses pin
`/usr/bin/curl` because an M1 PATH-shadowing wrapper once appended a second
Authorization header and caused a false 401. This curl rule is unrelated to
the Actions JIT path.

That read access enables more than a dashboard. It lets the deployment
prove that disposable Tart macOS runners, the separate Proxmox Linux pool, and
native Intel macOS capacity are attached to the right capability before work is
admitted. The result is useful local capacity without making a public-repository
self-hosted runner a general-purpose execution target. Grant **Read & write**
only to an unattended controller that must configure runner groups or remove
registrations; observation and verification need read-only access.

This verifier is a host-specific integration, not currently a built-in
`shipyard runner` check. Runner-group policy also is not a sandbox: any permitted
workflow can execute the code it checks out. Untrusted PR work still requires a
disposable guest with no host credentials or writable host mounts, along with
the repository's fork and approval controls.

Changing the GitHub App definition is only half the operation:

1. Save the new organization permission on the App.
2. Approve the pending permission update on the organization installation.
3. Expire or replace any locally cached installation token, then mint a new one.
4. Verify the exact group with the App-backed CLI:

   ```bash
   ghapp api orgs/<org>/actions/runner-groups/<group-id>
   ghapp api orgs/<org>/actions/runner-groups/<group-id>/repositories
   ghapp api orgs/<org>/actions/runner-groups/<group-id>/runners
   ```

If the App settings show the permission but these calls return
`403 Resource not accessible by integration`, first compare the installation's
approved permissions with the App definition, then refresh the token. Do not
work around the failure with a broader personal token.

---

## 2. macOS lane (Tart)

Native, fast, CoW clones. **Layered golden tiers** keep re-bakes cheap:

```
base  (cirruslabs macOS) → toolchain (Xcode CLT, brew deps, ccache) → project (Skia/Dawn baked, ccache warm)
```

Summary recipe (the macOS plan has the full detail):

```bash
# 1. Pull the cirruslabs macOS base image
tart pull ghcr.io/cirruslabs/macos-sequoia-xcode:latest

# 2. Bake Tier 0 (toolchain): clone the base, install brew deps + ccache, inject keys
tart clone ghcr.io/cirruslabs/macos-sequoia-xcode:latest macos-build-base
#   ...provision inside (brew bundle, ccache, sshd keys, Tailscale)...

# 3. Bake Tier 1 (project): clone Tier 0, bake immutable/expensive artifacts
#    (Skia/Dawn static libs) into the golden so each clone gets them CoW-free
tart clone macos-build-base pulp-mac-build
```

### Release Rust must be baked, not downloaded per job

Pulp's release lane builds the Rust CLI on both Darwin architectures. The
`pulp-build-runner` golden must therefore carry stable Cargo plus the Intel
standard library. Homebrew's `rustup` formula is keg-only and does not include
`rustup-init`; installing the formula alone is not enough. Before tagging a
golden, run this as the guest's `admin` user:

```bash
eval "$(/opt/homebrew/bin/brew shellenv)"
brew install rustup
rustup_bin="$(brew --prefix rustup)/bin"
mkdir -p "$HOME/.cargo/bin"
for tool in rustup cargo rustc rustdoc rustfmt cargo-clippy clippy-driver; do
  test ! -x "$rustup_bin/$tool" || ln -sfn "$rustup_bin/$tool" "$HOME/.cargo/bin/$tool"
done
export PATH="$HOME/.cargo/bin:$PATH"
rustup default stable
rustup component add rustfmt clippy
rustup target add x86_64-apple-darwin
```

Verify a fresh clone, not the mutable bake VM: `~/.cargo/bin/cargo --version`,
`~/.cargo/bin/rustup target list --installed`, and a TLS probe to GitHub must
all succeed. This keeps releases working during a transient rustup outage and
proves the state that disposable runners actually inherit. Pulp's release
workflow deliberately probes `~/.cargo/bin` by absolute path and appends that
directory to `GITHUB_PATH`, so shell-profile PATH persistence is not required;
link both `cargo` and `rustup` there so the following Intel-target step inherits
both commands.

**Cache split (applies to every OS):**
- **Immutable + expensive → baked into the golden** (Skia/Dawn static libs).
  CoW-shared, ~free per clone.
- **Mutable + growing → host-mounted virtio-fs** (ccache). Match guest/host uid
  so the shared cache is writable both ways.
- **FetchContent sources → a read-only snapshot.** Pulp's `setup.sh --deps-only`
  replaces git indexes and submodule configs in the live cache on every run,
  and a guest copying it then failed with `FetchContent seed changed during
  three hydration attempts`. Before each boot `scripts/fetchcontent_snapshot.py`
  copies the cache (copy-on-write on APFS) to `tartci-fetchcontent-snapshots`
  beside it and the VM mounts that copy. A copy is reused until a source file or
  a checked-out commit changes. If sources keep changing, the boot is
  deferred before a lease or VM exists (event `fetchcontent_snapshot_failed`,
  `rc=75`; `rc=1` means the copy could not be made, and the lane log says why).
  A lane this keeps from serving is reported NOT SERVING with the cause
  `no stable FetchContent copy`.
  Copies unused for three days are removed at the next new copy.

### What the JIT runner declares to each job

The macOS JIT runner writes three optional keys into the guest runner's `.env`,
after stripping any preserved copies so a golden cannot forge them:

- `TARTCI_GUEST_CORES` / `TARTCI_GUEST_MEM_MB` — the VM lease the clone was
  sized to (`tartci_set_tart_vm_size`). An in-guest build governor with no host
  profile can read these instead of inferring its budget; Pulp's
  `tools/ci/governed-build.sh` and its ctest step treat them as a ceiling that
  can only narrow what the guest sees. They change no number on their own: the
  guest's memory is already sized so its tier-0 bound is `-j(C-1)`. A faster
  gate on a small host comes from a larger lease (`vm_pool_cores`, the
  `TARTCI_VM_LEASE_MAX_MEM_MB` ceiling), not from these keys.
- `TARTCI_PIP_WHEELHOUSE` — set only when a host wheelhouse was mounted (below).
- `TARTCI_ARTIFACT_CACHE` — set only when a host artifact cache was mounted (below).

### Optional pip wheelhouse (no rebake)

A job that pip-installs wheels otherwise reaches PyPI through the guest's
egress relay, so an allowlist gap or an index outage fails a required gate. A
host directory of pre-downloaded, hash-verified wheels removes that network
dependency without touching the golden:

```bash
scripts/pip-wheelhouse.sh sync \
  --lock /path/to/pulp/tools/motion/visual/requirements.lock \
  --python-version 3.14 --platform macosx_14_0_arm64
```

This fills `${TARTCI_CI_CACHE:-~/.cache/pulp-ci}/pip-wheelhouse` (override
with `TARTCI_PIP_WHEELHOUSE_DIR` or `--dir`). The next VM boot mounts it
read-only as `pip-wheelhouse` and declares `TARTCI_PIP_WHEELHOUSE`; no service
restart is needed, and an empty or absent directory leaves boots unchanged.
`--python-version` is the guest interpreter the job installs into (Pulp's gate
installs into the Homebrew Python CMake resolves, 3.14 on the current golden),
not the host's. The sync refuses an unhashed lock, never rewrites a wheel in
place (a guest may be reading it), and is additive: re-run it after the lock
changes. The consuming job still installs with `--require-hashes`, so the
wheelhouse decides where the bytes come from, never which bytes are accepted.

### Signing keychain: never a password dialog

A process in the GUI login session that touches a locked non-login keychain
makes securityd show a password dialog for that keychain, and only
`~/.config/pulp/secrets/keychain.env` holds that password. macOS locks those
keychains again at every login and logout. Three things keep the dialog away:

- Every tartci signer names its keychain (`codesign --keychain <dedicated>`)
  and unlocks it in its own session first. The dedicated keychain is
  keychain.env's `PULP_SIGN_KEYCHAIN`, or its `-unattended` sibling when
  `pulp ship doctor` has built one.
- `com.danielraffel.tartci.keychain-unlock` (installed by `tartci setup`, and
  reinstalled by the launchd watchdog wherever keychain.env exists) runs
  `tartci keychain-unlock` at login and every 15 minutes. It unlocks only the
  dedicated keychain, with the password on `security -i`'s standard input, and
  clears any auto-lock. State: `~/.tartci/state/keychain-unlock/last.json`.
- `tartci pool status` prints `signing prompts:` and `tartci doctor fleet`
  reports `signing_prompts_*`. It flags a second signing keychain on the user
  search list, a password that no longer unlocks the dedicated keychain, a
  keychain that re-locks on its own, and an unlock agent that is missing,
  failing or stopped.

Never run `security show-keychain-info` (or anything that reads a keychain)
against a keychain that may be locked: on a GUI host that read is itself what
raises the dialog. Unlock with `unlock-keychain -p` first, which never prompts.

### Optional artifact cache: git mirrors and pinned archives (no rebake)

Every job on a disposable guest otherwise re-downloads the same bytes. Measured
on Pulp's required `macos` gate (2026-09-30): a depth-2 checkout (56 MiB) plus
the GPU-provenance `--unshallow` (57 MiB) on every job, the pinned Chrome for
Testing archive (187 MB) and the prebuilt Skia archive (57 MB), and the iOS
simulator Skia slice (69 MB) whenever the iOS gate runs. A host directory
shared read-only lets the guest take those bytes from local disk:

```bash
scripts/artifact-cache.sh git-sync --repo Generous-Corp/pulp
scripts/artifact-cache.sh add --url <archive url> --sha256 <pinned digest>
scripts/artifact-cache.sh status
scripts/artifact-cache.sh prune --older-than-days 30
scripts/artifact-cache.sh refresh [--compact-above 16]
```

`tartci artifact-cache <args>` runs the same script through the installed
wrapper.

This fills `${TARTCI_CI_CACHE:-~/.cache/pulp-ci}/artifact-cache` (override with
`TARTCI_ARTIFACT_CACHE_DIR` or `--dir`). The next VM boot mounts it read-only
as `artifact-cache` and declares `TARTCI_ARTIFACT_CACHE`; no service restart is
needed, and an empty or absent directory leaves boots unchanged.

- `git/<owner>/<repo>.git` is a bare mirror of one branch. A job adds its
  `objects` directory as a Git alternate before fetching, so the server sends
  only what the mirror lacks. A stale mirror still saves every byte it holds;
  re-run `git-sync` to keep the saving near total. The mirror never collects
  garbage on its own and `git-sync` only adds packs; fold them with
  `compact --repo ...`, which refuses while any Tart VM is running because a
  guest reads the packs through the share for its whole job. Never delete a
  mirror while VMs are running.
- `refresh` keeps every mirror that already exists current: it re-fetches each
  branch the mirror holds and never creates a mirror, so a host that never ran
  `git-sync` is unchanged and an absent cache is a no-op. With
  `--compact-above N` it also folds a mirror holding more than N packs, but only
  when Tart reports zero running VMs at that moment; a running or unknown VM
  count defers compaction to a later pass. A failed mirror does not stop the
  others and the pass exits 1. After the mirrors and pins it also stores the
  GitHub Actions Runner archive that `providers/tart-macos/runner.sh` pins (url
  and digest from `runner.sh --print-runner-archive`), so a VM copies it from the
  mount, re-hashes the copy, and downloads only when the entry is absent or does
  not verify. Like the rest of `refresh` it runs only on a host that already has
  a mirror, and a lane that overrides `TARTCI_RUNNER_VERSION` or
  `TARTCI_RUNNER_SHA256` must give the refresh agent the same override or that
  lane keeps downloading. The `com.danielraffel.tartci.artifact-cache-refresh`
  LaunchAgent (`launchd/com.danielraffel.tartci.artifact-cache-refresh.plist.template`)
  runs `refresh --compact-above 16` every 6 hours (`StartInterval`, so not
  aligned to the clock; `RunAtLoad` off) at `ProcessType=Background` with
  `LowPriorityIO`, against the same `TARTCI_CI_CACHE` the runner plists use.
  `tartci setup` installs it with `scripts/install_artifact_cache_refresh_agent.sh
  --install` (idempotent; `--plan` shows what it would do). Its log is
  `~/Library/Logs/tartci/tartci-artifact-cache-refresh.log`.
- `sha256/<hex>` holds a file whose SHA-256 is `<hex>`. `add` takes the digest
  the consuming job already pins and refuses bytes that do not match it, and a
  consuming job must re-verify the digest and fall back to its own download
  when the entry is absent: the cache decides where the bytes come from, never
  which bytes are accepted. Re-adding a present blob re-verifies it and
  refreshes its age; `prune` removes blobs nobody re-added within the window.

Nothing is rewritten in place (a guest may be reading it): blobs and new mirrors
are staged beside their destination and renamed into place, and one writer runs
at a time per cache. Size is bounded by what you add: one mirror per repository
plus the pinned archives you list.

### Per-job ccache write isolation (on for every fleet lane)

Without it every guest mounts the host ccache read-write, so a job torn down
mid-build (a Tart hang, a timeout, a cancel) can leave half-written direct-mode
manifests that every later job trusts, and any job, red or green, can write or
overwrite any entry a later job (a merge-group gate included) links. On m3 in
September 2026 torn manifests made every gate build link the wrong objects for
17 hours. Setting `ccache_write_isolation = true` on a `[[lane]]` (it renders
`TARTCI_CCACHE_WRITE_ISOLATION=1`) makes each job:

- boot with ONE ccache mount instead of the legacy read-write `ccache`:
  `ccache-shared` = `<layers>/shared`, **read-only**, read through ccache remote
  storage that is also marked `read-only`;
- write its new entries only to a **guest-local** directory
  (`~/.tartci-ccache/job/remote`, `remote_only`). The guest has no writable
  path, link or inode on the host cache filesystem for its ccache;
- when, and only when, the job's verdict is green (clean listener exit, no
  lifecycle quarantine, and the host's own GitHub observation: a `terminal`
  receipt with conclusion `success`, bound to this run and job, for a trusted
  ref: a push to `main` or a merge-group run). A job that completed while later
  jobs of its run were still going is observed as `terminal_pending_run` and
  carries the `listener_exited_workflow_active` lifecycle quarantine; that
  pairing is accepted when the receipt says the job completed with `success`
  and is bound to both the run and the job. The guest-written runner log is
  attacker-controlled output; it can turn a verdict red but never green, and
  no receipt means red. A pull-request job's results are never promoted. The host
  pulls the guest's entries over ssh as a tar stream while the VM is still up
  (`ccache_layer.py receive`, bounded by `TARTCI_CCACHE_LAYER_PULL_SECS`,
  default 900, and `TARTCI_CCACHE_LAYER_PULL_MAX`, default 20G; every member's
  declared size counts against the cap before it is read, accepted or not, and a
  second `stats.txt` fails the pull). Every member is validated: only regular files named `remote/<k0k1>/<rest>` that start with a
  ccache entry header are written, by the host, `O_EXCL|O_NOFOLLOW`, mode 0644,
  mtime = receive time; links, devices, other paths and non-entries are
  dropped. The layer is promoted into the shared store once `tart list` proves
  the VM is gone. A red, cancelled or timed-out job is never pulled; a failed,
  timed-out or oversized pull settles red.

`<layers>` is `$CACHE_ROOT/ccache-layers-v1`, a **sibling** of the legacy
`$CACHE_ROOT/ccache`, never inside it, so a lane still on the legacy writable
mount (one not yet switched, or an operator `run.sh`) cannot reach the shared
store. If the layers root is unusable at boot (a symlink anywhere in it, a
failed create), the VM boots with **no** shared cache (a cold, private guest
cache), never the legacy writable mount; the lane logs
`ccache_layer_attach_failed` in its `events.jsonl`, and a lane that keeps
logging it is running every job cold. A pull interrupted mid-stream leaves a
host layer that teardown (`ccache_layer_abandon`) or the next boot's sweep
deletes unpromoted. With isolation on, the boot neither prepares nor guards the
legacy ccache directory, which no VM mounts.

Promotion hard-links result entries so an existing result is never
overwritten, replaces an existing manifest with a newer one (newer = received
later, since the host sets every mtime), rejects anything that is not a ccache
entry in a well-formed key path, and runs after the job, off its critical
path. The pull itself does hold the slot: a warm job's layer is small, a cold
job's can be several GB.

The store uses ccache's `file:` remote layout, which differs from the legacy
primary cache, and starts **cold** on each host: until the first green job of
a host promotes, that host's gate builds miss. The shared store is trimmed to
`CCACHE_MAX_SIZE` by mtime (receive time; a read-only hit does not refresh it),
so eviction is oldest-promoted, not least-recently-used. The legacy primary
cache is no longer mounted or hit; the fleet profiles set
`gate_ccache_max_age_days = 3` so `gate_ccache_trim` empties it within days
(m3's held 3.8 GB on 2026-11-14). The per-host disk delta is the new store, up
to `CCACHE_MAX_SIZE`.

**Seeding a cold host from a peer.** `tartci ccache seed --from <host>` warms a
cold store, and `--dry-run` validates identities and source receipts without
copying. The command uses the same `ccache_layer.py seed` path as the lanes.
It defaults to the host's `ccache-layer-state/identity.json` and
`ccache-layer-state/peers/<host>.identity.json`; override those with
`TARTCI_CCACHE_IDENTITY_FILE` and `TARTCI_CCACHE_PEER_IDENTITY_FILE` when the
files live elsewhere. `--force-warm` is retained for explicit operator intent,
and rerunning a seed is safe because existing keys are never replaced.
The lower-level `ccache_layer.py seed` warms the store from keys a trusted
peer's own promoter recorded. It builds the pull itself:
`ssh <peer>`, then the peer's `<CACHE_ROOT>/ccache-layer-state/promotions/*.keys`
select files from the fixed source `<CACHE_ROOT>/ccache-layers-v1/shared`, so a
file in that store that no promotion recorded is never exported. There is no
free-form pull command. A `--peer-cache-root` that names a `ccache`,
`tartci-layers-v1` or `ccache-layers-v1` component, a `..`, or a relative path is
refused. The September write-isolation opt-in kept its store at
`$CACHE_ROOT/ccache/tartci-layers-v1/shared`, inside the guest-writable legacy
mount, and its entries pass header validation, so that path must never be a
source.

The stream goes through `receive` unchanged (every member validated, capped by
`--max-bytes`, created fresh with the host's mtime) into a `jobs/seed-<peer>-*`
layer, then through `promote_layer` with manifest replacement off, so a key the
host already has, result or manifest, always wins. The store is then trimmed to
`--max-size`. A seed refuses:
- unless both identity files parse and match exactly (before anything is pulled);
- while `green/` holds a layer waiting to promote, because its manifests would
  lose to the seeded ones. This is checked only when the seed starts: a job that
  settles green during a long seed can still lose a manifest to a seeded one,
  which costs that key a miss, never a wrong object;
- while another seed holds `seed.lock`.

Every run writes exactly one `ccache_seed` audit event: `seeded` (peer,
`bytes_received`, counts, identity) or `refused` with the reason, including lock
contention, a failed ssh, a full disk and an invalid peer name.

Blast radius: a seed trusts the peer's promoter. A compromised peer, or a bug in
its promotion, controls every key the cold host does not already have, for every
later trusted and untrusted build on that host, until the entries are trimmed or
removed. Seed only from a fleet host whose own audit shows trusted promotions.

Rollback: each seed lists the keys it added (written even when promotion fails
partway) in
`ccache-layer-state/promotions/seed-<peer>-<ts>-<id>.keys`. Deleting those
entries returns the store to its state before the seed (a later job may have
used them; removing an entry only causes a miss):

    cd "$CACHE_ROOT/ccache-layers-v1/shared"
    while IFS= read -r k; do rm -f -- "${k%"${k#??}"}/${k#??}"; done \
      < "$CACHE_ROOT/ccache-layer-state/promotions/seed-<peer>-<ts>-<id>.keys"

Both lanes must run the same golden and compiler. The identity (schema 2) is
the golden's name, the guest compiler's version line, and `golden_shape_sha256`:
the SHA-256 of the golden's `tart get --format json` reduced to `CPU`, `Memory`,
`Disk`, `DiskFormat`, `Display` and `OS`, with sorted keys. `Size` (the disk's
used bytes), `State` and `Running` change with use and between hosts, and the key
order differs between Tart versions, so they are left out; a missing key refuses.
Hosts on the same golden and compiler match even when their Tart versions differ.

The shape keys say nothing about Xcode, the SDK or macOS: they catch a golden
name that points at a differently shaped VM and nothing else. The `compiler`
line is the only field that tells two toolchains apart, so it must carry the
clang build number, for example `Apple clang version 21.0.0
(clang-2100.1.1.101)`; a line without `(clang-<build>)` is refused. Read each
host's line from that host's own gate job log (the Pulp job's toolchain check
prints `clang++: Apple clang version ...`) or `xcrun clang --version | head -1` in a booted clone
of that host's golden. Never paste one host's line into both files.

The identity is a guard against an operator mistake, not a proof that the two
disks hold the same bytes: tartci records no content digest for a macOS golden.
`CCACHE_COMPILERCHECK=content`, which the gate guests set
(`providers/tart-macos/runner.sh`), hashes the file ccache is handed. The Pulp
gate builds through `/usr/bin/cc` and `/usr/bin/c++` (CMake's `Check for working
CXX compiler: /usr/bin/c++`), which is the xcrun shim, one file shared by many
`/usr/bin` tools, so it does not hash clang itself. What makes a differing host
miss is the content of every header in each translation unit's include closure
(SDK, libc++, clang resource headers), plus flags and source, hashed in direct
and preprocessor mode. The residual risk: a translation unit whose whole include
closure is byte-identical under two Xcodes can take an object a different clang
built. A rebake of the mutable `:latest` golden on one host already carries the
same exposure; the build-number check on `compiler` keeps a seed from adding a
new one.

A schema-1 identity (the SHA-256 of the raw `tart get` output, which never
matched across hosts) is refused as retired; regenerate both files.

On each host, write the identity with the gate golden and that host's compiler
line. Point Tart at the host's fleet store (`host.tart_home` in
`~/.config/tartci/macos-fleet-profile.toml`), or `tart get` reads the default
store, which may hold another copy of the golden or none:

    TART_HOME=<host.tart_home> \
    python3 scripts/ccache_layer.py --root "$CACHE_ROOT/ccache-layers-v1" \
      --state "$CACHE_ROOT/ccache-layer-state" identity \
      --golden pulp-build-runner:latest \
      --compiler "Apple clang version 21.0.0 (clang-2100.1.1.101)" \
      > /tmp/lane.identity.json

Copy the peer's file to the cold host, then run on the cold host:

    python3 scripts/ccache_layer.py --root "$CACHE_ROOT/ccache-layers-v1" \
      --state "$CACHE_ROOT/ccache-layer-state" seed --from m5studio \
      --local-identity /tmp/lane.identity.json \
      --peer-identity /tmp/m5studio.identity.json --max-bytes 20G --max-size 40G

Judge it by the next trusted gate job on that host: its `ccache per-job json`
hit rate and its `Build` step minutes.

What it does not close:

- A promoted layer is still the guest's own claim about which object a key
  names. Only layers from trusted refs (a push to `main`, a merge-group run) are
  promoted, so a pull-request author cannot repoint a manifest; but a trusted
  job's new results are trusted, and its manifests replace older ones. Fork pull
  requests never reach these lanes; release-tier boots mount no shared cache.
- `configure-checks` is mounted **read-only** under isolation; the guest seeds a
  local copy with rsync, so no writable share sits beside `ccache-shared` and a
  cross-share `link()` has no writable target. The cost: configure-check results
  a job produces are no longer written back to the shared host directory.
- The operator `providers/tart-macos/run.sh` still mounts the legacy ccache
  read-write, and the Linux provider mounts its own `ccache-linux` read-write;
  neither reaches `<layers>`. Guest network is unchanged (Tart NAT).
- Only a unit test (`ProfileTests.test_every_fleet_lane_enables_isolation`)
  enforces that every fleet lane sets the key; the profile validator only
  type-checks it.

Host-only state, including the audit log (`audit.jsonl`, one JSON line per
receive / settle / promote / discard / trim, with the job's own hit and miss
counters, pulled as data, on each promote) and the list of keys each promotion
wrote (`promotions/*.keys`), is in `$CACHE_ROOT/ccache-layer-state/`.

Rollout: the key is set on every lane of every fleet profile; the normal fleet
install re-renders the lane plists and reloads each lane at an idle boundary.
Roll back a lane by deleting its key and re-rendering. Verify with:

```bash
state="$CACHE_ROOT/ccache-layer-state"
grep -c '"event": "promote"' "$state/audit.jsonl"                   # grows on green jobs
grep '"event": "settle"' "$state/audit.jsonl" | grep '"verdict": "red"'  # and no promote follows these
grep -h 'ccache_layer_attach_failed\|ccache_layer_pull_failed' "$STATE_DIR"/events.jsonl  # lane state dir; should stay empty
grep '"event": "promote"' "$state/audit.jsonl" | tail -5             # per-job hit counters after warm-up
```

**Ephemeral runner concept:** an ephemeral per-job GitHub Actions runner clones
the golden, mounts the host caches, runs **one** job, and self-destructs. The
golden is never mutated; all per-run state lives in the disposable clone.

> macOS-guest **2-running-VM kernel cap** applies (Apple Virtualization limit).
> Linux/Windows guests are **uncapped** — that's where local parallelism lives.

---

## 3. Linux lane (Tart)

End-to-end: pull base → bump resources → durable keys + mounts → deps → Skia →
build → test. Native arm64 builds at full speed; x64 is cross+emulate (§3.8).

### 3.1 Pull a **pinned** Ubuntu 24.04 arm64 base (never `:latest`)

`:latest` drifts glibc/sysroot underneath your golden. Pin a concrete tag or
digest and record it in the manifest:

```bash
tart pull ghcr.io/cirruslabs/ubuntu:24.04        # then re-pin to a digest you record
# manifest: base = "ghcr.io/cirruslabs/ubuntu:24.04@sha256:<pin>"
tart clone ghcr.io/cirruslabs/ubuntu:24.04 pulp-linux-build
```

### 3.2 Bump disk / RAM / CPU (on a **stopped** VM)

`tart set` only works while the VM is stopped. Cloud-init auto-grows the root
partition to fill the larger disk on next boot.

```bash
tart set pulp-linux-build --disk-size 80 --memory 16384 --cpu 8
tart run  pulp-linux-build --no-graphics &     # boot once; cloud-init grows the FS
```

### 3.3 Durable SSH keys (work around cloud-init)

cirruslabs cloud-init images **re-apply the default `~/.ssh/authorized_keys` on
every boot**, so anything you add there is wiped. The durable pattern:

1. Write your injected keys to an **unmanaged** file cloud-init doesn't touch:
   `~/.ssh/authorized_keys_ci`.
2. Add an sshd drop-in that tells sshd to read it:

   ```
   # /etc/ssh/sshd_config.d/10-ci-keys.conf
   AuthorizedKeysFile .ssh/authorized_keys .ssh/authorized_keys_ci
   ```

This survives reboot; the standard file is **not** durable here. Never bake
private keys.

Then sync your host `~/.ssh/config` so `ssh pulp-linux` works (a managed block
between `# >>> pulp-ci` / `# <<< pulp-ci` markers, one `Host` stanza per running
VM pointing at the current `tart ip`):

```bash
# tart-sshconfig.sh sync   (vmnet IPs are per-boot; this keeps the alias current)
ssh pulp-linux 'echo ok'
```

### 3.4 Durable host-ccache mount (systemd .mount, NOT fstab)

cloud-init **reverts `/etc/fstab` on every boot**, so an fstab line for the
virtio-fs cache won't stick. Use a **systemd `.mount` unit** instead (or mount at
job runtime). The virtio-fs mechanics:

```bash
# Each `tart run --dir="NAME:host-path"` exposes the share under the automount tag.
tart run pulp-linux-build --dir="ccache:<vm-store>/linux-ccache" --no-graphics &

# Inside the guest, the automount tag is com.apple.virtio-fs.automount;
# each named --dir appears as <mnt>/NAME:
sudo mount -t virtiofs com.apple.virtio-fs.automount <mnt>
ls <mnt>/ccache        # the rw named subdir (the share ROOT is perm-restricted)
```

> **ccache hashing config MUST match** between the cache-populating build and the
> warm build, or the keys differ and you get near-zero hits. Set `CCACHE_BASEDIR`
> / `CCACHE_NOHASHDIR` identically in both. A mismatched prime once gave a
> misleading 10.69%; matched config gave **99.93%**.

### 3.5 Install the full build dependency set

Mirror the project's canonical Linux dependency list **first**, then add the CI
extras. (For Pulp this is `build.yml`'s "Install Linux dependencies" step.)

```bash
ssh pulp-linux sudo apt-get update
ssh pulp-linux sudo apt-get install -y \
  libasound2-dev libdbus-1-dev libdrm-dev libegl1-mesa-dev \
  libfontconfig1-dev libgbm-dev libgl1-mesa-dev libx11-dev libxext-dev \
  libxfixes-dev libxi-dev libxinerama-dev libxkbcommon-dev libxrandr-dev \
  libxrender-dev libxss-dev libxtst-dev libwayland-dev wayland-protocols \
  libicu-dev \
  cmake ninja-build clang lld ccache git git-lfs python3 \
  gcc-x86-64-linux-gnu g++-x86-64-linux-gnu binfmt-support
```

- `libicu-dev` is needed because Pulp opts into direct `icu::Locale` /
  BreakIterator calls when Skia + ICU public headers are present; libskia exports
  SkUnicode, not ICU's own symbols (see gotchas: ICU link).
- `libjack-jackd2-dev` is **deliberately omitted** — base Linux compiles fine
  without it; only add it for a JACK-enabled lane.
- `gcc/g++-x86-64-linux-gnu` + `binfmt-support` are for the x64 smoke lane
  (§3.8). The provision script also installs Rosetta-for-Linux and the amd64
  runtime libraries needed by dynamic x64 binaries.

### 3.6 Fetch prebuilt Skia (linux-arm64) + bake it

Bake the static lib into the golden so each clone gets it CoW-free:

```bash
ssh pulp-linux 'cd pulp && python3 tools/deps/fetch_skia_for_release.py --arch linux-arm64'
```

> **Arch-path collision (matters for §3.8):** the fetch script maps **both**
> `linux-arm64` and `linux-x64` to the **same** `linux-gpu/lib/Release/libskia.a`
> (`arch_subdir=""` for Linux), and Skia is selected by OS, not target arch. You
> **cannot bake both Linux arches into one tree** as-is — use separate `SKIA_DIR`
> roots per target arch, or add a Linux arch-subdir to the fetch script. Native
> arm64 alone (this section) is unaffected.

### 3.7 Configure Release, build, test

```bash
ssh pulp-linux 'cd pulp && cmake -S . -B build -DCMAKE_BUILD_TYPE=Release'
ssh pulp-linux 'cmake --build pulp/build -j8'
ssh pulp-linux 'ctest --test-dir pulp/build --output-on-failure'
```

**Proven results (Tart Linux golden, arm64):** build **1003/1003 green**
(VST3+CLAP+standalone); `ctest` **99% (9366/9370)** — the 4 failures are
env/golden-baseline (no git remote, arm64 raster goldens, fs iteration order),
not regressions. Cold build ≈ **1:47** compile (configure ≈ 273 s); **warm build
20.8 s @ 99.93% ccache hits** across a CoW clone (beats the macOS lane's 88%).

A fast inner-loop variant: `-DPULP_ENABLE_GPU=OFF` for a no-Skia smoke.

### 3.8 Linux x86_64 — cross-compile + Rosetta-emulated test (wired)

The guest is ARM64; you reach x86_64 by cross-compiling in-guest and running the
test subset under Rosetta-for-Linux (binfmt). This is wired into the provider —
`tartci up linux --target-arch x86_64` (or `providers/tart-linux/run.sh
--target-arch x86_64`). The manifest declares it with `target_arch = "x86_64"`,
`cross = true`, and an `[emulation]` table (see `manifests/example.x64.toml`).

What the provider does when `target_arch != arch`:

1. **Toolchain** — install-if-missing `gcc-x86-64-linux-gnu` /
   `g++-x86-64-linux-gnu`, plus Rosetta binfmt registration. CMake is
   configured with `-DCMAKE_SYSTEM_PROCESSOR=x86_64
   -DCMAKE_C_COMPILER=x86_64-linux-gnu-gcc -DCMAKE_CXX_COMPILER=…-g++`.
2. **Rosetta runtime** — host Rosetta is installed with
   `softwareupdate --install-rosetta --agree-to-license`, Tart boots x64-smoke
   clones with `--rosetta=rosetta`, the guest mounts the Rosetta virtiofs share
   at `/mnt/rosetta`, and systemd re-registers binfmt after reboot. The golden
   also carries an amd64 apt source + `libc6:amd64 libstdc++6:amd64
   libgcc-s1:amd64 zlib1g:amd64 libtinfo6:amd64 libxml2:amd64`, so dynamic x64
   binaries have `/lib64/ld-linux-x86-64.so.2`. The binfmt register string must
   be written with literal `\xHH` escapes (`printf '%s'`); `binfmt_misc` decodes
   them itself.
3. **GPU off by default.** The fetch script maps both `linux-arm64` and
   `linux-x64` to the SAME `build/linux-gpu/lib/Release/libskia.a`
   (`arch_subdir=""` — §3.6), so you can't reuse the baked arm64 Skia for an x64
   link. The cross build therefore defaults `-DPULP_ENABLE_GPU=OFF`. To build
   GPU-on, fetch the `linux-x64` Skia into a **separate** tree and pass
   `--gpu --skia-dir <that tree>` (or `[emulation].skia_dir`); without an
   explicit x64 `SKIA_DIR` the provider refuses `--gpu` rather than silently
   linking the arm64 lib.
4. **Full cross-LINK also needs x64 system libs.** ALSA / X11 / wayland / etc.
   must be present for x64 (`dpkg --add-architecture amd64` + the `:amd64` -dev
   packages, or a baked x64 sysroot). If absent, the configure/link fails with a
   clear missing-lib error — it never emits an arm64 artifact under an x64 name.
5. **Tests** run via `ctest` under Rosetta binfmt, excluding
   `sanitizer|simd|gpu|timing` labels.

**Prove just the chain, golden-agnostic:** `tartci up linux --target-arch
x86_64 --self-test` cross-compiles a dynamic trivial program and runs it under
Rosetta — no Pulp checkout or Skia needed. A project with V8's bundled clang can
also verify the real workload toolchain with
`third_party/llvm-build/Release+Asserts/bin/clang --version`; it should print
`Target: x86_64-unknown-linux-gnu`.

**Treat emulated-x64 green as a smoke signal, NOT a gate.** Sanitizers
(ASan/TSan/UBSan/MSan/RTSan) don't translate reliably under emulation — run those on real
x64 (GitHub). SIMD/Highway dispatch, futex/signal semantics, and RT-audio timing
are all unreliable emulated. GitHub-hosted x64 stays authoritative.

### 3.9 Native Linux x64 Proxmox golden refresh

The Mac Pro's native x64 pool is not a Tart provider, but its golden refresh is
versioned here so it inherits the same Pulp render identity contract. Use
`providers/proxmox-linux/bake-pulp-golden.sh`; the complete host topology,
drain/canary procedure, and rollback boundary live in
[`proxmox-macpro.md`](proxmox-macpro.md#refreshing-the-render-toolchain-golden-m153).

The short contract is: preserve template `9005`; choose a new unused VMID; clone
additively; bind the supplied SSH peer to that exact VMID with a guest-agent
nonce; detach at `manifests/pulp.linux.toml`'s exact Pulp SHA; derive m153
Skia/Dawn/V8 identity from that checkout's exact manifest; deep-validate provider
receipts; compile/link both m153 Skia capabilities, execute the non-global
`GetInstance`/Graphite paths, and record that process-global `SetInstance` is
link-proven but intentionally not executed; warm the local Release
build; publish and independently validate the host receipt; scrub clone identity;
stop; then and only then template the new VMID. A failed candidate is retained,
not automatically destroyed. This repository step creates tooling only—running
it is a separately governed host operation.

```bash
providers/proxmox-linux/bake-pulp-golden.sh \
  --new-vmid <unused-vmid-at-or-above-9006> \
  --guest-host <candidate-ip>
```

The bake, `tart-linux/provision.sh` and `tart-macos/provision.sh pulp-readiness`
read their TOML manifests through `tartci_toml_python`
(`providers/common/toml-python.lib.sh`, the resolver the `tartci` shim sources),
not a bare `python3`: an operator's ssh login shell on m1 resolves `python3` to
`/usr/bin/python3` 3.9.6, which has no tomllib. With no 3.11+ interpreter found,
they stop and say `set TARTCI_PYTHON`.

> **Windows x86_64 (Prism).** The Windows-on-ARM analog runs x64 binaries under
> Prism, but the cross-build toolchain story there (MSVC x64 cross + x64 deps) is
> heavier and not yet wired — `--target-arch` is Linux/Rosetta today. Tracked
> as a follow-up; until then the Windows lane builds native ARM64.

### 3.10 macOS render-golden readiness is fail-closed

`manifests/pulp.macos.toml` records the exact m153 source/provider generation,
but the current generic macOS list/resize/tag helper cannot prove an existing
golden contains it. The manifest therefore says `golden_readiness.status =
"unready"`. This is deliberate: inventory operations and a rolling `:latest`
alias are not provider evidence.

Run `providers/tart-macos/provision.sh pulp-readiness` for the exact preparation
report. It prints the required Pulp, Skia, and V8 identities and exits 3 (determined unready; 2 means it could not decide).
A future implementation may turn this green only after it binds a deep render
receipt to the exact golden being promoted; changing the manifest status alone
fails closed.

---

## 4. Windows lane (QEMU)

AVF can't install Windows (no inbox virtio-blk driver → 0 bytes written; black
installer display), so Windows is **first-class on standalone QEMU/hvf**, not a
fallback. The golden ends up a qcow2 you can also open in UTM as a GUI bench.

> **Two ways to get a host its Windows golden — copy first, bake only if you must.**
> The golden is a portable ~26 GB qcow2, so a new host almost never needs to bake
> its own:
> - **(A) Copy from the pool (preferred, fast).** If any host already has the
>   canonical golden, run **on the new host** (once tartci is deployed there):
>   `tartci goldens sync --from <peer-that-has-it>` — it picks the fastest link
>   (Thunderbolt → LAN → Tailscale), verifies the sha, and points the local runner
>   at it. (Or push from a host that has it: `tartci goldens sync --to <newhost>`.)
>   See `docs/golden-sync.md`.
> - **(B) Bake from scratch (below).** Only for the **first** golden in the pool
>   or a **new Windows version** — the ISO → autounattend → provision recipe in
>   §4.1–§4.8. Once baked, other hosts get it via (A).

Approximate timing once set up: **Windows cold build ≈ 7 min** on an 8-core arm
QEMU VM.

### 4.1 Get a Win11 **24H2** ARM64 ISO (NOT 25H2)

25H2 install media fails to boot with BCD `0xc000000d` across every QEMU/AVF
permutation — it's a media/version incompatibility, not config. **Use 24H2.**

If Microsoft's download page blocks your IP (anti-VPN, e.g. via Tailscale), build
the ISO with **UUP dump**'s macOS converter, which pulls directly from the
Windows Update CDN:

```bash
# UUP dump → "Download using aria2 + convert" → run the macOS converter script.
# chntpw won't build on Apple Silicon → stub it (no-op). The autounattend handles
# the registry bypass chntpw would otherwise do, so the stub is harmless.
```

### 4.2 512-byte-pad the ISO (and any disk image)

AVF/QEMU reject disk/ISO images whose byte size isn't a multiple of 512
("Invalid disk image. The disk image format is not recognized.").

```bash
# Pad <iso-store>/win11-24h2-arm64.iso up to the next 512-byte boundary.
# (hdiutil-produced ISOs are already aligned; UUP/MS ones often are not.)
```

### 4.3 Author `autounattend.xml`

Generated by `providers/qemu-windows/make-autounattend.sh` (keys come from a
**configurable** set; never bake private keys). It must include:

- **LabConfig bypass** for TPM / SecureBoot / RAM / CPU checks.
- **Local admin + autologon**, OOBE-skip attempt.
- **OpenSSH server enabled**, with your **public** keys injected into
  `administrators_authorized_keys`.
- **viostor arm64 DriverPaths** (`Microsoft-Windows-PnpCustomizationsWinPE`) so
  Setup can see disks if needed.

```bash
providers/qemu-windows/make-autounattend.sh \
  --pubkey ~/.ssh/id_ed25519.pub \
  --out <vm-store>/win-provision/autounattend.xml
```

### 4.4 The QEMU flags that matter

Reference `providers/qemu-windows/qemu-run.sh`. The load-bearing choices:

- `-accel hvf -machine virt,highmem=on -cpu host`
- **NVMe** system disk (`-device nvme,...`) — Win-ARM has an **inbox NVMe
  driver**, sidestepping the AVF virtio-blk wall.
- **`-device ramfb`** display — **NOT** virtio-gpu (WinPE has no virtio-gpu driver
  → boot-splash hang).
- **ALL install media on `-device usb-storage`** — **NOT** virtio-scsi (WinPE
  can't read virtio-scsi → autounattend.xml is never found).
- `-netdev user,hostfwd=tcp::2222-:22` + `-device virtio-net-pci` (network works
  via netkvm → FOD/downloads + SSH on `localhost:2222`).
- `-vnc 127.0.0.1:N` so you can drive the headless install.

```bash
providers/qemu-windows/qemu-run.sh \
  --disk    <vm-store>/win-provision/win.qcow2 \
  --install <iso-store>/win11-24h2-arm64.iso \
  --virtio  <iso-store>/virtio-win.iso \
  --autounattend <vm-store>/win-provision/autounattend.xml
```

### 4.5 Drive the headless install via vncdotool

```bash
pip install --user vncdotool
```

Flow: **UEFI Boot Manager → boot the install CD → dense-keyspam the "press any
key to boot from CD" prompt → WinPE/Setup picks up the autounattend.** vncdotool
mistypes some shifted chars (e.g. `>`); it's fine for `:` and `\`.

### 4.6 Make the ESP self-booting (auto-boot on reboot)

After the image is applied, copy the boot manager into the fallback path so
reboots boot Windows directly — no UEFI-shell babysitting:

```powershell
mountvol S: /s
copy S:\EFI\Microsoft\Boot\bootmgfw.efi S:\EFI\Boot\BOOTAA64.EFI
```

Verified: reboot → SSH back in ~15 s.

### 4.7 Get SSH up, then provision via **direct SSH commands**

```bash
ssh -p 2222 admin@localhost 'whoami'    # alias this as pulp-win in ~/.ssh/config
```

**Do NOT scp `.cmd` batch files and run them** — they mis-execute. Run commands
directly: `ssh pulp-win '<cmd>'`. The OpenSSH default shell is `cmd.exe`; for
complex PowerShell, dodge cmd quoting/`%`/`>` mangling with base64:

```bash
ssh pulp-win "powershell -EncodedCommand $(printf '%s' "$PS_SCRIPT" \
  | iconv -t UTF-16LE | base64)"
```

Install the toolchain over SSH:

- **CMake / Ninja / Git** (msi / zip / exe).
- **Python (arm64)**.
- **MSVC Build Tools** — arm64 VCTools + Win11 SDK.

> **MSVC gotcha (the big one):** a *partial* VS install makes the installer
> silently no-op — exits 0, installs nothing. Fully nuke `BuildTools` +
> `Packages` + `Setup`, **reboot**, then clean-install. **Verify `cl.exe`
> exists** under `VC\Tools\MSVC\<ver>\bin\Hostarm64\arm64` — do not trust the
> installer's exit code. (Prefer an offline VS layout / host-side cache over a
> live web installer for reproducibility.)

### 4.8 Build + test

```bash
# Git bash: fetch deps only
ssh pulp-win 'C:\path\to\bash setup.sh --ci --deps-only'

# Configure under the MSVC env. Use GPU=ON for the published Windows Skia
# slice; use GPU=OFF only for a deliberately CPU-only smoke.
ssh pulp-win 'vcvarsall arm64 && cmake -S pulp -B pulp\build -G Ninja \
  -DCMAKE_BUILD_TYPE=Release -DPULP_ENABLE_GPU=ON'

ssh pulp-win 'cmake --build pulp\build'
ssh pulp-win 'ctest --test-dir pulp\build'   # apply the CI exclude set (gpu/visual labels)
```

Two Windows-specific musts:

- **Create `C:\tmp`** — tests use POSIX `/tmp/...` paths, which resolve to
  `C:\tmp` on Windows. Without it those tests fail.
- **Bake hosted-runner-compatible command paths** — Pulp's current GitHub
  workflow assumes `bash`, `choco`, and `ccache` can be found on `PATH`. Install
  Chocolatey, install `ccache`, and add `C:\Program Files\Git\bin`,
  `C:\Program Files\Git\usr\bin`, and `C:\ProgramData\chocolatey\bin` to the
  machine PATH before tagging the golden.
- **If `cl` hangs on a translation unit, kill it and resume** — Ninja is
  incremental, and the arm→x64 emulation can transiently stall a TU.

Tag the golden when green: `pulp-windows-build:<date>`. Prefer **sccache** for
new Windows-native cache work; if the consuming workflow still calls `ccache`,
bake `ccache` too so the first job does not have to install it.

Before tagging, run the golden optimizer against the booted single-operator VM:

```bash
tartci windows optimize
# Optional x64/Prism smoke validation in the same booted ARM64 Windows guest:
TARTCI_WIN_VCVARS_ARCHES=arm64,x64 tartci windows optimize
```

The optimizer is idempotent. It creates `C:\tmp`, persists the standard Git
Bash/Chocolatey/ccache PATH entries when those directories exist, prewarms common
PowerShell module analysis, preinstalls the configured Windows ARM64 Actions
runner version, creates the standard cache roots, configures ccache, fails if
hosted-runner compatibility tools are missing, and verifies `vcvarsall` + `cl`
for each requested architecture before `tartci windows golden <name>` shuts the
VM down and snapshots it.

Windows cache contract for projects:

- **C/C++ object cache:** use `ccache` first unless the project has already
  standardized on `sccache`. CMake projects should set
  `CMAKE_C_COMPILER_LAUNCHER=ccache` and `CMAKE_CXX_COMPILER_LAUNCHER=ccache`
  or auto-detect `ccache` like Pulp does. Restore/save
  `~/AppData/Local/ccache` in the workflow. This is the cache that turns repeated
  compile-heavy Pulp jobs from "compile the world" into "compile only changed
  translation units".
- **Rust or mixed-language cache:** if a project uses `sccache`, set
  `SCCACHE_DIR=%LOCALAPPDATA%\sccache`, `RUSTC_WRAPPER=sccache`, and for CMake
  use `sccache` as the compiler launcher. Restore/save `~/AppData/Local/sccache`.
  Do not enable both ccache and sccache for the same C/C++ target.
- **Dependency/source cache:** restore/save the project's source cache, not build
  outputs. For Pulp that is `~/AppData/Local/Pulp/fetchcontent-src`, which backs
  `PULP_SHARED_FETCHCONTENT_SOURCE_DIR` / the default `PulpFetchContent.cmake`
  lookup. This avoids re-fetching/re-unpacking dependencies; ccache then avoids
  recompiling them.

The current QEMU Windows lane has disposable overlays and no proven host-mounted
Windows filesystem cache yet. Until an SMB/virtiofs-style host mount is proven,
durability comes from workflow cache restore/save into the above guest paths.
Measure with the workflow's `Ccache stats` step plus `tartci timings`; a faster
boot without cache hits is not the win.

### 4.9 Serve Windows jobs from QEMU hosts

The Windows pool is intentionally QEMU, not Tart. Each GitHub job gets a fresh
qcow2 overlay from the golden, a dynamic localhost SSH port, a one-time JIT
Actions runner, and then the overlay is discarded. Use the same setup on every
Apple Silicon host that should participate in the Windows pool.

Host prerequisites:

```bash
brew install qemu
gh auth status -h github.com
mkdir -p "$HOME/.tartci/goldens" "$HOME/VMs/tmp" "$HOME/VMs/logs"
```

Install a Windows golden with its separately supplied, trusted SHA-256 sidecar
on each host. If the source has no sidecar, establish its provenance and issue
one before this step; do not compute a new checksum from an untrusted copy.

```bash
source_golden=/path/to/pulp-windows-build-24h2-arm64-YYYY-MM-DD.qcow2
test -f "$source_golden.sha256" || { echo "trusted source sidecar required" >&2; exit 1; }
golden="$HOME/.tartci/goldens/pulp-windows-build-24h2-arm64-2026-06-12-cacheopt.qcow2"
cp "$source_golden" "$golden"
cp "$source_golden.sha256" "$golden.sha256"
python3 scripts/verify_windows_golden.py --no-cache "$golden"
```

The manual clone and Windows runner require an adjacent `.qcow2.sha256`
sidecar. The first shared-source check streams the image; subsequent checks can
use a private cache keyed by image identity and sidecar digest. After taking a
VM lease, each job makes a private APFS CoW snapshot, fully hashes its exact
bytes against the sidecar, seals it, and creates the overlay against that
snapshot. If APFS cloning or hashing fails, the job refuses to boot. Use
`python3 scripts/verify_windows_golden.py --no-cache /path/to/base.qcow2`
for a forensic recheck. A checksum proves that the disk matches its recorded
bytes; the boot/toolchain probe and provenance receipt are separate admission
requirements. Do not regenerate a mismatched sidecar to silence a refusal.
The runner, the manual clone and the snapshot script hash with the host's
pinned interpreter (`tartci_toml_python_path`, see "Pinned interpreter"), never
PATH's `python3`: the hash reads the whole golden from the VM store, and macOS
grants for that store belong to the binary. Each job logs `Windows snapshot
hash: <N>s for <bytes> bytes (<interpreter>)`, which is the per-job cost of the
full hash. When the Windows lane is next enabled, enable it on one host (m1 or
m5) and see one green job before the other.

Keep the runner code on a home-backed path so launchd and non-interactive SSH do
not depend on a mounted workspace:

```bash
./tartci support-manifest write \
  --root . --output .tartci-support-manifest.json
./tartci fleet-macos install profiles/<host>-macos-fleet.toml \
  --support-source . \
  --support-manifest .tartci-support-manifest.json \
  --apply
```

Always run both commands with the **new checkout's own `./tartci`**, never an
older installed `tartci` pointed at a newer checkout with `--support-source`.
The support cohort's directory set is versioned with the code: a generation
that ships `fleet/` writes a manifest an older verifier rejects ("member path
is invalid: 'fleet/README.md'"). That refusal fails closed before any
mutation, but it looks like a broken checkout rather than a version mismatch.
A launcher re-seal (m3) likewise needs the launcher and the support cohort
from the same commit, which the receipt already enforces.

Generate the manifest only from the exact clean source commit being deployed.
It requires and binds the canonical `danielraffel/tartci` GitHub repository key
and every selected provider,
runtime helper, profile, and LaunchAgent template by path, mode, and SHA-256.
Before mutation, `fleet-macos install --apply` also uses `ghapp` to prove that
the exact commit exists in that repository. A profile `[github_app]` block, when
present, supplies host-local references for the proof and rendered services;
otherwise the proof uses `ghapp`'s installed machine-global Shipyard App
context. It verifies the
clean Git source, stages a
non-writable runtime generation under
`~/.local/share/tartci-generations`, atomically switches the canonical
`~/.local/bin/tartci` wrapper, and records the source commit, entrypoint, and
complete cohort in `macos-fleet-install.json`. LaunchAgents execute a
generation-local, non-writable verification entrypoint using the receipted
`/usr/bin/python3`; the mutable convenience wrapper is not launch authority.
Every CLI or supervisor start verifies the cohort, so an ordinary launchd
restart cannot execute post-install drift. Profile, plist, receipt, and wrapper
publication is file- and directory-synced in dependency order; a power-loss
subset either verifies as complete or keeps admission closed for a supported
reinstall. `tartci pool on` verifies the
installed cohort and activates only services named by that receipt, then
compares launchd's in-memory arguments and governed environment against the
receipt before opening admission. Unreceipted persistent or legacy runner
services require their own explicit install/activation authority; this fleet
transaction will not start them incidentally — and, for the same reason, will
not stop them. `tartci pool off` and `tartci pool drain` act on exactly the set
`pool on` can bring back, and print every runner agent they deliberately left
alone; `tartci pool status` marks the same distinction per runner (`pool_owned`
in `--json`). An operation that stops more than its inverse starts is not a
pause, it is a deletion: the unscoped version booted out and `launchctl
disable`d a foreign repository's persistent Actions runner that no `pool on`
would restore, twice taking the sole server of a required check offline with
the plist still sitting on disk. Stopping an unreceipted runner is a deliberate
act performed under its own authority. The composed readback is published as
`~/.config/tartci/macos-fleet-loaded.json`. Missing helpers, unreceipted runtime
files, symlinks, mixed generations, stale loaded arguments, or obsolete loaded
environment fail closed. The prior wrapper/generation remains available for
rollback; generation cleanup is a separate explicit idle operation.

One-shot proof, with the same PATH launchd will use:

```bash
PATH="/opt/homebrew/bin:/usr/local/bin:$HOME/.local/bin:/usr/bin:/bin:/usr/sbin:/sbin" \
TARTCI_WIN_GOLDEN="$HOME/.tartci/goldens/pulp-windows-build-24h2-arm64-2026-06-12-cacheopt.qcow2" \
TARTCI_RUNNER_REPO=OWNER/REPO \
TARTCI_RUNNER_LABELS=self-hosted,Windows,ARM64,pulp-build-windows \
TARTCI_WIN_WORK="$HOME/VMs/tmp/tartci-win-proof" \
TARTCI_WIN_LOGS="$HOME/VMs/logs/tartci-win-proof" \
"$HOME/.local/bin/tartci" serve windows
```

To create a matching queued job, prefer a Windows-native workflow. For Pulp,
use `Build and Test` with a per-run selector override for a full proof:

```bash
gh workflow run build.yml -R Generous-Corp/pulp --ref main \
  -f runner_provider=github-hosted \
  -f 'windows_runner_selector_json=["self-hosted","Windows","ARM64","pulp-build-windows"]'
```

A tiny workflow can also prove assignment, but it must use a Windows-compatible
shell. A Unix-shell step such as `chmod +x tools/check-docs.sh` will correctly
prove that the runner claimed the job, then fail under Windows PowerShell. Treat
that as an availability probe only, not as a green-lane proof.

After a proof, inspect both GitHub and the host logs:

```bash
gh api repos/OWNER/REPO/actions/runs/RUN_ID/jobs \
  --jq '.jobs[] | [.name,.status,(.conclusion//""),.created_at,.started_at,.completed_at,((.labels//[])|join("|")),(.runner_name//"")] | @tsv'

find "$HOME/VMs/logs/tartci-win-proof" -name timing.tsv -print -exec cat {} \;
tail -F "$HOME/Library/Logs/tartci/qemu-runner-windows.log"
```

The supervisor writes:

- `preflight.log`: guest clock sync, PowerShell execution policy, GitHub/broker
  TCP checks, runner version, JIT config byte count, `vcvarsall` discovery, and
  `cl.exe` visibility after the MSVC environment import.
- `early-clock.log`: minimal guest clock sync before any HTTPS runner download.
- `runner-output.log`: stdout/stderr from `Runner.Listener.exe run --jitconfig`,
  including the runner-process `vcvarsall` import and `cl.exe` diagnostic before
  the Actions agent starts.
- `runner-diag.log`: tail of the latest Actions runner `_diag` logs.
- `qemu.log`: QEMU stderr.
- `timing.tsv`: `boot_to_ssh`, `preflight`, `runner_process`, `post_diag`, and
  `total` seconds for rough host-to-host and hosted-runner comparisons.

Only enable normal routing after a Windows-native workflow proves the lane:

```bash
gh variable set PULP_LOCAL_WINDOWS_RUNS_ON_JSON -R Generous-Corp/pulp \
  --body '["self-hosted","Windows","ARM64","pulp-build-windows"]'
```

Until that variable is set, ordinary Pulp Windows jobs continue to use
GitHub-hosted `windows-latest`. The QEMU supervisor is still safe to leave loaded
because `TARTCI_RUNNER_QUEUE_MATCH_LABELS=1` makes `--loop` boot only when a
fresh queued job's requested labels can be satisfied by this runner's labels.

### 4.10 Speed up the Windows QEMU lane

Optimize from `timing.tsv`, not from intuition. The first smoke proofs showed
QEMU startup was not the dominant cost: boot-to-SSH was roughly 25 seconds,
while preflight diagnostics took about a minute. A full Build and Test run will
mostly be build and test time, so keep both the host timing file and the GitHub
job timestamps when comparing against `windows-latest`.

```bash
tartci timings
tartci timings "$HOME/VMs/logs/tartci-win" "$HOME/VMs/logs/tartci-linux"
```

The Windows runner defaults to `TARTCI_WIN_PREFLIGHT_MODE=fast`: sync the clock,
verify the JIT config landed, record the runner listener version, then launch
the job. The old verbose probe path is still available with
`TARTCI_WIN_PREFLIGHT_MODE=full` when diagnosing a new golden or network/toolchain
issue.

Highest-return changes, in order:

1. **Move deterministic preflight into the golden.** The normal supervisor path
   verifies only clock, runner version, and JIT config by default. Toolchain
   discovery, PATH fixes, execution policy, certificate setup, SDK validation,
   and GitHub broker probes should be baked into the golden and proven during
   image creation. Run `tartci windows optimize` before tagging the qcow2, then
   keep `TARTCI_WIN_PREFLIGHT_MODE=full` for debug rather than paying for those
   probes on every job.
2. **Add a real Windows build cache.** Use `sccache` for C/C++ and Rust
   compilation, plus the project-specific package caches that matter
   (`CMake` downloads, `NuGet`, `Cargo`, `pnpm`/`npm`, and similar). The cache
   must be restored into the guest at job start or live outside the disposable
   qcow2 overlay so every fresh VM can reuse it.
3. **Prefer host-backed cache storage once the clean lane is stable.** A
   VirtIO-backed or otherwise host-mounted cache on local NVMe avoids virtual
   disk churn and survives VM recreation. Treat source trees and build outputs
   as disposable unless a project deliberately opts into an incremental build
   directory.
4. **Keep QEMU on the fast device path.** The runner already uses HVF
   acceleration, virtio networking, NVMe storage, and an ARM64 Windows guest on
   Apple Silicon. Do not spend time on hypervisor swaps until the guest-side
   timings show QEMU itself is the problem.
5. **Trim Windows background work in the golden.** Disable noisy services only
   when the lane is isolated for CI and the effect is measured. Search indexing,
   scheduled maintenance, update orchestration, and Defender scans can affect
   consistency, but they are not a substitute for build caches.
6. **Consider warm workers last.** A pool of already-booted VMs can remove most
   boot latency, but it complicates per-job cleanup, runner registration, and
   rollback. Keep the cold CoW overlay lane as the reliable baseline first; add
   warm workers only after the full Windows proof is green and cache behavior is
   understood.

For ARM64 Windows workloads, this lane can beat GitHub-hosted Windows when the
golden is current and caches are warm because there is no hosted-runner queue and
no x64 translation tax. For x64 coverage or test execution, Windows-on-ARM still
runs through Microsoft's x64 translation layer, so local hardware mainly helps
availability and cache locality rather than raw CPU efficiency.

Treat x64-on-Windows-ARM as a separate smoke lane until proven. The QEMU provider
boots an ARM64 Windows guest with `qemu-system-aarch64`; it does not emulate a
full Intel Windows machine. A repo can try the x64 MSVC environment with
`TARTCI_WIN_VCVARS_ARCH=x64`, but release-fidelity x64 gates should stay on
GitHub-hosted `windows-latest` until those smoke runs are consistently clean.

---

## 5. Per-project manifest, bench (UTM), and metrics

### Per-project manifest (`vm-image` v2)

A repo plugs in by dropping one `.shipyard/vm-image.<os>.toml` (or an
`[[images]]` array) declaring `os` / `arch` / `target_arch` / `cross` / `base` /
OS-scoped `[packages]` / `[caches]` / `[[mounts]]`. tartci bakes or clones a
golden from it with zero hand-provisioning — keys, ssh-config, Tailscale, log
collection, and cache mounts are inherited framework defaults. See `manifests/`
in this repo and the `README` "Per-project use" section.

### Bench (UTM) for GUI / DAW testing

The **golden** is pristine, generic, headless, and never mutated. A **bench** is
a separate **persistent, snapshot-able** clone you open in UTM to install DAWs +
test plugins by hand:

1. Start from the golden of the target OS (never customize the golden).
2. Clone → bench (one persistent copy); snapshot before big changes.
3. Open the bench in UTM with a GUI display profile (`ramfb` → `virtio-gpu` for
   Windows) and install your DAWs / plugins.

Keep the NVMe controller constant between golden and bench; only the display
profile + installed apps differ. The bench may carry a live Tailscale identity +
activation; the golden must not. See the README "bench" section and the design
notes for the per-OS UTM story (Windows imports its qcow2 directly; Linux needs a
qcow2 export; macOS is recreate-from-IPSW).

### Metrics

Each VM job wraps configure → build → ctest with a timer and emits **one
structured JSONL record per run** (os, arch, git_sha, provider, phase wall-times,
ccache/sccache hit %, test pass/fail, ctest label times, cold/warm). Append to a
per-OS host store; a small reporter computes rolling median + flags >N%
deviation. `.ninja_log` + `ninjatracing` gives a per-target flamegraph on demand.
Graduate to a dashboard (VictoriaMetrics + Grafana, or Grafana + SQLite) only if
at-a-glance trends are wanted. See `metrics/` and the README.

---

## 6. Serve the GitHub Actions pool (per-job ephemeral runners)

§3–§4 cover **on-demand** builds (`tartci up <os>` — one build, then discard).
To make a host **serve the GitHub Actions pool** instead — boot a throwaway VM
per *queued job* and let the workflow drive the build — use the runner
supervisors. They are the pool-serving siblings of the `run.sh` provider
scripts, ported from Pulp's proven `tools/ci/{tart-runner-linux,qemu-runner-windows}.sh`.

```bash
# One job then exit (pilot-safe): mint a JIT runner, boot a clone, run one job, discard.
tartci serve macos
tartci serve linux
tartci serve windows

# Keep serving (what the LaunchAgents run):
tartci serve macos --loop --labels self-hosted,macOS,ARM64,pulp-build,pulp-build-vm
tartci serve linux --loop --labels self-hosted,Linux,ARM64,pulp-build-linux,pulp-host-macstudio
tartci serve windows --loop --labels self-hosted,Windows,ARM64,pulp-build-windows,pulp-host-macstudio
```

What the supervisor does each job: clone the golden (Linux/macOS) or make a
CoW overlay on a free SSH port (Windows), wait until the guest is reachable,
optionally require Shipyard's final admission-clean verdict, then mint a
**Just-In-Time** (single-job) runner config via
`gh api .../generate-jitconfig` (needs repo admin). It runs the Actions agent
once with that JIT config, then discards the VM. Minting after boot avoids
spending the time-sensitive JIT token during guest startup. The agent processes
exactly one job and deregisters — no long-lived runner state. The `--loop` gate only boots
when there is queued work matching `TARTCI_RUNNER_WORKFLOW_NAME` or any exact
newline-delimited name in `TARTCI_RUNNER_WORKFLOW_NAMES`, default
`Build and Test`. `TARTCI_RUNNER_WORKFLOW_TIERS` instead accepts ordered
`class-label|workflow` lines. The first tier with demand supplies the JIT
runner's extra labels; a lower tier is rechecked against all higher tiers after
VM boot and before JIT minting. Mutually exclusive job labels make priority
enforceable at GitHub's assignment boundary while preserving GitHub FIFO inside
each tier. `TARTCI_RUNNER_WORKFLOW_TIER_GROUPS` optionally maps those same class
labels, in the same order, to exact runner-group IDs. Group `1` uses the
repository JIT endpoint; a non-default ID uses the organization endpoint only
after a fresh, paginated proof that the target repository can access the group.
Discovery is intentionally bounded and rotated to keep GitHub
API use stable. Consequently, `--print-queue` returning `0` means no match in
that scan window, not that every workflow in the repository was inspected. Use
`shipyard runner fleet-status --repo OWNER/REPO --json` to diagnose the
merge-queue front and required contexts; use Tart CI state and logs to diagnose
VM capacity. `ERR` is the distinct scanner/authentication failure sentinel.

For an exception-only workflow whose availability matters more than avoiding a
rare losing boot, multiple Mac supervisors may watch one shared label. Stagger
them without long-lived runner registrations:

```bash
# Preferred M3 recovery worker
TARTCI_RUNNER_MIN_QUEUED_AGE_SECONDS=0

# M5 fallback after five minutes of unclaimed queue time
TARTCI_RUNNER_MIN_QUEUED_AGE_SECONDS=300

# M1 fallback after ten minutes
TARTCI_RUNNER_MIN_QUEUED_AGE_SECONDS=600
```

Use a distinct runner-name prefix on each host and keep the shared label
exclusive to that recovery workflow. The minimum age is checked from GitHub's
job/run timestamp before VM boot and defaults to zero, so every existing lane
is unchanged. A negative or malformed value fails before the serve loop starts.
Once GitHub assigns the single job, a returning preferred host cannot preempt
it; any losing disposable VM reaches the existing bounded idle teardown.

After the coordinated Shipyard deploy, set
`TARTCI_ADMISSION_CLEAN_MODE=required` on every Linux, macOS, and Windows
provider LaunchAgent. Optionally set `TARTCI_SHIPYARD_CLI` (default `shipyard`),
`TARTCI_ADMISSION_CLEAN_BASE` (default `main`), and the bounded
`TARTCI_ADMISSION_CLEAN_TIMEOUT_SECS` (default 300, range 1..1800). Required
mode fails closed: a typed `admit` is the only path to JIT registration.
`defer` or any operational/contract error tears down the still-unregistered VM,
releases its lease, and lets `--loop` back off by `TARTCI_VM_POLL`.

An `error` verdict is not one thing, and the difference decides whether the
fleet can stop. `mutation_failed` and `invalid_labels` are conclusive: Shipyard
either saw a superseded run it could not cancel, or the lane is misconfigured.
Those stay closed permanently. `observation_failed`, `authority_failed`, and
`revalidation_failed` mean Shipyard could not look at all, which says nothing
about the queue -- as does an `error` reason this TartCI generation does not
recognize, since Shipyard is released separately. Backoff alone does not bound
those: a blindness that outlasts the backoff stops every lane for the repo
indefinitely, and if the cause scales with the repo's own backlog the outage
prevents the draining that would end it.

So an inconclusive verdict opens a bounded circuit breaker instead. The first
`TARTCI_ADMISSION_CLEAN_DEGRADE_AFTER` (default 3) consecutive inconclusive
verdicts still fail closed, so a transient blip keeps the gate at full
strength. Past that the gate emits a degraded admit carrying
`tartci_degraded`, logs a loud line, and counts up to
`TARTCI_ADMISSION_CLEAN_DEGRADE_MAX` (default 20), after which it closes again
rather than staying open forever. Any real `admit` or `defer` resets the count.
Counters live per `(repo, base, labels)` under
`TARTCI_ADMISSION_CLEAN_STATE_DIR` so lanes never pool each other's failures.
A rejected envelope is written to `rejected-envelope.json` in that directory,
so a Shipyard contract skew is diagnosable without reading Shipyard's source.

A `defer` for `observation_in_progress` or `stewardship_in_progress` is not a
verdict about the queue: another caller on the host holds Shipyard's exact-key
observation (or stewardship) lock for the same `(repo, base, labels)`, and
Shipyard answers with a try-lock. Returning it discarded a booted VM for no
reason (130 of them in one day on the Pulp gate, when both lanes of a host asked
at once). The adapter now re-asks for up to
`TARTCI_ADMISSION_CLEAN_CONTENTION_WAIT_SECS` (default 90, range 0..600; 0 is
single-shot) at `TARTCI_ADMISSION_CLEAN_CONTENTION_POLL_SECS` intervals
(default 5, range 1..60). Every verdict that ends the wait is a fresh Shipyard
answer, so the gate stays fail-closed; when the budget runs out the contention
`defer` is returned exactly as before. Every other `defer` reason is a statement
about the queue and is returned at once. A verdict that waited carries
`tartci_contention_waits`, and the provider event renders it as
`contention_waits=N`.

A `revalidation_failed` error is Shipyard failing to re-read GitHub (on
2026-10-25 a `gh pr list` 504) after it has already looked once. TartCI cannot
hand Shipyard an older PR list, but it can reuse Shipyard's own last `admit`
for the same `(repo, base, labels)`, which was computed from a PR list that
did read. The adapter records every genuine admit under
`TARTCI_ADMISSION_CLEAN_STATE_DIR` and, on `revalidation_failed` only, admits
on that record when Shipyard's `observed_at` for it is no older than
`TARTCI_ADMISSION_CLEAN_REUSE_SECS` (default 60, range 0..300; 0 disables). Any later `defer` or conclusive error
deletes the record, a reuse never rewrites it, and a missing, unreadable or
older record fails closed exactly as before. The failure still counts toward
the inconclusive breaker. A reused verdict carries `tartci_reused_admit` and
its age, the provider emits `admission_reused age_secs=N`, and on macOS the
parallel boundary proof dates it from the original observation, so
`TARTCI_BOUNDARY_PROOF_MAX_AGE_SECS` bounds the reuse as well.

On macOS the boundary's two network proofs, the admission verdict and the
runner group's repository-access proof, start in the background as soon as the
VM lease is held, beside the clone and boot, and the boundary consumes their
results (`boundary-proof.lib.sh`). This takes their duration off every job's
critical path without changing what they decide: a refusal still discards the
booted VM with the same code and events, and an admission verdict older than
`TARTCI_BOUNDARY_PROOF_MAX_AGE_SECS` (default 120, range 0..600) when the
boundary reads it, or any missing or partial result, is replaced by the
synchronous call the boundary always made. The `admission_check` event says
which answer was used (`source=parallel age=Ns` or `source=boundary`).
`TARTCI_BOUNDARY_PROOF_PARALLEL=0` restores the fully sequential boundary.

The pre-clone precheck asks the same admission question before the lease, so
on a served job the verdict is asked twice and the first ask holds the VM slot
for its whole duration (p50 37-48 s per served job, about 6 slot-hours a day
across the four hosts in the 2026-11-07..09 lane logs). A lane profile can opt
in to `admission_precheck_overlap = true` (`TARTCI_ADMISSION_PRECHECK_OVERLAP=1`):
run_one then skips the serial precheck, logs `admission_precheck_overlap`, and
the parallel proof above answers the question beside the clone, boot and guest
preflights. Nothing is admitted that would not have been: the boundary still
refuses, discards the unregistered VM and returns the same code. What changes
is the price of a refusal, which now costs a clone and a boot. So a refusal of
an overlapped run (at the boundary, or found in the unconsumed proof of a run
that left earlier) logs `precheck_overlap_backoff stage=...` and brings the
serial precheck back for `admission_precheck_overlap_backoff_seconds`
(default 600, range 0..3600, 0 = never). A serial refusal during the backoff
re-stamps it (`stage=serial`) and a serial admit ends it
(`precheck_overlap_backoff_cleared`), so a down authority costs one booted VM
per refusal episode. The state is one file per lane, shared by its slots,
`$STATE_DIR/<runner-name-prefix>.precheck-overlap-backoff` (an epoch); an
unreadable or future-dated file counts as an open backoff until a serial admit
removes it. Replaying the 2026-11-07..09 lane logs through this policy: 1086
prechecks a day, 214 refused; 885 would have overlapped (5.4 slot-h saved) and
77 would have been refused after a boot (about 0.9 slot-h and 77 clones, 35 of
them on m3, whose refusals are mostly `stewardship_in_progress` defers). Enable
it first where refusals are rare (m5: 10 a day).
The overlap is inactive while parallel proofs are off or a warm VM is parked.
To turn it off, remove the profile key, re-render and reload the lane at an
idle boundary.

A repository-access proof that GitHub could not answer (a timed-out or failed
API call, not a denial) is asked once more, synchronously, before the booted VM
is discarded; each retry logs `jit_repository_access_retry` with a `reason=`.
A denial (`rc=3`, HTTP 401/403/404 that is not a rate limit) is never retried
and still logs `jit_repository_access_denied`. A rate limit is not retried at
once either; it backs off and logs `jit_github_rate_limited`. A proof that still cannot be answered logs
`jit_repository_access_error`, so every discard at this boundary names its
cause in the lane's event log.

Degrading trades one ephemeral single-job VM that a superseded run may claim --
bounded, non-corrupting, and unable to satisfy the current head's required
checks -- against an unbounded fleet stop. Never widen this to `admit`
verdicts. Keep the
mode `disabled` only during the staged TartCI-before-Shipyard rollout.
The managed macOS fleet profiles always render `required`; for event-class V2,
the gate runs after guest preflight and immediately before repository-access
verification, the pool lock, live assignment/admission rechecks, and JIT minting.
Linux and Windows scan queued and in-progress workflow runs for queued jobs and
add two more default guards: they ignore queued jobs older than
`TARTCI_RUNNER_MAX_QUEUED_AGE_SECONDS` (default six hours), and
`TARTCI_RUNNER_QUEUE_MATCH_LABELS=1` requires a queued job's requested labels to
be satisfiable by the configured runner labels before a VM boots. Set it to `0`
only for debugging broad workflow polling. For coordinated multi-host routing,
add a host label such as `pulp-host-macstudio` or `pulp-host-m5` after the shared
`pulp-build-*` label, then point the workflow's primary and overflow selectors
at those exact label sets. Linux/Windows runners are JIT ephemeral, so they are
not visible as idle registered GitHub runners before a job is queued; the
workflow resolver should compare configured per-host capacity with in-progress
jobs already using each exact host selector. A GitHub Actions job cannot change
`runs-on` after it is queued, so GitHub-hosted fallback must be selected before
the job enters the queue. If multiple Windows hosts are accidentally configured
to race the same queued job, any VM that does not claim work exits after
`TARTCI_RUNNER_IDLE_TIMEOUT_SECS` (15 minutes by default), deletes its stale
GitHub runner registration by ephemeral runner name, and discards the overlay.
Linux applies the same assignment deadline and discards the Tart clone, runner
process, state, and VM lease if `Running job:` never appears. Once that marker
appears, the assignment deadline is disabled so it cannot terminate a valid
long-running build. At the deadline, an exact GitHub runner-state check protects
a runner already marked busy; operational uncertainty is retried a bounded
number of times, and confirmed-idle registrations are removed during teardown.
Invalid or zero timeout values fail before any VM boot.
Before Linux JIT registration, the provider exports `CCACHE_DIR=~/.ccache`,
which must physically resolve to the
writable `/mnt/host/ccache` share with the expected virtio-fs source tag; a stale real directory is replaced
and an unusable mount fails closed rather than silently running with an
ephemeral cold cache. The provider also exports
`CMAKE_BUILD_PARALLEL_LEVEL=${TARTCI_LINUX_BUILD_PARALLEL_LEVEL:-4}`, capped by
the acquired VM lease's cores, so ordinary `cmake --build` workflow steps use
bounded guest parallelism.
Ephemeral Windows runner names include a host-derived prefix by default; set
`TARTCI_RUNNER_NAME_PREFIX` only when a host needs a stable custom prefix.
Windows writes per-job timing to `$TARTCI_WIN_LOGS/<runner>/timing.tsv`; Linux
writes the same shape to `$TARTCI_LINUX_LOGS/<runner>/timing.tsv` (default
`$HOME/VMs/logs/tartci-linux`). Compare those files with `tartci timings` and
GitHub job timestamps before promoting local routing.
macOS supervisors atomically replace their heartbeat state file; `doctor`,
`observe`, and Shipyard fleet probes should treat an unreadable state file as a
real health problem, not as "no active runner."

### Classify a Pulp Actions wait before touching TartCI

First inspect the run's jobs endpoint. A workflow run with **zero jobs** has not
reached `runs-on`, a persistent preamble runner, TartCI, a host lease, or a VM;
changing fleet labels or restarting supervisors cannot repair it. A queued job
requesting `pulp-preamble` is also outside TartCI: verify the persistent runner
registration, launchd-owned process, exact labels, and a real assigned job. Only
a queued job with TartCI lane labels should lead to runner-group, exact-label,
admission, lease, disk, and VM-slot diagnosis.

If required Shipyard admission is repeatedly rejecting a managed M3 Pulp lane,
contain only that lane while preserving the preamble and other repositories:

```bash
uid=$(id -u)
for label in \
  com.danielraffel.tartci.tart-runner-macos-fleet.studio.pulp-gate \
  com.danielraffel.tartci.tart-runner-macos-fleet.studio.pulp-gate.slot2
do
  launchctl disable "gui/$uid/$label"
  launchctl bootout "gui/$uid/$label" 2>/dev/null || true
done
```

The disabled state is required because booting out a KeepAlive service alone
does not prevent resurrection. Re-enable only after the installed Shipyard
command passes and a one-job physical canary reaches assignment; an online JIT
registration without assignment is insufficient. Before any deploy or reload,
also prove each existing job terminal, JIT registration gone or appropriately
idle, lease released, and VM absent. Never preempt a live lease merely to make
the installed profile match `main` sooner.

Do not set a fixed `TARTCI_VM_LEASE_PRIORITY` on a managed Pulp event-class-V2
lane. Its exact selected label derives merge-group priority `110` or PR-head
priority `100`; fleet validation rejects an explicit priority that would flatten
that ordering or prevent M1 from using reserved gate cores. Other required-gate
lanes may explicitly set `gate`; an omitted lane priority renders no override
and delegates to the provider's exact-label policy. Advisory supervisors must
yield. Keep required and advisory workflows on distinct class labels. Once a JIT runner is online,
GitHub—not Tart CI—selects any queued job with a satisfiable label set, so
identical labels let an optional snapshot, example, coverage, or GPU job consume
capacity intended for the merge-queue front. Queue order, exact-head
re-enrollment, bounded reruns, and redundant-run coalescing belong to Shipyard.
Do not run Orchard alongside Shipyard and Tart CI.

Everything is env-driven for genericity: `TARTCI_RUNNER_REPO`,
`TARTCI_MACOS_GOLDEN` / `TARTCI_LINUX_GOLDEN` / `TARTCI_WIN_GOLDEN`,
`TARTCI_RUNNER_LABELS`, `TARTCI_RUNNER_GROUP_ID`,
`TARTCI_RUNNER_WORKFLOW_NAME`, `TARTCI_RUNNER_WORKFLOW_NAMES` (macOS and Linux,
one exact name per line), `TARTCI_RUNNER_WORKFLOW_TIERS` (macOS
ordered exclusive workflow classes), `TARTCI_RUNNER_WORKFLOW_TIER_GROUPS`
(matching per-class JIT runner-group IDs), `TARTCI_RUNNER_VERSION` (macOS and Windows agent),
`TARTCI_RUNNER_SHA256` (required with a non-default runner version),
`TARTCI_WIN_VCVARS_ARCH` (Windows MSVC environment, default `arm64`),
`TARTCI_WIN_PREFLIGHT_MODE` (`fast` by default, `full` for diagnostics),
`TARTCI_WIN_GPU` (`on`/`off`, default `off` for the on-demand lane),
`TARTCI_WIN_CTEST_JOBS`, `TARTCI_WIN_CPUS`, `TARTCI_WIN_MEMORY_MB`, `TARTCI_WIN_WORK`, and
`TARTCI_WIN_LOGS`. Defaults target `Generous-Corp/pulp`
(the first consumer). When multiple macOS hosts serve the same selector, keep
the workflow selector shared and make the runner name unique by adding an extra
host-specific label after the shared `pulp-build-*` pool label or by passing a
unique `--name-prefix` in the installed plist.

VM runners participate in the host-core lease store by default. Set
`TARTCI_MACOS_VM_CORES`, `TARTCI_LINUX_VM_CORES`, or `TARTCI_WIN_VM_CORES` when a
host needs a provider-specific lease size; otherwise the host profile's
`vm_pool_cores` value is used. A managed macOS fleet lane may declare positive
integer `vm_cores`, which renders the macOS override only for that lane. Pulp's
M3 lane uses 7 so two guests fit its 14-core gate reserve, and M3's Vellum lane
uses 8 so its non-gate guest fits beside a 4-core agent build; M1 and M5 inherit
3 and 6.
The macOS hard cap remains a separate <=2 guest
semaphore and fails closed: if `tart list` is unavailable or malformed, the
macOS serve loop treats the cap as already full and waits. Disable the lease
consumer with `TARTCI_VM_LEASES=0` only during operator-controlled break-glass
debugging.

A lane may also declare `process_type`, which sets the rendered LaunchAgent's
`ProcessType`. A fleet supervisor accepts only `Standard` (the default) or
`Interactive`; the validator refuses `Background` and `Adaptive`. Every lane's
queue scan holds the host-global observation lock, so a supervisor in the
darwinbg band is a priority inversion for the whole host: launchd puts a
`Background` job there always, and an `Adaptive` job whenever it holds no XPC
transaction, which a supervisor never does. In that band the task runs at
scheduling priority 4 on efficiency cores, each `ghapp` call costs 4-22 s
instead of about 2 s, and one exhaustive scan held the lock for 154 s on a
loaded host (18 s for the same scan at `Standard`) -- past the 120 s every other
lane waits, so every lane on the host went SCAN BLIND. `taskpolicy -B` cannot
lift launchd's role from outside or inside the job; the value has to be in the
plist, which is rendered from the profile (a hand edit is reverted by the next
render). Confirm a host with `ps -o pri= -p <supervisor pid>`: 20 or above is
out of the band, 4 is in it.

**Windows gotchas preserved from the Pulp original** (debugged live; don't
"simplify" them away): the multi-KB JIT blob is **streamed via ssh stdin into a
file**, never on the outer ssh command line (cmd.exe's 8191-char limit blows
through the ssh→cmd→powershell chain); the agent is started through
`Runner.Listener.exe run --jitconfig` directly while the blob is read from that
file inside PowerShell; the configured Actions runner version is enforced before every JIT run;
stale `C:\actions-runner` registration files are removed because a golden may
cache the runner binary but must not cache `.runner` or `.credentials`;
long preflight / runner PowerShell probes are **streamed into guest `.ps1`
files** and executed there, because adding toolchain diagnostics can push
`powershell -EncodedCommand` past cmd.exe's command-line limit; `vcvarsall` is
discovered via `Get-ChildItem` (vswhere returns empty for a BuildTools-only
install) and imported before both preflight diagnostics and the Actions runner
process so workflow Bash steps can see MSVC; the supervisor **bails the moment
QEMU dies** (`kill -0 $qpid`) so a free-port TOCTOU surfaces fast instead of
burning the full ~10 min SSH window; and a post-extract integrity check asserts
`Runner.Listener.exe` exists before running.

### Serve across reboots (LaunchAgent)

Install one of the templates in `launchd/` so the supervisor runs under
`launchd` and survives reboot. The shipped templates are **Pulp's concrete
instance** — their known labels (`com.danielraffel.pulp.tart-runner-macos-gate`,
`com.danielraffel.pulp.tart-runner-macos-release`,
`com.danielraffel.pulp.tart-runner-linux`, and
`com.danielraffel.pulp.qemu-runner-windows`) are what the
[shipyard-macos-gui](https://github.com/danielraffel/shipyard-macos-gui) "Serve
CI builds from this Mac" switch toggles via `launchctl load/unload` once the
GUI knows about the label. See `launchd/README.md` for the install `sed` recipe
and how to serve a different repo. Two traps carried over from the Pulp lane:
launchd does **not** expand `$HOME`/`$TARTCI_REPO` (the install `sed` must write
absolute paths), and a LaunchAgent can't read a `/Volumes` golden store without
**Full Disk Access**.

For Pulp, keep the macOS workflow lanes distinct:

```text
Build and Test -> self-hosted,macOS,ARM64,pulp-build,pulp-build-vm
Tagged release -> self-hosted,macOS,ARM64,pulp-build-vm-release,pulp-release-tagged
PR release gate -> self-hosted,macOS,ARM64,pulp-build-vm-release,pulp-release-pr-gate
```

The `pulp-release-tagged` label maps to gate-priority host leases, allowing a
real release to use reserved cores even when an advisory VM owns the non-gate
budget. `pulp-release-pr-gate` intentionally stays at ordinary VM priority.
Conflicting release class labels also fail down to ordinary VM priority.
An explicit `TARTCI_VM_LEASE_PRIORITY` still overrides label-derived priority
for this non-V2 release lane; managed Pulp V2 profiles reject that override.

Load the release VM lane only as one separate LaunchAgent with ordered
`TARTCI_RUNNER_WORKFLOW_TIERS`: `Release CLI` and `Sign and Release` share the
first tagged-release class, while `Release-path PR gate` occupies the second.
Do not create one supervisor per workflow or point release jobs at
the Build and Test `pulp-build-vm` lane, and do not flip
`PULP_RELEASE_MACOS_RUNS_ON_JSON` away from the fallback lane until a real
Release CLI proof has claimed `pulp-build-vm-release` and completed.

### Lane python3 cannot import tomllib (`lane_python_no_tomllib`)

Lanes run `gate_supply.py decide` (gate placement), `macos_fleet_lanes.py
render` and `host_profile.py` with a bare `python3`. That is correct only while
the lane plist's PATH puts a 3.11+ python3 (Homebrew's `/opt/homebrew/bin`)
ahead of `/usr/bin`, because macOS's `/usr/bin/python3` is 3.9 and has no
tomllib. `tartci doctor fleet` takes the PATH from each installed lane plist,
resolves `python3` on it the way a shell would, runs it once, and reports
`lane_python_no_tomllib` with the interpreter path, its version and the lanes
that use it when it cannot import tomllib (`scripts/lane_python.py`). Fix the
interpreter (reinstall Homebrew's python3), not the helpers: they read the
fleet profile, and a guess in its place is a mis-placed gate. An interactive
ssh shell has a different PATH and is not what this checks.

### VM DHCP not answering (`vm_dhcp_unanswered`)

A booted VM gets its address from the host's DHCP server: bootpd, a
socket-activated system daemon that macOS Internet Sharing manages. When bootpd
stops answering, every boot waits 120 s for an address (`boot_failed no_ip`) and
is discarded. On m5 this happened on 2026-09-23 (13 VMs in 47 min) and
2026-10-04 (10 VMs in 40 min). On 10-04, bootpd ran nothing from 20:53Z until
macOS itself disabled and re-enabled it at 21:48:51Z.

Each host keeps one breaker (`scripts/vm_dhcp_breaker.py`,
`~/.tartci/state/vm-dhcp/breaker.json`):

- **Opens** on two `no_ip` in a row within 15 min, with no address in between.
  A single `no_ip` has never been an outage. `vm_dhcp_unanswered` records
  bootpd's state, run count and last exit at that moment, and the `no_ip`
  times.
- **While open,** no lane clones. Each pass is idle, not blocked, and takes no
  job claim: the breaker is the first pre-boot check, before the job claim and
  the pre-clone demand check. One lane probes with a single VM every 300 s, or
  at once when the VM-network chain changes (bootpd loaded or its run count,
  `/etc/bootpd.plist`'s mtime, or InternetSharing's pid, all readable without
  root), or at once after `tartci vm-dhcp probe-now`
  (`vm_dhcp_probe result=ip|no_ip cause=…`).
- **Closes** on the first address any VM on the host gets.
  `vm_dhcp_recovered` reports `reason`,
  `open_s`, `vms_spent`, `probes`, and `latency_s` (time since the last probe,
  or since the chain last changed).
- **The trade:** an outage costs about one VM per 300 s instead of one per lane
  every 2 to 4 min. Recovery is noticed within 300 s plus a boot instead of
  within minutes. `latency_s` above 300 s plus boot p99 means the cadence is
  wrong.
- **Verifies after a boot** (`verifying`, doctor `vm_dhcp_verifying`): when
  kern.boottime differs from the one recorded, when no boot time is recorded
  (first run, or a breaker file from before this state), and after a
  self-update's `pool on` (receipt step `vm-dhcp-verify`, which runs
  `tartci vm-dhcp verify --reason self_update`), exactly one lane probes and
  the others idle. Its address closes the breaker (`vm_dhcp_verified`); its
  `no_ip` opens it at once with the failing layer
  (`streak=1 trigger=post_boot alert=now`). A probe that reports nothing within
  960 s opens it with `cause=probe_unreported` and frees the slot; a later
  address still closes it. A reboot used to close the breaker outright, and on
  m5 on 2026-10-07 every lane cloned again into a broken VM network (about 56
  VMs). The cost is one serialised boot, about 3 min, per reboot or
  self-update. **On first deploy every host verifies once** (no boot time is
  recorded yet). The self-update trigger runs from the installed
  orchestrator, so it takes effect one update after deploy.
- **A probe refused by VM admission** (`admission_blocked`, doctor
  `vm_dhcp_probe_blocked_by_admission`): when the probe lane's lease (or the
  disk-floor precheck) is refused before it clones, the lane cancels its turn
  with `--blocked-by <reason>` (`disk_capacity_exceeded`, `memory_exceeded`,
  `capacity_exceeded`, `home_volume_below_floor`, `deferred_to_waiter`). That
  turn never reached the address wait, so it is no DHCP evidence: nothing is
  counted, nothing opens, and no alert is due. The breaker leaves `verifying`
  for `admission_blocked` and says what blocks it; the other lanes back off
  with `blocked_by` and log `VM admission on this host refuses VMs (<reason>)`
  under heartbeat `vm-lease-denied`, and their serving cause is `disk`. Lanes
  still try admission one at a time, so a freed disk cannot let two clone
  before the network is proven; the first probe that clones settles it the
  way `verifying` would. A disk refusal is a doctor problem at once; a cores
  or memory refusal (`capacity_exceeded`, `deferred_to_waiter`,
  `memory_exceeded`) is ordinary contention and reads ok until it has held
  10 min. A cancel for any other reason returns it to
  `verifying`. An `open` breaker whose probe is refused keeps its DHCP cause
  and records `probe_blocked` beside it. On m1 on 2026-11-08 a self-update's
  verify met a disk-refused host: the probe never cloned, the breaker sat in
  `verifying` for hours and the idle slot reported "VM DHCP on this host is not
  answering (breaker open)" for what was a full disk.
- **The 960 s bound** is twice the slowest probe report on current lane code
  (clone_start to `boot_failed no_ip`, which ends the 120 s address wait),
  rounded up to the minute. `TARTCI_VM_DHCP_VERIFY_SECS` overrides it. Measured
  2026-10-07 from every lane's `events.jsonl`:

  | Host | n | p50 | p90 | p99 | max (s) |
  |---|---|---|---|---|---|
  | m3 | 6 | 197 | 200 | 200 | 200 |
  | m1 | 298 | 199 | 353 | 392 | 1129 (one 2026-07-09 event in the retired pre-fleet `macos` lane; next 400) |
  | m5 | 303 | 205 | 220 | 316 | 464 |
  | m5s | 0 | — | — | — | — (1032 clones, never a `no_ip`) |

  The success report comes earlier. `boot_ip clone_to_ip_s=` (logged at the
  address since this change) gives clone_start to address directly; before
  it, clone_start to `boot_ok`, which also counts SSH and the JIT mint,
  passed 960 s in 5 of 5215 boots over 30 days. **Re-derive the 960 s default
  once 30 days of `boot_ip` exist**: on each host,
  `tartci vm-dhcp boot-times --days 30` reads every lane log (at any depth:
  m5studio nests them under `macos-fleet/<lane>/`) and prints both report
  distributions and `suggested_verify_secs`; take the fleet-wide maximum.
- **Tells someone, once per outage** (`tartci_launchd_watchdog.py`
  `vm_boot_pass`, every 300 s): a GitHub issue on danielraffel/tartci, through
  the same once-per-episode path as a host left OFF, closed when a VM gets an
  address. Its title is the host and the episode's start only
  (`[tartci] m5: cannot boot VMs since 2026-10-09T01:33:48Z`), and its first
  three lines are the statement,
  `Run: ssh <host> 'tartci doctor fleet'`, and the remedy read from
  fleet_reasons, so it is usable from a phone notification. It is raised when
  the breaker is open and:
  - a post-boot probe got no address (`alert=now`): within one pass, at most
    300 s;
  - it has been open 300 s and a probe failed since, or no lane has probed at
    all (an idle host would otherwise stay silent): about 14 min after it
    opens;
  - two consecutive probes never reported, whatever opened it. A probe is
    unreported once the next is granted before it reported, so this holds at
    the third grant: about 10 to 15 min after the breaker opens. One unreported
    probe is a slow boot and raises nothing; neither does a closed or
    `verifying` breaker.
  **One issue per episode, keyed by host and start.** A reboot and a
  self-update re-verify both send the breaker through `verifying` and reopen
  it with a fresh `opened_at`, and a probe often reclassifies the cause. None
  of those ends the outage, so none opens a second issue: the episode's start
  is kept in `alert.json` while it is open (a new episode starts from the
  breaker's running outage, which a reboot carries), a cause change is posted
  once as a comment on the open issue (`Cause changed: <old> -> <new>`, with
  the new remedy; a failed comment is retried next pass), and the issue
  closes only when a VM got an address after the episode began. Before this,
  m5's outage of 2026-10-09 became three issues (#427, #428, #430), each
  closed and reopened 2 s apart; `test_m5_on_2026_10_09_is_one_issue` replays
  that sequence and asserts one.
  Events `host_vm_boot_down` and `host_vm_boot_up` (`down_s`, from the
  episode's start) go to the breaker's `events.jsonl`. A close that fails at
  recovery is kept as `stale_issues` in the alert state and retried every
  pass, so no issue is left open.
  `TARTCI_VM_BOOT_ISSUE=0` keeps the event and the watchdog's WARN line but
  opens no issue.
- **Measures every boot** (doctor `vm_boot`): each `record ip|no_ip` adds one
  boot to its UTC hour (kept 14 days), and every outage that ends is appended
  to a history of the last 50 (`opened_at`, `closed_at`, `duration_s`,
  `vms_spent`, `cause`, `closed_by`: `probe`, `boot_ok`, `verified` or `late`).
  An outage that runs across a reboot is one outage, from its first opening.
  The breaker keeps these through every change of state (`CARRIED_KEYS`).
  `vm_boot_ok` reports the 24 h and 7 d boots that got an address, with the
  rate, and the outages of the last week; `vm_boot_degraded` means at least
  `max(2, lanes)` boots got no address in the last 24 h, where `lanes` is the
  host's installed lane agents (the same count the home-volume floor uses).
  The threshold is a count, not a rate, from 30 days of the fleet's lane logs
  (2026-10-07):

  | Host | days | days with any no_ip | worst days (ok/no_ip) |
  |---|---|---|---|
  | m3 | 31 | 0 | — |
  | m1 | 29 | 0 | — |
  | m5s | 9 | 0 | — |
  | m5 | 31 | 8 | 0/172, 0/122 (2026-10-06/07), 63/13 (09-23), 53/10 (10-04), 51/2 (09-22) |

  One failed boot per lane in a day trips every m5 outage day and leaves its
  isolated 2-in-53 day OK; `max(2, …)` keeps a one- or two-lane host from
  reading degraded on one isolated failure. The rate is reported and never
  judged: at these volumes one failure moves it.
- **Fails open:** an unreadable breaker reads as closed and never verifies.
  Writes are atomic under a lock.
- **Turning it off:** set `vm_dhcp_breaker = false` under `[host]` to disable
  it for one host, including the post-boot verification.

Recovery needs root, and tartci never runs it. Each `no_ip` records which
layer failed (`cause`), read while that VM is still up, and `tartci doctor
fleet` names the most fundamental one. Fix the layers in this order; a lower
one cannot help until the one above it works.

**Never kickstart the `com.apple.NetworkSharing` job.** System Integrity
Protection refuses it ("150: Operation not permitted while System Integrity
Protection is engaged", m5, 2026-10-07).

**Never move `/etc/bootpd.plist` or
`/Library/Preferences/SystemConfiguration/com.apple.vmnet.plist` aside.**
`dhcp_enabled = false` there is the normal state while no VM runs: an idle
healthy host (m3) reads exactly that, and InternetSharing rewrites the file
with `dhcp_enabled = [bridge100]` and a `Subnets` entry when a VM's network
comes up. It is not stale configuration.

1. **pfd crash-looping** (`vm_dhcp_pfd_crash_loop`): no `bridge100`, and
   `launchctl print system/com.apple.pfd` (no root) shows it not running with a
   non-zero last exit and a climbing run count. InternetSharing waits on pfd
   before it creates the VM network, and pfd exits 3 when pf holds no enable
   reference, logging "no pf starter references held". A healthy pfd serves
   its requests and then idle-exits with last exit 0. On m5 on 2026-10-07,
   after a reboot, `sudo pfctl -s info` read "Status: Disabled" with no
   starter references, and pfd exited 3 every 10 s. **Fix: `sudo pfctl -E`.**
   It takes one ref-counted enable reference and prints a token; keep the
   token, which is the undo key (`sudo pfctl -X <token>`). On m5 pfd then ran
   and idle-exited 0, bridge100 came up on the next VM, and the breaker closed
   on its probe's address; `tartci vm-dhcp probe-now` makes that probe
   immediate. A reference taken by hand does not survive a reboot; hold one
   at boot with the LaunchDaemon below. Never `pfctl -d`: it drops every
   holder's references.

   **pf enable reference at boot** (doctor `pf_reference`). m5 lost its VM
   network after reboots on 2026-10-07 and 2026-10-09; on 10-09 Daniel
   installed a LaunchDaemon that takes a reference at every boot, and it has
   not recurred. The doctor's `pf_reference` check reads pfd's launchd record
   on every run (no root, no VM needed) on any host with VM lanes, and reports
   `pf_reference_missing` (PROBLEM) while pfd exits 3, before a lane spends a
   VM on it. Applicability is the host's VM lanes, not InternetSharing:
   InternetSharing is launched on demand and reads "not running" between jobs.
   The finding also names any boot-time holder. m3, m5s and m1 have none and
   a healthy pfd, so a missing holder alone is a fact, not a problem. On a
   host whose breaker history records a `pfd_crash_loop` outage it is a
   problem, `pf_boot_holder_missing`: the fault is proven to recur at the next
   reboot there.

   **Install the holder** (tartci never does this; it needs sudo). From the
   host's tartci checkout:

   ```sh
   sudo scripts/install_pf_enable_ref.sh            # plan: what would change
   sudo scripts/install_pf_enable_ref.sh --install  # write, bootstrap, verify
   ```

   It installs `launchd/system/com.danielraffel.pf-enable-ref.plist` (the
   plist m5 has run since 2026-10-09) as
   `/Library/LaunchDaemons/com.danielraffel.pf-enable-ref.plist`, root:wheel
   0644. The daemon runs `/sbin/pfctl -E` at each boot and keeps the token in
   `/var/run/pf-enable-ref.token`; bootstrapping it takes a reference now too.
   The installer verifies launchd ran it with exit 0 and the token exists, and
   is a no-op when the same plist is already loaded, so it never stacks
   references on a re-run. Then `tartci vm-dhcp probe-now`, and
   `tartci doctor fleet` reads `pf_reference_ok ... taken at boot by
   com.danielraffel.pf-enable-ref`. The token is the undo key
   (`sudo pfctl -X <token>`); Never `pfctl -d`.
2. **VM network never created** (`vm_dhcp_vm_network_missing`): no `bridge100`
   existed while a VM ran, and pfd is healthy. Tart's NAT network is vmnet
   shared mode, which InternetSharing creates per VM. Restarting the
   InternetSharing process did not bring it back on m5. No verified remedy
   yet: run `tartci vm-dhcp probe-now` after any change and capture
   `ifconfig -l`, `launchctl print system/com.apple.NetworkSharing` and the
   InternetSharing pid. The Internet Sharing toggle in System Settings and a
   reboot are the known resets.
3. **bootpd not loaded** (`vm_dhcp_bootpd_not_loaded`): `launchctl print
   system/com.apple.bootpd` exits 113 ("Could not find service"; no root
   needed to check). bootpd's plist ships Disabled and Internet Sharing
   normally loads it. `sudo launchctl bootstrap system
   /System/Library/LaunchDaemons/bootps.plist` (proven on m5 with SIP on). A
   bootpd kickstart, or disable/enable, cannot load a job launchd does not
   have.
4. **DHCP not enabled on the VM network** (`vm_dhcp_config_disabled`):
   `bridge100` exists but `/etc/bootpd.plist` does not list it in
   `dhcp_enabled`. InternetSharing did not finish configuring it: same capture
   as layer 2, no verified remedy yet.
5. **bootpd loaded but silent** (`vm_dhcp_unanswered`):
   `sudo launchctl kickstart -k system/com.apple.bootpd`; if no address within
   2 min, `sudo launchctl disable system/com.apple.bootpd && sudo launchctl
   enable system/com.apple.bootpd`; a reboot also clears it.

After any fix, `tartci vm-dhcp probe-now` makes the next lane probe at once
instead of waiting out the 300 s cadence; a fix that changes the chain usually
triggers it on its own.

### A runner stopped mid-job (`stale_action`, `runner_stopped`)

Two triggers end an assigned job from the host side: the guest heartbeat went
silent for `guest_heartbeat_stale_seconds` (`guest_heartbeat_stale`), or the job
reached `TARTCI_JOB_TIMEOUT_SECS` (`job_timeout`). The lane key `stale_action`
(env `TARTCI_STALE_ACTION`) decides what happens next:

| `stale_action` | What it does |
|---|---|
| `cancel-run` (default) | Revalidates the assignment, then `POST .../actions/runs/<id>/cancel`, then kills the listener and discards the VM. The cancel covers the whole workflow run: sibling jobs on other hosts, a `merge_group` entry (the queue ejects it) and a release tag run all end `cancelled`. |
| `stop-runner` | Kills the listener and discards the VM. Posts nothing and keeps the assignment receipt. Records `runner_stopped` with `reason`, `repo`, `run_id`, `job_id` and `event_type`. Only this one job is affected. |

The two values are the only accepted ones; the profile validator refuses any
other. To canary `stop-runner` on one host, add `stale_action = "stop-runner"`
to that host's lanes in `profiles/<host>-macos-fleet.toml`, render and reload
the lanes, then watch `runner_stopped` events in each lane's `events.jsonl`.
Rollback is removing the key.

**The limit itself** is two hours. The lane key `job_timeout_seconds` (1800
through 10800) changes it for one lane; keep it above the longest usual run of
the lane's jobs and below the workflow's own `timeout-minutes`. At three
quarters of the limit the lane writes `job_warn`, and the watchdog tells the
lead which job it is and when it will be stopped
(`scripts/job_limit_alarm.py`). It sends a second message when the limit ends a
job, because GitHub shows that job as a lost runner.

**Recovery after `stop-runner`.** tartci never re-runs anything. GitHub fails
the orphaned job once it stops hearing from the runner, with a check-run
annotation like "The self-hosted runner: ... lost communication with the
server" (or "received a shutdown signal"). After that the steward decides:

- **Pull request heads:** the steward's infra re-run (Shipyard
  `merge_steward_cmd/infra_rerun.rs`) re-runs a required job that
  `shipyard diagnose` classifies as `infra`. A lost-runner failure is `infra`
  when the job recorded no steps (`lost_runner`), or when the failing step's
  log carries "lost communication with the server" or "The runner has received
  a shutdown signal" (`infra_marker`). The classifier does not yet read a failed
  job's own annotations, so a runner lost after a step started, whose log
  never received the line, reads as `real` and is not re-run. Whether GitHub
  writes that line into the job log, and not only into the annotation, has not
  been confirmed. Until Shipyard reads the annotation, check such a job by hand:
  `ghapp api repos/<owner>/<repo>/check-runs/<job_id>/annotations`.
- **Merge queue:** a failed `merge_group` job still ejects the entry. With
  `queue.environment_requeue.enabled`, Shipyard's environment requeue allows one
  re-enqueue per head when the check's annotations name a lost runner
  (`RUNNER_LOST_ANNOTATIONS`). Only that job failed, so the batch's other
  jobs and hosts were not cancelled with it.

**Recovery after `cancel-run`** is worse. The run ends `cancelled` after a
runner took the job, and Shipyard re-runs neither kind of check. The
steward's transient re-run (`RerunTransient`, `transient_interruption.rs`)
re-runs only a cancellation no runner ever took, created 16 to 20 minutes
before it ended. One job cancelled after a runner took it makes the whole run
a genuine result there. The infra re-run leaves cancelled checks to that path. So a
`cancel-run` red stays red until someone re-runs it by hand.

### Holding a failed gate VM for debugging (`tartci held`, `[debug_hold]`)

Off by default. Turning it on is a host behaviour change, so it is on per
host only with Daniel's OK:

```toml
[debug_hold]
enabled = true
min_free_gb = 100        # required; derived below
# ttl_hours = 24, max_per_host = 3, inspect_idle_minutes = 60 (defaults)
```

When a served gate job's runner log closes with `result: Failed`, the lane
(`providers/tart-macos/debug-hold.lib.sh`) keeps the VM instead of deleting
it, in this order, and deletes it as usual if any step cannot be proved:

1. Admission (`scripts/debug_hold.py admit`): the key is on, fewer than
   `max_per_host` VMs are held (a new failure never evicts an older hold), and
   free disk is at least `min_free_gb`. A refusal is a `debug_hold_refused`
   event naming the reason; with the key off nothing is logged.
2. The guest's runner service, JIT config and runner state are removed, and
   no `Runner.Listener` is left in the guest.
3. GitHub is read again and must list no runner of that name (it is deleted
   first when listed). A read that fails proves nothing and refuses.
4. `tart stop` (disk kept, no guest change), `tart rename` to
   `held-<vm>`, then the lane releases its lease and slot as after a delete.
   `debug_hold_kept` names the run and job; `~/.tartci/state/debug-hold/held/`
   holds a record with its PRs (a merge-queue run's PR comes from its
   `gh-readonly-queue/.../pr-<n>-...` branch).

A stopped VM uses no slot: Apple's limit counts running guests, and so does
`tart_inventory`. `held-` is a declared prefix: `vm_reap` and
`tart_image_prune` never select a `held-` VM.

```sh
tartci held list
tartci held inspect held-<vm>   # boots it, waits for SSH, prints the ssh command
tartci held stop held-<vm>      # stopped automatically after inspect_idle_minutes
tartci held delete held-<vm>
```

`inspect` is refused when no slot is free, and while running the held VM
counts as one. It boots without `--dir` shares, so the logs, build tree and
test artifacts on its own disk are what you see, and it trusts an address
only once SSH answers on it (`tart ip` can return the failed run's stale
3600 s lease). It never registers: its runner service and JIT config are
gone and nothing mints one.

The launchd watchdog expires holds: at `ttl_hours`, or once every PR the
failed run belonged to is merged or closed (one batched GraphQL read per
repository, at most every 15 min), and it stops an inspection left running.

**Deriving `min_free_gb`.** A held VM keeps the blocks its job wrote. On m3 on
2026-10-09 one pulp gate job (slot2) grew the guest's data volume from
25.2 GB at boot to 36.7 GB (11.0 GiB) and then stayed flat; the VM's disk
image never shrinks, so that is a lower bound on what a hold keeps. With the
host's VM disk floor (`TARTCI_VM_DISK_FREE_FLOOR_GB`, 25 GB), room for two
running gate VMs and the new hold, each at twice the measured growth rounded up to 24 GB (one sample),
`min_free_gb` = 25 + 3 x 24 = 97, so 100. Re-derive it from the first holds'
recorded sizes once a host has some.

Suspend (`tart run --suspendable`) is not used: it changes every gate VM's
device set (output-only audio, no entropy device) for every job, whether it
fails or not. A lane may opt into it only after its parity canary (the Pulp
suite on `--suspendable` against cold boots, same results and timings within
noise) passes, and its restore path then needs the virtiofs remount and the
cpu/mem pin, each with a test (planning `2026-10-08-vm-saved-state-trial.md`).
### launchd stalled on a peer (`peer_launchd_stalled`)

A stalled macOS automatic install can leave a host's launchd refusing every
non-demand spawn. The interval guard (`scripts/launchd_interval_guard.py`)
keeps the timers running from inside a lane supervisor, self-update included,
and an update during the stall starts and verifies its own lanes (see
`docs/gotchas.md`, "Timer jobs stop running while the lanes look healthy").
The host needs nothing, but the stalled host opens no issue of its own: m3 was
stalled from 2026-10-05T05:41Z for 97 h before anyone looked (self-update was
then paused for the episode; it no longer is). A host in that state is the
wrong one to rely on for its own alert, so its peers raise it.

- **Who reads.** Every fleet host's launchd watchdog runs
  `scripts/peer_stall_alert.py` after its heal work, at most once every
  30 min (`TARTCI_PEER_STALL_READ_SECS`). It reads each published peer (the
  same list and SSH targets self-update uses) with one SSH command that prints
  the peer's clock and its guard receipt
  (`~/.tartci/state/launchd-interval-guard/status.json`), and judges the
  receipt with the guard's own `classify` on the peer's clock, so clock skew
  cannot make a fresh receipt look stale.
- **When it alerts.** A stall episode open for 6 h
  (`TARTCI_PEER_STALL_ALERT_SECS`) opens one issue:
  `[tartci] <peer> launchd stalled / self-update paused since <episode start>`.
  The title is kept as it was because readers on every generation adopt the
  open issue by its exact title. The body gives
  `Run: ssh <peer> 'tartci doctor fleet'` and the fix: nothing; the host heals
  itself, and the next planned reboot clears the stall. Only when the peer's
  guard still lists self-update as paused (a generation from before the
  stall-safe update) does the body instruct an operator to run the installed
  shim unscheduled: `~/.local/bin/tartci fleet-macos self-update --apply`.
  The watchdog log prints a
  `WARN peer-stall` line each read while it holds.
- **One reader acts.** Every watchdog runs on the same cadence, so reads of a
  peer line up. The peer's primary reader, the lowest published host id other
  than the peer, is the one that opens and closes its issue. The same SSH
  command that reads a host's guard receipt also reads that host's own last
  peer-stall pass, so every other reader can see whether the primary read the
  peer within two read intervals. After two consecutive reads where it did not
  (unreachable, stale, or it could not read the peer), the next reader acts.
  Before opening, any reader adopts an open issue with the exact title, which
  covers a fallback and a returning primary overlapping. A host that opened
  or adopted an issue keeps closing it.
  A host whose own id is unknown (no readable profile) reads and reports but
  never opens or closes an issue.
- **When it closes.** When a reader sees a fresh receipt, written after the
  episode began, that reports no stall. A stale receipt (no guard running
  there; that host's doctor `launchd_timers` says so) never closes it, and an
  unreachable peer (often a host mid-reboot) or a guard that never ran decides
  nothing, so the issue stays as it is.
- **Where to look.** The reader's `~/.tartci/state/peer-stall/` holds
  `last-read.json` (every peer's last verdict, whether this host acted and
  why, and its count of primary misses), one `<peer>.json` per alert,
  and `events.jsonl` (`peer_launchd_stalled`, once per episode).
  `TARTCI_PEER_STALL_ISSUE=0` keeps the event and the WARN line and opens no
  issue.
- **Shipyard drift.** The same read prints the peer's
  `~/.tartci/state/tool-freshness/state.json`. A peer more than one Shipyard
  release (`TARTCI_SHIPYARD_DRIFT_RELEASES`, 1) or more than 3 h
  (`TARTCI_SHIPYARD_DRIFT_HOURS`, 3, counted on the peer's clock from the
  pass at which the peer first saw the first release newer than what it runs
  published, `behind_published_since`; a peer on an older TartCI reports only
  the tag time, `behind_since`) behind the latest release opens
  `[tartci] <peer> Shipyard behind the latest release since <that time>`. A
  Shipyard tag sits in draft until its macOS assets are uploaded, and that
  window is not rollout time. So
  does a peer whose freshness was last measured more than 3 h ago, since a
  host whose watchdog stopped cannot report itself. The body quotes the
  peer's own apply line (`waiting for steward host studio: ...`), so it names
  the gate that holds it. It closes when a fresh reading says `current`, and
  a peer with no measurement decides nothing. The primary-reader rule above
  applies, and the episode is `<peer>.shipyard-drift.json`. This exists because
  m1 and m5s sat on 0.439.2 for 12 h behind 0.440.0 on 2026-11-17 while
  every per-host view called them only "behind".
- **Host-vitals timer stall.** The same peer tick reads
  `~/.local/state/pulp/host_vitals.json` using the peer's clock. A sample older
  than `TARTCI_HOST_VITALS_ALERT_SECS` (default 300 seconds) opens one issue
  titled `[tartci] <peer> host-vitals stalled since <sample time>`; its remedy
  is `ssh <peer> 'tartci launchd heal'`. A fresh sample closes the episode.
  This check is deliberately peer-driven because a watchdog cannot report its
  own StartInterval stall. Its receipt is recorded beside the existing peer
  alert state as `<peer>.host-vitals.json`. The issue links any open
  privacy-prompt or store-stall issue for the same host, and gets a comment
  when that set changes later (`<peer>.host-vitals-links.json`; a failed issue
  read changes nothing); with a privacy prompt open it names that as the
  likely cause. Readers never message the owner: the stalled host's own
  prompt pass is the one sender, so a wedge is announced once. A reader can
  only see a prompt issue the host opened, in the same pass that sends the
  message; the one gap is a host whose first post failed and that then stopped
  running its watchdog before a retry.

### System resolver dead while TCP is alive (`resolver_dead`)

The same watchdog tick also runs `scripts/resolver_health.py`. It looks up
`github.com` through the system resolver and connects to the known GitHub IP
literal `140.82.112.3:443`; it never gives a name to the TCP probe. The four
results are `resolver_dead` (lookup fails, TCP works), `network_down` (both
fail), `upstream_unreachable` (lookup works, TCP fails), and `healthy`.

The host publishes `~/.tartci/state/resolver-health/state.json` only after
three consecutive non-healthy ticks. A peer reads that state through the
existing peer-alert SSH path and the primary reader opens or updates one issue:
`[tartci] <peer> resolver dead while TCP alive since <time>`. The first remedy
line is to restart Tailscale through the LAN fallback (`scutil --nc stop/start
Tailscale`, then `tailscale up` with no flags); expect `scan_recovered`. The
fallback is `sudo killall -HUP mDNSResponder`. The issue closes when a peer
reads a later non-`resolver_dead` state. The watchdog never changes host
network configuration itself.

### A fleet host off the tailnet, or a dead fallback route (`tailnet_offline`, `fallback_route_broken`)

Every watchdog tick also runs `scripts/tailnet_peer_alert.py`. Everything it
does is read-only: it never starts, stops or reconfigures Tailscale, never
touches tailnet DNS or ACLs, and never edits ssh config or the fleet-ssh
table. Per tick it runs:

- this host's own `tailscale status --json` (the CLI at
  `/Applications/Tailscale.app/Contents/MacOS/Tailscale`, or
  `TARTCI_TAILSCALE_CLI`);
- one `ssh-keyscan -T 5` per route of every other host. The routes are the
  ones the fleet SSH table lists (`danielraffel/fleet-ssh`
  `fleet/hosts.tsv`, read through ghapp at most hourly and cached in
  `~/.tartci/state/tailnet/hosts.tsv`): the tailnet address, the Ethernet
  address (`<host>-lan`) and the Wi-Fi address (`<host>-wifi`). A route is
  `up` only when it answers with the host key known_hosts holds for that
  host. An address now owned by another machine is `wrong_host`, and an ssh
  alias that resolves somewhere other than the table says is `stale_alias`.

Every address comes from that table; tartci, a public repository, holds
none. A host is matched to its tailnet node by the table's tailscale address
(table names map to tartci host ids as m3 is `studio`, m5s is `m5studio`).
A published host the table does not list is reported as `unmapped`.
Machines without a tartci profile (macmini, macpro) are checked too.

A route can be marked optional in the table's eighth column, `optional`
(space-separated: `lan`, `wifi`), for an interface that is legitimately
absent, such as a laptop's Ethernet when it is undocked. An optional route
is still probed and shown by `--status` as `down (optional)`, but opens no
issue. The tailnet route is never optional.

Each of these is an episode, alerted after 10 min:

| state | meaning |
|---|---|
| `offline` | the host's node reads Online=false (from its `LastSeen`) |
| `route_down` | the node reads Online=true, but this host's tailnet probe to it fails. fleet-ssh falls back to the LAN, so only this check sees it |
| `local` | this host's own tailscaled is Stopped, logged out or unreadable |
| `local_route_down` | control lists two or more peers online and none answers over the tailnet from here: the broken path is this host's |
| a fallback route | a `-lan` or `-wifi` route the table lists is down, `wrong_host` or `stale_alias` |

A host whose own tailscaled is down judges no peers' tailnet state. For any
other host, one published host acts: the lowest published host id, other
than that host, whose tailnet route reads up from here. Issues go through
the peer-alert open-or-adopt path: `[tartci] <host> is off the tailnet` per
host and `[tartci] <host>-<lan|wifi> fallback route to <host> is broken` per
route. A broken route's issue names the address that failed, what this
host's alias resolves to, and the addresses the host reports for itself (read
with a read-only `ipconfig getifaddr` per interface over its default route).
Each body ends with the tartci-incident marker. On recovery `fixed_at` is
PATCHed in and the issue closes; a failed PATCH or close is retried every
pass.

A host that reaches no Ethernet or Wi-Fi route of two or more hosts the
tailnet does reach is LAN-blind: the fault is its own, not theirs. Its routes
read `unchecked`, it attributes nothing to them, and after 10 min it opens
`[tartci] <host> cannot reach the LAN from tartci` (`lan_blind`). One other
host with dead routes is never enough; that is the other host's fault. If
several hosts report this at once, suspect the LAN itself (router or switch).
Otherwise something on the host keeps its tartci process off the LAN while
the tailnet works; check, from the watchdog's own context, the route the
kernel picks for a LAN address (`route -n get`), any firewall holding the
probe binary, and the host's privacy settings for the binary that runs the
probe (for example Homebrew Python, which needs a re-grant after each
upgrade; on m5s, 2026-10-15, Local Network was denied to Homebrew Python
3.15, the interpreter its watchdog picked). See "Pinned interpreter" below.

`python3 scripts/tailnet_peer_alert.py --status` prints which routes reached
each host in the last pass. `TARTCI_TAILNET_ISSUE=0` keeps the events and
WARN lines without opening issues; `TARTCI_TAILNET_OFFLINE_ALERT_SECS` changes
the 10 min bound.

### Reloading a lane supervisor safely (`tartci launchd reload`)

launchd caches a job's spec, so `kickstart`/`KeepAlive` re-run the CACHED spec;
only `bootout`+`bootstrap` re-reads the plist. `tartci launchd reload <label>`
does that full cycle, and it refuses (exit 3, nothing changed) when the lane
is **mid-job** (`scripts/lane_busy.py`, per label, so a sibling lane building
does not block reloading an idle one). For the supervisor launchd runs now, a
lane is busy when any of these hold:

- a descendant is `tart run`, `tart clone`, `qemu-system-*` or a
  `Runner.Worker` (a persistent Actions runner executing a job);
- the supervisor (or a descendant) holds a VM lease in the host lease store
  (`~/.tartci/state/leases/leases.json`, read without its lock). A supervisor
  takes its lease and clones BEFORE `tart run` exists, so this is the only
  signal during the clone;
- its fresh heartbeat (`$TARTCI_STATE_DIR/<runner>.state.json`) names a phase
  past waiting: `booting`, `guest-proxy-probe`, `ensuring-runner`,
  `aqua-preflight`, `chrome-preflight`, `admission-check`,
  `admission-deferred`, `admission-error`, `minting-jit`, `idle-wait`,
  `idle-retarget-check`, `job-running`, `cancel-pending-terminal`. The
  waiting phases (`waiting`, `loop`, `yielding`, `draining`, `stopped`,
  `scan_blind`, `scan_blind_escalated`, `jit-admission-denied`,
  `vm-lease-denied`, `admission-precheck`, `admission-precheck-deferred`,
  `admission-precheck-error`, `backoff`) are idle. The supervisor writes
  `loop` (or `backoff` before its retry sleep) as soon as a work entry
  returns, so a finished or refused entry does not read busy through the sleep.

This closes the window the 2026-09-22 incident fell into: that lane held its
lease and had logged "launching JIT runner" (phase `idle-wait`) with no job
yet, and the process-tree check alone read it idle. A heartbeat older than
max(600 s, 10 x the lane's `TARTCI_VM_POLL`) is stale and ignored, so a
supervisor that died or wedged after a busy phase, holding no lease and no
VM, reads idle rather than refusing forever. Unknown refuses: an unreadable
`launchctl print` (other than "Could not find service"), process table or
lease store, or an unrecognised phase. A lane with no heartbeat from its
running supervisor (one that crash-loops before its first heartbeat, or
cannot write its state file) reads idle when the process tree and the lease
store show no VM, so it never blocks `pool off` or a reload. Wait for the lane to go idle,
or `tartci pool drain`; the explicit
override that accepts killing the job is `--force` (`--allow-mid-job` still works).

`--dry-run` runs every precondition, including the mid-job probe, and prints
the plan (`would bootout …`, `would bootstrap …`, `would kickstart -k …`) or
`REFUSE: <reason>`. Exit codes for `--reload`: `0` reloaded / would proceed,
`1` a mutation ran and failed its postcondition, `3` refused before changing
anything. The unattended `tartci launchd heal` path keeps its host-wide "no VM
running" gate, and before any bootout it runs the same per-lane mid-job probe
plus a read of the lane's `events.jsonl` for an open `job_assigned`. Busy or
unknown defers the heal with `heal-deferred: mid-job (<evidence>)`; there is no
override, because nobody is there to accept killing the job. A stale-boot heal
skips the probe (its verdict already proves no run or job identity) but still
reads the event log.

A lane's `events.jsonl` is bounded: once it reaches 16 MiB the supervisor
renames it to `events.jsonl.1` (replacing the previous one) at the top of its
loop with no VM, never mid-job, so the open `job_assigned` above is always in
the current file. `tartci pool status --usage`, `pre_mint_outcomes`, the
serving-truth alarm and the DHCP breaker's boot times read `events.jsonl.1`
first. Tail readers (lease-fit transitions over 24 h, the watchdog) read only
the current file, so for the first hours after a rename their window is
shorter. A `grep` by hand should include `events.jsonl.1`.

### Runners the janitor must never delete (`keep_not_minted_here`)

Every host's janitor (`scripts/vm_reap.py`, run by the `reap` LaunchAgent) reads
every self-hosted registration in the repository, but it holds a state file
only for the runners its own lanes minted. "Offline, not busy, no local state"
therefore proves a registration is a dead ghost only when this host could have
minted it. GitHub also reports a healthy, connected runner as `offline` for the
seconds its broker long-poll stalls, so a single offline reading proves nothing
about a persistent runner.

That combination deleted a persistent bare-metal runner that lived on a
different host. The runner noticed its registration was gone, deleted its own
`.runner` and `.credentials` files, and exited cleanly. That left its launchd
job loaded but not running, and the lane stayed dead until someone re-registered
it by hand.

A pass now keeps an offline row, recording `action: keep_not_minted_here` and a
`refusal`, whenever any of these holds:

| `refusal` | Meaning |
|---|---|
| `persistent_runner` | The name is listed in `TARTCI_REAP_PERSISTENT_RUNNERS` (comma-separated) or passed with `--persistent-runners`. |
| `not_a_per_boot_name` | The name lacks the `<runner>-<pid>-<n>` shape that tartci gives every registration it mints, so this host did not mint it. |
| `not_this_hosts_prefix` | The per-boot name does not start with a prefix this host mints. Those prefixes come from this host's fleet lanes (`<runner_name>-`, never the shared lane identity) and its installed Linux/Windows lane plists (`linux-ephr-`, `win-ephr-<host>-`), plus `TARTCI_REAP_OWN_NAME_PREFIXES`. When no prefix is known, everything is kept. |
| `bound_to_other_host:<label>` | The runner carries a host-bound label (a prefix in `TARTCI_REAP_HOST_LABEL_PREFIXES`, default `pulp-host-`) that is not one of this host's own. This host's label is read from the `--labels` of its installed Linux/Windows lane plists, plus `TARTCI_HOST_LABEL`. A host owns exactly one host-bound label. If those sources give more than one, or one that disagrees with `TARTCI_HOST_LABEL`, the host owns none and the pass reports `host_label_conflict:<labels>`. Linux per-boot names (`linux-ephr-<pid>-<n>`) carry no host, so for Linux runners the label is the only ownership axis. The digest's `config.host_labels` shows the effective set. |
| `offline_too_recent` (action `wait_offline_age`) | Every other check passed, but GitHub has reported the runner offline on fewer than `TARTCI_REAP_MIN_OFFLINE_PASSES` (3) consecutive passes, or for less than `TARTCI_REAP_MIN_OFFLINE_SECS` (900). Any online or busy reading resets the clock, which is kept in `<state root>/reap/runner-offline.json`. |

The janitor no longer reaps ghosts of retired lanes, such as legacy
`pulp-vm-*` names, because no installed lane on this host claims those names.
Remove them by hand, or list them in `TARTCI_REAP_OWN_NAME_PREFIXES` for a pass.

A kept row is not a problem and does not change the exit status. Its owner is
responsible for it: the persistent runner's own host, or the reaper of the pool
that minted it. The janitor still deletes its own residue, meaning per-boot names
that carry no host label or carry one of this host's own labels.

**Runner inventory.** Before you register a runner by hand, decide which kind it is.

- *Per-job (JIT / ephemeral).* tartci's VM lanes and other pools that mint a
  fresh name per job. A stale registration can't outlive the job, and a ghost
  is harmless residue.
- *Persistent, host-bound.* One long-lived registration on bare metal. Give it
  a `<project>-host-<host>` label, add its name to
  `TARTCI_REAP_PERSISTENT_RUNNERS` on every host that runs the janitor, and give
  it its own health check, because nothing else revives it.

**Keeping a persistent runner alive.** Two jobs work together. Neither needs a
long-lived credential on the runner's host.

- `scripts/runner_host_health.sh` runs on the runner's own host every 5
  minutes, at background priority
  (`launchd/com.danielraffel.tartci.runner-host-health.plist.template`). If the
  runner is configured but its listener is not running, the script kickstarts
  the runner's launchd job. That job, written by svc.sh, has no KeepAlive. If
  `.runner` is gone, the script writes a `deconfigured` marker, because only a
  registration token can fix that.
- `tartci runner-heal --fix` runs on one fleet host that has `ghapp` and ssh
  access to the runner hosts
  (`launchd/com.danielraffel.tartci.persistent-runner-heal.plist.template`). It
  reads the runners declared in `~/.config/tartci/persistent-runners.json` and
  compares GitHub's view with each host's view over ssh. A registered runner
  whose listener is down gets restarted. A runner that is missing on GitHub, or
  whose host lost `.runner`, gets re-registered: the job mints a one-hour
  registration token and sends it over ssh stdin. The old local identity is
  moved aside, not deleted, and each runner is re-registered at most once an
  hour. Without `--fix`, the job only reports. An unreachable host or an
  unreadable census is reported and never acted on.

Roll out one host at a time, and run report-only for a few passes first.

**If a persistent runner has vanished.** Its log in `_diag/Runner_*.log` ends
with `Runner registration no longer exists ... Cleaning up local
configuration.`, `.runner` is missing, and the lane's jobs wait for a runner
until they are cancelled.

1. Find who deleted it. Search the org audit log for
   `action:repo.remove_self_hosted_runner` or
   `action:org.remove_self_hosted_runner` in the minute before that log line.
   Then search each host's `~/Library/Logs/tartci/tartci-reap.log` for
   `github_runner_deleted:<name>`.
2. `tartci runner-heal --fix` re-registers it automatically if it is declared.
   To do it by hand, re-register it with a short-lived registration token
   (`POST repos/OWNER/REPO/actions/runners/registration-token`), then run
   `./config.sh --unattended --replace --url https://github.com/OWNER/REPO
   --token <token> --name <name> --labels <labels>` and restart its launchd job.
3. Confirm it reads `online` in `GET repos/OWNER/REPO/actions/runners`, and that
   a dispatched job lists it as `runner_name`.

### Published fleet supply and how to fact-check it

`fleet/advertised-labels.json` is the declared label supply other projects read
(raw URL and contract in `fleet/README.md`). Check a host against it with
`tartci fleet-macos verify-supply` (also the `supply` finding of `tartci doctor
fleet`), and check GitHub's job history against it with
`scripts/supply_observed.py --repo OWNER/REPO`.

For Pulp's `Build and Test` macOS gate, m3 and m5studio advertise
`pulp-build-merge-group`. Both m5 gate slots advertise `pulp-build-pr-head`
only. Check the installed profile with `tartci fleet-macos verify-supply`
after an update. Use the self-update procedure below to change the profile
after in-flight jobs finish.

### Keeping a host on main's tartci (`tartci fleet-macos self-update`)

`tartci fleet-macos self-update [--plan|--apply] [--target REF]` is the
2026-09-23 manual update procedure, codified, with verification and rollback.
`--plan` (the default) is read-only for the host; `--apply` performs it.

- **Target.** The installed commit is the executed cohort (the sealed
  launcher's `bundle.json` source_commit on a `[launch_helper]` host, else the
  installed generation's manifest). Main is read from a tartci-owned clean
  clone at `~/.local/share/tartci/update-checkout`, created atomically. The
  target is the newest **first-parent** main commit that is past the soak (30
  min) **and whose check runs are all green**; a red commit is skipped for an
  older green one, and with none green nothing happens (`unverified`). An
  explicit `--target` must be on main's first-parent chain and meet both.
- Recovery from an off-history receipt may move a host to an older soaked,
  green commit when that is the explicit target; skew remains unknown until a
  verified apply records a generation in the tartci history.
- **Prepare** (changes nothing on the host): `support-manifest write`,
  `fleet-macos validate`, install dry-run; on a sealed host the signing
  identity is **extracted** from the live bundle's leaf certificate and proven
  by a timestamped `codesign` probe with a 60 s bound (a keychain prompt would
  hang an unattended run; the refusal says to run `pulp ship doctor`), then the
  launcher is built under the reseal runbook's immutability preconditions and
  verified.
- **Skew after a verified apply.** The run re-measures skew for the generation
  it just installed and verified, and rewrites `skew.json` (`recorded_by:
  verified_apply`) before finishing, so status reads current at once instead
  of the pre-update skew until the watchdog's next refresh. Checks are not
  re-queried; a failure to record never fails the update.
- **Which code runs which step (and why a change lands one update late).**
  The self-update agent runs `~/.local/bin/tartci`, so the **installed**
  generation orchestrates: the gates (one host at a time, capacity floor,
  rate limit), drain, the mid-job wait, pool off/on, verify, rollback and the
  decision to converge support agents are the code already on the host. The
  **target's** code runs only through the update checkout: `support-manifest
  write`, `fleet-macos validate`, `fleet-macos install` and the support-agent
  template check. A change to orchestration therefore takes effect from the
  update after the one that installs it; a change to validate or install takes
  effect in the update that carries it. This is deliberate: rollback authority
  stays with the known-good generation, and the update never re-executes into
  code that has not yet run on this host. Each attempt receipt records
  `orchestrator_generation` (the commit whose code ran it) beside `target`, so
  `~/.tartci/state/self-update/attempts/*.json` shows which code orchestrated
  each step. A PR that changes orchestration should say "effective from the
  update after next".
- **Gate-reserve ratchet.** Prepare runs `fleet-macos validate <profile>
  --check-reserve`, which fits each gate lane (no explicit priority, or
  `priority = "gate"`) into THIS host's gate reserve from its live
  host-profile, per axis: `supervisors x` the lane's VM cores (an explicit
  `vm_cores`, else the reserve share for `vm_cores_from = "gate-reserve"`, else
  `vm_pool_cores`) against `reserved_gate_cores`, and `supervisors x` the derived VM memory
  against `reserved_gate_mem_mb` (`scripts/gate_reserve_fit.py`). Every
  overcommitted pair is printed as `gate_reserve_overcommitted lane=...
  axis=... demand=... reserve=...` on every update, and `tartci pool status`
  and `tartci doctor fleet` (`gate_reserve_overcommitted`) show the same from
  the installed profile.
  The same check also refuses a non-gate lane (for example Vellum) whose
  `supervisors x` VM cores exceed the non-gate lease budget (`lane_concurrency_unreachable`,
  `scripts/gate_reserve_fit.py`): its slots could never run together, whatever the load.
  A host with `vm_slot_lending` is held to its lease capacity instead. The update is refused only when the target profile's
  overcommit on some (lane, axis) is strictly greater than the installed
  profile's, both against the same live reserve (`gate_reserve_worse`). This is
  a ratchet because a host whose installed profile overcommits (m1: 2 x 3
  against 3) must still be able to update; a check that let the overcommit
  grow would be no check (m3, 2026-10-04: 2 x 12 against 14 lease-denied the
  second Pulp slot while jobs queued, #373). Resizing is a profile decision
  with the host's owner and must not take agent cores. The resize that keeps
  the reserve and the agent cores as they are is `vm_cores_from =
  "gate-reserve"` on the lane: each slot's VM gets the largest core count, at
  most `vm_pool_cores`, at which all of the lane's slots fit the reserve on
  cores and on derived memory (`gate_reserve_fit.share_cores`; `python3
  scripts/gate_reserve_fit.py share-cores --slots N` prints it for this host).
  The plist carries the rule (`TARTCI_MACOS_VM_CORES_FROM`,
  `TARTCI_MACOS_VM_CORES_SLOTS`), not a number, and the lease helper, `tartci
  gate-supply` and this fit all compute the size the same way. m5 sizes its two
  Pulp slots this way (2 x 4 against 8); on m3's facts the rule gives the 7 that
  #373 chose by hand. A host that reserves no gate cores (a CI runner, or a role
  that keeps none for gates) has no reserve to fit lanes into, so the check
  reads `gate reserve: n/a (this host reserves no gate cores)` and the doctor
  `gate_reserve_not_applicable`, never "fits"; a missing memory reserve beside
  a cores reserve adds a `memory axis n/a` line. The flag is passed by the orchestrating (installed)
  generation, so it starts with the update after the one that installs it.
- **One host at a time.** Every other host in main's
  `fleet/advertised-labels.json` must be `on` and not self-updating, read over
  SSH at every attempt (the read is never cached). The marker's age is
  measured on the peer's own clock. The marker is read before the pool state:
  a self-update announces and then drains, so a peer mid-update is reported
  as `peer X is self-updating to <commit> (N min in)`, never as plain
  `draining`. A peer that is not serving for any other reason is reported with
  how long its pool state has been unchanged (the mtime of its
  `~/.config/tartci/pool-state`).
- **What a target profile may not drop.** Before anything drains, the update
  compares the installed profile with the target. It refuses a target that
  drops a lane not named in `[host] removed_lanes`. It also refuses one that
  drops a release label (`release` is one of its dashed parts, such as
  `spectr-release`) that no other host's profile serves for that repository,
  because the release job would wait forever. A host-native service declared as
  `actions.runner.<owner>-<repo>.<label>-native` counts as serving it. To drop
  such a label on purpose, name it in `[host] removed_release_labels`; when
  every host drops it in one change, each of their profiles needs that line.
- **An installed profile that newer rules refuse.** If the file is still the
  one the install receipt recorded (`config_sha256`), its lanes and labels are
  compared as written, so a tightened rule cannot lock a host out of the update
  that fixes its profile. A file changed since its install is refused. The
  target profile is always validated in full.
- **A long markerless drain stops holding the turn.** A peer that is
  `draining` with no live update marker, whose pool state has not changed for
  `PEER_DRAIN_STALE_SECONDS` (3 h, the marker's own TTL), is treated like an
  off peer: it holds no turn and the capacity floor counts it as serving
  nothing. A self-update holds a live marker through its whole drain, so this
  is an operator drain or an update that died after draining. A drain of
  unknown age (the peer's pool-state file could not be read) still holds the
  turn, and a peer that is `on` but not participating always does.
- **An operator drain or a paused peer stops holding the turn sooner.** A
  `draining` peer with **no update marker at all** whose pool state has been
  unchanged for `PEER_DRAIN_GRACE_SECONDS` (15 min) is an operator drain (a
  containment drain, say): a self-update writes its marker before it drains,
  and the grace only covers a marker written between the two reads. A
  `draining` peer whose own self-update is paused
  (`~/.tartci/state/self-update/scheduled-pause.json`) or halted (the
  consecutive-failure halt, computed on the peer by its own `/usr/bin/python3`)
  holds no turn at once, unless it has a live marker. The deferred host's log
  names the rule that released the peer: `its self-update is paused` (or
  `halted`), or `an operator drain: no update marker for more than 15 min`. Both are left to the capacity floor like an off
  peer, which still refuses this host's drain when it would leave a required
  label unserved. An expired marker keeps the 3 h bound above.
- **The recorded reason is as old as the last attempt.** `waiting.json`'s
  `reason` is the survey of the last attempt, up to one 30 min interval old.
  A reason that names a peer which now reads `on` is not a stale view: the
  next attempt reads the peer afresh. On 2026-10-09 m5studio finished its
  update at 06:10Z and m5's next attempt, which took the turn, ran at 06:36Z;
  each hand-off between hosts costs up to one interval.
- **Update queue.** A host that defers keeps a ticket in
  `~/.tartci/state/self-update/waiting.json` whose `since` records when it
  joined the queue and survives new targets. Hosts take turns in `since`
  order, earliest first, ties to the lower host id: every host computes the
  same order from the same tickets, whenever its survey runs. An off peer and
  a ticket not refreshed within the TTL hold no place.
- **A finished turn starts the next one.** After a self-update succeeds and
  its update marker is gone, the host runs a plain `launchctl kickstart` of
  `com.danielraffel.tartci.self-update` on each peer over SSH, only when that
  peer has a queue ticket file (`waiting.json` or `waiting-aside.json`). The
  next host attempts within its stagger (up to 10 min) instead of at its next
  30 min tick. Plain `kickstart` does nothing to a job already running; `-k`
  is never used. A kick is best effort, recorded as the receipt's
  `handoff-kick` step, and never sent after a failed, rolled-back, refused or
  deferred run, so a failed canary does not speed up the rest of the fleet.
  A kick is a demand start, which launchd still honours during a timer
  stall, and the kicked run updates like any other: during a stall it
  demand-spawns its own lanes back after `pool on`.
- **A host the capacity floor refuses steps aside.** The floor is read
  before a host defers. When it refuses (the host is the last server of a
  required label and no peer can mint it on demand), the host cannot take a
  turn, so it withdraws `waiting.json` and keeps its place in
  `waiting-aside.json`, which peers do not read. The next host in line goes;
  the first attempt the floor admits publishes the kept `since` again. On
  2026-11-04 m5studio, the only host whose fleet was ready while m1, m3 and
  m5 reported `disk_pressure`, kept its ticket and every peer yielded to it.
- **A host that cannot read a peer steps aside.** When any blocking peer is
  unreadable to this host (SSH transport or authentication failure, or no
  parseable pool status), the host is refused as before but withdraws
  `waiting.json` and keeps its place in `waiting-aside.json`, the same way a
  floor refusal does. A host that cannot read the whole fleet cannot take a
  turn, so it must not hold one. Each peer still refuses on its own reads, so
  this never lets two hosts go out at once. The starvation bound runs on the
  kept place as on a published ticket, also when the capacity floor refuses
  the same host: the event, the issue and exit 3, and `pool status` says
  `STARVED, stepped aside`. A peer already excluded as dark does not count as
  unread. When a peer is dark to every host, every host steps aside and no
  ticket is published, so the first host to run after the exclusion goes,
  whatever its place. That costs one turn per episode: the others defer on
  its update marker, publish their kept places, and take turns in order. On 2026-11-18 only m1's route to
  m5studio was dark; m1 held the oldest ticket for 3.5 h while m5 and m3,
  which read every peer, yielded to it at every attempt and no host updated.
- **A host drains only while its gate queue is light.** Once the peers and
  the capacity floor would let a host take its turn, it reads the queued
  self-hosted gate jobs it serves fleet-wide (the same `gate-queue.json` read
  the starvation bound uses, refreshed at that attempt). More than
  `queue_light_max_jobs` (default 1) queued jobs, or a demand read that failed
  or was partial, steps the host aside like a floor refusal: nothing is
  drained, `waiting.json` is withdrawn so a peer with a lighter queue can go,
  and the receipt's `queue-light` step names the count. A host that serves no
  published gate registration is always light. A host a failed update left
  off (`last.json` `host_off` with no pool-state change since, pool off,
  participation 0, no Tart hold) skips
  the gate, since a drain idles no slot there; a host an operator turned off
  still honours it.
  After
  `queue_heavy_max_defer_seconds` (default 3 h, below both starvation bounds)
  in the update queue, or that long behind main (the oldest undeployed commit's
  age past the soak, counted from no earlier than the host's last turn), the
  host drains anyway, so a fleet that is never idle cannot hold a host on old
  code. The behind-main clock matters because a pre-drain host fault such as a
  slow store volume releases the queue place. It counts any reason for being
  behind (a red main, a pause, a backoff), so after a long hold hosts take
  their turns, one at a time, without waiting for a light queue. Both are top-level keys in
  `~/.config/tartci/self-update.toml`. From 2026-11-10 m3 drained ten times for
  self-updates and once sat idle 25 minutes while gate jobs waited.
  `pool status` reports the host as `stepped aside, holding no update turn`.
  It exits 0 when a peer was also out of service, otherwise 3.
- **A capacity change waits a shorter heavy-queue bound (opt-in).** With
  `[self_update] capacity_max_defer_seconds` set in a host's profile (0, the
  default, is off; otherwise at least 1800, and a value below the soak is
  treated as off), a heavy queue holds a capacity-class update for that long
  past the commit's soak instead of 3 h. A host takes at most one such
  fast-path drain per `queue_heavy_max_defer_seconds` window (counted from
  its receipts); after that a capacity change waits the 3 h bound, so a
  stream of profile commits cannot keep it draining. A commit is capacity-class for a host
  when it changes that host's checked-in profile, the slot scheduler
  (`scripts/slot_priority.py`, `slot_demand.py`, `queue_scan.py`) or the lease
  admission code (`providers/common/vm-lease.lib.sh`, `scripts/leases.py`,
  `scripts/fair_share.py`), and otherwise only other profiles,
  `fleet/advertised-labels.json`, tests or docs (`scripts/deploy_class.py`).
  The provider runner (`runner.sh`) stays ordinary: nearly every runner change
  would qualify. The checked-in m3 and m5studio profiles set the bound to
  1800 (30 min past the soak); a host whose profile comes from a private
  fleet source sets it there. Before 2026-12-16 no profile did, so the fast
  path never fired: the
  merge-group lease class (#1934) and the m5 Vellum merge-group tier (#1932)
  waited the 3 h bound in the backlog they were merged to relieve. Only commits this update installs count
  (installed..target), the clock starts no earlier than the host's last turn,
  and a commit that also changes anything else waits the full bound. The class
  is read from the diff, not a commit trailer: a trailer is self-certified,
  sits on the PR's commits rather than main's merge commit, and cannot say
  which host a change is for. The soak, green checks, the one-host turn, the
  drain and the wait for in-flight jobs are unchanged, so the shorter bound
  only moves when a host gives up gate capacity, not whether it waits for
  running jobs. The receipt's `queue-light` step names the commit (`deploy
  class capacity`). On 2026-12-06 the Pulp slot reserve (#1536, m3 and
  m5studio) waited out the backlog it was merged to relieve while m1 took the
  turn on the 3 h bound and waited 54+ min for an in-flight Vellum proof.
  Which code classifies: on a sealed host the target's own orchestrator runs
  the gates (`handoff_target_orchestrator`), so the target's copy of
  `scripts/deploy_class.py` classifies the range and a commit can change how
  it is itself classified. The bound is read from the installed profile, so a
  commit cannot turn the fast path on for itself. On an unsealed host the
  installed generation classifies, from the update after the one that
  installs this. The scheduler scripts are not inert (the renderer and
  self-update import them); counting them is acceptable because the class
  only moves a drain earlier, and the soak, green checks, validate and
  install-with-rollback still gate them.
- **A peer declared away stops holding the turn while it is unreachable.**
  For a host that leaves the fleet on purpose (a travelling laptop with its
  pool off), declare it on every host that surveys it:
  `tartci fleet-macos self-update --peer-away m5 --reason "travelling"`, and
  `--peer-back m5` when it returns. The declaration lives in
  `~/.tartci/state/self-update/peers-away.json`
  (`{"m5": {"reason": "travelling", "since": "2026-11-28T15:00:00Z"}}`); a
  host whose CLI predates the flags honours the same file written by hand
  once it runs this code as its update orchestrator. A declared peer that
  cannot be read is left to the capacity floor like an off peer, and its
  unreadable streak is still recorded for other hosts. A declared peer that
  answers is read normally, and the run warns that the declaration is stale.
  A peer that is not declared, a missing or malformed file, or an entry
  without a `reason` keeps the fail-closed rule below. The automatic
  exclusion below needs a fresh read of the dark peer from every readable
  peer, so it cannot fire once a host is current and has stopped surveying
  (m1 on 2026-11-28 left m3 and m5studio stepped aside on m5 for hours).
- **A peer that stays unreachable stops holding the turn.** An unreadable
  peer counts as busy, because it may be mid-update. Each survey records the
  peers it could not read in `~/.tartci/state/self-update/peer-unreadable.json`
  (`since`, `reads`, `last`); any readable read, whether the peer is on, off,
  draining or updating, drops its row. A peer is excluded from turn-taking,
  and only from turn-taking, when all of these hold:
  - this host has read it unreadable at least 4 times in a row over at least
    3 h. That is `ACTIVE_MARKER_TTL`, the age at which a peer's own update
    marker already counts as stale, so a dark peer gets no more trust than a
    seen one. It also outlasts the longest legitimate update;
  - this host reads more than half the published fleet, counting itself. A
    host cut off from the rest excludes nobody, and neither half of an even
    split can proceed;
  - at least one peer is readable, and every readable peer's own record shows
    the same host unreadable at its last read, within the last hour on that
    peer's clock. One peer that can still reach it means it is alive.

  An excluded peer still serves nothing for the capacity floor, so a drain
  that would leave a required label unserved still refuses. At the
  post-announce re-read it is skipped only while it stays unreadable; if it
  answers, the normal protocol applies. Events: `peer_unreachable_excluded`
  once per episode, and `peer_unreachable_rejoined` on its first readable
  read. Doctor: `peer_unreachable` (dark, still holding the turn) and
  `peer_unreachable_excluded`. A host that flaps between readable and
  unreadable never qualifies and keeps blocking; `self_update_starved`
  reports after 4 h when gate jobs this host serves are queued (one hour past
  the 3 h exclusion, so one dark peer cannot raise issues on every other host
  before the queue heals), and after 6 h otherwise or when the demand read
  fails. Those bounds only cover a host deferred to a peer. Separately, every
  scheduled apply that finds the host more than 2.5 h behind main (its oldest
  undeployed commit's age past the soak) logs `self-update: STARVED: ... behind
  main` whatever held it (a step-aside, a host fault, the rate limit, a pause),
  writes `self_update_behind` once per episode and opens one issue, at most
  one per host per 6 h (`behind-alert.json`, `behind-alert-last.json`; the last measured age is kept in `behind-skew.json` for attempts that stop before measuring). The
  issue closes once the host is back inside 4 h. The behind-main age is also
  `self_update_deferred_hours` in the status summary. Past 24 h, status and
  the doctor show `self-update: DEFERRED ... past the 24 h alarm`, and the
  lead is paged once a day while it lasts (`lead_relay`,
  `self-update-deferred-lead-relay.json`; the relay command is
  `TARTCI_LEAD_RELAY_COMMAND`, else `[host] lead_relay_command` in the fleet
  profile, which the installers render into the self-update and fleet-macos
  plists; no committed profile sets it, so paging is off until a host does). The issue alone was not enough:
  m5studio's and m5's opened on 2026-12-07 and still read 2.8 h six days
  later. Status and the doctor also name a cause that keeps coming back:
  `self-update: RECURRING REFUSAL N of the last M attempts` when one refusal
  makes up at least 3 of the last 10 apply attempts. Designed waits (a heavy
  gate queue, yielding the turn to a peer) are left out of that count. They
  are bounded elsewhere, and the real fault hides between them (m5studio's
  `pool off` refusal of the Linux lane's `pool-off` phase came 7 times, never
  twice in a row). Demand is a queued
  self-hosted *job* whose labels a registration of
  this host serves, for a workflow it names, at most 12 h old
  (`scripts/gate_job_demand.py`); runs carry no labels, so a run-level read
  would count hosted-only runs and the 2026-08-19 zombie merge group. The
  starvation issue names the peer holding the turn and why, the queued jobs,
  the fix per cause and how to verify, and ends with a `tartci-incident`
  marker line whose `fixed_at` is written before the issue closes. If that
  PATCH or the close fails, the fix time waits in
  `~/.tartci/state/self-update/pending-fix.json` and the next run retries it;
  the issue is never closed with `fixed_at` still null. An issue GitHub
  reports gone (404 or 410) is dropped from the record and logged once as
  `self_update_issue_gone`; no retry could reach it. Recovery of
  the dark host itself is manual: it needs someone at the machine.
- **A change to the queue or peer gates cannot fix a wedge it caused.** Each
  host decides with its *installed* tartci, so a fix to the deciding code only
  takes effect after some host updates. If the queue itself is wedged, unwedge
  it once by hand: move the waiting ticket of a host that is wrongly ahead
  aside (it rejoins at the back on its next attempt), or update the first host
  manually. Delete the moved ticket after that host updates.
- **Capacity floor.** `--allow-last-serving-host` only when every last-serving
  label is either idle by design (the pulp-release classes) or **minted on
  demand by another host**, logged in the receipt. On an ephemeral JIT fleet a
  runner is registered only while it holds a job, so "no other host has a
  runner registered right now" is the idle norm, not a missing server. A label
  counts as served when another host publishes a registration carrying it (for
  the same repository) in main's `fleet/advertised-labels.json` and that host's
  `pool status --json`, read over SSH, proves it can mint: pool `on` and
  participating, `managed` and `fleet_ready`, no `problems`, every expected
  supervisor verified running, `serving.blocked` false, and installed supply
  `match`ing the published supply. Any field missing or unreadable (including
  an older peer tartci) does not count, and a `capacity_unknown` census still
  refuses.
- **Snapshot, update, verify.** Before draining, the running generation is
  snapshotted under `~/.tartci/state/self-update/rollback/<time>-<commit>/`:
  the installed profile, the approval pin and (sealed) a `ditto` copy of the
  live launcher. Then drain, wait up to 90 min for no mid-job lane, `pool off`,
  pin the new approval, install dry-run and `--apply` (retried), relay
  reconcile, `pool on` through the installed shim, verify (pool on and fleet
  ready, serving not blocked, executed commit == target, `launchd guard`
  present).
  The wait counts only tartci's own lanes. A lane is mid-job when its
  supervisor has a `tart run`, `tart clone`, `qemu-system` or `Runner.Worker`
  descendant, holds a VM lease from its own process tree, or has a fresh busy
  heartbeat. A manual VM, or a lease taken outside every lane's process tree,
  never blocks the drain. Each change in what it waits on is logged as
  `wait-idle: waiting on <lane: state, detail>`. If the 90 min bound passes,
  the attempt fails, the host goes back ON, and one issue opens:
  `[tartci] <host> self-update drain timed out after <N> min waiting on a lane`
  (`self_update_drain_timeout`). It names the lane and closes on the next
  drain that completes.
  If a plan repeats `wait-idle: still waiting` with an `UNKNOWN` heartbeat
  phase, pause scheduled attempts with `tartci fleet-macos self-update
  --pause "wait-idle investigation"`, send the active self-update agent
  `SIGTERM` (the documented abort path), inspect the receipt's
  `wait_idle_unknown_phase:<phase>` entry, then run `tartci pool on`. Unknown phases are bounded
  (20 minutes by default, configurable as `wait_idle_unknown_phase_seconds`),
  so they never hold the fleet indefinitely.
- **A failure never leaves the host off if `pool on` can work.** Every
  failure path ends with `pool on` (three attempts, 15/45/90 s apart). If it
  still refuses (for example a receipt it rejects after a macOS update), the
  running generation is reinstalled from its own commit and `pool on` is tried
  again. A reinstall needs the pool off, so a still-draining host is first
  waited idle and taken off; if it never goes idle it is **undrained** instead
  (`tartci pool undrain`: re-enables the owned agents drain disabled and
  reopens admission, installing and verifying nothing), which restores exactly
  the service it had. A terminated run (launchd SIGKILL pending) only tries
  `pool on`. The receipt and `last.json` record the real resulting pool state
  (`pool_state`); anything but on/undrained is `host_off` and is shown by
  `pool status`, `doctor fleet` and the watchdog. Reinstalling a target that
  failed verification (because the rollback also failed and it is what the
  host runs) is written as such in the receipt.
  `pool on` itself now waits up to 45 s for a just-kickstarted persistent
  Actions runner to reach `running` instead of failing on the first read.
  Self-update recovery passes `pool on --restore-receipt` when restoring the
  previous serving generation. That mode intentionally skips both
  network-profile convergence and the fresh relay proof; it reuses the
  previously receipted serving set so a transient relay failure cannot strand
  a recovered host out of service. A normal operator `pool on` still performs
  convergence and the relay proof.
- **macOS updates.** A macOS update replaces `/usr/bin/python3`, so the
  install receipt's interpreter hash stops matching. When the OS-managed
  interpreter changed (still root-owned, same path and mode) and the OS build
  differs from the one the receipt records (`support.os_build`; for older
  receipts, `/Library/Receipts/InstallHistory.plist` records a "macOS
  <version>" install of the running version after the receipt was written;
  SystemVersion.plist's mtime is the sealed image's build date, not the
  install date, so it cannot say), `pool status`
  reports `interpreter_changed_by_os_update` with its remedy instead of a
  bare `receipt_mismatch`, and `self-update` reinstalls the same generation
  at its next idle window even when current with main. Any other interpreter
  difference is still an unexplained mismatch and fails closed. Until the
  reinstall, `pool on` on that host still refuses.
- **Rollback.** A failure before anything new is installed (the installer
  rolls its own failure back) restores the pin and runs `pool on`. A failure
  **after** a successful install (relay, pool on, verify) rolls back: wait for
  idle, `pool off`, check out the previous commit, reinstall it from the
  snapshot profile (sealed: the snapshot bundle, with the previous pin), `pool
  on`, and **verify the previous generation**. The receipt says `rolled_back`
  ("rolled back to X and verified"); if the rollback itself fails, the host is
  put back on if possible and the receipt says `ROLLBACK FAILED` with what the
  host now runs. `pool on` is retried; a host it could not bring back is
  recorded as `HOST LEFT OFF`. SIGTERM (launchd stopping the agent) raises
  inside the run: the host is put back on, the marker cleared and the receipt
  finished (no full rollback in the stop window; the receipt names what runs).
- **Receipts, rate limit, halt.** One receipt per attempt under
  `attempts/`; `last.json` holds only real outcomes (succeeded, failed,
  rolled_back), so a refusal never hides a failure. One attempt per target per
  6 h. After 3 consecutive failed or rolled-back attempts for the same target
  automatic attempts stop until `self-update --clear-halt`. A new target gets
  its own attempt window. Refusal receipts older than 7 days are pruned.
- **Pausing scheduled updates.** `tartci fleet-macos self-update --pause
  "reason" --for 6h` pauses automatic attempts for up to 24 h. The default is
  6 h. Older pause records without `expires_at` expire 24 h after `paused_at`
  (or their legacy `at` field), and status shows the expired reason until the
  pause is resumed or cleared.
- **Recovering a halted host after a lane retirement.** A profile update that
  removes a managed lane records that removal in the new install receipt, so
  `pool on` can distinguish an intentional retirement from a stopped live lane.
  After this fix is deployed, clear the recorded halt with
  `tartci fleet-macos self-update --clear-halt`; the next self-update can then
  retry the host. To retire a lane, remove its `[[lane]]` or `[[linux_lane]]`
  block from the profile and install through the normal self-update path. Do
  not hand-delete a LaunchAgent or add an unrelated label: the installer
  computes the managed generation diff and bounds the receipt to managed plist
  families.
- **Applying a settings change now: `--reinstall-current`.** A change to
  `self-update.toml` (removing `[fleet_source]`, say) reaches the installed
  generation only with the next install, and on a current host self-update
  reports `nothing to do`, so the receipt keeps the old setting and `pool
  status` reads `fleet ready: NO` (`receipt_mismatch`).
  `tartci fleet-macos self-update --apply --reinstall-current` reinstalls the
  generation the host runs with the current settings, through the same drain,
  install, pool-on and verify path (and rollback) as any update; `--plan
  --reinstall-current` shows it first. The attempt rate does not hold an
  operator's reinstall back; the pause, halt, peer and capacity gates still
  apply. It takes no `--target` and is never `--scheduled`. It never installs a
  NEW private source: when `[fleet_source]` selects a commit other than the
  one the receipt records it refuses, since only the canary-gated update may
  move the source. It reinstalls on the installed source, or moves to the
  public profiles when `[fleet_source]` is removed.
- **Always visible.** `pool status`, `doctor fleet` (`self_update`) and the
  watchdog show the skew line, `STALE` after 24 h, a failed or rolled-back last
  attempt, and a halt.
- **A host left OFF is put back, and it is loud** (`scripts/host_off.py`).
  When `last.json` says a failed update left the host OFF and nobody has
  changed the pool since (the pool-state file is not newer than that record,
  or than the last recovery attempt), both the self-update run (before any
  update logic, so the same-target guard cannot block it) and the launchd
  watchdog (every 5 min, first thing in its pass) run `pool on` for the
  generation installed now, at most once per 5 min. Recovery installs nothing,
  so the one-attempt-per-target guard does not apply to it. While the host is
  unexpectedly OFF, `pool status` shows `problem: host_off_unexpected` with the
  cause and duration and the watchdog logs `WARN host-off` every pass. Past
  15 min, `~/.tartci/state/self-update/events.jsonl` gets one
  `host_off_unexpected` event per episode and a GitHub issue is opened on
  danielraffel/tartci through `ghapp`, run from the update checkout
  (`TARTCI_HOST_OFF_ISSUE=0` turns the issue off). Recovery logs
  `host_off_recovered` and closes the issue. m3 on 2026-09-29 was OFF from
  08:40Z to 17:16Z: two updates and their rollbacks could not `pool on`
  because the launch helper's volume probe timed out on a stalled Workshop
  volume, and the same-target guard then refused every scheduled run.
  When that `pool on` fails with "launcher bundle executable is invalid", or
  self-update says "installed commit unknown", the live launcher itself is
  broken and no automatic recovery can proceed: use
  `tartci fleet-macos self-update --restore-snapshot` (above, next to
  `pool repair-lock`).
- **Serving truth: is this host taking the gate work it serves?**
  (`scripts/serving_truth_alarm.py`). Every watchdog pass, each host judges
  only itself, never a peer: its own lane event logs
  (`~/.tartci/state/macos-fleet/*/events.jsonl`, read back 6 h from the end,
  not whole) against the queued self-hosted jobs its own registrations in
  `fleet/advertised-labels.json` serve (`scripts/gate_job_demand.py`: jobs,
  not runs, so hosted-only and zombie runs are not demand). Its host_id is
  `TARTCI_HOST_ID` or the installed profile's `host.id`; neither is a WARN,
  never a guess. Rules: a served job waited 20 min with no `job_assigned` here
  while a serving lane was free; a serving lane scan-blind 3 cycles while a
  served job waits; 3 admission errors in a row; one first error on 3 heads in
  30 min; a lane holding a job killed by a quarantining signal. Each
  (rule, host) is an episode with its own receipt under
  `state/serving-truth/` and, with `TARTCI_SERVING_TRUTH_ALARM=on` (default
  shadow: receipts and the rendered issue body only; `0` disables), its own
  issue: what happened, evidence, likely cause, the fix to run, whether it is
  safe to auto-apply, how to verify, and the tartci-incident marker. An episode
  is fixed only by evidence on that host after detection (`job_assigned`, or a
  successful terminal receipt for the failure rules); the marker's `fixed_at`
  is PATCHed in before the issue closes.
- **Disk pressure.** `pool status` prints a `disk:` line for the VM store
  volume (`host.tart_home`) and the home volume: `WARN` at 85% used. At 92%
  the VM store volume is a readiness problem (`disk_pressure`, fleet ready: NO),
  because a volume that full stalls I/O. The home volume only warns: what fills
  it (iCloud, caches, Chrome's code-sign clones) is outside what the fleet can
  act on.
- **Launch helper volume probe.** `pool on` proves the signed launcher can
  write the VM store (`--probe-store`: write, read back, remove one small file
  under `tart_home`). It runs at `ProcessType` Standard (a Background job's disk
  I/O is throttled behind the host's own I/O) with a 60 s deadline
  (`TARTCI_LAUNCH_HELPER_PROBE_TIMEOUT_SECS`, 10-300). A denial fails at once
  with an exit code; only a slow volume reaches the deadline, and the error
  says so.
- **Periodic agent** (`launchd/com.danielraffel.tartci.self-update.plist.template`,
  every 30 min, `--apply --scheduled` with a per-host stagger of at most 2 min,
  ExitTimeOut 120)
  is not installed by default: `scripts/install_self_update_agent.sh` prints
  the plan and the resolved peers, and `--install` loads it.

- **Interruptions.** The installer runs in its own process group, and its
  pgid and start time are recorded in `~/.tartci/state/self-update/installer.json`
  while it runs. launchd gives the agent 120 s (ExitTimeOut) after SIGTERM
  before SIGKILL, so a SIGTERM is deferred for at most 80 s while the
  installer finishes; after that the installer group gets TERM and 10 s for
  its restore trap, and recovery (re-pin to the live launcher, `pool on`,
  finished receipt) runs inside the window. The trap is not guaranteed to
  finish: an installer still running then is left recorded, and the next run
  refuses ("installer is still running (pgid N)") until it has exited. An
  install past 30 min gets TERM to its group and up to 120 s for its trap,
  and is never retried on top of itself.
- **Killed runs are recovered.** Every apply receipt is on disk from its
  first step with the run's pid and start time. The next run that finds a
  `running` receipt whose process is gone recovers it: re-pin to the live
  launcher, `pool on`, finish the receipt as `failed` ("interrupted"),
  write `last.json` (it counts toward the halt) and clear the stale
  `active.json`; it then stops, and the following run proceeds. A run killed
  before it announced changed nothing and is closed as refused. A receipt
  whose process is alive refuses the new run. `tartci fleet-macos self-update
  --verify` checks the running generation without changing anything; use it
  after any interrupted run.
- **Snapshots are verified up front.** On a sealed host the `ditto` copy of the
  live launcher must verify against the current approval pin before the drain
  (the copy rollback would reinstall), or the run refuses. The newest 5
  snapshots and 3 builds are kept.
- **Rolling back to a commit that predates self-update** (for example
  `ee28821`) leaves a host whose installed tartci has no `fleet-macos
  self-update`: the periodic agent then fails on every run (it fails closed;
  nothing is changed) and the host no longer updates itself. Recover by hand
  from a checkout of current main, with that checkout's own tartci: `./tartci
  fleet-macos self-update --plan`, then `--apply` (or the manual install
  procedure). After the fix that caused the rollback lands, the next scheduled
  run on a host that still has self-update picks it up normally.

#### Rolling out an urgent fix

A merged fix normally waits for a light gate queue on each host, up to
`queue_heavy_max_defer_seconds` (3 h), one host at a time. When a fix should
reach every host sooner (a fix for the backlog itself, a host refusing work,
a broken Tart), list it in `fleet/urgent-deploys.json` on main:

```json
{
  "schema": "tartci.urgent-deploys/v1",
  "entries": [
    {"commit": "545d43afea646f787fd5b5903805c40fca221a87", "pr": 1935,
     "reason": "VM disk floor refused every gate job on a host with a full boot disk",
     "expires": "2026-12-18T00:00:00Z"}
  ]
}
```

- **Naming the change.** `commit` is the full merge commit on main (`git
  rev-parse` it, never hand-type it). `pr` alone also works and is resolved to
  the first-parent commit whose subject is `Merge pull request #N from ...`;
  with both, they must agree. A Tart pin bump is `{"tart": "X.Y.Z", ...}`: it
  applies to the turn that upgrades Tart to that version from
  `fleet/tart.toml`. Listing the pin-bump commit itself also works for the turn
  that installs it.
- **Every entry needs `reason` and `expires`** (UTC, `YYYY-MM-DDTHH:MM:SSZ`, at
  most 7 days ahead). An expired, too-distant, malformed or unknown entry is
  ignored, and the receipt's `urgent-deploy` step says why.
- **It goes through review.** Open a PR that adds the entry; it lands like any
  other change. A commit trailer is not a signal: it is self-certified.
- **When it takes effect.** Each host reads the manifest from the target it is
  about to install, so the entry counts once the PR adding it has soaked and
  passed checks on main, and only on hosts whose installed tartci knows the
  manifest. The update that installs the listed commit then:
  - skips the heavy-queue wait: the host drains at its next pass;
  - takes the next update turn as soon as the host updating ahead of it
    finishes, instead of stepping aside for its queue. Turns stay one host at
    a time.
- **What it does not skip.** The target is still the newest soaked commit with
  green checks on main, so a listed commit that is still soaking or is red is
  not urgent. The drain still waits for in-flight jobs; validate, install and
  rollback on failure run as always. A host drains for an urgent deploy at
  most once per `queue_heavy_max_defer_seconds`; a second urgent change in
  that window waits the ordinary bound.
- **Watching it.** Each host that drains for an entry writes an
  `urgent_deploy` event (with the entry and its reason) to
  `~/.tartci/state/self-update/events.jsonl`, and the receipt's `queue-light`
  step says `urgent deploy`. `tartci fleet-macos self-update --plan` shows
  whether an entry matches without draining.
- **Clean up.** Remove entries once every host runs the fix; an entry for an
  installed commit is ignored, and expiry retires a forgotten one.

### Shipyard and pulp CLI freshness (`tartci fleet-macos tool-freshness`)

tartci's skew covers tartci only. The other tools every gate and agent session
on a host runs are measured the same way, so a merged improvement is seen to
arrive, and a host that did not get it is loud:

- **What is measured.** The installed version (`~/.local/bin/shipyard
  --version`, `~/.pulp/bin/pulp version`) against the newest plain `vX.Y.Z`
  release in the repository's public Atom feed (no REST quota). A behind tool
  is dated from the first release newer than it; an install older than every
  release in the feed is shown as `>=` that oldest entry, and the bound never
  moves later. `STALE` once behind for more than `stale_hours` (12).
- **Where it shows.** A line per tool in `tartci pool status` and `tartci
  fleet-macos config-verdicts`, a `tool_freshness_*` finding in `tartci doctor
  fleet` (stale is a problem, so doctor exits 1), and a rate-limited WARN in
  the launchd watchdog log. Never folded into `fleet ready`. `pool status` also
  prints fseventsd from the host-vitals sensor's published reading
  (`~/.local/state/pulp/host_vitals.json`), warning above 1024 MB; the remedy is
  `sudo killall fseventsd`, which nothing here runs.
- **When it refreshes.** Every watchdog pass, at most every 30 minutes, and
  on every 5-minute watchdog pass (an interval of 240 s, under the pass
  interval, so no pass is skipped) while a release is in motion on the host:
  a tool `waiting` for its apply age, the canary, a steward host or a steward
  verdict, a release not ready yet, or a steward verdict pending in
  `steward.json`. Each host then acts on its gate within one 5-minute pass
  instead of up to 30 minutes per hop. A hold, a
  spent attempt or a rejected release keeps the 30-minute interval;
  `tartci fleet-macos tool-freshness --refresh` measures now.
- **Cached lines carry an age limit.** Every status line read from a cached
  measurement is flagged once it is older than three of its refresher's
  intervals (`scripts/state_age.py`, `STALE_FACTOR = 3`): tartci skew and tool
  freshness against the watchdog's 30 minutes, fseventsd against the
  host-vitals sensor's 60 s. The line then reads `STALE (measured N ago, older
  than 3 x <interval>; is the <refresher> running?)`, the same text becomes the
  surface's problem (doctor `self_update_problem` / `tool_freshness_stale`, the
  watchdog WARN), and an unreadable time counts as stale. One missed run is
  ordinary; three in a row mean the refresher is not running, which is how m3's
  skew read "1 commits behind main" for two days while the watchdog's pass
  never ran.
- **Automatic apply.** Shipyard updates itself from here by default: once its
  newest release is 30 minutes old (on the canary host; the others wait for
  it, below), `shipyard runner fleet-update --to <tag>
  --host-class <this host> --apply --json`, the governed rollout that stages
  CLI, daemon, ghapp, token helper and close guard as one content-addressed
  generation, probes it, swaps atomically and rolls back on failure. Success
  needs the JSON `fleet_summary` verdict `verified` AND the re-read CLI and
  ghapp generation versions both equal to the release. The host class is
  `host_class` in the settings, else the installed fleet profile's `host.id`
  (studio, m1, m5); with neither, apply refuses. One attempt per release per
  6 hours. Never `shipyard update --refresh-daemon` here: it swaps only the
  CLI and daemon and leaves ghapp on its old generation (m3's ghapp stayed on
  0.217.0 under a 0.222.0 CLI).
  The pulp CLI is applied too: its own session-start update runs only from a
  checkout that carries the hook, and m1/m5 agents open primary checkouts
  thousands of commits behind that do not, which left both 27.8 h STALE. The
  watchdog fetches `tools/install/install.sh` at the release tag and runs it
  pinned (`PULP_VERSION`, into `~/.pulp/bin`, no PATH or SDK changes), refusing
  an installer that still excludes the WebGPU runtime; success is the re-read
  `pulp version` equal to the release. `~/.config/tartci/tool-freshness.toml`
  overrides per host:

      stale_hours = 12
      host_class = "studio"
      [tools.shipyard]
      auto_apply = false     # stop automatic Shipyard updates on this host
      held_since = "2026-11-08T12:00:00Z"   # the hold lasts hold_max_hours from here
      # hold_until = "2026-11-10T00:00:00Z" # or an explicit end; "never" = permanent

  Turning `auto_apply` off there for a tool that applies by default is a
  hold, and a hold expires: at `hold_until`, else `hold_max_hours` (168)
  after `held_since`. With neither key, the start is when tool-freshness first
  saw the hold (`~/.tartci/state/tool-freshness/holds.json`, taken once from
  the file's time, and the line says so), so `cp -p`/`rsync -a` or a touch
  never expires or renews a hold. An unreadable `hold_until` or `held_since`
  keeps the hold and is a doctor problem until fixed. While it holds, the
  tool's line reads `HELD: auto_apply = false in <file> until <time>` and the
  stale problem in `tartci doctor fleet` and the watchdog WARN names it. A
  Shipyard hold written on 2026-10-23 for a failed v0.345.0 canary never came
  off and kept m1, m3 and m5s off every Shipyard release for 16 days, with the
  doctor reporting only "behind".

- **One host goes first (canary gate).** Both automatic applies follow the
  rollout roles in `fleet/tool-rollout.json`, published into
  `fleet/advertised-labels.json` as `tool_rollout` (`canary`, `m5studio`: always on,
  and the Mac whose release script can install a Shipyard release at
  publication (its fleet stage covers only its own host class); the m5 laptop
  was the canary until 2026-11-18, and every host waited while it slept; `steward_hosts`, the hosts that run the merge
  steward, `studio`). Every host reads the same committed copy, so no two can
  name different canaries; the generator refuses a role that is not a
  published host and an empty `steward_hosts` (which would drop the steward
  stage fleet-wide), and `tool-freshness.toml` cannot set either. A missing or
  unreadable role list fails closed: no host applies. To move the canary,
  edit `fleet/tool-rollout.json`, regenerate the published file and merge.
  List the old canary in `former_canaries` there until every host runs a
  TartCI generation that names the new one: a former canary still applies
  first, so a host on the older generation, which waits for it, is never left
  waiting on a host that in turn waits for it. Readers wait only for
  `canary`. A former canary does not wait for the new one, so while it is
  listed, pausing the rollout means holding both. Remove the entry once `tartci fleet-macos self-update --plan`
  reports every host current.
  The canary applies a release at 30 minutes, as above. Every other host
  applies it only once the canary's `events.jsonl` shows a `tool_deployed` for
  the tool's CLI with `to` equal to the release and `verify` current or behind,
  nothing after the newest such deploy that failed it (`tool_apply_failed`
  for it, `tool_rolled_back` or `tool_steward_failed` for it, or a downgrade
  away from it), and a health signal: when the canary runs the merge steward
  (its deploy event carries `steward_host: true`), a `tool_steward_verified`
  for the release recorded after that deploy; otherwise `canary_soak_hours`
  on the canary's clock since the deploy: 0.5 for Shipyard, whose steward
  stage below is the real health check, and 2 for pulp. A deploy first recorded with
  another `verify` (the re-read right after the swap failed) is re-recorded
  (`rerecorded: true`) on the canary's next pass that measures it, so one
  failed read does not strand the fleet.
  For Shipyard there is a second stage: a host that is neither the canary nor
  a steward host also waits for every steward host to have deployed the
  release and recorded `tool_steward_verified` for it, whatever its deploy
  event says. With the defaults the order is m5s, then m3 (30 minutes after
  m5s's deploy), then m1 (after m3's clean tick), so a release that breaks the
  steward stops on m3. m5 follows m3 like m1 once it is no longer listed in
  `former_canaries`; while it is listed it applies first with m5s, and a
  former canary's deploy also clears the canary step for the hosts behind it
  (a new canary still on the older TartCI waits for m5 and for m3, so m3 must
  not wait for the new canary alone). Every host is on a Shipyard release
  within about 1 h 45 min of publication: the canary sees it on its next pass
  (up to 30 minutes, or at publication when the release script installed it
  there), soaks 30 minutes, m3 applies on its next 5-minute pass, the next
  complete steward tick judges it (10 to 15 minutes with the pass that reads
  it), and m1 then applies on its next pass. The drift alert below fires at
  3 h, counted from publication.
  To pause the whole rollout, hold the canary (`[tools.shipyard] auto_apply =
  false` in m5s's `tool-freshness.toml`, and in m5's while m5 is listed in
  `former_canaries`): every host waits behind it. A bad
  release that reached m3 is rolled back there automatically; to roll back a
  host by hand, run its `shipyard runner fleet-update --to <previous release>`. pulp does not wait for the steward hosts.
  Of the soaked releases a host applies the newest one every host it waits
  for cleared. Those hosts are read over fleet ssh (`ssh -n -o BatchMode=yes
  <target> tail events.jsonl`, once per pass each); the target is the host's
  published row in `fleet/advertised-labels.json`, else `tartci-<host_id>`. It
  fails closed: an unreadable host or an unsafe target waits, and a host that
  cannot name itself (no fleet profile `host.id` and no `host_class`) waits
  without reading anyone, since it cannot tell whether it is the canary or a
  steward host. None of them applies. The wait reads `waiting for canary m5studio: ...` (or `steward host
  studio`) on the tool's line, is appended to the stale problem once the tool
  goes STALE, and every waiting pass writes exactly one line to
  `~/.tartci/state/tool-freshness/canary-gate.log`. There is no urgent-release
  bypass (no such marker exists on Shipyard or pulp releases); to move a host
  now, run its `shipyard runner fleet-update` by hand. A canary or steward
  host that is held, retired or down stalls the automatic applies behind it,
  and says so on every host.

      # tool-freshness.toml (overrides every tool's own soak on this host)
      # canary_soak_hours = 2

- **The steward judges each Shipyard swap where it runs.** On a published
  steward host, or any host whose
  `~/Library/Logs/shipyard-steward-tick/summary.log` has a tick line from the
  last hour, a Shipyard deploy is recorded in
  `~/.tartci/state/tool-freshness/steward.json` with the time of the swap
  (taken after the apply returns, not at the start of the pass). Each later
  watchdog pass judges it by **complete** ticks only. Only the tick's own
  lines count (its `fleet` line and one line per `owner/repo`); the other
  writers that share summary.log (`fleet-deploy`, `drain-watch`,
  `loss-report`) stamp their own lines and are ignored, since they would
  otherwise pose as a later tick. A tick writes one line
  per repository over several minutes, so it counts once a later tick has
  started or every repository in
  `~/.local/share/shipyard-steward/fleet-repos.txt` has its final line (`rc=`,
  `ERROR`, `skipped=`); the list counts only if it has not changed since the
  tick started, since a repository removed mid-tick would otherwise complete
  the tick before its last line is written. A tick judges the release when it started after the
  swap and either ran it (`ver=`) or could not run the steward at all (only
  `ERROR rc=` lines, no pass). The baseline is the last tick known to have
  finished before the swap (the tick after it also started before the swap);
  the tick in flight at the swap is never the baseline, since its later
  repositories may have run the new binary under the old `ver=`. The steward
  ticks every 5 minutes, so the check lands within one or two watchdog
  intervals of the swap.
  - The first judging tick with no `ERROR` line whose every `invariants=`
    token is ok, or a `FAIL` the baseline tick already had in the same
    repository, writes `tool_steward_verified`. A repository added to the
    fleet with a standing failure therefore no longer holds every release on
    the steward host and the hosts behind it: on 2026-11-16 skia-builder and
    v8-builder joined with `required_never_ran` and m3 sat on 0.439.3, with
    m1 and m5s on 0.439.2, for nine hours. The comparison is per repository,
    so a standing failure in one repository does not excuse the same
    invariant newly failing in another. The baseline (the last tick finished
    before the swap, and whether the tick in flight could not run the steward)
    is stored with the deploy in `steward.json` at the swap. summary.log is
    read from a 512 KiB tail, and a verdict judged after the pre-swap ticks
    scrolled out would otherwise blame a standing failure on the release and
    roll it back. A record without one (written by an older checkout) still
    reads the baseline from the log.
  - The first one with a failing invariant the baseline did not have, or the
    second in a row in which the steward could not run at all (every
    repository wrote `ERROR` or a skip; one such tick is often a timeout or a
    rate-limit skip), fails it: an automatic apply is rolled back with
    `shipyard runner fleet-update --to <previous release>` (the same governed
    swap; the previous release is the older of the CLI and its ghapp
    generation, what really ran), recorded as `tool_apply_failed` (verdict
    `steward_invariants`) and `tool_rolled_back`, and that release is never
    retried on the host (`attempts.json` marks it rejected). Once recorded, the
    failure stands: later passes only retry the rollback, so a clean tick after
    the fact (or a truncated log) cannot verify it. A steward outage that
    predates the swap is not the release's fault: when the tick in flight at
    the swap had only `ERROR` lines too, ERROR-only ticks after it are
    inconclusive rather than a failure. Tool-freshness
    state is written after the rollback and after every tool, so a pass the
    watchdog kills at its 600 s limit keeps it. A rollback counts as landed
    only when fleet-update exits 0 with a `verified` verdict and the re-read
    version equals the previous release. A rollback whose download failed
    before installing anything (fleet-update exit 75, a GitHub outage) is
    retried on every pass and never counts toward giving up; any other
    failure is retried on the next two passes, then left as a `roll back by
    hand` problem.
  - `invariants=ERROR` (the tick could not read its own pass output) and a
    tick where only some repositories wrote `ERROR` are inconclusive: they
    neither verify nor fail, and the next complete tick decides.
  - A failure on a version installed by hand is recorded as
    `tool_steward_failed` and not rolled back. No conclusive tick after an
    hour is a problem, never a rollback: `is the steward tick running?` when
    no complete tick ran the release, `N complete steward ticks ... none
    conclusive` when ticks ran it but an `ERROR` token, a repository `ERROR`
    line, or an invariant newly failing in another repository kept each one
    from deciding. An invariant already failing before the swap never rolls
    back.
  - While a deploy waits for its verdict, a newer release waits too, so the
    verdict and its rollback target are never overwritten. A steward host
    that rolled back onto a release it had verified earlier still clears that
    release for the hosts behind it.

- **A fleet host must carry its maintenance agents.** `tartci doctor fleet`
  reports `host_agents_missing` (a problem) when a host with an installed
  fleet profile has no loaded `com.danielraffel.tartci.launchd-watchdog` or
  `com.danielraffel.tartci.self-update`. m5studio was brought up serving gate
  VMs with no watchdog, so its freshness was never measured and Shipyard sat
  on 0.224.2 behind 0.230.0.
- **The ghapp generation is measured too.** `readlink
  ~/.local/bin/ghapp.shipyard-generation` names the generation; that
  directory's `shipyard --version` is its release. The line reads `shipyard:
  0.222.0 (ghapp generation 0.217.0) behind ...`, and the older of the two
  decides behind and STALE. An unreadable generation is UNKNOWN, never
  current; a host with no generation link measures the CLI alone.
- **Deploy log.** `~/.tartci/state/tool-freshness/events.jsonl` gets one
  `tool_deployed` event (tool, `component` cli or auth_generation, from, to,
  `by` auto_apply, observed or steward_rollback, verify, and `steward_host`
  when a steward host recorded a check for it) whenever an installed version
  changes, whoever changed it, and a `tool_apply_failed` event when an
  automatic apply does not land or the steward fails it. The steward check
  adds `tool_steward_verified`, `tool_steward_failed` and `tool_rolled_back`.
  This file is what the canary gate reads.
- **A pulp release is installed only when it is complete, and waited for
  patiently until then.** The pulp repository's Atom feed lists a tag the
  moment auto-release pushes it, about an hour before the release build uploads
  its archives (v0.884.0: tag 12:25Z, darwin-arm64 archive 13:29Z, release
  13:32Z), so the 30-minute minimum age alone does not cover it. Before any
  install the watchdog checks every asset the install needs
  (`pulp-<platform>.tar.gz`, `SHA256SUMS`) at its release download URL (HEAD
  200; no REST quota). Until they are there, `pool status` reads
  `pulp v0.884.0 not ready yet (asset pulp-darwin-arm64.tar.gz missing),
  waiting`. That is not an attempt, not an alert and not a problem; it is
  re-checked on every refresh. Only a release still incomplete after
  `not_ready_alert_hours` (6) becomes a problem and logs one
  `tool_release_incomplete` event. The install then downloads the installer,
  `SHA256SUMS` and the archive, and installs only an archive whose sha256
  matches. Any download failure exits 75 before anything is installed and is
  handled the same way. The one-attempt-per-target guard (`apply_retry_hours`)
  covers only failures after the downloads succeeded (a checksum mismatch, the
  install, the verify). Attempt records whose text shows a download 404 (written
  before this change) no longer hold a host back. Optional backup:
  `[tools.pulp] local_archive_dir` holding `<tag>/pulp-<platform>.tar.gz` is
  used only while the release archive is not downloadable, and only if its
  sha256 matches the release's own `SHA256SUMS`.
- **The watchdog must actually run.** `tartci launchd heal` reconciles the
  relay network profile first, and that reconcile defers whenever any Tart VM
  is running. It used to return 6 before the watchdog, so a busy host with a
  network profile never ran its heal pass, skew refresh or config warnings (m3,
  for two days). A failed reconcile is now printed to the watchdog log and the
  pass runs anyway; the exit stays 6 to keep the signal.
- **Retired lanes no longer hold the reconcile.** A runner LaunchAgent kept on
  disk but disabled in launchd (m3's two legacy `tart-runner-macos-release*`
  agents) cannot be bootstrapped, yet the reconcile planned a full reload for
  it and so deferred forever behind the host's running VMs. A disabled,
  unloaded controller is now staged (`stage-disabled`: plist kept current,
  receipt `staged`, never loaded) without waiting for idle; a controller that
  is enabled, or disabled but still loaded, still reloads only when no VM runs.

#### Adding a machine

1. Add `profiles/<host>-macos-fleet.toml` with `[host] ssh = "<alias>"`, the
   SSH alias the other fleet hosts reach it by (for example `m3`). Without it
   the convention `tartci-<host_id>` is used, so each host needs that alias in
   `~/.ssh/config`.
2. Regenerate `fleet/advertised-labels.json` (CI rejects a stale copy) and
   merge. Every host's one-at-a-time check now includes the new machine; no
   per-host file is edited. `~/.config/tartci/self-update.toml [peers]` exists
   only to override a target.
3. On the new machine: install, then `tartci fleet-macos self-update --peers`
   to see every peer it will check and the target it resolves to.

### Runner agent age in the goldens (`tartci doctor runner-age`)

Every job VM is cloned from a golden that carries the GitHub Actions runner
agent at `~/actions-runner`. GitHub retires old runner versions; a retired
agent registers, prints `Runner version vX is deprecated and cannot receive
messages` and exits, so every clone of a golden that carries it fails the same
way. A Linux pool stopped for 13 days this way with nothing alerting.

- **What it reports.** Per golden on this host (`pulp-build-runner`,
  `pulp-linux-build`), the runner its VMs run and a verdict. `fail`: a runner
  log shows GitHub refusing that version (`Runner version vX is deprecated and
  cannot receive messages`). The watchdog pass remembers a refusal in
  `~/.tartci/state/golden-runner/<golden>.refused.json`, so the alert stays
  after the log ages out or the lane stops trying, and clears only when the
  version changes. `warn`: the version
  trails the latest `actions/runner` release by two minor versions or more.
  `ok` otherwise. `unknown`: the version has no record, the latest release
  could not be read, or the local Tart images could not be listed (then nothing
  is judged, because the host may not hold the golden).
- **One rule.** The lag verdict comes from `scripts/runner_version.py`, the rule
  the macOS pin check already uses, so the two cannot disagree about how far
  behind is too far. Refusals are read from every lane's recent runner logs,
  including the fleet lanes' directories under `state/macos-fleet/`. There is no
  date arithmetic: GitHub's actual retirement dates do not follow a fixed
  number of days after a release, and the refusal line is the direct signal.
- **Where the version comes from.** Nothing boots a golden to read it.
  For `pulp-build-runner` it is the supervisor's pin
  (`providers/tart-macos/runner.sh --print-runner-version`), because the macOS
  lane installs that pin into every VM and the golden's own copy never runs.
  For a Linux golden it is a record in
  `~/.tartci/state/golden-runner/<golden>.json`. `providers/tart-linux/provision.sh`
  installs the shared pinned release, verifies the Linux archive checksum, and
  attempts to record the version reported by the installed listener.
- **Where it shows.** `tartci doctor runner-age [--json]` (exit 1 on `fail`), a
  section in bare `tartci doctor`, and the tool-freshness refresh the launchd
  watchdog runs.
- **What alerts.** Only `fail`, a live refusal. It joins the tool-freshness
  problem, which reaches `tartci doctor fleet` as `tool_freshness_stale` and the
  watchdog WARN. `warn` and `unknown` are doctor output and never a problem: a
  lag warning would fire on every host whenever upstream ships two releases,
  its text would change with each release, and it depends on a release lookup
  that can be stale. The problem text names only the refused version.
- **Setting** in `~/.config/tartci/tool-freshness.toml`:

      [runner_age]
      goldens = ["pulp-build-runner", "pulp-linux-build"]

- **Runtime symptom.** The macOS supervisor backs off and records
  `runner_version_deprecated` when a listener says it is retired. The Linux
  supervisor also logs a named `runner_version_deprecated:` line for the same
  output, whatever the runner's exit status. A listener refusal counts before
  the listener takes a job. The golden checks can also report a runner below
  the lane's version floor before registration.
  `TARTCI_RUNNER_BREAKER_K` defaults to three consecutive observations for the
  same golden or golden-and-floor pair. At that threshold, the breaker records
  a `runner_version_deprecated` incident with the golden and observed version.
  It stops the affected boots until an operator resets it. Persistent
  writes require successful SSH verification against this boot's virtio host-key
  pin. Unauthenticated observations fail the attempt and log an incident without
  changing breaker state. Only isolated lanes can create a block because they
  pin the guest host key. A retirement block covers every lane using that
  golden. A floor block covers lanes with golden checks enabled for the same
  golden and minimum version.
  On a non-isolated lane without a matching block, a refusal fails the current
  attempt and the next poll may boot the same golden again. For an
  authenticated boot without a refusal, a log line with
  `Listening for Jobs` or `Running job:` clears that golden's streak.
  A missing or unreadable log leaves the streak unchanged.
  Linux keeps this breaker in `~/.tartci/state/linux-runner-breaker/breaker.json`,
  separate from the host-wide runner-connectivity breaker.
  The read-only lookup and the locked Linux admission check use the same
  strict decoder. A missing state file starts closed. An unreadable or
  malformed file holds the lane, as does a failed write during admission.
  `status` and every recording writer refuse malformed state (exit 2 or a
  raised error) and leave the file untouched. An unkeyed `check` reads it as
  closed and boots, but never writes it back. Only `pool undrain` replaces a
  malformed file with a closed state. Before taking inventory or resetting,
  run `runner_breaker.py validate`. It exits 0 for missing or valid state and
  2 if the file fails to read, decode, or render. On exit 2, copy
  `breaker.json` aside, then either repair it and rerun `validate`, or run
  `pool undrain` to start from a closed state.
- **Remedy, macOS.** Update the shared version and the platform archive
  checksums in `providers/common/actions-runner-pin.lib.sh`.
- **Remedy, Linux.** If the version in the shared pin itself is the retired one,
  first advance `TARTCI_ACTIONS_RUNNER_VERSION` and the archive checksums in
  `providers/common/actions-runner-pin.lib.sh`: rebuilding from the same pin
  reinstalls the retired runner, and `--smoke` cannot tell, because it never
  registers with GitHub. Refresh the golden named by `golden` in the lane's
  `[[linux_lane]]` profile. The fleet-handbook lane uses
  `fleet-handbook-linux-build`, a derivative of `pulp-linux-build:latest`
  with its own supervisor-only `authorized_keys` and SSH host keys.
  Choose an unused staging name and bake the base with
  `tartci prepare linux --name pulp-linux-build-staged`. The recipe verifies
  the pinned `actions-runner-linux-arm64` archive before installing it.
  Follow the [derivative rebuild steps](https://github.com/danielraffel/tartci/pull/1530)
  using that staged base and an unused derivative name. The `fleet-ci` checks
  require the supervisor's key only and the configured minimum runner version.
  Verify each replacement under its unused staging name while pool admission
  is open. Normal supervisors still use their configured names. For an
  isolated lane, keep the lane's isolation and minimum version settings:

      TARTCI_LINUX_GOLDEN="<the staged golden>" providers/tart-linux/runner.sh --smoke

  In the smoke output, find `TARTCI_GOLDEN_CHECK ok actions runner`.
  Compare the reported version with the refreshed pin. Proceed only when
  they match. The lane's minimum can still allow the retired version.

  For a non-isolated lane, including the default Linux lane, boot a disposable
  clone of the staged golden. Run `~/actions-runner/bin/Runner.Listener --version`
  inside the clone and compare the result with the refreshed pin. Stop the
  clone before cutover.

  Close host admission with `tartci pool drain`. Wait for every Linux lane
  that shares the breaker directory to finish cleanup, including lanes that
  use other images. A finishing attempt can still write a block. Run
  `tartci pool off` without force and wait for it to succeed. It waits for
  the managed supervisors to unload. Record and stop Linux LaunchAgents
  outside the pool's ownership and manually started supervisors that share
  the breaker directory. Wait for their cleanup. Keep admission closed through inventory
  and reset. Select the lane's Tart store for every raw Tart command in this
  cutover: export the `tart_home` the lane's profile sets (for the m5studio
  macOS fleet, the volume that holds its VMs), because raw Tart otherwise defaults to
  `~/.tart` and can miss the fleet golden or touch an unrelated image with the
  same name. Run `TART_HOME=<the lane's tart_home> tart list` and confirm the
  configured golden name is in that store before you rename anything. Use
  `tart rename` with that same `TART_HOME` exported to move
  the old images to unused backup names and give the staged images their
  configured names. Keep the backups through the cutover. Verify the
  replacement derivative is installed under the configured name before the
  raised `min_runner_version` reaches the lane (profile install or
  activation); the floor blocks the lane until then. Name the lane's
  configured golden in the record:

      python3 scripts/runner_age.py record --golden <the lane's golden> --version <version> --source operator
      tartci fleet-macos tool-freshness --refresh

  `~/actions-runner/bin/Runner.Listener --version` inside the golden prints the
  version. The record is per host, so repeat it on every host that holds the
  golden, including after a golden sync. Recording a version other than the
  refused one clears the `fail`, unless a log written after the record still
  shows a refusal; the refresh makes the watchdog's stored result catch up at
  once. Only after the refreshed golden is recorded, reset the Linux breaker from
  the TartCI checkout on each affected host. The breaker blocks per golden, so
  the reset releases every blocked golden on the host; check that each one was
  refreshed and verified first. Confirm the state file is valid, then list the
  blocked Linux goldens, both using the same state directory as the reset. Do
  not use `status` as the inventory unless `validate` exits 0. Each command sets
  `TARTCI_RUNNER_BREAKER=1`: with the breaker switched off (the supported
  `TARTCI_RUNNER_BREAKER=0`, or a profile's `runner_breaker = false`), `status`
  reports it disabled with no blocks and `undrain` clears nothing, though the
  recorded blocks stay in the file and hold the lane once it is switched on:

      TARTCI_RUNNER_BREAKER=1 TARTCI_RUNNER_BREAKER_DIR="${TARTCI_LINUX_RUNNER_BREAKER_DIR:-$HOME/.tartci/state/linux-runner-breaker}" python3 scripts/runner_breaker.py validate
      TARTCI_RUNNER_BREAKER=1 TARTCI_RUNNER_BREAKER_DIR="${TARTCI_LINUX_RUNNER_BREAKER_DIR:-$HOME/.tartci/state/linux-runner-breaker}" python3 scripts/runner_breaker.py status --json

  For each listed golden, including each version-floor entry, confirm that
  the staged replacement passed the verification above and is now installed
  under the configured name. Verify every listed golden passes before the host-wide reset.
  If any golden remains unverified, do not reset:

      TARTCI_RUNNER_BREAKER=1 TARTCI_RUNNER_BREAKER_DIR="${TARTCI_LINUX_RUNNER_BREAKER_DIR:-$HOME/.tartci/state/linux-runner-breaker}" python3 scripts/runner_breaker.py operator --action undrain

  Reopen pool admission with `tartci pool on` after the reset. Restore the
  independent lanes that were running before the drain through their own
  service manager or launcher.

### Keep agents off raw `launchctl` (`tartci launchd guard`)

The 2026-09-22 incident was a raw `launchctl kickstart` by an agent on a lane
supervisor: no tartci code was on that path, so no tartci refusal could fire.
The choke point is the agent harness's PreToolUse hook. `tartci launchd guard
--hook` reads the hook's JSON on stdin and exits 2 (blocking the tool call,
with the reason on stderr) when a shell command would run `launchctl`
`kickstart|bootout|unload|remove|kill|disable|stop` against a runner/lane
supervisor (`com.danielraffel.<repo>.tart-runner*` / `.qemu-runner*`, which
includes the fleet lanes `com.danielraffel.tartci.tart-runner-macos-fleet.*`)
or an `actions.runner.*` service. tartci's non-runner agents (launchd-watchdog,
reap, reclaim, the relay) are not lanes and pass. Here-document bodies are
data (a commit message or file that mentions `launchctl bootout` passes)
unless the heredoc feeds `bash|sh|zsh|dash|ksh` or `ssh`. It sees through `&&`, `;`, `|`, newlines, `bash|sh|zsh -c '…'`,
`eval`, `$(…)`, `env`/`sudo`/`nohup` prefixes, `launchctl asuser`, `ssh host
'…'`, `/bin/launchctl`, and `gui/<uid>/<label>`, `user/<uid>/<label>`, plist
paths or bare labels. A target it cannot resolve statically (a loop variable,
a glob, labels piped into `xargs`, `bootout gui/<uid>` of the whole domain)
is blocked too. Read-only verbs (`print`, `list`, `print-disabled`) and
  services outside those families pass silently. The explicit, auditable escape
  hatch is `TARTCI_ALLOW_RAW_LAUNCHCTL=1` written in the command itself
  (allowed with a warning). Malformed hook input exits 0 with a note so a broken
  hook never breaks the agent's shell.

The same Claude and Codex hook formats refuse broad process kills: bare-name
`pkill` or `killall` of `bash`, `sh`, `zsh`, `python`, `python3`, or `node`,
`-f` patterns naming shell snapshots, and `kill -9 -1`. These commands can
remove every agent shell and leave forking lane supervisors behind. Kill the
tree's top PID when a specific process must stop, or run `tartci launchd heal`.

`tartci hooks print` prints (never writes) the settings snippet for Claude
Code (`~/.claude/settings.json`, PreToolUse matcher `Bash`) and for Codex
(`.codex/hooks.json`), both pointing at `hooks/claude-pretooluse-launchctl.sh`,
a shim that resolves `tartci` relative to itself. Merge it by hand. Try a
command without a hook: `tartci launchd guard --command '<cmd>'; echo $?`.

### Emulation note

Pool jobs build whatever arch the **workflow** targets. The emulated **x86_64**
lane belongs on the **on-demand** side (`tartci up <os>`, see the cross-arch
manifest work), not as a pool-serving lane — a serving runner that "picks up
jobs" would misrepresent an emulated local build. GitHub-hosted x64 stays the
authoritative gate.

---

## Where the lanes stand

- **Linux:** done — green build + 99% ctest + 99.93% warm ccache, golden tagged.
- **Windows:** 24H2-ARM golden boots headless + auto-boots; toolchain installs;
  the published ARM64 and x64 Skia slices now support a GPU-linked build. A
  headless compile and scan prove the binary path; headed UTM plus a DAW is
  still required for UI/audio acceptance.
- **macOS:** the proven lane this toolkit generalizes from.
- **Pool serving:** `tartci serve macos|linux|windows` wired (ported from Pulp's
  proven `tools/ci` supervisors and the macOS tartci provider); LaunchAgent
  templates in `launchd/`.

## Host resource governance

A tartci host is shared: CI validation builds, agent builds, and VM runners all
land on the same Mac. tartci is the per-host **governor** that keeps them from
oversubscribing it (two hosts melted in July 2026 — one CPU-bound, one
memory-bound/OOM — before this existed). Three pieces tie together:

- **Weighted lease store** (`scripts/leases.py`) — every build and VM runner
  acquires a lease before it starts. Priority classes (`background` < `build` <
  `vm` < `runner` < `gate`) order contention, and a reserved gate-core headroom
  (`reserved_gate_cores`) keeps the required `macos` gate schedulable even when
  non-gate work fills the host. `tartci leases` inspects/acquires/releases it.
- **Required runner admission** — with `[leases] rank_vm_waiters = true`, a
  waiting `vm`-class runner lease is checked before a new `build`-class lease
  takes the same non-gate cores. A new build yields when the runner would fit
  once the running builds end and would not fit with this build, so builds
  that already hold the non-gate cap drain toward the runner instead of
  handing each freed core to the next build. Existing builds are never
  preempted, and a yielding build that asked for `--allow-floor` runs on a
  floor lease instead of waiting. m5studio enables this
  for its Linux fleet runner. The gate reserve remains unchanged. `tartci
  status` reports a runner that has waited at least ten minutes, including when
  builds hold the non-gate cap.
- **Memory as a second axis** — leases carry a memory weight (`--mem-mb`,
  capacity via `--capacity-mem-mb`); admission is `min(core-budget,
  memory-budget)`, so a build is refused when it would exhaust RAM even if cores
  are free. Legacy core-only records are estimated as `cores × per-job memory`
  so a mixed store never over-admits. The gate reserve applies on this axis too
  (`reserved_gate_mem_mb`, overridable with `--reserved-gate-mem-mb`): a
  non-gate lease is held to `capacity - reserve`, because a non-gate build that
  fits the non-gate *core* budget could otherwise consume the RAM the next gate
  VM needs and darken the required `macos` gate. The reserve is derived
  proportional to `reserved_gate_cores` and clamped so non-gate work always
  keeps at least one compile job's worth. A denial names which limit bound it
  (`memory_limit_class`: `non_gate` or `host`).
- **Disk as a third, per-volume axis** — macOS/Linux Tart clones reserve growth
  against `TART_HOME`; Windows overlays reserve against `TARTCI_WIN_WORK`.
  Device ID, not a spelling of the path, is the accounting key, so aliases on
  one volume contend while internal and external stores remain independent. The
  free-space check and reservation commit occur under the same `leases.lock`
  transaction as CPU/RAM admission. JSON status and denial records emit
  `free_bytes`, `reserved_bytes`, `requested_bytes`, and `required_bytes` for
  diagnosis.

- **Agent core floor (opt-in, default off)** — when the non-gate core budget
  is full, a build lease is denied and Pulp's `governed-build.sh` falls back to
  a leaseless `-j2`. Setting `agent_floor_cores` (and optionally
  `agent_floor_pool_cores`, default equal to it) in a fleet profile's `[host]`
  table lets a caller that passes `leases acquire --allow-floor` receive a
  *floor lease* instead: `min(requested, agent_floor_cores, pool remaining)`
  cores, marked `floor: true` and `qos: background`. Floor leases are excluded
  from every figure other admissions read (`used_cores`, `non_gate_used_cores`,
  and both memory totals), so gate, VM and ordinary build leases admit exactly
  as if they did not exist; they are reported as `floor_used_cores` /
  `floor_available_cores`. CPU is the only oversubscribed axis, arbitrated by
  background QoS (the caller must run the build under `taskpolicy -b`). Memory
  is not oversubscribed: a floor lease must still fit the non-gate memory limit
  counting every live lease, and the pool is clamped to the host's unleased
  memory (OS headroom + link/LTO reserve, e.g. 10 jobs on a dedicated builder).
  Gate and VM requests never take a floor. `TARTCI_AGENT_FLOOR_CORES` /
  `TARTCI_AGENT_FLOOR_POOL_CORES` override the profile for one shell; `tartci
  host-profile` exports the effective values.
- **One config surface: `tartci governor`** — every tuning knob lives in
  `~/.config/tartci/governor.toml` (flat `[governor]` table; override the path
  with `TARTCI_GOVERNOR_FILE`). `tartci governor show` prints each knob, its
  value and where it came from, plus the derived budget; `tartci governor set
  KEY=VALUE ...` edits the file (validated) and re-shows; `unset KEY` returns a
  key to its default; `explain` says what an interactive build, a background
  build, a class-less build and a gate VM would be granted right now; `fleet
  --hosts a,b` reads `show` from each host over SSH; `keys` lists every knob.
  Precedence per key: CLI flag > `TARTCI_GOV_<KEY>` env > governor.toml >
  legacy source (the role file; the fleet profile's `[host]
  agent_floor_cores`) > role default. Knobs: `role`, `human_reserved_cores`
  (headroom), `gate_guarantee_cores` (static gate reserve S),
  `gate_prompt_reserve_cores` (P), `interactive_share_cores`,
  `background_share_cores`, `interactive_min_cores`, `interactive_wait_secs`,
  `agent_floor_cores`, `agent_floor_pool_cores`, `agent_floor_clamp`,
  `dynamic_lending`,
  `fleet_hosts`.
- **Build classes** — `leases acquire --class interactive|background`.
  *Interactive* (someone is waiting: `pulp build`, a release build) runs at
  normal QoS, may take a partial lease (`--min-cores`), may wait locally for one
  (`--wait-secs`, retried every 2 s, no remote calls) and is never given a
  background-QoS floor lease. *Background* (Shipyard-local PR validations,
  opportunistic work) is capped at `background_share_cores` in total (defaults:
  dedicated builder half of N, laptop 4, light 2), never borrows, and keeps the
  role QoS and the agent floor. A lease without `--class` follows the exact
  pre-class rule. `host-profile` exports `TARTCI_GOVERNOR_SCHEMA=1` so a caller
  can tell the store accepts `--class`.
- **Floor clamp** (`agent_floor_clamp`, default true). `leased-build` runs a
  floor or check lease at utility QoS and nice 10, so it yields to gate VMs.
  That also throttles its disk reads: on m5studio a self-test of about 5 s took
  14 to 149 s in 12 of 27 clamped runs. `tartci governor set
  agent_floor_clamp=false` runs such leases at nice 19 without the QoS, from the
  next lease on; `agent_floor_clamp=true` puts it back. Watch the gate VMs' job times
  while it is off. Callers that apply the lease's `qos` themselves, such as
  Pulp's `governed-build.sh`, are not affected.
- **Check class** — `leases acquire --class check` is for git and Python checks
  (fast gates, provenance verify, observatory reconcile), which used to queue
  behind compiles for 1 to 2.5 h on a busy m5studio. Whatever `--cores` asks,
  it is granted 1 core from a pool of its own (2 cores per host) whenever that
  pool has room, however many compiles hold or wait for cores. Like a floor
  lease its core is charged to no other admission and it runs at
  `agent_floor_qos` (the result says `"floor": true`); it never counts against
  the build floor pool, so compiles cannot fill it. Its memory is charged, at
  grant and to every later admission. A full pool falls back to an ordinary
  background lease, and so does a request with `--min-cores` above 1, since a
  1-core grant would break that promise.
- **Dynamic gate lending (opt-in per host, default off)** — with
  `dynamic_lending = true`, an interactive lease may grow non-gate use past the
  guaranteed budget N = T - S, up to `max(N, T - G - P)` where G is the cores
  gate leases hold and P is the prompt reserve kept free for the next gate job
  (`auto`: one gate VM on a host whose fleet profile declares a gate lane — the
  size of the last gate lease admitted here, recorded in `gate_hint.json` — else
  0; a live gate-priority VM waiter raises it to the waiting cores). Non-gate
  use above N is **lent**: gate admission does not count it, so a gate lease is
  never admitted less often than without lending. When a gate grant overlaps
  lent cores, the store marks the newest borrowers `preempted` and moves their
  whole process tree to background QoS (`taskpolicy -b -p`); nothing is killed,
  and new non-gate admissions are already denied. The next acquire, release or
  heartbeat after the overlap clears moves them back (`taskpolicy -B -p`).
  `TARTCI_QOS_ACTION_LOG=<file>` records those calls instead of making them.
  Status reports `gate_used_cores`, `lent_cores`, `interactive_used_cores`,
  `background_used_cores` and `preempted_lease_ids`. Memory is not lent: the
  static gate memory reserve is unchanged. Turning lending off does not strand a
  live borrower; it stays preemptible until it ends.
- **Ranked VM lease waiters (opt-in, default off; m5 canary)** — `[leases]
  rank_vm_waiters = true` in a fleet profile lets a VM lane register as a
  waiter (`leases wait` / `leases withdraw`) and defers a VM `acquire` or
  `resize` (`reason=deferred_to_waiter`, rc 75) while a strictly
  higher-priority live waiter that fits now would not fit after it. Ties stay
  first-come, a waiter that cannot fit blocks nobody, and non-VM (agent build)
  leases are never ranked themselves; they still defer behind a live VM waiter
  that would not fit after them, and status reports a long VM wait as held by
  builds only when non-floor build leases fill the non-gate cap. Waiters live in `waiters.json` beside
  `leases.json` and expire after `waiter_fresh_secs` (default 90) without a
  refresh or when their owner process exits. Full rules and the canary proxy:
  `docs/assignment-v2-rollout.md`, "Ranked VM lease waiters".
- **VM slot lending (opt-in, default off; m5 canary)** — `[leases]
  vm_slot_lending = true` lets the non-gate macOS VM lease that takes the
  host's LAST guest slot (a second Vellum VM beside the first) be admitted
  against the host totals T instead of the non-gate budgets N = T - S, on the
  core and memory axes. While non-gate guests hold every one of the
  `macos_vm_cap` slots no gate guest can start, so no gate VM can use the gate
  reserve S. Everything else is unchanged: a non-gate guest that leaves a slot
  open is held to N, so a gate guest of any size (Pulp 4, forge 6 on m5) finds
  what the static model guarantees; agent builds stay within N; T binds every
  lease. Only `tart-macos-vm` leases hold slots (Linux and Windows VMs do not;
  parked warm VMs do), and any live gate-priority lease (a gate guest, or a gate
  build that holds S without a slot) turns lending off. The one cost: a
  gate-priority lease that holds no slot and ARRIVES while lending is open
  finds only T minus the lent guests, so enable it only on a host that runs no
  gate-priority builds or Linux VMs (m5). A lent lease carries
  `vm_slot_lending: true`, and its cores are not counted as preemptible `lent`
  cores. `--vm-slot-lending on|off` and `TARTCI_VM_SLOT_LENDING=0|1` override
  the profile; `lease_fit.py` answers with the same rule and reports
  `max_concurrent` = the slot cap when cap x VM fits T. Why: Vellum's queue is
  the fleet's longest (96 job-hours queued on 2026-11-09) and each host runs one
  Vellum supervisor whose VM fills N, so a host with a free slot and an idle
  Pulp queue could not start a second Vellum job (10.9 slot-hours/day idle
  while queued, fleet-wide). The canary profile pairs the key with
  `supervisors = 2` on the vellum-gate lane and `last_slot_yield` on it: when
  a supervisor's boot would take the host's LAST guest slot (running guests or
  live slot reservations already hold cap - 1, whoever owns them), it runs the
  fail-closed priority probe against Pulp's `Build and Test` queue and does not
  boot while any Pulp gate job is queued unassigned anywhere in the fleet; a
  claim that filled the last slot without that probe (two supervisors counting
  at once) probes after the claim and releases the slot on demand
  (`last_slot_yield_after_claim`). With two slots free it boots as before.
  With `fair_share_after_secs` on, a starved supervisor skips the probe and
  does not yield (`fair_share_yield_lifted`; see "Fair share between
  repositories" below).
  `last_slot_yield.merge_group_labels` (optional, a subset of `labels`)
  narrows the probe while the supervisor's selected class is a merge group
  (a tier label ending in `-merge-group`, or a class whose scan's slot-demand
  detail counts a `merge_group` job, such as a class label that serves both
  events): it then yields only to the Pulp
  jobs those labels serve. m5studio sets it to Pulp's merge-group labels, so
  a Vellum merge group still leaves the last slot to a Pulp merge group but
  not to a Pulp PR head. Without it the two yields cancelled out:
  pulp-gate slot 2 held its PR head back for the Vellum merge group
  (`yield_pr_head_to`), the Vellum lane yielded to that same PR head, and
  pulp-gate slot 1 took the slot for it. The narrower set scans under its own
  lane id and state file (`-priority-merge-group`), and `yielded_to_priority`
  records the selected `labels=`, so a merge-group yield is measurable.
  `last_slot_yield.release_labels` (optional) is the same for a selected
  release class (a tier label ending in `-release`), scanned under
  `-priority-release`. It need not be a subset of `labels`, and may not name a
  `*-pr-head` label. m5 and m5studio set it to Pulp's merge-group labels, so a
  Vellum release tag leaves the last slot to a Pulp merge group but not to a
  Pulp PR head. It changes only this yield: slot priority still ranks a
  Vellum release tag behind a Pulp PR head that has waited past
  `slot_priority_promote_after_secs`, and on a host without
  `slot_priority_release_first` a tagged Pulp release and a Vellum one go by
  age.
  (`rank_vm_waiters` cannot do this: a lane registers its lease waiter only
  after it holds a slot reservation.) Limits, by design: a Pulp job queued in
  the minute between the probe and the lease, or after both slots hold Vellum,
  waits for a Vellum job to end; forge-gate and spectr-gate demand is not
  probed (almost none on m5). The yield also applies beside a Pulp guest, so
  the last slot goes to Pulp first whenever Pulp work is queued; under a
  steady Pulp backlog m5's Vellum throughput can fall below the
  one-supervisor baseline, so the Vellum queue wait on m5 is a canary
  guardrail. The key cannot be combined with `warm_vm`. Watch: `vm_slot_lending` leases per day, Vellum queue wait p50,
  and Pulp `macos` queue wait on the canary host.
- **Slot priority (opt-in, default off)** — `[leases] slot_priority =
  "shadow"` or `"on"` ranks the lanes on a host that want the next FREE macOS
  VM slot: merge_group jobs of any repo, then other events, then pull_request;
  longest wait first within a class (the older of the job's `created_at` and
  the lane's continuous `waiting_since`); a lower-class job queued
  `slot_priority_promote_after_secs` (default 2700) ranks as merge-group. With
  `slot_priority_release_first = true` (m5studio canary only) a lane about to
  serve a queued `pulp-release-tagged` job ranks ahead of all of them. Only
  intents whose VM lease would be admitted now count, and nothing running is
  touched. Shadow logs `slot_priority_shadow` ("would have given slot to ...")
  and still claims first-come; on logs `slot_priority_deferred` and skips the
  claim for one poll, at most `TARTCI_SLOT_PRIORITY_MAX_DEFER_SECS` (default
  300) in a row. Intents live in `slot-intents.json` beside `leases.json`
  (`scripts/slot_priority.py status`). A lane waiting for cores scans when the
  wait begins and every `TARTCI_SLOT_PRIORITY_WAIT_SCAN_SECS` (default 180) and
  keeps its intent (`slot_priority_wait_scan`); a lane that selected a short job
  ahead of a waiting merge-group job is ranked as the merge-group job
  (`slot_rank_carried`). Full rules and limits:
  `docs/assignment-v2-rollout.md`, "Slot priority".
- **PR-head yield to another repository's merge group (per lane slot,
  opt-in)**: `[[lane]] yield_pr_head_to = [{ repo = "OWNER/REPO", class =
  "merge_group", tier = "<PR-head tier label>", slots = [N] }]`. Before the
  named slots start a VM for that tier, `scripts/pr_head_yield.py` reads the
  slot-demand detail files the named repository's lanes on this host wrote
  (`~/.tartci/state/macos-fleet/<lane>[-slotN]/*.slot-demand.*.json`, at most
  `TARTCI_PR_HEAD_YIELD_MAX_AGE_SECS` old, default 600) and this lane's own. It
  waits a poll (`pr_head_yield_to_merge_group repo=... demand=N`, once per
  stretch; `demand_waiting reason=pr_head_yield` per poll;
  `pr_head_yield_ended` when it claims again) only while the other repository
  shows queued merge_group demand and this lane's own files show no
  merge_group demand and no demand in a tier whose label names a release.
  Merge-group and release claims are never held, and no GitHub call is made.
  No fresh file for the other repository is unknown, and unknown claims as
  before. The other repository's demand is only as fresh as its own scans: a
  lane held by its lease budget or running a VM does not scan, and a tier lane
  stops at its first tier with demand. Needs `[leases] slot_priority` on or
  shadow, which is when scans write detail. Rollback: delete the key and
  re-render.
- **PR-class yield to a queued merge group (per lane, opt-in)**:
  `[[lane]] pr_class_yield_to_merge_group = true`, optionally
  `merge_group_grace_secs = N` (30 to 600, default 120), on a `[[lane.tier]]`
  lane with one `*-merge-group` tier and at least one tier after it (the PR
  class). Before the lane starts a PR-class VM into a free slot it makes one
  fresh `gh api` read (`TARTCI_GH_CLI`, no cache) of the repository's queued
  `merge_group` runs of the merge-group tier's workflows. If one is queued it
  yields and holds the slot for the grace period with a placeholder reservation
  (`resv.yield.<repo>` in the reservation directory) that every lane's slot
  claim counts; the placeholder carries a backdated stamp, so it stops counting
  at the end of the grace period on its own. The hold ends early when the run is
  no longer queued (the next PR-class poll's read sees it claimed on any host)
  or when the repository's merge-group tier is claimed on this host. A run id
  holds at most once per host (`~/.tartci/state/pr-class-yield/<repo>.json`),
  so a run that is never claimed cannot starve PR work. Any read error,
  timeout or rate limit claims as before. Events: `pr_class_yield` (repo, host,
  run_id, job_ids, grace), `pr_class_yield_served`, `pr_class_yield_expired`,
  and `demand_waiting reason=pr_class_yield` per held poll. Cost: about one
  call per PR-class claim attempt that finds a free slot, up to grace/poll more
  while a hold is active, and one for job ids when a hold starts. The count
  includes polls that find a free slot and do not serve (admission deferred,
  job claim contended): worst case one uncached read per poll, 180 an hour per
  supervisor, on the shared ghapp App budget. Every read attempt logs a
  `pr_class_yield_read` event (`reads=N`, `outcome`); sum `reads` per hour
  across hosts, and disable if it exceeds about 300 an hour fleet-wide. One hold covers every run queued
  when it starts. A yield also asks the lane's next selection to scan uncached
  and read the held run first (the `refresh_after_serve` path), so the lane
  needs `forced_discoveries_per_hour` (validator-enforced) and
  `min_queued_age_seconds = 0` (m1's Vellum lane has 600 and is refused). The
  placeholder's lifetime encodes the writer's `TARTCI_MACOS_RESV_TTL`: a lane
  with a larger value counts it for the difference, a smaller one never counts
  it, so leave the TTL at its 7200 default. Failed reads log a throttled
  `pr_class_yield_read_error`. Set it on every lane of the repository that
  should honor it. Details:
  `docs/assignment-v2-rollout.md`, "PR-class yield to a queued merge group".
- **Short job first (per lane; needs slot priority)**: `[[lane]] short_jobs =
  [{ workflow = "...", job = "..." }]` names a lane's short jobs (today only
  Vellum's `sterile-consumer`, about 1.5 min); the lane's queue scan counts
  them per event class in its slot-demand detail file, with no extra GitHub
  call. With `short_job_first = "on"` a lane whose scan saw one queued ranks
  ahead of the other lanes of its own effective class for the next free slot;
  the class order (release, merge group, other, pull request) is unchanged.
  Starvation bound: a waiting lane is passed over at most `[leases]
  short_job_first_max_passes` times (default 1), and not at all once it was
  first passed `short_job_first_max_pass_secs` ago (default 600); after that
  its class ranks by age alone until that lane stops waiting.
  `TARTCI_SLOT_PRIORITY_MAX_DEFER_SECS` (300) still caps any one defer streak.
  The switch defaults to `"shadow"` for a lane that names short jobs: order is
  unchanged and the short lane logs `short_job_first_shadow`
  ("would-boot-short-first") when the rule would have given it a slot; `on`
  logs `short_job_first_granted`. Both name the short job's id and run id.
  GitHub, not tartci, picks which matching job the booted runner takes, so a
  boost can serve a long job that shares the short job's label: the lane's
  next boot after either event logs `short_job_first_outcome` with the job the
  VM ran and `served_short=yes|no|no_job|unknown`. Keep the vellum-gate lanes
  in shadow until sterile-consumer's own first tier (`vellum-sterile-consumer`,
  requested once Vellum sets `VELLUM_LOCAL_MACOS_STERILE_RUNS_ON_JSON`) has been
  measured live: a runner booted for that class can only take the journey, and
  the tier order already serves it first.
  Rollback: set `short_job_first = "off"` (or delete the line to return to
  shadow), re-render, restart the lanes at an idle boundary.
- **Fair share between repositories (opt-in, default off)**: `[leases]
  fair_share_after_secs = N` (300-14400). A VM lane with work it could not
  place for N seconds is admitted at gate priority while another repository
  uses or waits for a VM on the host, and other repositories' lanes yield it
  the next VM: lease_fit answers `yield` (exit 5, `fair_share_yield`) and
  acquire defers (`deferred_to_waiter`). Order within one repository is
  unchanged. A promoted lease carries `fair_share_promoted_from`; the lane logs
  `fair_share_granted`. Full rules and limits: `docs/assignment-v2-rollout.md`,
  "Fair share between repositories".
  A lane never yields while its own queue holds the queue head: a merge_group
  job, or one of its `short_jobs` of any class, read from its slot-demand
  detail files (a lane with no fresh file scans once before yielding,
  `fair_share_hold_probe`). It keeps the turn at lease_fit and at acquire and
  logs `fair_share_yield_skipped reason=merge_group_demand|short_job_demand`;
  pull-request demand yields as before. Release ranking and slot priority are
  unchanged. Rollback: `[leases] fair_share_hold_queue_head = false` (or
  `TARTCI_FAIR_SHARE_HOLD_QUEUE_HEAD=0`), re-render.
  A lane yields only to a waiter its own acquire would admit: the waiter is
  ranked at the priority acquire would give it (gate only while promoted),
  against the same budget, so a starved lane held to the non-gate budget
  makes nobody yield. A yield must also be claimed: the first yield stamps
  the waiter (`fair_share_yield_since` in waiters.json), and if it still has
  no VM `fair_share_claim_secs` later (default 300, 60-3600, 0 off;
  `TARTCI_FAIR_SHARE_CLAIM_SECS`) other lanes stop yielding to it for one
  more window, then it may hold a yield again. A grant withdraws the waiter
  and its stamp.

- **A VM lease's memory is the guest's memory** — for a Tart lane, the figure
  charged on the memory axis is the figure the clone is booted with
  (`tart set --cpu C --memory M`). A clone otherwise inherits its golden's baked
  memory, so the charge and the boot size would agree only by coincidence, and
  Pulp's guest-side build governor derives its job count from the memory the
  guest can actually see. The size is derived after the non-gate core clamp, so
  a clamped lane is charged for the cores it receives; an explicit
  `TARTCI_<PROVIDER>_VM_MEM_MB` override is used verbatim instead.
  `TARTCI_VM_LEASE_MIN_MEM_MB` / `TARTCI_VM_LEASE_MAX_MEM_MB` bound the
  derivation. Raise the ceiling only against a fresh measurement of
  per-Virtualization-process RSS against configured guest memory: that ratio
  runs above 1, so concurrent guests cost more host RAM than they are
  configured for.

  Managed macOS fleet lanes also set one host-level
  `TARTCI_DISK_DENIAL_RECEIPT_DIR` and their configured stable
  `TARTCI_RECEIPT_HOST_ID` (`m1`, `studio`, or `m5`). After every lease attempt,
  TartCI atomically overwrites one receipt named for the exact stable runner
  identity. A denied receipt distinguishes
  `disk_capacity_insufficient`, `disk_probe_failed`, and
  `disk_floor_misconfigured` and
  carries one authoritative frame of `free_bytes`, `reserved_bytes`,
  `requested_growth_bytes`, `floor_bytes`, `required_bytes`,
  `available_after_reservations_bytes`, and
  `required_after_reservations_bytes`, plus probe path and device identity.
  `available_after_reservations_bytes` is clamped at zero when reservations
  exceed current free bytes; `required_after_reservations_bytes` is
  `floor_bytes + requested_growth_bytes`, while `required_bytes` is
  `floor_bytes + reserved_bytes + requested_growth_bytes`.
  A later success or non-disk denial overwrites it as `resolved`; observers must never
  infer disk pressure from exit 75, which is shared by several admission and
  supervisor outcomes. Receipt publication is best-effort telemetry only: a
  write or decode failure cannot change the lease decision or its exit status.
  Observer input is capped at 1 MiB and publication has a two-second wall-clock
  deadline; atomic replacement leaves either the preceding complete receipt or
  the new complete receipt if that deadline fires.
  TartCI does not delete user work in response to this receipt.

  A denial is a symptom, and nothing in the lease path fixes its cause. The
  `com.danielraffel.tartci.reclaim` LaunchAgent
  (`launchd/com.danielraffel.tartci.reclaim.plist.template`) is what keeps a
  host from reaching the denial at all: hourly, it removes regenerable build
  directories that are idle past an age gate, and exits non-zero when the host
  is still below `TARTCI_RECLAIM_FAIL_BELOW_GB` afterwards so a full disk
  surfaces as a failing agent rather than only as refused leases. That floor is
  judged on the volume lease admission probes, the one holding the Tart store
  (`TARTCI_RECLAIM_LEASE_PATH`, else `TART_HOME`, else the fleet profile's
  `[host].tart_home`); a scanned volume elsewhere (m3's boot-disk `~/Code`,
  mostly personal data) is reported and noted when low but cannot fail the
  pass. With no Tart store declared, every scanned volume is judged. Preview a host
  with `tartci reclaim` (dry run) before installing it; see
  `launchd/README.md`. Ask `tartci status` whether this host actually has that
  agent, whether launchd holds it, and how much room is left on each volume it
  scans: a host that never got the agent looks exactly like a host whose passes
  are all finding nothing, and that is how m3 ran a stale generation while m1
  and m5 carried no reap agent at all. This does not contradict the line above: the reclaimer
  deletes generated build output that carries no source marker, never a
  checkout.

  Pulp worktrees need Pulp's knowledge to be reclaimed, not an age gate: on m3
  on 2026-09-27 the pass above ran under pressure and reclaimed 0 bytes while
  1,330 GB sat in 40 merged worktrees' build dirs, and one 2-day-old 40 GB
  build-cov alone exceeded the 21 GiB left (a gate VM lease needs about 49).
  A host opts in with a fleet-profile table, off unless present:

      [reclaim]
      pulp_worktree_builds = true
      repo = "/Volumes/<data-volume>/Code/pulp"
      worktrees_root = "/Volumes/<data-volume>/Code/agent-worktrees"
      pressure_free_gb = 200          # optional
      worktree_build_idle_hours = 2   # optional, 2..24

  Each pass then materializes a sparse origin/main worktree of `repo`
  (tools/scripts + tools/ci) under `~/.tartci/state/reclaim/pulp-reapers` and
  runs Pulp's `clean_build_cov.sh --yes` every pass and
  `clean_worktree_builds.sh --yes` while the `worktrees_root` volume is under
  pressure, both with `PULP_WORKTREES_ROOT=worktrees_root`.
  By default the pressure trigger is below 200 GiB free (the profile's
  `pressure_free_gb` overrides it), or 90% used in the installed launchd agent;
  manual runs leave the percentage trigger off unless
  `TARTCI_RECLAIM_PRESSURE_USED_PERCENT` or `--pressure-used-percent` sets it. This
  catches a large volume with hundreds of GiB free while retaining the 200 GiB floor for smaller
  volumes. The same test disk_reclaim applies to its own build dirs: below
  `pressure_free_gb` free, or at least
  `TARTCI_RECLAIM_PRESSURE_USED_PERCENT` used, so a multi-TiB volume at 92%
  with ~290 GiB free still counts. The skip reason in the receipt names both
  measures. Their own
  gates (merged and proven, idle, no process using it, lineage not `active`,
  a fresh path check) are the safety; tartci adds and relaxes none.

  Finished git checkouts that agents left in `/private/tmp` are a separate
  opt-in (`scripts/tmp_checkouts.py`), because nothing else ever looks there:
  m5 held 432 on 2026-09-27. With `tmp_checkouts = true` (and optionally
  `tmp_checkout_idle_hours`, 24..720, default 48) in the same `[reclaim]`
  table, each pass removes a checkout directly under `/private/tmp` only when
  no process has its cwd inside it and no live build names it, it has been
  idle for the window, `git status --porcelain` is empty, HEAD (and, for a
  plain clone, every branch) is on a remote-tracking ref, and a clone has no
  stash. Worktrees go through `git worktree remove` without `--force`, so
  git's own refusals (submodules, locks) stand; clones are removed outright.
  A worktree whose parent repository is gone (orphaned) and a `.git`
  directory without a HEAD (broken) are counted and listed, never removed.
  An unreadable process table removes nothing. The `reclaim_pass` event's
  detail and fields carry what was removed (`removed_paths` names every path),
  what was kept by reason, and the orphaned and broken counts.

  Before any removal, with or without disk pressure, the checkout passes one
  check for work that git's plain status does not show
  (`merged_checkouts.work_reason`): edits hidden by assume-unchanged or
  skip-worktree (`hidden_changes`), ignored files that are not build output
  (`ignored_files`), an ignored clone with local work
  (`nested_repo_unpushed`), a stash, commits only a reflog
  reaches (`reflog_only`; a clone's branches included), and a clone's
  submodules, local tags and other refs.

  A build folder is build output only when its content shows it. Every cleaner
  that removes one (this sweep, disk_reclaim, `scripts/worktree_outputs.py`)
  first looks for a document or other hand-made file in it
  (`scripts/hand_made.py`): a `design.md` beside the `CMakeCache.txt` keeps the
  folder and its worktree. Files that the build's own lists name, that git
  tracks with the same content, or that a tracked build script writes do not.
  When git cannot answer, the file counts as hand-made. The build-folder pass
  reports `hand_made_file (<path>)`; commit or move that file to free the folder.
  The search gets 300 s per build-folder pass; then the pass stops
  (`hand_made_search.cut_off`), and the next one goes on from that folder.

  `worktree_root_checkouts = true` applies the same rules to `worktrees_root`
  (enabled on m3 only, where that root is agent territory; on m1 and m5 it is
  the directory beside the primary checkouts). Three more gates apply to every
  root: a live `.pulp-build-active` marker (in use), a clone other worktrees
  point into (`has_worktrees`) and a branch whose Pulp lineage is `active`
  (`lineage_active`). Git is asked with `--no-optional-locks`, so checking a
  checkout never refreshes its index and makes it look recently used.
  Keep-verdicts are cached in `~/.tartci/state/reclaim/checkout-verdicts.json`
  while the checkout's newest mtime is unchanged, for at most a day. The
  event's `by_root` gives each root's counts, plus `resumed_after` and
  `next_cursor`: a pass that runs out of budget records the last checkout it
  examined in `~/.tartci/state/reclaim/scan-cursors.json`, and the next pass
  starts just after it (wrapping around), so deferred checkouts are reached
  first instead of the same alphabetical head being re-examined every hour.

  Merged worktrees are cleared after their PR lands (`scripts/merged_checkouts.py`,
  the "merged" rule of the same sweep). It covers `worktrees_root` and
  `extra_worktree_roots`, ON by default only while the root's volume is under
  pressure (the same GiB-or-percent test); `merged_worktrees = true` in
  `[reclaim]` runs it every pass, `false` never. A checkout is removed only when
  HEAD is an ancestor of the GitHub remote's `main` (fetched once per repository
  per pass) or a PR for its branch is MERGED or CLOSED with `headRefOid` equal
  to HEAD (one batched GraphQL read per pass, through the read-only scan App,
  `[github_scan_app]`; without it squash-landed checkouts stay); `git status
  --porcelain --untracked-files=normal --ignore-submodules=none` is empty and
  no assume-unchanged/skip-worktree entry hides an edit; every ignored path is
  build output without a hand-made file, a tool cache, or a nested clone that is clean and pushed; no
  commit is reachable only from its own HEAD reflog or per-worktree refs; no
  stash entry names its branch or sits on its HEAD; no process cwd is inside it
  and no running command line (`ps`, every command) names it; its lineage is not
  `active`; and it has been idle `merged_worktree_idle_hours` (24..720, default
  24). Removal is `git worktree remove`; a worktree git refuses only for
  populated submodules (Pulp's `planning`) gets one `--force` after each
  submodule proves clean, stash-free and fully pushed. The local branch is kept
  and its lineage recorded `merged` (with the PR URL when known);
  `git worktree prune --expire 3.months.ago` (git gc's own window) runs only
  when every such entry lies under a root that exists. The in-use gates are
  re-read against a fresh process table just before each removal. Plain clones are eligible only where `worktree_root_checkouts` already
  allows them, under the every-branch-pushed check plus a merged HEAD. A
  checkout holding work no remote has (dirty, a stash, or commits on no remote)
  is never removed and is listed in `~/.tartci/state/reclaim/merged-worktrees-report.json`.
  The sweep runs at macOS background priority even when a pressured pass went
  foreground. Each pass writes a `merged_worktrees` event (removed, bytes,
  holding, PR read) to `events.jsonl`; the `reclaim_pass` detail repeats it.
  Rollback: `merged_worktrees = false`.

  Build output in agent checkouts has a short tier of its own
  (`scripts/checkout_outputs.py`), opt-in with `checkout_build_outputs = true`
  (and `checkout_build_output_idle_hours`, 1..168, default 4) in `[reclaim]`.
  On a volume under pressure only, the pass also considers Rust `target/`
  (`CACHEDIR.TAG`), `node_modules/` (a package-manager lockfile marker) and
  `DerivedData/` (`info.plist`) and judges them, and the CMake build trees it
  already knew, idle for hours instead of the pressure tier's days. Everything
  this tier takes must also lie inside a git checkout, hold no file git
  tracks, and belong to a checkout that is clean (`git status --porcelain
  --untracked-files=no`) or untouched for 48 h; git that cannot answer keeps
  it. Every disk_reclaim gate still applies (no checkout below it, except
  SwiftPM's clones under `DerivedData/SourcePackages`; no live build naming
  it; the age re-read just before the delete). The JSON report's
  `checkout_build_outputs` gives `selected` and `kept` by checkout-gate reason.
  Why: on m1, 2026-11-06..08, about 277 GB of agent build output under
  `~/Code` left 41 GiB free and 703 of the pulp-gate lane's 1,215 lease
  attempts (slot 2: 653 of 1,085) were refused `disk_capacity_exceeded`; the
  7-day pressure gate could not touch output that was hours or days old.
  Enabled on m1 and m5, whose code and Tart store share the internal disk.

  A `--fix` pass runs as a macOS background process (efficiency cores,
  throttled disk I/O and network, inherited by its git, du, lsof and ccache
  children); the receipt's `priority` says `darwin_background`. It takes
  longer, and a per-command timeout then keeps a checkout rather than
  removing it. `TARTCI_RECLAIM_FOREGROUND=1` keeps a manual pass at normal
  priority. The `--on-lease-denial` reclaim is never demoted.

  Listing the build directories has a budget of 300 seconds, shared between the
  roots. Examining and removing then get the rest of the pass, and at least 600
  seconds. A pass that runs out of either saves its position for each root in
  `~/.tartci/state/reclaim/disk-reclaim-cursors.json`, and the next pass starts
  there and wraps around at the end. The position never passes a build
  directory that was not examined. A dry run does not move it. Delete the file
  to start at the top. The root that got no turn in the last pass goes first,
  then the one whose volume is under pressure.

  The summary counts `examined`, `unmeasured` (could not be read, or took longer
  than the whole budget) and `deferred` (not reached). The receipt's
  `scan_by_root` has the position and the end of the last full round for each
  root. The result is `incomplete` when the listing was cut off or more than
  half of the examined directories were unmeasured; the exit codes are
  unchanged. `doctor fleet` reports a problem (`reclaim_pass_degraded`) for the
  second case, and for a root without a full round in 24 hours.

  `[reclaim] keep_folders = [".fleet-pass-*"]` lists folder names that no tier
  touches, at any depth and age. Pulp's own reapers do not read it. A profile
  whose list cannot be read fails the pass before anything is removed.

  Exit 3 means the pass ran and a scanned volume is still below the
  `--fail-below-gb` floor. `pool status` and `doctor fleet`
  (`reclaim_low_space`) name the volume and its free space instead of calling
  the pass failed. Exit 5 means the lease volume is fine but the boot data
  volume, which no lease floor covers (m3), is still below
  `--boot-floor-gb` (30); status says `boot_low` and the doctor
  `reclaim_boot_low`. Look in `/private/tmp` and the per-user temp dir: the
  pass's `scratch_dirs` field shows what the scratch reaper removed and why it
  kept the rest.

  A reclaim pass that goes STALE because its own `git` hung is often a store
  stall, not a reclaim problem. `tartci doctor fleet` and the launchd
  watchdog (at most every 15 min) probe each store volume the installed
  profile names (the Tart store listing and `tart list`, and `git rev-parse` on
  the `[reclaim]` repository and a listing of its worktrees root) with a 15 s
  bound, and cache the result in `~/.tartci/state/store-stall/status.json`.
  `pool status` only reads that cache (`store: STALLED since <time> (as of
  <time>)`): it runs every few minutes from agents and peers, and a probe there
  would pile stuck children up on a stalled host. A probe that does not finish
  is killed and never waited on again; its PID stays in the volume's
  `<volume>.pids` marker, and while that PID is alive no new probe of the
  volume starts (`an earlier probe ... is still hanging`). A stall names the
  volume, since when, how long the oldest `git` or `tart` on it has been
  hanging, the likely cause (a system-wide sandbox or TCC stall, which does not
  clear on its own) and the step: drain, let running jobs finish, reboot.
  Nothing on a lane's path runs it.

  With `gate_ccache_trim = true` (and optionally `gate_ccache_max_age_days`,
  default 14, and `gate_ccache_trim_interval_hours`, default 24) the pass runs
  `ccache -d $TARTCI_CI_CACHE/ccache --evict-older-than <N>d` on the gate ccache
  (the cache the runners mount; without the variable, the profile's
  `[host].cache_root`),
  at most once per interval and only while no Tart VM runs or holds a VM lease
  and the pre-boot guard's lock is free (`scripts/gate_ccache_trim.py`). ccache
  recounts its files and size counters during the eviction, which the gate
  cache needs: its counters drift about 100x low, so ccache's own cleanup never
  starts. The event's `gate_ccache_trim` field shows the entries and bytes on
  disk before and after. Never run a bare `ccache -c` on that cache from the host: the host's
  `ccache` has no `ccache.conf` there and treats its 5 GiB default as the cap,
  not the guests' 40G; once the counters are recounted that evicts by size.

  **On a disk-refused lease** the lane does not wait for this pass. A VM lease
  (or the disk-floor precheck before it) refused `disk_capacity_exceeded`
  with only the disk axis exceeded runs `scripts/denial_reclaim.py` once
  (`tartci reclaim --on-lease-denial --fix` is the same step by hand) and, only
  when it ran, retries admission exactly once:
  - gate ccache entries unused for `denial_reclaim_ccache_max_age_days`
    (default: `gate_ccache_max_age_days`, else 14), through the same
    `gate_ccache_trim.evict` (the same busy gate and guard lock, without the
    opt-in or the 24 h interval);
  - OCI cache images (`tart list --source oci`, in `$TART_HOME`, the profile's
    `[host].tart_home` and `~/.tart`) that no profile value, file under
    `~/.config/tartci` or `~/.tartci/state` (logs, journals and the reclaim
    receipts excluded), LaunchAgent plist, or checkout profile/manifest names.
    The digest a referenced tag points at is kept; an image accessed in the
    last 24 h or running is kept; nothing is deleted while a `tart pull` or
    `tart clone` runs, checked again before every delete (the first one seen
    stops the deletes). A store is touched only after its bounded
    storage-health probe reads healthy (the watchdog's rule before its own
    `tart list`), so a hung kernel open cannot hang the lane. A name must carry
    a registry path, so a local VM can never be deleted.

  At most once per `denial_reclaim_interval_minutes` (default 30, 5..1440) per
  host, stamped at start, under a non-blocking lock; one 300 s budget for every
  step (`TARTCI_DISK_DENIAL_RECLAIM_BUDGET_SECS`), of which the reference scan
  gets at most half (a scan that runs out deletes no image). The lane first
  heartbeats `disk-denial-reclaim`: a stale-boot phase for the launchd
  watchdog (900 s), a blocked lane for gate_supply and a busy one for
  lane_busy. The lane logs
  `disk_denial_reclaim status=… freed_gib=… ccache=… oci_deleted=…` and
  `disk_denial_reclaim_retry rc=…`; the run appends `reclaim_on_lease_denial`
  to `~/.tartci/state/reclaim/events.jsonl`. Fail open: a cooldown, a held lock,
  a non-zero exit or unreadable output leaves the refusal as it was. Off:
  `[reclaim] denial_reclaim = false`, or `TARTCI_DISK_DENIAL_RECLAIM=0`.

  **Before it blocks:** `tartci doctor fleet` reports `vm_disk_headroom_low`
  when the Tart store admits one more VM but not two (free space under the
  lease's floor + live reservations + one VM's growth, plus one more growth),
  and `vm_disk_headroom_refusing` when the next lease is refused for disk
  (`scripts/disk_headroom.py`, read-only). A granted lease that leaves no room
  for the next VM logs `disk_headroom_low … next_vm=refused` in the lane log.
  m1 sat at about 56 GiB against a 49 GiB per-VM need after its 2026-11-08
  manual reclaim, one VM from refusing again, with nothing reporting it.

  The same origin/main checkout carries Pulp's host-vitals sensor. Its
  installer copies `host_vitals.sh` and `host_vitals_sensor.sh` into
  `~/.local/bin`, so a change to them never reached a host: on 2026-09-29 m1,
  m3 and m5 ran the 09-25 copy without the fseventsd reading, and m5studio had
  none. Each pass compares the installed copies with the checkout by SHA-256
  and, in fix mode, re-runs Pulp's `install_host_vitals_sensor.sh` from it when
  they differ or when the sensor is missing (`scripts/host_vitals_sensor.py`).
  This runs even while the worktree root is missing. `pool status` prints
  `host-vitals sensor: DRIFT` or `NOT INSTALLED` until it matches. The pass
  records the outcome in the receipt as `pulp_reapers.host_vitals_sensor`.

  Every pass writes `~/.tartci/state/reclaim/last-run.json` and appends a
  `reclaim_pass` event (and one `pulp_reaper` event per reaper run, with free
  space before and after) to `~/.tartci/state/reclaim/events.jsonl`. `tartci
  pool status`, `tartci status` and `tartci doctor fleet` report that
  receipt's age and result, so a reclaim agent that stopped running reads as
  STALE rather than "installed and loaded"; `doctor fleet` also flags any
  loaded tartci LaunchAgent registered from a plist outside
  `~/Library/LaunchAgents` (a leaked test registration shadowing the real one).

  **The home volume has its own floor.** The disk axis above judges the
  volume holding the Tart store. When the store is on another volume
  (m5studio's `/Volumes/<data-volume>`), a VM lease also judges the home volume,
  which holds every supervisor's temp files and the build trees
  (`scripts/home_volume_floor.py`). m5studio, 2026-10-04: the boot Data volume
  reached 99% with coverage build dirs, ENOSPC killed a merge-group runner and
  every lane supervisor, and leases kept being granted. The floor is computed
  per host: `clamp(max(30 GiB, fill_rate x hours to the next reclaim pass),
  30 GiB, 20% of the volume)`, with the fill rate measured over at least 6 h of
  admission samples so a transient spike cannot inflate it. The profile's
  `[host] home_volume_floor_mode` decides what happens below it, and every
  shipped profile is `report`: the lease is admitted and the supervisor logs
  `home_volume_would_refuse volume=home free=... floor=...`. In `refuse` mode a
  NEW clone is denied instead (`lease_denied axis=disk
  reason=home_volume_below_floor volume=home free=... floor=...`). Flip a host
  to `refuse` only after a day of report data shows no would-refuse event that
  was not a genuinely full volume, and with Daniel's OK. Either way, running
  jobs and supervisors are never touched. An unreadable volume admits the lease and logs `disk_axis_unread`
  on every such admission. `tartci doctor fleet` reports `disk_floor_refusing`
  when the refusals run as long as the host's lane count (a floor that refuses
  everything looks exactly like a full disk; would-refusals count in report
  mode), and `disk_axis_unread` when the
  volume has been unreadable for a reclaim cadence. State:
  `~/.tartci/state/leases/home-volume.json`. `TARTCI_HOME_VOLUME_FLOOR=0` turns
  it off for a lane; `TARTCI_HOME_VOLUME_FLOOR_HOURS` (default 1, the reclaim
  agent's interval) sets the pass horizon.

  The macOS lane judges that VM floor on the Tart store (`$TART_HOME`), where
  the clone grows. The per-VM log directory and the CI cache are host-side
  roots on their own volume and use `TARTCI_LOG_DISK_FREE_FLOOR_GB` (default 2).
  A refusal logs `disk: refusing ...` with the volume, free bytes and floor,
  writes a `disk_floor_refused` event and reports `serving_blocked_cause=disk`.

  Defaults retain `TARTCI_VM_DISK_FREE_FLOOR_GB=25` after all reservations and
  charge `TARTCI_VM_DISK_GROWTH_GB=24` per VM. The 24 GiB value deliberately
  exceeds the approximately 19 GiB store growth observed during a Pulp full
  gate. Override only from measured evidence, globally or with
  `TARTCI_{MACOS,LINUX,WIN}_VM_DISK_GROWTH_GB`. Zero or `false`/`off`/`no`
  disables growth charging or the floor respectively; this is the rollback,
  but it restores the old concurrent-admission race and should be temporary.

  On macOS every admission floor (the VM floor check, the lease disk axis and
  the home-volume floor) measures free space the way macOS counts it: free plus
  purgeable (`volumeAvailableCapacityForImportantUsage`, read by
  `scripts/disk_available.py`). `df` reads only the free blocks, and macOS keeps
  those low on purpose (14 GB raw beside 516 GB available on one host). Raw free
  space under `TARTCI_DISK_RAW_FLOOR_GB` (default 5) is taken as it is, to cover
  the lag before macOS purges. Denial receipts record `free_source`:
  `important_usage`, `df` (no macOS reading; Linux, or the helper failed) or
  `raw_floor`. `TARTCI_DISK_PURGEABLE=0` turns the macOS reading off.
  Readiness and reclaim keep the 20 GiB raw floor.

  Existing core/memory leases remain readable. A live legacy **VM** lease has
  unknown disk growth, so new VM admission fails closed until that VM finishes
  and its supervisor is restarted on the upgraded tartci snapshot; native build
  leases remain backward-compatible. During a rolling upgrade, first drain VMs
  owned by the old supervisor snapshot, then restart that provider on the new
  snapshot and verify its lease store before admitting another VM. Do not
  restart every provider together or edit a live lease JSON record to bypass the
  mixed-version denial: the denial is the compatibility fence that prevents an
  old unaccounted VM from sharing a supposedly reserved volume.
  Normal exit and signal cleanup release the unified lease; dead-owner reaping
  releases its disk reservation after a crash or reboot, but an exact live
  Tart/QEMU guardian keeps the lease after its supervisor dies. Storage roots
  must already exist; admission never creates a missing configured root. Paths
  under `/Volumes/<name>` are pinned to that mount automatically. Other hosts
  can persist an equivalent check with
  `TARTCI_VM_DISK_EXPECTED_{DEVICE_ID,MOUNT_PATH}` or the provider-specific
  `TARTCI_{MACOS,LINUX,WIN}_VM_DISK_EXPECTED_{DEVICE_ID,MOUNT_PATH}` overrides.
  The recorded `st_dev` device ID is an identity for the current boot: it joins
  path aliases and detects a changed filesystem while leases are live, but it
  is not guaranteed stable across reboot or device remapping. Prefer the
  expected mount path as the durable external-volume assertion. Configure an
  expected device ID only on hosts where it is stable, or refresh that value as
  part of the host boot check before providers are enabled.
  Provider cache, log, and Windows work leaves are the cold-start exception:
  the supervisor creates a missing leaf relative to an already-open authority
  parent, verifies it stays on that parent's device, and refuses a
  `/Volumes/<name>/...` path unless `<name>` is an actual mounted filesystem.
  Home-backed defaults use the existing home directory as authority; ephemeral
  defaults use an already-existing `TMPDIR` or `/tmp`. A missing temporary root
  is a failed reboot/session prerequisite and is never recreated from `/`.
- **Role profiles** (`scripts/host_profile.py`) — each host derives a role from
  its cores + `hw.model` — **dedicated-builder**, **dev-overflow**, or
  **light** — each carrying a core budget *and* a memory budget. `tartci
  host-profile` emits the derived budget (`PULP_BUILD_JOBS`,
  `PULP_BUILD_MEM_BUDGET_MB`) that a consumer's build path reads; `tartci status`
  shows the resolved role + capacity. Onboarding persists the role and verifies
  the host is governed — see [Onboarding a new host](#onboarding-a-new-host).

### Warm pre-booted gate VM (opt-in, off by default)

A host with RAM and cores to spare can keep one gate VM booted and parked under
a memory-only lease (`leases.py acquire --memory-only`), upgraded in place to
its core lease at hand-off (`leases.py resize`). It yields to other lanes,
expires, and is reported by `tartci pool status` and `tartci doctor`. No host
enables it. Design, events, and the runbook for trying it on a new high-RAM
host (prerequisites, exact profile lines, idle-cost and minutes-saved
measurement, turning it off): [warm-vm.md](warm-vm.md).

## Retention of per-boot state and support generations (`tartci retention`)

Two trees grow without bound on every fleet host. `~/.tartci/state` gets one
actions-runner log, one admission-clean receipt and one repository-access
receipt per VM boot, and `~/.local/share/tartci-generations` gets one
generation per self-update. Neither is large (under 200 MB a host), but every
scan of them grows forever. On 2026-10-09 the plan below found these:

| host | old per-boot files | generations kept / to delete |
|---|---|---|
| m1 | 5,362 | skipped: m1 was mid self-update |
| m3 | 4,780 | 10 / 40 |
| m5 | 5,585 | 10 / 54 |
| m5studio | 0 | 10 / 29 |

`tartci retention` prints the plan and changes nothing. `tartci retention
--apply` deletes, and `--json` gives the machine-readable form. It deletes only:

- **Per-boot files** named `<runner>-<pid>-<seq>.<kind>`, where kind is
  `actions-runner.log`, `admission-clean.json`, `repository-access.json`,
  `repository-access-error` or `jit-error`, that are older than
  `--max-age-days` (default 30) and outside the newest `--keep-per-dir`
  (default 50) of their directory. Per-lane files without a boot suffix
  (`*.state.json`, `events.jsonl`, `*.disk-admission.json`, locks) and
  self-update receipts are never touched.
- **Generations** outside the newest `--keep-generations` (default 10, at
  least 3) and older than `--generation-grace-days` (default 2), that nothing
  names: not the wrapper `~/.local/bin/tartci`, not any LaunchAgent plist,
  not a `~/.config/tartci/*.json` receipt, not the `previous` commit of any
  rollback snapshot, not the generation running the pass. Generations are kept
  by count, not age, because a host deploys several times a day. A rollback
  that needs a deleted generation re-stages it from source.

Idle safety: a per-boot file whose `<runner>-<pid>-<seq>` appears on any
running command line, and a generation that any process names in its command
line or holds as its working directory, is kept. If `ps` or `lsof` cannot be
read, nothing is deleted. While a self-update marker
(`~/.tartci/state/self-update/active.json`) exists, generations are left alone
for that pass, since an install may be staging one. Generations are installed
read-only; `--apply` makes a doomed one writable before removing it.

The hourly reclaim agent runs it at these defaults on every pass: it plans on
a dry run and deletes under `--fix`, and the result is the receipt's
`state_retention` section. It deletes nothing when `TARTCI_HOME` names a
tree other than `~/.tartci`, and `TARTCI_RECLAIM_RETENTION=0` turns it off
for a pass. `tartci retention` still runs it by hand with other bounds.

## Fleet scheduling boundary

GitHub Actions is the only fleet scheduler. Shipyard supervises queue ordering,
merge enrollment, and wedge detection; Tart CI owns per-host disposable VM
capacity and lease governance. Orchard is not used, even if its binary or old
shadow configuration remains installed on a host. During an upgrade, run
`scripts/disable_orchard.sh` to preview the exact two retired labels, then
`scripts/disable_orchard.sh --apply` to boot them out, remove their installed
user plists, and verify they are absent. Do not start its controller or workers
and do not route any profile lane through it.

### Boot decisions: per-job claims and lease fit (macOS)

Two local checks run before a macOS lane spends a queue scan, a Shipyard
admission call, a lease or a clone. Both fail open: if either cannot answer,
the lane does exactly what it did before they existed.

**Lease fit** (`providers/tart-macos/lease-fit.lib.sh`, `scripts/lease_fit.py`).
Each poll, before scanning the queue, the lane asks the lease store, read-only
and with the same capacity model `leases.py acquire` uses, whether its VM lease
could be granted.
- *Not now* (another VM or agent build holds the cores): the lane waits a poll
  with heartbeat `lease-wait`. It does not scan the queue or ask Shipyard.
- *Never* (the VM is larger than the budget it is admitted against): the lane
  stops polling, logs a `CONFIGURATION` line, and reports heartbeat
  `lease-never-fits` and event `lease_never_fits`.
- Each lane writes its verdict to `$TARTCI_STATE_DIR/<runner>.lease-fit.json`,
  where `<runner>` is the name the supervisor derives from the plist (prefix +
  slot, `scripts/macos_runner_identity.py`); fleet plists rarely set
  `TARTCI_RUNNER_NAME`. `tartci doctor fleet` (`lease_fit` check) and
  `tartci pool status` (text line and `lease_fit` JSON key) read it. They
  report a lane that can never lease (`lane_lease_never_fits`) and more
  identical lanes (same VM size, budget, repository and runner labels) than
  the budget runs at once (`lanes_exceed_lease_capacity`), for example two
  12-core gate lanes in m5's 14-core universe. The `pool status` line also
  counts each lane's current verdict and its last 24 h of `lease_unfit_now` /
  `lease_fit_restored` transitions from the lane's event log, e.g.
  `lease fit: ok (6 lanes: 5 fits now, 1 not now; last 24h: 404 not-now waits, 399 restored)`.
- `TARTCI_LEASE_FIT_GATE=0` disables the check.

**Per-job claim** (`providers/tart-macos/job-claim.lib.sh`, `scripts/job_claim.py`).
Before cloning, a lane claims one queued job of its selected class (repo +
runner labels) in a host-wide store (`TARTCI_JOB_CLAIM_DIR`, default
`~/.tartci/state/job-claims`). The claim is granted only while the queued count
is larger than the claims already standing against that class. Two kinds of
claim stand:
- live claims of other lanes on this host;
- online, idle runners anywhere in the fleet whose labels cover the class, that
  is, lanes that have already minted and are waiting for GitHub to assign them
  a job. One runner listing per boot attempt; `TARTCI_JOB_CLAIM_FLEET=0` makes
  claims host-local.

If every queued job is covered, the lane does not boot (event
`job_claim_contended`, heartbeat `job-claim-covered`). Such a pass does not
count toward the serving-blocked streak.

An event-class V2 count is only "at least one", so the lane buys an exhaustive
count only when a sibling already holds a claim.

A claim is released when the runner is assigned its job, when `run_one`
returns, and in cleanup. A crashed supervisor's claim dies with it (pid +
start time) or at `TARTCI_JOB_CLAIM_TTL_SECS` (default 1800).

A lane on another host that is still booting and has not minted yet is not
visible to any state tartci publishes. That race remains, and the pre-mint
recheck still resolves it. `TARTCI_JOB_CLAIM=0` disables claims.

## Onboarding a new host

`tartci setup` is the one command to bring a fresh Mac into the pool. Beyond
installing prereqs + creating stores, it now:

1. **Persists the role** — writes `~/.config/tartci/role` from the role
   `host_profile.py` derives (cores + `hw.model`), unless an explicit role file
   already exists (operator intent wins; a re-image/rename can't silently
   re-classify the host).
2. **Runs a verification gate** — confirms `host-profile` advertises a build
   budget (`PULP_BUILD_JOBS`) and the lease store answers. If either fails,
   `tartci setup` reports the host is not fully onboarded instead of exiting
   clean, so a half-provisioned host is visible.
3. **Joins the pool paused** when the host has no pool state yet (neither
   `~/.config/tartci/pool-state` nor `native-build-participation`): it writes
   state `draining` and participation 0, the records `tartci pool drain`
   writes, and prints `tartci pool undrain` as the step that admits work. A host
   with either file is left exactly as found, so re-running setup is safe.
4. **Installs the host agents**: the disk reclaimer, the artifact-cache
   refresher, the keychain unlocker, and the schedule backstop where the fleet
   profile says `schedule_backstop = "live"` or `"dry-run"` (only m3 is live;
   see `launchd/README.md`, "Schedule backstop"). Each installer is idempotent
   and non-fatal.

After `tartci setup`, deploy the clean receipt-bound support generation through
`tartci fleet-macos install` as described above and — for a CI host — register
runners. Helpers: `providers/common/onboard.lib.sh`.

## Drain or opt a host out of the CI pool (`tartci pool`)

`tartci pool {on|drain|off|status}` is the host-level participation switch — "this
machine, not now". It is deliberately decoupled from the per-lane GUI toggles
and from any placement engine, so opting a Mac out can't silently vanish when
lanes change.

- `tartci pool drain` — atomically persist native participation `0`, then
  `pool-state=draining`, before process changes. Every tartci provider requires
  both records to be open, so the first write closes native and JIT admission.
  Every tartci provider also checks this
  at its idle loop and again immediately before JIT minting. An assigned JIT
  job keeps its exact lease and finishes; an unregistered VM is discarded.
  The host-global transition lock covers only that final admission check, JIT
  mint, and successful listener spawn. Once a live listener is owned by its
  provider state, VM lease, and cleanup trap, the global lock is released so an
  idle secondary repository listener cannot block unrelated JIT minting. Drain
  disables restart but does not terminate that in-flight listener, including
  the interval after GitHub accepts a job and before `Runner.Worker` appears.
  Runner LaunchAgents are disabled so reboot cannot re-admit work. A detached
  local watcher retires a persistent `actions.runner.*` service only after
  an authoritative Shipyard integration has removed the host from routing,
  confirmed every such runner idle, and atomically published `held-idle` at
  `~/.config/tartci/persistent-runner-admission-hold`. This includes host
  preamble runners that do not match the tart-runner naming family. The current
  supported Shipyard CLI does not include that integration or any command that
  produces this receipt. Do not write the file manually: without an
  authoritative producer, `pool drain` deliberately leaves the durable
  provider/native gates closed, exits 3, and reports drain pending. Local worker
  absence is not accepted because it misses the
  accepted-job-before-worker-spawn race.
  The state survives terminal disconnect and reboot.
- `tartci pool off` — write `~/.config/tartci/native-build-participation=0`
  and `pool-state=off`, disable restart, and immediately boot out every runner
  agent. It deliberately bypasses a provider's cooperative JIT-start lock, so
  it can terminate active work; use drain for normal roaming. Because of that,
  `off` first probes every owned lane (the same per-label probe as `tartci
  launchd reload`: its launchd pid owns a `tart run` VM or `Runner.Worker`) and
  refuses with exit 12, before writing anything, when one is mid-job or its
  state cannot be read. The message names the lane and process. `tartci pool
  off --now` is the emergency stop that kills that work anyway.
- `tartci pool <on|off|drain> --plan` — print the transition and write nothing
  (no participation/state record, no lock, no launchctl mutation, no drain
  watcher): the state change, the owned services it would stop or start, the
  unowned ones it leaves alone, the capacity-floor verdict, and which lanes are
  mid-job right now (would be KILLED by `off`, would finish under `drain`).
  For `off`/`drain` it runs every precondition the real transition runs and
  exits with the code it would refuse with (11 capacity floor, 12 mid-job
  `off`), else 0. `on --plan` is narrower: it checks only the installed
  receipt (exit 7). The launch-helper probe (9), the network-profile reconcile
  (6) and the loaded-generation verification cannot run without acting, so they
  run only on the real `pool on`, and a `0` from `on --plan` does not promise
  that `on` succeeds.
- **A failed `pool on` does not stop a running job.** When a runner does not
  load or verify, `pool on` closes admission and turns the pool off again. If a
  lane is mid-job then, or its state cannot be read, it leaves the lanes that
  were already loaded alone and the pool `draining` instead, and still exits 7
  (10 when it could not prove every runner disabled). TartCI's own lanes then
  take no new work. A persistent `actions.runner.*` service that stays loaded
  still can, as after `tartci pool drain`; when the lane check itself cannot
  run, that includes one this very `pool on` started. This happens when a
  self-update gives up waiting for a job and puts the host back. Once the job
  is done, run `tartci pool off` and `tartci pool on`; `tartci pool undrain`
  admits work again as before. After 15 minutes in either state the launchd
  watchdog logs a WARN on every pass and opens one issue; it closes when the
  pool changes state again. A drain or an off somebody asked for raises nothing.
  **`--plan` is not free:** for `off`/`drain` it takes the same dual-scope
  runner census the real transition takes (two paginated GitHub API calls per
  protected repository). Do not run it in a tight loop; poll no faster than
  once a minute, and never on a host whose census CLI is anonymous (see below).
- **`fleet_not_ready` names each problem's lane and age.** `tartci doctor
  fleet` prints every readiness problem as `code (lane, detail)`, for example
  `heartbeat_stale (m1.pulp-gate.slot2, heartbeat 71m old)`. A stale
  heartbeat on one lane makes the whole host count as not serving for its
  peers' capacity floor, so read the lane, then its state file under
  `~/.tartci/state/macos-fleet/<lane>/` and its `events.jsonl`. A lane stuck
  in `booting` after `boot_ip` is the guest's sshd not answering; the boot
  helper gives it `TARTCI_BOOT_SSH_DEADLINE_SECS` (default 180) of wall-clock
  time, killing each attempt at `TARTCI_BOOT_SSH_ATTEMPT_SECS` (default 15),
  then discards the VM with `boot_failed no_ssh` (gotchas: "A gate lane sits
  in `booting` for over an hour").
- **Capacity-floor refusals come in two kinds, and only one is overridable.**
  `last serving host` (the floor's exit 3) means the census answered and no
  other host serves the label: none has an online runner carrying it, and no
  host declaring it in the published supply proved, through its own `pool
  status --json` over SSH, that it is on, participating, fleet-ready, free of
  fleet problems (a stale heartbeat is one), with every supervisor running and
  supply matching. The refusal lists each declaring peer and why it was not
  counted; `--allow-last-serving-host` takes it to zero
  deliberately. `capacity unknown` (exit 4) means the census could not answer;
  `--allow-last-serving-host` does NOT override it, and the refusal names the
  cause. `census_unauthenticated` (e.g. `API rate limit exceeded for <ip>`):
  the census CLI reached GitHub anonymously and spent the per-IP 60/hour
  allowance every host behind that IP shares; run with `TARTCI_GH_CLI=ghapp`
  (the default whenever `ghapp` is on PATH or in `~/.local/bin`) or repair its
  login. `census_identity_lacks_access` (`Resource not accessible by
  integration`): the App token was minted for the wrong installation. The
  census now binds every call to the queried repository through
  `SHIPYARD_GHAPP_REPO`/`GH_REPO` (ghapp reads those, not the checkout it runs
  from), so this should not recur; if it does, check which installation ghapp
  minted for before touching GitHub App permissions. `tartci doctor fleet`
  reports the census CLI's identity as `census_identity[<repo>]` (60/hour core
  limit = anonymous).
- `tartci pool on` — persist `pool-state=on`, participation=1, re-enable and
  bootstrap the installed runner agents. On a receipt-managed macOS fleet, both
  dynamic controllers and persistent `actions.runner.*` services must be named
  and digest-bound by the exact verified profile receipt; arbitrary persistent
  plists and unreceipted legacy Tart controllers remain stopped. This is the only transition that
  reopens provider admission, so a reconnect cannot leave a half-on host.
- `tartci pool status [--json]` — durable state + participation + each runner agent's
  loaded/stopped state. It also reports the host-global transition lock as
  `absent`, `owned`, `orphaned`, `invalid`, or `unobservable`, with typed owner
  and filesystem identity evidence in JSON. `tartci doctor` includes the same
  classification in its human-readable output. Receipt-managed macOS fleets additionally report
  `fleet_ready`, `expected_supervisors`, `verified_running_supervisors`, and
  structured problems. Readiness requires the exact receipted launchd snapshot,
  running supervisors, fresh PID/start-bound provider heartbeats, no retired or
  unexpected managed service, and no live supervisor from an older installed
  generation. Supervisor counts are control-plane health, not the host's two-VM
  physical capacity. Use `tartci pool status --require-ready` for a nonzero gate;
  ordinary status remains observational.
- **`serving` is a separate verdict from `fleet_ready`, and both are printed.**
  A supervisor can be receipted, loaded, running and freshly heartbeating while
  serving nothing at all: a lane that takes queued work and fails before a job
  is assigned looks identical to a healthy idle one from every liveness signal.
  `pool status` therefore prints a `serving:` line reading `ok`, `BLOCKED` or
  `unknown`, and the JSON carries a `serving` object with the blocked lanes,
  each lane's serve-less streak, and the phase it last reached.
  A lane is reported blocked only when both gates trip: a streak of consecutive
  work entries that served nothing (`--blocked-serving-streak`, default 6) and
  elapsed time since the streak began (`--blocked-serving-seconds`, default
  5400). The streak is the shape test, so failures interleaved with served jobs
  never accumulate; the elapsed time is the transience test, so an upstream
  blip cannot raise a fleet-wide alarm. A lane with no queued demand clears its
  streak on every idle pass, so zero VMs at rest never reads as blocked.
  A blocked lane deliberately does NOT clear `fleet_ready` and does not
  decrement the verified supervisor count. `fleet_ready` is a host-local,
  host-fixable question, and the dominant cause of a blocked lane is upstream
  and hits every lane on every host at once; gating the fleet on a condition it
  cannot fix would turn a serving outage into a control-plane outage. Use
  `tartci pool status --require-serving` (exit 9) when you want a nonzero gate
  on service specifically.
- `tartci host-profile --delivery [--json]` reports how code actually reaches
  each lane on this host, read off the live plist. Reports the delivery mechanism
  (`generation` or `sealed-bundle`), the commit in force inside the artifact
  the plist really execs, whether that is stale relative to this checkout, and
  whether `fleet-macos install --apply` updates the lane at all. On a sealed
  host that command stages a generation the launcher never execs, so it is a
  silent no-op there; the report says so per lane rather than leaving it to be
  inferred from a hostname.
- `tartci pool repair-lock` — recover a transition lock orphaned by power loss,
  reboot, or SIGKILL. It refuses unless admission is already closed (`off` or
  `draining`, participation `0`) and the recorded owner PID is dead. If an
  orphan blocks rejoin, run `pool off`, then `pool repair-lock`, then `pool on`.
  `pool off` there refuses with exit 12 while an owned lane is mid-job (or its
  busy state is unreadable): wait for the job, or use `pool drain`, and re-run
  it. Reach for `pool off --force` (or `--now`) only when killing that job is
  intended; `pool off --plan` names the lane and process first.
  Self-update runs `pool repair-lock` itself, under the same rules, before
  each install attempt and each `pool on` when the lock's recorded holder is
  dead: on m5studio (2026-12-06) its own failed installer left the lock and
  the rollback and every `pool on` after it said "pool transition busy".
- `tartci fleet-macos self-update --restore-snapshot [PATH]`: put a rollback
  snapshot's sealed launcher back when the live one is broken. Use it when a
  failed self-update left `~/.local/libexec/TartCILauncher.app` without
  `Contents/MacOS` ("launcher bundle executable is invalid") or with no
  `bundle.json`, so self-update and the watchdog refuse with "installed commit
  unknown (no source_commit in sealed launcher)". PATH defaults to the newest
  complete snapshot under `~/.tartci/state/self-update/rollback/`. It refuses
  unless the live launcher is invalid or names no commit, admission is closed
  (`pool off`, participation `0`), the snapshot has its bundle,
  `approved.sha256`, `profile.toml` and `snapshot.json`, the current approval
  pin equals the snapshot's (a failed rollback's `pin-restore` already put it
  back), and the snapshot bundle verifies against that pin and the installed
  profile's identifier and Team ID (`codesign --verify --deep --strict` with
  the designated requirement, through `macos_launcher_identity.py verify`).
  It refuses while `active.json` names a live self-update run, holds the pool
  transition lock while it copies the snapshot beside the live path, verifies
  the copy, reads admission again and swaps it in with one exchange, keeping
  the broken bundle in
  `~/.tartci/state/self-update/restore/<UTC>/TartCILauncher.broken.app` and
  writing `receipt.json` there. A failed install also rewrote the installed
  profile and re-rendered the plists, so the launcher alone is not the
  generation: it then reinstalls the snapshot's generation exactly as an
  update's rollback does (the update checkout at the snapshot's commit, the
  snapshot's `profile.toml`, `--launch-helper-source` the snapshot bundle, its
  launcher layout and `TARTCI_ROLLBACK_PYTHON`), which restores the profile,
  plists and receipt together. It runs `pool on --restore-receipt` only when
  the receipt and profile on disk are then the snapshot's and the failed
  update's receipt says the pool was on (not held) before it ran and nobody
  has changed the pool state since; a host an operator turned off stays off.
  Before anything runs it publishes `restore-active.json` (its pid), which a
  scheduled update's `previous_run_state` and its post-announce check refuse on,
  and it keeps that marker through the reinstall and `pool on`; it refuses
  itself while an update run, an installer or an unrecovered interrupted
  receipt exists. It also refuses a snapshot whose `snapshot.json` disagrees
  with the verified bundle: `previous` must equal the commit the bundle is
  sealed to (`bundle.json` `source_commit`), and the interpreter must be an
  absolute executable that matches the snapshot profile's `host.python` and
  its own `python_pin`. A verifier that exits nonzero without output still
  refuses, and `pool on` needs the receipt's `pool_prior` to say `on`,
  `participating: true` and `held: false` explicitly.
  It restores v1 launcher snapshots only. Snapshots also
  record the plists (name and SHA-256) and profile digest the previous
  generation had installed, for diagnosis. The installed generation on such a
  host may predate this flag, and self-update cannot deliver it while the
  installed commit is unknown: run it from a TartCI checkout that has it
  (`./tartci fleet-macos self-update --restore-snapshot`).
- **Who changed the pool.** Every `tartci pool on|off|drain|undrain`, and
  every `tartci launchd reload` except `--dry-run`, appends one JSON line to
  `~/Library/Logs/tartci/manual-changes.log`. A refused attempt is recorded
  too. Each line has:
  - the action, its arguments, and the outcome (refused, proceeding, forced
    or requested);
  - how the caller got there: `launchd` with its job label, `ssh` with the
    client address and tty, or `terminal`;
  - up to eight parent processes with their command lines.

  Credentials in those command lines are redacted before the write:
  - the value of a variable or flag whose name ends in TOKEN, KEY, SECRET,
    PASSWORD or CREDENTIAL(S), so `StrictHostKeyChecking=` and `--keychain`
    survive;
  - a URL's `user:pass@`;
  - `security unlock-keychain -p` passwords;
  - curl `-u`/`--user USER:PASS`;
  - `Authorization:` and `Bearer` values;
  - GitHub token shapes (`ghp_`, `gho_`, `ghs_`, `github_pat_`). The file is owner-only (0600), and a file
  that already exists is tightened to 0600 on the next write.

  On m5 at 05:19Z on 2026-10-16 an off/on over ssh killed two required jobs
  and left no record of who ran it. To find the next one:
  `tail ~/Library/Logs/tartci/manual-changes.log | python3 -m json.tool --json-lines`.
  Providers check for an already-present transition lock before allocating a
  port or VM lease and before cloning or booting. The existing serialized check
  immediately before JIT mint remains authoritative for a lock created after
  that early observation; the early check only suppresses known-doomed
  boot/discard churn and never reclaims a lock automatically.

Drain is deliberately not a second scheduler. New jobs keep their existing
shared GitHub labels, so GitHub may assign them to another eligible host (for
example M1/M3 after M5 drains). If connectivity disappears after assignment,
do not manufacture a duplicate while ownership is ambiguous: let the GitHub
job reach a terminal lost-runner result and let Shipyard reconcile its exact
receipt before retry/reassignment. On rejoin, `tartci pool status` must still
say `draining`; run `tartci doctor --reap --json` to classify stale registrations
and local ownership, verify no active lease/guest remains, and only then run
`tartci pool on`. An `offline_busy_unconfirmed_local_state` or
`offline_busy_orphaned_no_local_owner` result is a reconciliation hold, not
permission for tartci to guess or delete live/ambiguous state.

### A travelling or remote host (`overflow`, the runner breaker)

A laptop on a hotel network, or a Mac at the end of a slow link, can join the
fleet without slowing the hosts that are healthy. Three pieces make that safe.

**Turn it on and off with one command each.**

- `tartci pool off` when you leave (it refuses while a lane is mid-job; use
  `tartci pool drain` to let the job finish first), and `tartci pool on` when
  you want it serving again.
- On every host that surveys it for self-update, also declare it away:
  `tartci fleet-macos self-update --peer-away m5 --reason "travelling"`, and
  `--peer-back m5` on return (see the self-update section above).

**Switch it by hand, at run time.** On a laptop (a Mac with an internal
battery, such as m5), or a host whose profile declares `[host] mobile = true`
or `overflow = true`, `tartci host mode away` makes every lane
take only jobs that have already waited the overflow age (below), on the
lanes' next poll, with no profile edit or reinstall. `tartci host mode home`
is normal participation, even on an `overflow = true` host. `tartci host mode
auto`, the default, does what the profile says. `tartci host mode` prints the
current mode and `tartci pool status` shows it (`host_mode` in `--json`).
`away` is refused (exit 3) on any other host: a core host set away by mistake
serves nothing younger than 20 minutes while the capacity floor still counts
it as serving.
Each lane logs `host_mode mode=...` when it sees a change. The runner breaker
below applies in every mode.

**Quiet window for a measurement.** `tartci host quiet on --until 45m
--reason "audio measurement"` atomically refuses new build leases below gate
priority at the TartCI lease broker, also those that name no `--class`. Gate
leases, VM leases and already-granted leases continue; to keep new VMs off the
host as well, take it out of the pool with `tartci pool`. The measurement
command may opt in with `leased-build --quiet-exempt`. Check or end the window
with `tartci host quiet status --json` and `tartci host quiet off`. The state expires at its deadline.

**Overflow mode: take only work that has already waited.** Add one line under
`[host]` in the host's fleet profile and re-install the profile:

```toml
[host]
overflow = true
# optional, default 1200 (20 minutes), 60 through 7200
overflow_min_queued_age_seconds = 1200
```

Every lane on the host then renders `TARTCI_RUNNER_MIN_QUEUED_AGE_SECONDS` as
the larger of its own `min_queued_age_seconds` and the overflow age, the same
rule m1's Vellum lane uses on its own. The host never competes with healthy
hosts for fresh work; it picks up only jobs that nobody else took for 20
minutes. Overflow also drops `refresh_after_every_serve` and
`pr_class_yield_to_merge_group` from the rendered lanes, since a job that has
just been queued cannot count under a minimum age. Delete the line and
re-install to go back. The rendered plists carry `TARTCI_HOST_OVERFLOW=1`.

**The runner breaker stops a host whose guest runners cannot reach GitHub.**
On 2026-11-28 m5, on a travel network, gave its VMs addresses and SSH, but the
JIT runner in each guest never printed `Connected to GitHub`. Every VM ended
at the 180 s listener startup cap (`listener_startup_timeout
never_listening=1`, `rc=124`): 58 VMs in 24 hours, no job served. Each boot
also published a job claim that healthy peers counted as covering a queued
job. A runner that did print `Connected to GitHub` but is not listening at the
cap gets twice the cap (360 s) before its VM is thrown away; its event says
`connected=1` and never counts for the breaker.

Each host keeps one breaker (`scripts/runner_breaker.py`,
`~/.tartci/state/runner-breaker/breaker.json`), on by default:

- **What counts.** Only the m5 signature: the listener ended the VM at its
  180 s startup cap, the runner shell was up in the guest (`TARTCI_DIAG
  aqua-runner-shell` in its log), and no `Connected to GitHub`, `Listening for
  Jobs` or `Running job:` line ever appeared. Guest prep failures (the
  FetchContent rsync, rc=1), idle retargets, stale heartbeats, JIT mint
  failures and VMs with no address do not count. Any connect on any lane
  clears the streak.
- **Opens** after 3 such events in a row that span at least 10 minutes.
  Failures less than 60 s apart are one event (three lanes that boot into the
  same network blip), and an event older than an hour no longer counts.
  `TARTCI_RUNNER_BREAKER_K` (never below 2) and
  `TARTCI_RUNNER_BREAKER_SPAN_SECS` override the defaults.
- **While open**, no lane boots. The check runs before the job claim, so a
  lane that backs off publishes nothing. The lane whose VM opened it runs
  `tartci pool drain` after its VM is gone and records the result, but only
  when the pool is `on`. A pool an operator or self-update already drained or
  turned off is left as it is and is never the breaker's to undrain. If the
  drain is refused (for example by the capacity floor), the breaker keeps the
  lanes idle on its own and the pool stays `on`. Lanes report heartbeat
  `runner-unreachable`.
- **Claims.** While the breaker is open or probing, or after any single VM
  whose runner never connected, `tartci job-claim status --publish` publishes
  no claims (`claims_withheld`). A host has to prove its runners connect before
  its boots hold back anyone else.
- **Recovers by itself.** After a cooldown (30 minutes;
  `TARTCI_RUNNER_BREAKER_COOLDOWN_SECS`), a lane
  waiting at the drained gate undrains the pool. It only undrains a drain it
  made itself and only while the pool is still draining. Then exactly one lane
  boots one probe VM. If its runner connects, the breaker closes
  (`runner_reachable`). If not, it opens again and drains. Only on a host that
  is `away` or has `overflow = true` does each failed probe double the
  cooldown, up to 4 hours. A core host keeps 30 minutes, so after a fleet-wide
  GitHub incident it is serving again within one cooldown. Automatic recovery
  needs a supervisor that is still running; one that exited stays disabled
  until `pool undrain`.
- **Reset by hand** with `tartci pool undrain`. It closes the breaker and, if
  the breaker drained the pool, undrains it. It also works when the breaker's
  own drain was refused and the pool is still `on`. `tartci pool on` from
  `off` makes an open breaker probe one VM at once instead of waiting out the
  cooldown. Self-update's `pool on --restore-receipt` does not touch it. An
  operator's `pool drain` or `pool off` is never the breaker's to undo.
- **Reading it.** `tartci pool status` prints a `runner breaker:` line, and
  `tartci pool status --json` has a `runner_breaker` object: `state` (`closed`,
  `open`, `probing`), `streak`, `evidence` (the VMs that never connected, with
  lane and time), `next_probe_in_s`, `failed_probes`, `drain` (`rc`, output,
  whether the drain is the breaker's) and `claims_withheld`. Events in each
  lane's `events.jsonl`: `runner_unreachable` (opened, with `vms=` and
  `span_s=`), `runner_unreachable_drain`, `runner_unreachable_undrain`,
  `runner_unreachable_probe result=granted|connected|never_connected|cancelled|unreported`,
  `runner_reachable` and `runner_breaker_reset`.
- **Turning it off:** `runner_breaker = false` under `[host]`. It fails open:
  an unreadable breaker reads as closed and publishes claims as before.

### Idle-only maintenance for very large reused checkouts

Shipyard should decide *when* a host is eligible; tartci only supplies the
provider-side safety boundary. Treat `git count-objects -vH` pack count >=64 or
`size-pack` >=20 GiB as a maintenance candidate, and >=128 packs or >=50 GiB as
urgent. These are scheduling thresholds, never permission to delete.

Maintenance may run only while the pool is `draining` or `off`, the lease store
has no active leases, no `Runner.Worker`, Tart/QEMU guest, Git lock file, or
checkout process exists, and the workspace identity is unchanged between the
first probe and execution. Ambiguous or dirty workspaces are retained and
reported. Prefer bounded `git maintenance run --task=incremental-repack` for
pack consolidation; do not run full `git gc`, prune objects, or delete a reused
workspace automatically. Recheck free space before and after, because repacking
temporarily needs additional disk.

For future jobs, avoid creating the problem: use shallow fetch for ordinary CI
(`fetch-depth: 1`, no tags) or a blob-filtered checkout when history is needed.
A request for full history in a repository already measuring tens of GiB should
be an explicit workflow exception, not the remote-runner default.

## Non-gate VM lanes are clamped to the non-gate core budget

A VM lane that runs at **non-gate** priority (linux, macOS-release) can never
lease more than the host's non-gate budget (`lease_capacity_cores -
reserved_gate_cores`); `leases.py` denies a larger request. On a host that is
both `dedicated-builder` **and** the gate host (e.g. m3: budget 26, reserved
gate 14 → 12-core non-gate budget), the role's `vm_pool_cores` (14) *exceeds*
that budget, so a naive linux lane would be un-leasable.

`tartci_acquire_vm_lease` therefore **clamps** a non-gate lane's cores to
`non_gate_capacity_cores`. This makes any over-sized `vm_pool_cores` (or a
hand-set `TARTCI_LINUX_VM_CORES` override) safe by construction — no per-host
override is load-bearing for safety, and no VM lane can encroach on the gate
reserve. The gate lane runs at gate priority and is **not** clamped.

Consequence for the m3 `TARTCI_LINUX_VM_CORES=6` override: it is now a *fairness*
knob (6 leaves room for the macOS-release lane + native builds within the 12-core
non-gate budget), **not** a redundant safety patch. Do **not** "pin
`TARTCI_ROLE=dev-overflow`" to shrink it — that would make the linux runner
acquire with dev-overflow's `reserved_gate_cores=0` and let it eat the gate
reserve. Keep the override (or remove it for a linux lane sized to the full
12-core budget); either way the clamp keeps the gate safe.

The clamp also means a non-gate macOS lane sized at or above the budget (the
role's 14 clamps to all 12 on m3) fits only while **no** non-gate build holds a
single core: `lease_fit` reports `not_now` (`cores=12 budget=12 used=4`) for as
long as any agent build runs. Fair share (`fair_share_after_secs`) promotes the
lane to gate priority after its wait, but by then the gate lanes may hold both
guest slots. Size such a lane below the budget with `vm_cores` (m3's Vellum lane
uses 8) so it can coexist with an ordinary agent build.
## Host hygiene: disk floor and foreign VMs

The watchdog runs two report-only checks (`scripts/host_hygiene.py`). They
never delete or stop anything. They run only on a host where
`~/.config/tartci/host-hygiene.enabled` exists. Enable one host at a time: m1
first, then m5, m3 and m5s, one per day.

- **Disk floor.** The volumes that hold `$HOME` and the VM store must keep 20%
  and 200 GB free. Below either, the log shows `WARN host-disk` and one issue
  opens: `[tartci] <host> is below its disk floor: <N> GB free (<P>%)`
  (`host_disk_floor`). The issue lists the top consumers with their sizes and
  the command to reclaim each:
  - `~/agent-scratch`, `~/agent-worktrees` and `~/Code/agent-worktrees`.
    Their owners remove these; use `git worktree remove`, never `rm -rf`.
  - Both Tart stores.
  - The build trees. `tartci reclaim --fix` is the only automatic reclaim.

  `tartci pool status` adds a `disk: vm_store attribution` line at the VM
  store's 92% PROBLEM threshold, separating CI directories (`vms`, `goldens`,
  `cache`) from other top-level directories by size; an unavailable scan is
  reported as such. `tartci bench-prune` plans expiry for clones with a
  `<clone>.tartci-bench.json` marker, and `--apply` deletes only expired,
  unopened marked clones. Unmarked owner data remains listed and untouched.

  Sizes are measured at most every 6 h. The issue closes when the floor holds
  again.
- **Foreign VMs.** Hourly, the VM store and `~/.tart` are judged with the
  image pruner's own ownership rule (`tart_image_prune.plan()`):
  - An image is reported only when that plan would delete it. Every
    `:latest` tag, golden, Pulp vm-image manifest image, newest rollback, and
    image a tartci file names is tartci's.
  - A non-image VM is reported when it is not this host's lane clone,
    nothing tartci installed names it, and it has been running more than
    4 h or stopped more than 14 days.

  It opens one issue: `[tartci] <host> has <N> VM(s) nothing tartci uses`
  (`host_foreign_vms`), with name, store, state, age, size and reason, plus
  stop and delete commands for an operator to run after the owner agrees.
  If the fleet profile is unreadable, nothing is judged. A store that cannot
  be judged is logged as `WARN foreign-vms: could not list <store>`.
- **Measuring cost.** `du` runs as a background task (`taskpolicy -b`), with
  one 300 s deadline for the whole measurement inside the heal pass.

```sh
touch ~/.config/tartci/host-hygiene.enabled
launchctl kickstart -k gui/$(id -u)/com.danielraffel.tartci.launchd-watchdog
ls ~/.tartci/state/host-hygiene/      # consumers.json, foreign-vms.json
```

## Scratch VMs for agents

`tartci scratch-vm` is the only sanctioned way for an agent, or a person, to
make a test VM on a fleet host. A VM made any other way has no owner and no
end: on 2026-10-16 an agent's repro VM ran on m1 for 11 h.

```sh
tartci scratch-vm create --owner <agent> --ttl <hours> [--from IMAGE] [--name scratch-...]
TART_HOME=<store it prints> tart run <name>
tartci scratch-vm list                       # owner, expiry, minutes left
tartci scratch-vm extend <name> --ttl <hours> # a new TTL from now
tartci scratch-vm delete <name>               # when done, before the TTL
```

- The TTL is at most 72 h.
- The VM lives in the host's VM store, so the lanes' disk and VM-cap checks
  count it.
- Its record is `~/.tartci/state/scratch-vms/<name>.json`.
- 30 minutes before the TTL, the watchdog logs `WARN scratch-vm: <name>
  (owner X) is stopped and deleted at <time>`. At the TTL it stops and deletes
  the VM, then the record. A failed delete keeps the record and retries on the
  next pass.
- Only VMs with such a record are ever touched, and only when the record's own
  name starts with `scratch-`.
- `tartci scratch-vm enforce --dry-run` prints what the next pass would warn
  about or delete.
- The default image is pinned by digest
  (`ghcr.io/cirruslabs/ubuntu@sha256:cb46e376...`); pass `--from` for a local
  golden.

## Running untrusted code in a disposable VM (`tartci run-in-vm`)

`tartci run-in-vm` runs one command against a source tree inside a disposable
macOS VM and returns its output, a patch and named files. It exists so that a
lane which must execute a pull request's own scripts (gates, pre-push checks,
builds, tests, regenerators) never runs them as the host user, where they could
read the host's keys, tokens, SSH agent and every same-user process's
environment. The host keeps its credentials and its git plumbing; only the
command runs in the guest.

```sh
tartci run-in-vm --src <worktree> --owner <lane> [--timeout 2700] \
  [--patch-out out.patch] [--artifacts-out out.tar --artifact build/report.json] \
  [--result-json result.json] -- tools/scripts/gates.sh origin/main
```

The patch is attacker-controlled data. Before the host pushes it:

```sh
git -C <worktree> apply --check out.patch            # applies cleanly, nothing else
git apply --numstat out.patch | cut -f3              # review every path it touches;
# refuse changes under .githooks/, .github/, .shipyard/, tools/ci/ (anything a
# host push, hook or CI on a privileged runner would execute) unless the repair
# was meant to change them
git -C <worktree> apply out.patch
git -C <worktree> -c core.hooksPath=/dev/null push --no-verify ...
```

Push with hooks off: the hooks already ran in the VM, and a hook taken from the
patched tree would run as the credentialed host user, which is exactly what
this command exists to prevent.

What it does, in order:

1. Takes a host-local lock (`~/.tartci/state/run-in-vm/host.lock`, a `flock`
   the kernel drops if the process dies): **at most one run-in-vm per host**.
   Under the lock it removes scratch directories left by a run whose process is
   gone.
2. Prepares on the host, before any admission: a scratch directory on the cache
   volume (`<cache_root>/run-in-vm/run-*`, never the boot disk), a `git bundle`
   of `HEAD` and `refs/remotes/origin/main` (plus any `--git-ref`), and an
   **export** of the source tree (below), which is what the guest mounts.
3. Admission, immediately before the clone: refuses (exit 75) while the pool is
   not `on` or a transition lock exists, while another `scratch-rivm-*` VM is
   listed, and when booting one more macOS guest would leave fewer than
   `--min-free-slots` (default 1) of the host's `--macos-vm-cap` (default 2)
   slots for the gates. With the defaults it starts only when no macOS guest is
   running. A leftover `scratch-rivm-*` VM whose recorded run-in-vm owner
   process is gone (pid and start time) is stopped, deleted and proved absent
   instead of refusing; one whose owner is alive, or that has no run-in-vm
   record, is refused.
4. Records the VM as a scratch VM (`scratch-rivm-<owner>-<UTC stamp>`, owner
   `run-in-vm:<owner>`, the owner pid and its start time, TTL = `--timeout` +
   30 min), so the launchd watchdog deletes it even if run-in-vm is killed with
   SIGKILL.
5. Takes a `tart-macos-vm` lease at `background` priority (10, the lowest) in
   the same lease store the lanes use, sized `--cores` (default 4) and
   `--mem-mb` (default 8192), smaller than a gate VM. A denial is exit 75. The
   clone runs under `leases.py guard-run` in its own process session (a timeout
   or signal kills the guard and its `tart clone` writer together), and
   `tart run` under `guard-exec`, as in the lanes.
6. Clones the golden (`pulp-build-runner:latest`) and sizes it, then **checks
   admission again** (a gate may have booted meanwhile; exit 75, the clone is
   deleted), boots it with the mounts below and a mandatory Softnet default-deny
   policy, and waits for an IP (120 s) and ssh (180 s). A boot failure's reason
   carries the tail of `tart run`'s own output (`tart_run_log_tail` in
   `--result-json`). The host must provide
   `~/.config/tartci/run-in-vm-network.json` (or
   `TARTCI_RIVM_NETWORK_POLICY`) with
   `{"version":1,"mode":"softnet","allow":["<DNS-or-relay-IPv4>/32", ...]}`.
   Missing, malformed, or unrestricted policy refuses before a VM is created.
7. Copies `/Volumes/My Shared Files/src` into a guest-writable `~/work`,
   rebuilds git history there from the bundle, resets the index to the host's
   commit so uncommitted host changes still read as changes, and commits a
   baseline. The patch is `git diff --binary` against that baseline.
8. Runs the command (argv quoted exactly, stdin `/dev/null`). Its stdout and
   stderr are copied to the caller's up to `--max-log-bytes` (default 64 MiB,
   then dropped and `log_truncated` set). Then streams the patch and the tar
   back over ssh, each capped by `--max-output-bytes` (default 512 MiB); their
   ssh stderr goes to a file, so a noisy guest cannot stall the stream.
9. While the VM runs, every 30 s it heartbeats the lease and checks for gate
   demand: if this lease is marked `preempted`, a live VM-lease waiter above
   background priority is registered in the lease store's `waiters.json` (lanes
   register there when `rank_vm_waiters` or fair share is on), or either read
   fails, it **yields**: tears the VM down and exits 79.
10. Stops and deletes the VM, proves it is gone (`tart list`, else the store
    directory), releases the lease and removes the scratch record and the
    scratch directory. Any clone attempt counts: a timed-out or interrupted
    clone is deleted and proved absent too. If deletion is not proved, the
    lease and the record stay, and the watchdog deletes the VM at its TTL.

`--timeout` (default 2700, at most 14400) bounds the whole run, export and boot
included, by wall clock; teardown runs after it.

### Exit codes

| Code | Meaning |
|------|---------|
| 0 | the command exited 0, every requested output was collected, the VM is proved deleted |
| 1 | the command exited non-zero; its own code is `guest_rc` in `--result-json`. Outputs were still collected |
| 2 | bad arguments; nothing was started |
| 75 | refused: another run-in-vm holds this host, the pool is not on, no macOS slot would stay free for the gates (before the clone, or again right before boot), a live run-in-vm VM is left over, or the lease store denied the lease. Retry later |
| 76 | export, bundle, clone, size, boot, IP, ssh, guest preparation, or the ssh connection itself (ssh rc 255) failed |
| 77 | the command ran but the patch or artifact stream failed or exceeded `--max-output-bytes` |
| 78 | the VM could not be proved deleted; its scratch record stays for the watchdog. Overrides every code but 2 |
| 79 | gate work started waiting for this host's capacity; the run yielded and the VM was torn down. Retry later |
| 124 | the `--timeout` wall clock ran out; the VM was torn down |
| 130 | SIGINT or SIGTERM; the VM was torn down |

A command that itself exits 255 reads as 76: ssh cannot tell the two apart.
Reasons in `--result-json` are printable text only (no terminal escapes).

### Isolation guarantees, and what they do not cover

- **Process.** The command runs in a separate macOS guest. It cannot read host
  process memory or any host process's environment (`KERN_PROCARGS2` does not
  cross the VM boundary), and the host never executes anything from the source
  tree. Its only work on it is `git rev-parse`, `git bundle create` and
  `git ls-files` (with `core.fsmonitor=false`, no system config), which run no
  hooks or filters from the tree, and copying files.
- **Filesystem.** The guest sees exactly these host directories, every one
  read-only:
  - `src`: a host-side **export**, not the work tree. It holds the files git
    would ship: tracked files as they are in the work tree (uncommitted edits
    included) plus untracked files that are not ignored. It never holds
    `.git`, ignored files (`build/`, `.env`, local configuration), or submodule
    checkouts (a submodule such as a private `planning/` is left out).
    Symlinks are copied as links and never followed. `--exclude` patterns
    (fnmatch on a relative path or any of its parent directories; a leading
    `/` anchors at the root) are applied on the host, so an excluded file is
    not readable in the guest at all. Anything a PR commits, or that sits
    untracked and un-ignored in the work tree, **is** visible to the guest.
  - `gitbundle`: the run's scratch directory, holding the bundle (only the
    named refs' history, not the repository config, hooks or other branches)
    and the export.
  - When present: `ccache-shared` (the gate ccache's shared store,
    `<cache_root>/ccache-layers-v1/shared`, a sibling of the legacy writable
    `ccache` directory, read through ccache's `read-only` remote),
    `fetchcontent`, `pip-wheelhouse` and `artifact-cache`.

  It never mounts the live work tree, the writable gate ccache directory, the
  configure-check cache, a home directory, `~/.config` or `~/.ssh`, so a run
  cannot write any host cache or plant anything a later job reads. The guest's
  own ccache and configure-check caches are guest-local and discarded with the
  VM.
- **Keychain.** No host keychain, certificate or signing material enters the
  guest.
- **Credentials.** None enter the guest. ssh runs with `-F /dev/null` (no user
  or system ssh config, so no `SendEnv`), `IdentitiesOnly=yes`,
  `IdentityAgent=none`, `ForwardAgent=no`, `ClearAllForwardings=yes`, no
  control socket, and an environment of `PATH`, `HOME` and `LANG` only;
  `SSH_AUTH_SOCK` is removed before anything starts. The host's
  `~/.ssh/id_ed25519` is used as the client key into the guest and never copied
  into it. GitHub App keys, cached installation tokens, `~/.config/pulp/secrets`
  and model credentials stay on the host; the caller pushes from the host with
  code it never executed, hooks off (above).
- **Network.** The guest is booted with Tart Softnet, a default-deny IPv4
  policy, and only the DNS or relay CIDRs in the host-owned run-in-vm policy.
  Tart's unrestricted shared NAT is never used as an isolation fallback. A
  missing policy refuses before clone, and a policy that allows `0.0.0.0/0` is
  rejected. The policy must include every destination needed by the command;
  network access is otherwise unavailable.
- **Persistence.** Nothing is writable on the host, and the VM, its disk, its
  build directory and the run's scratch directory are deleted at the end of
  every run.
- **Gate capacity.** A repair VM holds one of Apple's two macOS guest slots.
  With the defaults it boots only when both are free, re-checks right before
  boot, and yields (exit 79) as soon as gate work registers as waiting. Lanes
  that do not register waiters (neither `rank_vm_waiters` nor fair share on)
  give it no signal, so there it holds the slot until `--timeout` (default 45
  minutes).
- **Residuals.** What comes back (stdout, stderr, the patch, the tar) is
  attacker-controlled data: check and review the patch as above, extract the
  tar only as an unprivileged user into an empty directory, and do not render
  the logs in a terminal that trusts escape sequences.

Switching the Shipyard pass-runner's repair and operator lanes to this command
is owned by the m5s Shipyard session; this command does not change any lane.

## Leaked lane clones

`vm_reap` deletes a stopped clone of a loaded lane, `<runner>-<pid>-<n>`,
once its supervisor is gone and no state file or lease names it.

A clone left by a retired lane is a separate case. It is deleted only when
every one of these holds:

- **The retired lane's own state record names it.** A file
  `~/.tartci/state/<lane>/*.state.json` records exactly that VM, a `tart-*`
  provider, the same runner and the same supervisor pid. A name alone proves
  nothing: an agent's `pulp-m1-repro-20261016-1` is kept. m1 had kept
  `pulp-preamble-m1-target-06-99292-1` for two months, and its lane's state
  file still recorded it.
- **The name is shaped like this host's clone.** The runner carries the host
  id as one of its words, and starts with an allowed CI prefix or the host id.
- **Nothing tartci owns claims it.** It is not an image (no `:` tag), and the
  image pruner's ownership rule does not claim it: the fleet profile, a
  tartci config file or a LaunchAgent does not name it. An unreadable profile
  keeps everything.
- **It is truly abandoned.** Supervisor gone, no lease, stopped, and untouched
  for 24 h.

Deleting is off on each host until `~/.config/tartci/reap-retired-clones.enabled`
exists. Until then the digest lists the clone under
`orphans.retired_would_delete` and deletes nothing.

Roll out one host per day, in this order: m1, m5, m3, m5s. On each host, run
the dry run first and check that it names only clones you expect:

```sh
tartci doctor --reap --dry-run
touch ~/.config/tartci/reap-retired-clones.enabled
```

`--dry-run` changes nothing, even combined with `--fix`.

## Agents' stale Cargo target dirs

Agents' Cargo build caches under `~/agent-scratch` grow without bound. On m1
on 2026-10-16 they reached 246 GB and took the host down to 150 GB free. About
hourly, the watchdog (`scripts/agent_cargo_reap.py`) names every target dir
that meets all of these:

- Cargo made it: its `CACHEDIR.TAG` has the cache-dir signature and says it was
  created by cargo (pytest and ccache write the same signature).
- It is at most three levels under `~/agent-scratch`, reached without
  following a symlink.
- It is not under `~/agent-scratch/rcg`.
- Its newest build activity is at least 2 days old: the newest mtime across
  `debug/`, `release/`, their `deps/`, and every `.fingerprint` entry.
  `.fingerprint` itself keeps its first-build mtime.
- No process has its cwd or an open file inside it, per lsof. If lsof cannot
  be read, nothing is deleted.

The line it logs is `WARN agent-cargo: <N> stale Cargo target dir(s), <GB>:
<path> <GB> idle <d> d; ...`. It deletes those dirs only on a host where
`~/.config/tartci/reap-agent-cargo.enabled` exists.

Enable it one host at a time, after a dry run, starting with m1:

```sh
scripts/agent_cargo_reap.py --dry-run      # from the installed generation
touch ~/.config/tartci/reap-agent-cargo.enabled
```

Rollout: m1 opted in at 09:09Z on 2026-10-16. Its dry run named nothing: the
only CACHEDIR.TAG dirs there were two pytest caches, which the reap skips. m5,
m3 and m5s stay report-only until their own dry runs are reviewed.

## Git maintenance on shared object stores

Every agent worktree of a repository shares one object store, and any git
command can start `git maintenance run --auto` or `git repack` in the
background. On m3 around 07:15Z on 2026-10-16, 53+ of them ran at once on
`<checkout>` and the load reached 207. Three parts handle
this (`scripts/git_maintenance_guard.py`):

- **Check (every watchdog pass, report only).** More than 3 `git
  maintenance`/`repack`/`gc` processes on a host logs `WARN git-maintenance`,
  naming each repository with its count and the oldest process.
- **Enforce.** For each repository listed in
  `~/.config/tartci/git-maintenance.repos` (one absolute path per line), set
  `gc.auto=0`, `maintenance.auto=false` and `gc.autoDetach=false`. The fleet
  installer and every nightly run do this. Without the file it is a no-op.
- **Nightly.** Off unless `~/.config/tartci/git-maintenance.enabled` exists.
  Once a day it runs exactly one `nice -n 19 taskpolicy -b git maintenance run
  --task=gc --task=loose-objects` per listed repository, one at a time behind
  a lock. Pruning is pinned with `-c gc.pruneExpire=2.weeks.ago -c
  gc.worktreePruneExpire=3.months.ago`, so a repo config of `now` can never
  prune objects that concurrent agents just wrote. It defers in any of these
  cases:
  - a gate lane is mid-job or its state is unknown;
  - any other git maintenance, repack or gc process is running;
  - the 1-minute load is above twice the core count.

Enable it on m3 first:

```sh
echo "<checkout>" > ~/.config/tartci/git-maintenance.repos   # the shared checkout, absolute
scripts/git_maintenance_guard.py enforce
scripts/git_maintenance_guard.py nightly --dry-run
touch ~/.config/tartci/git-maintenance.enabled
```

## M3 disk-denial worktree recovery

The private M3 profile may declare the strict `merged-main-v1` worktree-cleanup
provider. It runs only after the M3 Tart-store preflight or current lease
attempt reports an exact disk-only capacity denial. The checked-in default is
`apply = false`; changing
it requires integration review and a new signed fleet cohort. CPU, RAM, probe,
malformed, and persisted/stale denials never trigger it.

The provider takes one nonblocking lock, fetches the exact current `origin/main`
from the literal canonical HTTPS remote under isolated Git configuration, and
requires a complete fail-closed system `lsof` observation. It retains primary,
detached, locked, dirty, active,
unmerged, ambiguous, or branch-mismatched worktrees. Apply mode durably
checkpoints before and after every removal and stops as soon as measured free
space reaches the denial target. A removal uses non-forced
`git worktree remove`, retains the branch at the same HEAD, and is immediately
verified. Any ambiguity stops the batch; admission remains denied. The atomic
receipt under the disk-admission state directory records bounds, before/after
capacity, fetched main SHA, dispositions, removals, branch proofs, and whether
one exact admission retry is eligible.

## Cross-host build disagreement (probable cache poisoning)

`tartci doctor build-disagreement` flags a gate host whose Build step fails to
compile or link what another gate host builds green: the signature of a
poisoned shared compiler cache. Read-only, never schedules, default off. Rules,
detection floor, enablement and remedy: [build-disagreement.md](build-disagreement.md).

#### Install-time interpreter pin

On macOS fleet installs, the installer resolves one regular interpreter, probes api.github.com through that exact path, and records it as TARTCI_PYTHON. LaunchAgents, sealed TartCILauncher lane bundles, and the ghapp token minter carry the same path; TARTCI_RENDER_PYTHON is the render-time handoff used while building a launcher. A probe failure names the interpreter and must be repaired before admission.

### Pinned interpreter (`host.python`)

A profile's `host.python` names the one interpreter the host runs: an absolute
path, never a PATH search. The installer uses it over `TARTCI_PYTHON`, the old
pin and any search, refuses the install if it is missing, renders it into
every lane as `TARTCI_PYTHON`, and writes it to `~/.config/tartci/python.pin`.
LaunchAgents rendered without their own `TARTCI_PYTHON` (the watchdog,
reclaim, self-update) resolve through that pin. Any LaunchAgent tartci ships
(every template and rendered lane sets `TARTCI_LAUNCHD=1`; an older agent is
recognised by its `com.danielraffel.*` label, though a wrapper such as
Homebrew's GNU `timeout` resets `XPC_SERVICE_NAME` to `0`) with neither
refuses to run, unless its installed fleet lanes carry an absolute
`TARTCI_PYTHON`: that bootstraps a host whose pin was never written (m3 and
m5s, 2026-10-15, where the self-update agent was refused before the install
that writes the pin could run). The bootstrap applies to every tartci
LaunchAgent on such a host (watchdog, relay, reclaim, reap and self-update),
each running the binary its lanes already run; when lanes disagree, the newest
lane plist wins. Each use logs `no ~/.config/tartci/python.pin: <job> uses the
fleet lanes' interpreter <path>`, and `tartci doctor fleet` reports a managed
host without a pin (`python_pin_missing`) or with one that names no executable
(`python_pin_unusable`), so a host cannot stay on the bootstrap unnoticed.
Otherwise it refuses to run
and logs `refusing an unpinned interpreter`; it never takes whatever
`/opt/homebrew/bin/python3` is today. The helpers that otherwise fall back to
`/usr/bin/python3` when no TOML-capable interpreter exists (status, reclaim,
governor, the network relay, job claims and the rest of
`tartci_toml_exec_or_python3`) do so only in an operator's shell; under a
LaunchAgent the refusal stands. Interactive commands keep the search.

Why: macOS privacy grants follow the binary. On m5s (2026-10-15) the watchdog
picked Homebrew Python 3.15, Local Network was denied to it, and every LAN
probe failed with `EHOSTUNREACH` while the tailnet worked. A Homebrew upgrade
replaces the binary and needs a fresh grant, so pin a path an upgrade does not
replace, and grant Local Network once for that binary.

The fleet pins Homebrew `python@3.12` 3.12.13_2, and every host runs `brew pin
python@3.12` so `brew upgrade` neither replaces that binary nor removes its
Cellar directory. To change the interpreter deliberately: `brew unpin`, install
the new one, set `host.python` to its absolute Cellar path, self-update, then
grant Local Network for the new binary (System Settings > Privacy & Security >
Local Network, entry "Python"). If the pinned binary vanishes anyway, the pin
fails closed: every tartci LaunchAgent refuses to run rather than fall back.

A refusal is loud: the job's log gets `refusing an unpinned interpreter` (or
`the pinned interpreter … is unusable`), the first refusal is recorded in
`~/.tartci/state/interpreter-refused`, and the watchdog opens
`[tartci] <host> refused to run an unpinned interpreter` (class
`interpreter_unpinned`), which closes itself once the installer writes a
working pin and removes that record.

Changing the lane interpreter is gated. Before an install moves the lanes to
a different binary, it starts that binary as a launchd job, the way the lanes
will run it, and has it write, read back and remove one file in the profile's
`tart_home` within 60 s (`scripts/interpreter_preflight.py`). macOS grants
(Full Disk Access, Files & Folders > Removable Volumes, Local Network) belong
to the binary, so a new one that was never granted waits on a consent nobody
answers. If the preflight fails, the install keeps the interpreter the lanes
run now, records `~/.tartci/state/interpreter-switch-refused`, and the
watchdog opens `[tartci] <host> kept its lane interpreter: <new> failed the
launchd preflight` (`interpreter_switch_refused`), naming the grant; it closes
once a later install switches or no switch is attempted. A self-update
rollback reinstalls with the interpreter the previous generation's lanes ran
and restores its `python.pin`, never the new generation's: it passes
`TARTCI_ROLLBACK_PYTHON`, which outranks the snapshot profile's `host.python`
(that profile may name the switch the preflight refused, and it is not
rewritten because a sealed launcher's policy digest covers it). A rollback is
not preflighted; it restores a binary the lanes already ran. The installer
honours `TARTCI_ROLLBACK_PYTHON` only when it equals `python.pin` (self-update
pins it first) or an installed lane's `TARTCI_PYTHON`, and refuses any other
value, so a stray export cannot skip the preflight. When the watchdog itself is refused,
`tartci launchd heal` still runs that alert alone under `/usr/bin/python3`
(`scripts/interpreter_alert.py`, stdlib only; Homebrew never replaces it) and
then exits 127, so a host with a broken pin reports it instead of going
dark. `tartci doctor fleet` reports a loaded watchdog or self-update agent
whose last exit is nonzero (`host_agents_failing`; 127 is a refusal).

The sealed launcher (`TartCILauncher.app`, on hosts whose Tart store is on an
external volume) carries the same kind of grant: Removable Volumes belongs to
the app, and replacing the app can reset it. Without it the helper blocks in
`open()` on the store and no lane starts. So:

- The installer leaves an identical live launcher in place. A same-generation
  reinstall, a retried install or a rollback whose bundle matches the live one
  byte for byte does not replace it (`launcher: unchanged, left in place`).
- **Automatic acknowledgement (default, plan item 12).** Self-update
  acknowledges a launcher change by itself, before any drain, when all hold:
  the target commit is on tartci `origin/main`; the new launcher is for the
  installed app's Team ID (v2: the signing certificate's team against the live
  app's `codesign -dv` TeamIdentifier; v1 and v2: the built bundle must pass
  `codesign --verify --strict` and carry the same TeamIdentifier, checked
  before the drain); it is not a `[fleet_source]` refresh or the move from v1
  to v2; and this target has not already failed automatically on this host.
  The receipt's `launcher_ack` records the mode, reason, target, key and both
  Team IDs, and its `launcher-ack` step says why an acknowledgement was or was
  not automatic.
  - A built launcher for another team, or one that does not verify, refuses
    before the drain and holds the target (`team_mismatch`); the refusal
    prints the manual ack.
  - If the automatically applied launcher then fails its volume probe (a lost
    Removable Volumes grant), self-update rolls back to the previous
    generation, whose byte-identical launcher keeps its grant, and holds the
    target in `~/.tartci/state/self-update/launcher-auto-apply.json`
    (`probe_failed`). The receipt is `rolled_back` with
    `launcher_consent_lost: true`, `tartci pool status` prints
    `self-update: LAUNCHER CONSENT LOST ...` with the remedy and the ack
    command (fleet-liveness alerts on it), and an issue opens
    (`[tartci] <host>: launcher auto-apply rolled back; ...`). It does not
    retry that target; a newer target is tried automatically once. To take the
    held target by hand: write the printed ack, and once it installs grant
    Removable Volumes and run `tartci pool on`.
  - A slow store volume is not a lost grant: that probe failure still stops
    with the host off, as below.
  - Owner override: `[launcher] auto_apply = false` in
    `~/.config/tartci/self-update.toml` makes every launcher change wait for
    the manual ack again; `tartci fleet-macos self-update --pause <reason>`
    stops all updates.
- With auto-apply off, or when it does not apply, self-update refuses, before
  any drain, to install a commit that would replace the launcher until an
  operator acknowledges that commit, and opens
  `[tartci] <host>: grant Removable Volumes to TartCI Launcher before
  self-update installs <commit>` (`launcher_consent_needed`). Every TartCI
  commit seals a new bundle, so each such update needs this step:

  ```sh
  echo <commit> > ~/.config/tartci/launcher-change-ack   # allow this one update
  # right after it installs: System Settings > Privacy & Security >
  # Files and Folders > TartCI Launcher > Removable Volumes (on)
  ```

  The key is the commit, not the bundle digest, because each build is re-signed
  with a new timestamp. The issue closes once the change is acknowledged.
- On a **launcher v2** host (opt-in, `docs/macos-dynamic-fleet-worker.md`) the
  app is stable, so most updates need no acknowledgement. Before any drain
  self-update compares what the target would build against the live app:
  the inputs digest (`main.swift`, `Info.plist`, `policy.json`), the signing
  identity (the live app's certificate while the dedicated keychain holds it,
  else the keychain's one Developer ID identity) and the team (the signing
  certificate's own Team ID, which must be the profile's `launch_helper.team_id`;
  a certificate for another team refuses before any drain). All three equal:
  no build, the app stays, and the update only writes and signs the new
  generation's launch set and moves the pointer. Any difference, or the move
  from v1, is a launcher change; the receipt's `launcher` step (and the plan)
  says which of the three differed, and the acknowledgement is one exact line
  printed by the refusal:

  ```sh
  echo 'v2 inputs=<sha256> identity=<cert sha1> team=<TEAM>' > ~/.config/tartci/launcher-change-ack
  ```

  An acknowledgement for any other inputs, identity or team, or a v1 commit
  line, does not cover it.
- A v2 rollback points the launcher back at the previous generation when its
  signed launch set still verifies with the same lanes, without signing
  anything. Otherwise it signs that set forward, which needs the dedicated
  keychain unlocked and a passing signing probe; if neither is possible it
  installs nothing unsigned and stops with the host off and the reason. A
  failed volume probe after a v2 update that did not change the app rolls back
  normally; stopping with the host off instead of rolling back applies only
  after a launcher change a person acknowledged (an automatic one rolls back,
  above).
- When the launch-helper volume probe times out, it times the same small write
  from its own (parent) process as a control. A fast control is reported as
  `helper blocked in open(); same-dir write from parent took N ms` with the
  grant to restore; a slow one as `volume I/O slow`.

The preflight proves a new interpreter once. A grant that is later revoked or
reset (a macOS update, `tccutil reset`, a box unticked) is caught by the
watchdog's hourly grant check (`scripts/interpreter_grant_check.py`). It starts
every interpreter the host runs now (each installed lane's `TARTCI_PYTHON`, and
`python.pin`, which the watchdog, self-update and pool-on run) as a one-shot
launchd job that writes, reads back and removes one file in `TART_HOME` within
30 s. It probes the exact path the lanes carry, so a mise-installed Python is
covered as soon as lanes use one. A failure records
`~/.tartci/state/interpreter-grant-lost`, logs `WARN interpreter-grant`, and
opens `[tartci] <host> lane interpreter can no longer use the VM store:
<binary>` (`interpreter_grant_lost`), naming the binary macOS attributes the
access to and the grant. It never takes the host off. The issue closes on the
next passing check; to re-check at once, remove
`~/.tartci/state/interpreter-grant-check.json` and kickstart the watchdog.

The check is off unless `~/.config/tartci/interpreter-grant-check.enabled`
exists on that host. It probes at most three interpreters per run and records
the probe time (`probe_seconds`) in the check's state file. Turning it off
closes any open issue. Enable it one host at a time: m1 first, then m5, m3 and
m5s. After each host's first run, confirm two things before enabling the next:
the watchdog log has no `WARN interpreter-grant` line, and the state file lists
the lanes' interpreters with an empty `failed`.

```sh
touch ~/.config/tartci/interpreter-grant-check.enabled
launchctl kickstart -k gui/$(id -u)/com.danielraffel.tartci.launchd-watchdog
cat ~/.tartci/state/interpreter-grant-check.json
```

### Pinned mise (`[mise]`)

A profile's `[mise]` table names one exact mise build: `version`, the absolute
`path` it is installed at (the path contains the version, so two pins never
share one), and its `sha256`. It is the binary Pulp's toolchain manifest pins
(`tools/toolchain/manifest.toml` `[mise.binary]`): built from source once,
copied between hosts by digest, never installed by Homebrew and never
self-updated (its `lib/mise-self-update-instructions.toml` points at
`pulp deps update mise`).

The installer verifies it (`scripts/mise_pin.py check`) right after validating
the profile, before any LaunchAgent, receipt or pin changes. A missing binary,
a different sha256, or a `--version` that is not the pin refuses the install
with exit 3 and one line naming the path, the expected and found values, and
the fix (copy the binary from a host that has it, then confirm its sha256).
After the interpreter pin it records `~/.config/tartci/mise.pin` (JSON:
version, path, sha256, verified_at). A profile without `[mise]` removes that
file, so deleting the table is the rollback.

The pin changes nothing a lane runs: no PATH, no shims, no tools. Moving a lane
to mise-provided tools is a separate, flagged step, and a new tool binary goes
through the same launchd preflight as a new interpreter first (macOS grants
belong to the binary). Rollout is one host at a time: m1's profile carries the
table first; m5, m5s and m3 follow only after m1's step.

Moving the pin to a new mise release keeps that order per host: put the new
binary at its versioned path and confirm its sha256 first, then merge the
table change. The reverse order makes that host's next install refuse until
the binary arrives. Leave the previous binary installed: rolling back is
restoring the table's previous three values, with nothing to copy back.
While no lane runs mise, a pin move starts no launchd job, so there is nothing
to preflight. Once a lane runs mise or its tools, a new mise path is a new
binary to macOS: run it once as a launchd job, the way the lane will, before
the table moves, and keep the old pin if it does not finish within 60 s
(`scripts/interpreter_preflight.py` does this for lane Pythons only).

A pinned toolchain never queries for updates. `mise_pin.py` asks the binary
its version with `MISE_DISABLE_UPDATE_WARNING=1`, because `mise --version`
otherwise asks GitHub for a newer release. A profile's `[rustup]` table (`path`
to the host's rustup, `auto_self_update = "disable"`) makes the installer run
`rustup set auto-self-update disable` and read rustup's `settings.toml` back:
without it rustup checks for, and by default installs, a newer rustup on every
`toolchain install` or `update`. A failure refuses the install with exit 3,
naming the recorded value and the fix. A profile without `[rustup]` leaves the
host's rustup as it is; undo the setting with `rustup set auto-self-update
enable`.

## Reading lease waits

`tartci leases acquire` journals one `acquire_outcome` row per call to
`<store>/events.jsonl` (granted, denied or timeout, with `wait_secs` from the
first attempt, or from `--demand-since` when the caller passes it), not one
row per 2-second retry. A VM lane that retries from its own loop with
`--waiter-id` records only the grant that ends the loop. `tartci leases stats
[--since 24h] [--json]` aggregates the rows per class and kind: count,
granted, floor share, timeouts and p50/p90 wait, next to current capacity. A
high floor share or a p90 that climbs while capacity sits full means the caps
are too tight for the demand; a p90 near zero with idle capacity means agents
get cores at once. The journal keeps one previous generation (about 8 MB), so
`--since` beyond a few days may be truncated on a busy host.

## Keeping builds and caches on the external volume

m3 and m5studio keep build trees, ccache, dependency sources and tool caches on
an external APFS volume (each host's own `/Volumes/<name>`); only m1 and m5
use the internal disk. m5studio's internal Data volume reached 98% on
2026-11-17 with `~/Library/Containers` at 159 GB, `~/.codex` 22 GB, `~/.pulp`
21 GB and `~/.android` 16 GB, and tripped `fleet_ready`.

**Policy.** When enabled, a host's fleet profile sets `[host] external_root` (the host's own
`/Volumes/<name>`; it must contain `tart_home`). `[host] external_only_mode` is `report` only: `tartci leases acquire` for a host
build warns on stderr, admits, and journals an `external_only_policy` /
`would_refuse` row in the lease store's `events.jsonl`. The policy runs once per acquire,
never fails an acquire (any error admits with a warning), and reports any path
that resolves, after symlinks, to the internal data volume, naming the path and
the fix. The refusing code path (exit 78, reason `external_only_internal_path`,
never retried by `--wait-secs`) exists but is disabled; when enabled it also
refuses (reason `external_only_device_unreadable`) if any judged path cannot be read,
because an unreadable path cannot be proven external. No shipped host profile
sets `external_root` yet: opting a host in is a separate data change. Judged:
`--build-dir` and `--cache-dir` (repeatable), `TARTCI_BUILD_DIR` (with no build
dir declared, the working directory stands in), `CCACHE_DIR` or the `cache_dir`
of the file `CCACHE_CONFIGPATH` names or of ccache.conf (or ccache's default
dir once it exists), `CPM_SOURCE_CACHE`, `FETCHCONTENT_BASE_DIR`,
`PIP_CACHE_DIR`, `UV_CACHE_DIR` (pip's and uv's default dirs are judged once
they exist and the variable is unset). A
path under an unmounted external volume is reported too, so a build cannot write
a copy of the cache to the boot disk. VM leases are not judged here (the disk
axis judges their store). Callers that know their build dir pass `--build-dir`.

Read-only audit on any host, and the defaults for unset caches:

    python3 scripts/external_only_policy.py check
    python3 scripts/external_only_policy.py exports   # export lines under <root>/caches/

**Refuse-mode checklist (follow-up; refuse is not reachable from config).**
Gate leases need no exemption but their callers must pass `--build-dir` (the
working-directory stand-in would otherwise refuse them); a free-form `--kind`
ending in `-vm` currently skips the check; judging should compare against
`external_root` and fail closed when the internal device cannot be read; callers
must treat exit 78 as terminal and surface stderr; and `cache_root` (below) must
be moved. Decide the flip from the `would_refuse` journal rows.

The m5studio profile now points `cache_root` at its external volume's
`/ci/pulp-ci` directory,
which keeps new gate writes on the VM-store volume. The former
`~/.cache/pulp-ci` directory is left untouched. After the lanes are idle and
the new cache has been verified, the operator may remove that old directory to
reclaim internal disk space.

**One-time migration (owner runs it; nothing here deletes data).** Stop the
writers first (no build, no `pulp dev`, no lane mid-job on the paths moved).
Set `X` to the host's external volume.
Each step copies, verifies, renames the old directory aside and symlinks; the
`*.pre-external` directories are what you delete later to actually free space.

    X=/Volumes/Example   # the host's external volume
    # An unmounted X would be created on the internal disk and the caches copied onto it.
    mount | grep -q " on $X (" || { echo "$X is not a mounted volume"; exit 1; }
    move() {  # move SRC DEST
      src="$1"; dest="$2"
      [ -d "$src" ] && [ ! -L "$src" ] || { echo "skip $src"; return 0; }
      mkdir -p "$dest" && rsync -a "$src"/ "$dest"/ &&
        diff -rq "$src" "$dest" >/dev/null &&
        mv "$src" "$src.pre-external" && ln -s "$dest" "$src" && echo "moved $src"
    }
    move ~/.pulp/sdk-dev            $X/caches/pulp/sdk-dev
    move ~/.pulp/sdk                $X/caches/pulp/sdk
    move ~/.pulp/sdk-source-dev     $X/caches/pulp/sdk-source-dev
    move ~/.cache/vellum-gates      $X/caches/vellum-gates
    move ~/Library/Caches/uv        $X/caches/uv
    move ~/Library/Caches/Pulp      $X/caches/Pulp
    move ~/Library/Caches/org.swift.swiftpm $X/caches/swiftpm
    move ~/Library/Caches/go-build  $X/caches/go-build
    move ~/.android                 $X/caches/android

Caches that take an environment variable are better pointed than symlinked.
Add to the interactive shell profile and the agent launcher environment (the
`exports` command above prints the cache ones):

    export CCACHE_DIR=$X/caches/ccache        # m5studio and m3 already set this in ccache.conf
    export CPM_SOURCE_CACHE=$X/caches/cpm
    export FETCHCONTENT_BASE_DIR=$X/caches/fetchcontent
    export PIP_CACHE_DIR=$X/caches/pip
    export UV_CACHE_DIR=$X/caches/uv
    export HOMEBREW_CACHE=$X/caches/Homebrew
    export GOCACHE=$X/caches/go-build

Then verify, and only after a day of green builds delete the `*.pre-external`
directories one by one:

    python3 scripts/external_only_policy.py check
    df -h /System/Volumes/Data
    du -sh ~/.pulp/*.pre-external ~/.cache/*.pre-external ~/Library/Caches/*.pre-external

Do not symlink the profile's `cache_root`: lane start refuses a symlinked cache
root. Restart m5studio's lanes at an idle boundary after applying the profile.
The old `~/.cache/pulp-ci` directory is a stale copy that its operator can
remove after verifying new runs use Atelier. On m3 the real root is already
external and its stale `~/.cache/pulp-ci` copy can likewise be removed by its
operator.

Leave `~/.codex` and `~/Library/Containers` alone: `~/.codex` is written by live
agent sessions (move it only with every session stopped), and the containers hold
app data. The largest on m5studio is `com.utmapp.UTM` (157 GB of VM disks);
moving those is done from UTM, by their owner. Stale leftover: with ccache's
`cache_dir` on the external volume, `~/Library/Caches/ccache`
(5 GB on m5studio) is unused and can be removed by its owner.

## Host mount checklist (Orchard `HostDirPolicy`)

Every host directory a guest mounts is judged against the policy Orchard
applies to `--dir` mounts (`HostDirPolicy`: deny by default, a prefix
allowlist, read-only where possible, no `..`, no symlinks). Reviewed against
`providers/tart-macos/runner.sh` (`tart_dirs`) on 2026-11-30:

| Mount | Deny by default | Named exactly (no `..`, no link) | Read-only |
|---|---|---|---|
| `ccache` (legacy) | mounted only for a shared-cache boot; release-tier boots mount nothing | lane roots: physical path must equal the named path (`tartci_lane_cache_root_refusal`) | no, by design (the guest writes it); replaced by the read-only layer under write isolation |
| ccache layer | attached only when the layer boots | layer code | yes |
| `configure-checks` | as `ccache` | as `ccache`, plus `tartci_shared_cache_tamper_refusal` checks its contents | yes under write isolation, otherwise no |
| `fetchcontent` | always mounted, as a snapshot in `tartci-fetchcontent-snapshots` beside the operator-set root, never the live cache | operator-set root; a linked snapshot directory is refused | yes |
| `pip-wheelhouse` | mounted only when it holds a wheel | **`.`/`..` and a linked directory refused** (`pip_wheelhouse_ready`) | yes |
| `artifact-cache` | mounted only when it holds a mirror or blob | **`.`/`..` and a linked directory refused** (`artifact_cache_ready`) | yes |
| `google-chrome`, chrome-for-testing | mounted only for a verified install | digest-verified install | yes |

Open items, deliberately not changed: there is no central prefix allowlist (each
root comes from the host or lane profile, which `macos_fleet_lanes.py` validates
as a normalized absolute path below `host.home` or a volume; the `TARTCI_*_DIR`
overrides are operator environment and are trusted), and ancestors of a shared
directory may be links (only the named directory itself is refused), because a
host cache that sits behind a linked parent would otherwise lose its mount
silently. Add a mount only with a row here.
