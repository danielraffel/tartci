# tartci reference

This page describes the parts of TartCI that matter when you operate a host:
resource admission, serving behavior, diagnostics, and environment variables.
Start with the [README](../README.md) for the overview, the [runbook](runbook.md)
for host setup, and [Prepare VM images](prepare.md) for image commands.

## What tartci provides
- **macOS + Linux** via **[Tart](https://github.com/openai/tart)** (Apple Virtualization): native speed, CoW
  clones, host-mounted ccache warm across clones.
- **Windows** via **standalone QEMU** (hvf): AVF can't install Windows (no inbox
  virtio-blk driver; black installer display), so Windows is first-class on QEMU
  with an NVMe disk + `ramfb` display.
- Host-mounted caches, SSH access + log collection, and a tiny metrics dashboard.
- **Host resource governance**: a per-host weighted lease store keeps builds and
  VMs from oversubscribing a shared Mac (see below).

### Host resource governance

**Drain a roaming host** with `tartci pool drain` (and bring it back with
`tartci pool on`; reserve `pool off` for an immediate stop;
`tartci pool status [--json]` shows state). This host-level switch writes the
native-build participation flag and a durable admission state. Drain refuses
new native leases and JIT registrations, lets an already assigned exact job
finish, and disables runner restart across reconnect/reboot. The persistent
Actions preamble runner requires a Shipyard routing hold plus authoritative
idle receipt before tartci will boot it out; without that receipt drain remains
pending and exits nonzero. The current supported Shipyard CLI does not produce
this receipt; do not create it by hand. Persistent-runner drains therefore stay
fail-closed until an authoritative producer is deployed. `pool off` remains
immediate and may terminate work.

**How the slots were used** comes from `tartci pool status --usage [--range 24h]
[--until TS] [--json] [--peer HOST=SSH_TARGET]` (read-only; `pool status` prints
a one-line summary). From the lane event logs it reports per lane, host and
fleet: slot occupancy (VM-minutes against slots x window), idle-with-demand (a
lane saw matching queued work, did not boot, and a VM slot was free), full-host
wait, VMs discarded without a job by cause, lease denials by axis and lease-fit
hold time. Demand is sampled by the per-poll `demand_waiting` event; before it
existed only the yield branches sampled demand, so older windows are a lower
bound and the report says so. Per-job VM CPU and IO are not sampled by tartci
and are omitted. `--peer` pipes the script to the peer's `python3`, so a peer
needs no tartci update to be read.

**Current eligible capacity** can be exported as a digest-bound, observation-only
receipt with `tartci fleet capacity --repo OWNER/REPO --target LABEL --json`.
The `tartci.fleet-capacity/v1` record binds the counts to the exact host boot,
TartCI generation, the profile digest used by the measured gate-supply report,
and the embedded gate-supply evidence/census. It has a short `valid_until`
interval and fails closed when the pool, heartbeat, lease store, or Tart
inventory cannot be verified; an unknown report is never treated as zero
capacity. If the command itself cannot read a report it emits an explicit
unknown receipt with the same identity and digest fields, so downstream
metrics can retain the gap. A readable inventory still applies the VM cap,
live reservations, and lease-fit limit; `free` is the minimum of those
verified bounds, not a promise that a later admission will succeed. The
record is an integrity-bound local observation, not an
authenticated attestation (`auth_method` is explicitly `untrusted_local`). The
command only reads local state. It does not route jobs, change leases, or open
admission. Shipyard can import these receipts later to measure fleet capacity
without inferring it from queue behavior.
Profile snapshots and the stricter blocked-lane checks apply only to capacity
receipts. Placement supply still reports known blocked lanes as zero free
slots; profile snapshot drift does not change its fallback decision.

**Where a VM's slot time went** is the report's `lifecycle` block. A macOS
lane writes one `vm_lifecycle` event per VM that reached a runner, at teardown
(`providers/tart-macos/lifecycle.lib.sh`), with each phase in seconds:
`pre_clone` (admission, job claim, lease wait; no VM yet), `clone`, `boot_ip`
(clone done to an address), `ip_ssh`, `prep` (SSH to JIT mint: preflights and
the admission boundary), `register` (mint to "Listening for Jobs"), `idle`
(listening to "Running job:", or to the runner's exit when unserved), `job`,
`teardown` and `total`, plus `served`, `warm` and `rc`. A warm handoff has no
clone or boot phases. The report gives per phase the VMs, total and median
seconds, the job share of VM seconds (clone through teardown) and the overhead
per served job, per host and fleet-wide. The runner log is read every 5 s, so
`register` and `idle` are host-observed to within 5 s. VMs discarded before a
runner write no event and stay in the discard counts; a host on a tartci
without the event reports none rather than zero overhead. With
`TARTCI_RUNTIME_MEASURE=1` the same phases are also `lc_*` rows in the VM's
`timing.tsv`.

The support LaunchAgents a host carries (reclaimer, artifact-cache refresher,
keychain unlocker, schedule backstop, reuse canary, launchd watchdog, reaper)
are declared in its fleet profile's `[support_agents]` table and compared after
every self-update; see [`launchd/README.md`](../launchd/README.md#declared-support-agents).

Both `drain` and `off` run a **capacity floor** first
(`scripts/capacity_floor.py`): they refuse when no host other than this one
serves a required gate label, because that mutation takes the label to zero
runners and stalls every pull request waiting on it. Another host serves a
label when it has an online runner carrying it, or when it declares a lane tier
for it in `fleet/advertised-labels.json` and its own `pool status --json`, read
over SSH, proves it is live and minting on demand (fleet runners are ephemeral,
so an idle fleet registers none), and its launchd watchdog's
`~/.tartci/state/store-health.json`, read over the same SSH, says its Tart store
is `healthy` and was written within 30 minutes. A peer whose store is
`draining` or `suspect` (a TCC wedge, a stalled volume) admits no VM however
healthy its pool reads, so it does not count, and neither does a missing,
unreadable or stale reading. The self-update drain check applies the same test
to the hosts it counts as covering. The refusal names the label, the host, and
every declaring peer with why it did or did not count; `--allow-last-serving-host` proceeds anyway. An
indeterminate answer (an unreadable runner scope, an unresolvable host
identity) refuses too, since it cannot tell "another host is serving" apart
from "nobody is". A later `pool on` restores only the exact
dynamic and persistent services named by the verified fleet profile receipt;
it does not revive arbitrary `actions.runner.*` plists or legacy Tart controllers.
See the runbook.

On a host whose governed budget supports two full macOS guests, use
`tartci gate-slot2 install` to preview the canonical event-class slot-2 profile.
Apply it only while the pool is drained/off; `tartci pool on` then loads both
managed supervisors. See `launchd/README.md` for the collision, routing, and
rollback contract.

Shared Macs run CI validation, local builds, and VM runners on the same
hardware. Without a shared budget they oversubscribe on CPU or memory. tartci
is the per-host governor:

- **Weighted lease store** (`scripts/leases.py`): builds and VM runners acquire
  a lease before starting. Priority classes (`background` < `build` < `vm` <
  `runner` < `gate`) order contention, and a reserved gate-core headroom keeps
  the required `macos` gate schedulable even when non-gate work fills the host.
- **One governor config per host**: `~/.config/tartci/governor.toml`, edited
  with `tartci governor set KEY=VALUE` and read with `tartci governor
  show|explain|fleet`. Builds declare a class (`interactive`: someone is
  waiting, normal QoS, never floored; `background`: validations, capped share),
  and with per-host `dynamic_lending` an interactive build borrows idle
  gate-reserved cores that any gate lease preempts by QoS. See
  `docs/runbook.md`, "Host resource governance".
- **Memory as a second admission axis**: leases carry a memory weight
  (`--mem-mb`, capacity via `--capacity-mem-mb`); admission is
  `min(core-budget, memory-budget)`, so a build that would exhaust RAM is refused
  even when CPU is free. Legacy core-only records are estimated as
  `cores × per-job memory` so a mixed store never over-admits.
- **Disk growth as a per-volume admission axis**: VM runners reserve their
  worst-case writable growth in the same locked transaction as cores and
  memory. Admission retains a free-space safety floor after active reservations
  plus the new request, keyed by filesystem device so two supervisors cannot
  independently pass a stale `df` check. The defaults are a 25 GiB floor and a
  configurable 24 GiB VM growth allowance, sized above the roughly 19 GiB
  observed Pulp full-gate growth. Shared ccache and baked CoW dependencies stay
  outside this accounting and are not copied per job.
- **Role profiles** (`scripts/host_profile.py`): each host derives a role from
  its cores + `hw.model`: **dedicated-builder**, **dev-overflow**, or **light**,
  each with both a core budget and a memory budget. `tartci host-profile` emits
  the derived budget (`PULP_BUILD_JOBS`, `PULP_BUILD_MEM_BUDGET_MB`) that a
  consumer's build wrapper reads.
- **Agent surfaces**: `tartci host-profile` (derived budget), `tartci leases`
  (inspect/acquire/release the store), `tartci status` (provider/capacity/role
  state, macOS guest occupancy against Apple's two-guest cap, free space on the
  volumes the reclaim janitor scans, and whether each janitor -- the disk
  reclaimer and the VM reaper -- is installed and loaded on this host), and
  `tartci profile validate`
  (check lane selectability).
- **One scheduler path**: GitHub Actions distributes label-matched jobs,
  Shipyard supervises queue progress, and Tart CI provides governed local VMs.
  Orchard is not part of the supported or operational fleet path. Upgraded
  shadow hosts must run `scripts/disable_orchard.sh --apply` to remove both
  retired LaunchAgents.

Deep setup (onboarding a host, role derivation, and pool verification) lives
in [`docs/runbook.md`](runbook.md).

## Command overview
```bash
./tartci doctor           # report host prereqs + golden/bench stores (always safe)
./tartci doctor --reap --json    # report owned stale CI VM/runner residue
./tartci setup            # brew-install tart/qemu/sshpass + create local stores
./tartci bench windows    # clone the Windows golden → open in UTM for GUI/DAW testing
./tartci metrics report   # text build/cache table (or `metrics dashboard` for HTML)
./tartci status --json    # host-local provider/capacity/profile state for agents
./tartci host-profile --json  # derived role budget; read-only
./tartci network-profile status --json # opt-in per-host relay intent/drift
./tartci leases status --json # host-wide core/memory/per-volume disk reservations
./tartci profile plan normal-local-fast --repo OWNER/REPO --json
./tartci timings          # summarize per-job Windows/Linux VM timing.tsv files
./tartci runtime summary --repo owner/repo --run-id 123 --json
./tartci prepare linux     # bake/provision the Linux golden (Rosetta x64 smoke enabled)
./tartci up linux         # ephemeral Linux build+test of a ref (clone→build→ctest→discard)
./tartci up linux --target-arch x86_64   # cross-build x64 + run tests under Rosetta (SMOKE)
./tartci up macos --src /path/to/pulp     # ephemeral macOS build+test clone (host caches mounted)
./tartci up windows       # ephemeral Windows build+test (GPU-off default)
./tartci up windows --gpu # same bounded run with the published Windows Skia slice + plugin scan
./tartci serve linux      # serve the GitHub Actions pool: ephemeral per-job runner(s)
./tartci serve macos --once --labels self-hosted,macOS,ARM64,pulp-build-vm
./tartci serve windows --loop   # keep serving Windows jobs (throwaway overlay each)
./tartci windows run      # boot the Windows installer/single-operator VM (from-scratch)
./tartci windows optimize # prewarm/validate the booted Windows golden before tagging
./tartci goldens list     # canonical Windows golden + drift / prune candidates
./tartci goldens sync --to HOST --prune     # Windows: push the canonical golden to a host over the fastest link, verify, repoint + reload its runner, prune old
./tartci goldens sync --from HOST           # Windows: pull the canonical golden onto this host from a peer instead of baking
```
`tartci doctor`, `bench`, `metrics`, `up linux`, `up windows`, and `serve
linux|macos|windows` are wired today. `tartci status --json` and `tartci profile
list|show|explain|plan` are read-only helpers for Shipyard, Codex, Claude, or
other agents to answer where CI should run from machine-readable config.
Pool-serving VM runners acquire host-core leases before booting guests. The
lease size defaults to the host profile's `vm_pool_cores`; override per host
with `TARTCI_MACOS_VM_CORES`, `TARTCI_LINUX_VM_CORES`, or
`TARTCI_WIN_VM_CORES`. A fleet-macos lane can instead set `vm_cores_from =
"gate-reserve"` to size its VMs so all of its slots fit the host's gate
reserve. Set `TARTCI_VM_LEASES=0` only for operator-controlled
break-glass debugging. Tart-backed macOS/Linux runners apply the lease size with
`tart set --cpu` after cloning and before boot; QEMU Windows passes the leased
size through `-smp`.

macOS admission inventory is bounded by one shared
five-second budget so a wedged `tart list` or `tart get` cannot freeze every
supervisor on a host; override it with `TARTCI_TART_INVENTORY_TIMEOUT_SECS`.
A failed or timed-out listing gets one retry with a longer budget
(`TARTCI_TART_INVENTORY_RETRY_TIMEOUT_SECS`, default 15) and then reads as
`unknown`, never as a full host. New macOS clones wait until inventory can be
read again; existing VMs continue. The lane reports an `inventory-unavailable`
heartbeat and an `inventory_unknown` event. Reservation files still account for
clones and VMs already owned by a lane, but cannot prove Tart or storage is
healthy enough to admit a new clone.

A teardown whose guardian is terminal but whose `tart delete` was not proved
(`teardown_incomplete reason=delete_unproved`) no longer restarts the
supervisor. The lane keeps the VM as pending-delete with its lease and
reservation, so capacity stays occupied, and retries the delete (or a readable
`tart list --source local` that no longer names the VM) at the top of each loop
(`teardown_pending_delete` → `teardown_reconciled`). Only after
`TARTCI_PENDING_DELETE_MAX_ATTEMPTS` (default 5) failed retries,
`TARTCI_PENDING_DELETE_RETRY_SECS` (default 10) apart, does it fall back to the
fail-closed `exit 75` restart. A live guardian or a refused teardown still
restarts immediately.

The in-loop retry bounds `tart delete` at `TARTCI_PENDING_DELETE_TIMEOUT_SECS`
(default 60, at most 600), not the 5 s teardown step bound: deleting a large
clone on a loaded host can outlast 5 s, and a delete killed at the bound every
time never finishes. Its absence proof re-checks
`TARTCI_DELETE_PROOF_ATTEMPTS` times (default 3) with doubling backoff from
`TARTCI_DELETE_PROOF_BACKOFF_SECS` (default 2). When the listing itself times
out and the storage-health probe last found the store healthy, a missing
`$TART_HOME/vms/<vm>` directory under a store holding at least one VM
directory is also proof; an unhealthy, unreadable or empty store proves
nothing. The delete and the proof run as waited-on background children, so an
INT/TERM (pool off, self-update, reload) interrupts them at once and the
signal handler terminates them before cleanup, well inside launchd's exit
timeout. A heartbeat keepalive refreshes the `teardown-pending` phase while
they run. With the defaults a VM that stays unproved reaches the fail-closed
restart after about 7.5 minutes (5 attempts of up to 60 s delete, about 21 s
of proof and a 10 s pause), not about 2 minutes as before. Each
`delete_unproved` event carries `absence=absent|present|unreadable`. When the
retries are exhausted the lane records a `delete_unproved_incident` event and
an incident line before restarting.

Held-slot self-check: if no readable observation has shown the pending-delete
VM (listed by tart, or its directory in the store) for
`TARTCI_HELD_SLOT_SELF_CHECK_SECS` (default 300) while the lane has queued work
and the storage-health probe last found the store healthy, the lane releases
its lease and reservation itself and records a `held_slot_released` event and
incident line. A VM that is still listed, or whose directory still exists,
resets the clock and keeps its slot. With the defaults the check is reachable
from the fourth or fifth retry onward (about 5 minutes after parking): a
readable listing or a healthy store normally proves absence first, so it
fires only when every listing kept timing out and the directory proof could
not decide. Incident lines go to `~/.tartci/state/incidents.jsonl`
(`TARTCI_INCIDENTS_FILE`), one JSON object per line with `ts`, `incident`,
`host`, `runner` and `detail`, for any monitor to tail.
`tartci up linux [--ref <git-ref>] [--no-gpu]
[--keep]` clones the `pulp-linux-build` golden, mounts the host ccache, and
builds + ctests in-guest. `tartci up windows [--ref <git-ref>] [--smoke] [--gpu]
[--keep]` makes a per-job CoW overlay off the Windows golden on a dynamic SSH
port (concurrent-safe), builds under MSVC arm64, optionally links the immutable
Windows Skia slice, scans produced CLAP/VST3 artifacts, then discards the overlay
(see `providers/`). `tartci up macos --src <checkout>` clones the
macOS runner golden, mounts source read-only plus ccache/FetchContent, builds in
`~/build`, runs ctest, and discards the clone. See
`docs/runbook.md` for the from-scratch, gotcha-by-gotcha guide and
`docs/new-repo-agent-guide.md` to onboard a new repo.

**The fleet is not Macs-only.** An x86_64 Proxmox host can serve the lanes
Apple Silicon structurally cannot: native x64 Linux and
non-blocking Windows x64 validation. `tart-linux` provisions **arm64** guests
and `qemu-windows` is Windows-on-**ARM**, so routing an x64 build at either is an
architecture change, not a relocation. See
[`docs/proxmox-macpro.md`](proxmox-macpro.md) and
[`docs/proxmox-windows.md`](proxmox-windows.md). Native Intel macOS/Metal
checks similarly run directly on a native Intel Mac, not inside tartci.

### Serve the GitHub Actions pool
`tartci up` does ONE on-demand build and exits; `tartci serve <os>` is the
**pool-serving** sibling. It mints a Just-In-Time (single-job) runner config,
boots a throwaway clone per queued job, and lets the GitHub **workflow** drive
the build: the host just supplies a clean VM each time. `--loop` keeps serving
(what the LaunchAgents run); the default is one job then exit (pilot-safe).
The Linux Tart and Windows QEMU loops scan queued and in-progress workflow runs for queued jobs,
ignores stale queued jobs older than `TARTCI_RUNNER_MAX_QUEUED_AGE_SECONDS` (six
hours by default), and checks queued job labels by default
(`TARTCI_RUNNER_QUEUE_MATCH_LABELS=1`). That keeps each supervisor safe to leave
loaded while the repo still defaults ordinary Windows jobs to GitHub-hosted
`windows-latest`; a race-loser VM that boots but never claims a job exits after
`TARTCI_RUNNER_IDLE_TIMEOUT_SECS` (15 minutes by default), deletes its stale
GitHub runner registration, and discards its VM/overlay while releasing the
capacity lease. Linux rechecks the exact runner's GitHub `busy` state at the
deadline, bounds API-uncertainty retries, and removes a confirmed-idle JIT
registration during teardown. Linux also exports `CCACHE_DIR=~/.ccache` and requires that
directory to resolve to the writable host
virtio-fs share with the expected filesystem tag before JIT registration; a
missing or incorrectly bound cache
fails closed instead of silently running cold. Linux exports
`CMAKE_BUILD_PARALLEL_LEVEL` from `TARTCI_LINUX_BUILD_PARALLEL_LEVEL` (default
4, capped by the VM lease's core count) so workflow `cmake --build` calls use
the provisioned VM without requiring workflow changes. Ephemeral Windows runner
names include a host-derived prefix by default so multiple Macs can serve the
same label without repo-scoped runner-name collisions.
Repo / golden / labels are env-driven (`TARTCI_RUNNER_REPO`,
`TARTCI_LINUX_GOLDEN` / `TARTCI_MACOS_GOLDEN` / `TARTCI_WIN_GOLDEN`,
`TARTCI_RUNNER_LABELS`); see each `providers/*/runner.sh` header.

### Isolated Linux lanes (`[[linux_lane]]`)

A host profile's `[[linux_lane]]` table renders an ephemeral Linux lane for one
workflow of a repository whose PR code is untrusted (validated by
`validate_linux_lanes` in `scripts/macos_fleet_lanes.py`). The repository must
be in `LINUX_LANE_REPOS` and have no macOS lane. The profile picks the one
workflow, one exclusive label after `self-hosted, Linux, ARM64` (compared
case-insensitively, as GitHub does), a local golden name, 1 or 2 VMs of 1 or 2
cores within the declared `host_non_gate_cores`, the maximum job time, the
minimum runner version and the queued-job alarm. The renderer fixes the rest,
and `providers/tart-linux/runner.sh` refuses to start unless all of it holds
(`TARTCI_LINUX_ISOLATED_LANE=1`, `providers/tart-linux/lane-isolation.lib.sh`):

| Variable | Isolated value | Effect |
|---|---|---|
| `TARTCI_LINUX_HOST_CACHE` | `0` | no `--dir` mount, no virtio-fs or ccache step |
| `TARTCI_LINUX_GUEST_NET` | `softnet` | `tart run --net-softnet`: globally routable addresses and the vmnet gateway only, never another guest or the LAN |
| `TARTCI_SOFTNET_BIN`, `TARTCI_SOFTNET_SHA256` | `/usr/local/libexec/tartci-softnet/softnet`, Softnet 0.23.0's hash | must be the first `softnet` on PATH, root-owned, setuid, writable only by root, in root-owned directories, outside Homebrew, and that exact release; checked at start. When the Tart/Softnet pin moves (2.42.0 / 0.26.0), re-copy it and move the hash in the same change |
| `TARTCI_LINUX_HOST_KEY_SOURCE` | `virtio` | after boot and before any ssh, the clone regenerates its SSH host keys and the supervisor reads the new public key with `tart exec` (the guest agent, not the network) into a per-VM known_hosts; every ssh requires it (`StrictHostKeyChecking=yes`, `UpdateHostKeys=no`), so no other guest answering for the address receives the JIT config, and no two clones share a key. `provision.sh` also gives each golden its own keys at bake |
| `TARTCI_LINUX_GUEST_HARDEN` | `1` | `guest-harden.sh` locks the password, turns sshd password and keyboard-interactive login off and reloads sshd (a failed reload fails); then the host proves with an `ssh -v` no-method attempt that the running sshd offers `publickey` only |
| `TARTCI_LINUX_GOLDEN_CHECKS` | `fleet-ci` | `golden-checks.sh`: jq, gh, git, curl, ssh-keygen, sudo, Python 3.11+, Ubuntu 24.04 aarch64, runner at `TARTCI_LINUX_MIN_RUNNER_VERSION`, no credentials, and only the supervisor's key across every `AuthorizedKeysFile` sshd reads (`sshd -T`) |
| `TARTCI_LINUX_MAX_JOB_SECS` | the profile's `max_job_seconds` | the job is killed and the VM discarded this long after assignment (monitor exit 125) |
| `TARTCI_LINUX_MAX_LOG_MB` | `16` | the listener's output, which the job can write, is kept to 16 MB on the host (the rest is drained and dropped), and only its last 256 KB is copied into the lane log |
| `TARTCI_VM_LEASE_PRIORITY` | `vm` | the lease stays in the host's non-gate budget |

The isolated lane runs `ssh` with `-F /dev/null`, no agent and no forwarding.

**JIT attestation (optional, per lane).** A lane's `jit_attest_key` (an
absolute path to an ssh ed25519 private key in a `~/.config` directory, mode
0600, owned by the supervisor's user; renders `TARTCI_JIT_ATTEST_KEY`) makes
the supervisor sign, after every proof and check passed and the JIT runner was
minted, a statement of the repo, lane, GitHub runner id, runner name, labels,
golden and an expiry (`ssh-keygen -Y sign -n tartci-jit-attest-v1`,
`providers/tart-linux/jit-attest.lib.sh`). It is written to the guest's
`/etc/tartci/jit-attestation` and `.sig` before the runner starts; a failure to
sign or write it discards the VM. A workflow verifies it before checkout with
the public key and compares the runner id with the one the jobs API reports
for the job (`actions: read`). A persistent runner registered with the lane's
labels and a lookalike name has a different runner id and cannot sign one.
This guards against a misrouted honest runner; a runner host that executes
steps dishonestly is outside what any in-job check can prove. A bad key stops
the supervisor at start.
A failed proof or check discards the VM before any runner is registered.
`runner.sh --smoke` (isolated lanes only) boots one VM, runs every proof and
check, and discards it without registering a runner. Each knob left unset keeps the Pulp Linux lane's
behavior. The launcher starts a lane's provider from its signed
`TARTCI_LAUNCH_PROVIDER` (`macos` or `linux`; anything else exits 77), and
`tartci serve` refuses a mismatch (exit 78). A lane renders only with
`enabled = true`; the installer retires a Linux lane plist the profile no
longer renders. The launchd watchdog on every host checks every declared lane,
enabled or not, and tells the owner once per episode when a job has been queued
past `queued_alarm_seconds` with no job of the lane running ("unserved"), or
past 8 hours behind running jobs ("backlog": a one-VM lane is busy for hours
on an ordinary burst); three failed reads in a
row are an owner message too (`scripts/linux_lane_queue_alarm.py`).

Softnet sets the host's bootpd DHCP lease to 600 s
(`/Library/Preferences/SystemConfiguration/com.apple.InternetSharing.default.plist`,
`DHCPLeaseTimeSecs`) for every guest on the bridge, gate VMs included, and
nothing restores it. The file may not exist before Softnet first runs. Before a
lane is first enabled, record its state:

```sh
P=/Library/Preferences/SystemConfiguration/com.apple.InternetSharing.default.plist
if [ -e "$P" ]; then sudo cp -p "$P" "$P.pre-softnet"; else sudo touch "$P.absent-pre-softnet"; fi
```

and on rollback put it back (restoring the copy, or removing the file Softnet
created), then remove the Softnet copy:

```sh
P=/Library/Preferences/SystemConfiguration/com.apple.InternetSharing.default.plist
if [ -e "$P.pre-softnet" ]; then sudo cp -p "$P.pre-softnet" "$P"; elif [ -e "$P.absent-pre-softnet" ]; then sudo rm -f "$P" "$P.absent-pre-softnet"; fi
sudo rm /usr/local/libexec/tartci-softnet/softnet
sudo rmdir /usr/local/libexec/tartci-softnet
```

Install the Softnet copy without the setuid bit, check its hash, and only then
set the bit, so a binary swapped in the fleet user's Homebrew directory never
becomes setuid root:

```sh
sudo install -d -o root -g wheel -m 0755 /usr/local/libexec
sudo install -d -o root -g wheel -m 0755 /usr/local/libexec/tartci-softnet
sudo install -o root -g wheel -m 0555 /opt/homebrew/Cellar/softnet/0.23.0/bin/softnet /usr/local/libexec/tartci-softnet/softnet
shasum -a 256 /usr/local/libexec/tartci-softnet/softnet
# must print 5982c8cde55cd039d4aa71add54356224b8b8a040df1a8786f16327b421f701d;
# otherwise: sudo rm /usr/local/libexec/tartci-softnet/softnet, and stop.
sudo chmod 4555 /usr/local/libexec/tartci-softnet/softnet
stat -f '%Su:%Sg %p' /usr/local/libexec/tartci-softnet/softnet   # root:wheel 104555
```
The macOS JIT runner also enforces a bounded warm-cache capacity through
`TARTCI_CCACHE_MAX_SIZE` (default `40G`) in the Actions runner environment, so
each disposable VM shares compiler objects without falling back to ccache's
small process default. Set a smaller value explicitly on space-constrained
hosts; depend mode remains disabled regardless of this capacity setting.
Before each VM boots, the runner quarantines suspect direct-mode manifests
(no include files, naming a result whose `.d` lists headers or that is
missing) from the shared cache (`scripts/ccache_guard.py`, fail-open,
`TARTCI_CCACHE_GUARD=0` disables, `TARTCI_CCACHE_GUARD_BUDGET_SECS` bounds it,
default 120; a run the budget cuts short leaves `cursor.json` in the
quarantine root and the next run resumes there, so a cache too large for one
budget is still covered across boots). Such a manifest matches every lookup and once linked another
source's object into every gate build on one host; see `docs/gotchas.md`.
`tartci ccache scan|quarantine|reset` is the operator surface.
Every guest writes the shared `ccache` and `configure-checks` directories, so
the guest and tartci's host ccache runs read no `ccache.conf` from them
(`CCACHE_CONFIGPATH` points at a guest-local file in the macOS and Linux
guests and at `/dev/null` on the host). Before each boot that mounts them, the runner also
refuses (event `cache_setup_failed`, the path in the note) when
`<cache>/ccache/ccache.conf` holds anything beyond size and hashing settings
(`max_size`, `compression`, `compiler_check = content`, ...) or a
`configure-checks/*.cmake` file (any case of the extension; the cache volume
is case-insensitive) holds any line Pulp's
`PulpConfigureCheckCache.cmake` writer would not produce. Inspect and remove
the file, or set `TARTCI_CACHE_TAMPER=quarantine` to move it into
`<dir>-quarantine/<UTC stamp>-tamper/` and boot. A boot for a release class
(`TARTCI_RELEASE_TIER_LABELS`, default `pulp-release-tagged`) mounts neither
directory and builds with an empty guest-local cache; a parked warm VM or a
pre-mint retarget never carries those mounts into such a class.
`TARTCI_RELEASE_TIER_NO_SHARED_CACHE=0` restores the mounts.
Limits: the check runs once before boot, and lanes sharing one `CACHE_ROOT`
run concurrently, so a guest on one lane can still plant a seed after another
lane's check; only a strict reader in Pulp or a per-trust-tier cache closes
that. A host build that sets `CCACHE_DIR` to the shared `ccache` directory
(Pulp's `tools/ci/pulp-worktree.sh`) reads a planted `ccache.conf` until it is
removed unless it sets its own `CCACHE_CONFIGPATH`. Release labels match
exactly (case and whitespace) and must be ones the lane actually advertises.

Pulp's merge-group/PR-head gate can use the staged event-class assignment V2
mode. It removes the legacy `pulp-gate-fast` selector from JIT advertisements,
requires the queued job's class token, exhaustively and fail-closed scans all
pages, and freshly revalidates higher plus selected demand before minting. The
shipped LaunchAgent remains in legacy mode; bounded observation, promotion, and rollback are documented in
[`docs/assignment-v2-rollout.md`](assignment-v2-rollout.md).

**Shipyard admission guard (coordinated rollout).** Provider supervisors can
require a final repository cleanup verdict after the VM is reachable and
immediately before JIT registration:

```sh
TARTCI_ADMISSION_CLEAN_MODE=required
TARTCI_SHIPYARD_CLI=shipyard
TARTCI_ADMISSION_CLEAN_BASE=main
```

The default is `disabled` so TartCI can be installed before the matching
Shipyard command is deployed. Do not set `required` until that host has a
Shipyard build exposing `runner admission-clean`. Once enabled, only its typed
`admit` verdict permits `generate-jitconfig`; `defer`, cancellation still in
flight, auth/API/schema errors, and partial observations all discard the
unregistered VM and back off for the normal provider poll interval. TartCI does
not inspect or cancel runs. Authority hosts let Shipyard clean and rescan;
non-authority hosts admit an already-clean queue or defer until the authority
tick finishes. This guard is the correctness boundary; a periodic queue-tick
health marker may avoid a wasteful boot, but never authorizes registration.

**Routing provider API calls off a personal PAT (`TARTCI_GH_CLI`).** Every
provider polls GitHub each `VM_POLL` seconds on every host (queue check, plus
JIT mint / runner reclaim / job + run polling). On a shared personal PAT that
polling is the dominant secondary-rate-limit ("token invalid") source, and it
multiplies with each host added. Set `TARTCI_GH_CLI` to a CLI that authenticates
as a **GitHub App** (e.g. a `ghapp` wrapper that runs `gh` with an App token) to
move all of it onto the App's separate rate-limit bucket. Default `gh`: generic
behavior is unchanged; opt in per host via the LaunchAgent env.
The same setting also governs `tartci doctor --reap` runner reads and cleanup,
so the fleet health surface cannot silently fall back to an exhausted ambient
token while the providers themselves use the App.

The generated macOS fleet LaunchAgents also set `SHIPYARD_GH_APP_REPO` to the
lane's exact `OWNER/REPO`. LaunchAgents run with `WorkingDirectory=$HOME`, so
the App wrapper cannot infer repository authority from a checkout. Keeping this
value identical to `TARTCI_RUNNER_REPO` gives queue reads, runner cleanup, and
JIT registration the same explicit per-lane authority on multi-repository
hosts.

**JIT credential exception and denial fuse (`TARTCI_JIT_GH_CLI`).** Keep
`TARTCI_GH_CLI=ghapp` as the default for queue scans, reads, cleanup, and all
ordinary control-plane calls. A host that has a separately governed classic
credential solely for the GitHub runner-registration edge may set
`TARTCI_JIT_GH_CLI` to its secret-free wrapper command; only
`generate-jitconfig` uses that override. Never put a token in a plist and never
silently fall back from `ghapp` to ambient `gh`.

**Read-only scan App (`[github_scan_app]`, `TARTCI_SCAN_GH_CLI`).** Queue
scans (`assignment_scan.py`) and current-job reads (`current_job_scan.py`) only
read, so a lane can run them as a separate read-only GitHub App and draw on its
own rate-limit bucket instead of the Shipyard App's. A host profile declares
`[github_scan_app]` (applied only to lanes whose repository is under `Generous-Corp/`, the only owner the reader App is installed on; other lanes keep scanning on `TARTCI_GH_CLI`) with `id`, `private_key_path` and `cache_dir` (same
host-local path rules as `[github_app]`); the renderer exports
`TARTCI_SCAN_APP_ID`, `TARTCI_SCAN_APP_PRIVATE_KEY_PATH` and
`TARTCI_SCAN_APP_CACHE_DIR` (references only), and the provider then runs scans
through `scripts/gh-scan-app`, which mints and caches an installation token with
`ghapp token --app-id` and execs `gh` with it. The provider binds the wrapper
to the lane's repository through `TARTCI_SCAN_APP_REPO` (the wrapper falls back
to `SHIPYARD_GH_APP_REPO`, then `GH_REPO`, when run by hand). It fails closed (exit 75) and
never falls back to ambient `gh`. `TARTCI_SCAN_GH_CLI` names a different scan
CLI explicitly. `queue_scan.py` (non-v2 lanes) still reads on `TARTCI_GH_CLI`. JIT registration, runner reclaim, cancel and every other write
stay on `TARTCI_GH_CLI`. Rollback: delete the table (or unset the variable) and
the next pass scans on `TARTCI_GH_CLI` again. Verify with
`TARTCI_SCAN_APP_*` set: `scripts/gh-scan-app api rate_limit` must (run with a real `gh`, not the ghapp shim) show a reset
time and `used` count that differ from `ghapp api rate_limit`.

For a non-default organization runner group, TartCI mints through
`orgs/<org>/actions/runners/generate-jitconfig`, not the repository endpoint.
The normal Shipyard App route is therefore also the JIT route unless a fresh,
exact endpoint probe proves otherwise. Before changing any lane, use `ghapp` to
mint one uniquely named disposable configuration for the exact group and label
set, then delete its returned runner record. A repository-endpoint 404 does not
prove that the App lacks organization-runner permission. A 401, 403, or 404 from
the exact organization endpoint is a fail-closed authorization problem: do not
boot a VM, retry with ambient `gh`, or substitute an unrelated token.

The dynamic macOS fleet profile supports this as the optional per-lane
`jit_github_cli` field. It accepts only an executable name (not a shell command
or token); the renderer emits it as `TARTCI_JIT_GH_CLI` for that lane alone.
Use it only after proving that a separately governed CI credential can mint the
exact organization runner-group JIT endpoint. Do not repurpose a registry,
package, image-pull, or experiment credential for JIT registration.

**A lane can own its caches.** Every macOS VM mounts `<cache_root>/ccache`
and `<cache_root>/configure-checks` writable, so on the host-wide root any job
on any lane, PR gates included, can plant an object that a later job links.
The configure-check cache is worse than an object: Pulp's
`PulpConfigureCheckCache.cmake` `include()`s its files, so a planted one runs
CMake in the next configure. That holds between two PR gate runs as well as
from a PR into a release. Both writable mounts derive from the lane's root, and
a test keeps every writable mount under it. A
lane that signs or publishes can set its own `cache_root`; the renderer emits
it as that lane's `TARTCI_CI_CACHE`, so only VMs booted for that lane mount it.
Validation requires an organization runner group (never the repository-wide
group 1), keeps every tier in that group, refuses a root that nests with the
host root or another lane's, and refuses to share one root across runner
groups. Restricting the group to protected workflows and refs is a GitHub
setting the profile cannot see; verify it before trusting the cache. The
FetchContent seed is already mounted read-only. Roll out on one host first.

A lane root must sit below `host.home` or a `/Volumes/<volume>/` mount, the
places where the disk-root preparation creates every component without
following links. Validation refuses a root reached through a symlink in any
existing component. At boot, `runner.sh` (`lane-cache-root.lib.sh`) refuses
the VM when the root, its `ccache` or its `configure-checks` is a link or
resolves elsewhere. It also refuses when the root's physical path is,
contains, or sits inside the host root (`TARTCI_HOST_CI_CACHE`, rendered only
for such a lane). Without these checks, a lane root that links to the host
root mounts the cache every PR gate VM writes.

Two things a lane root costs that lane:
- **No artifact-cache or pip-wheelhouse mount.** Both derive from the lane's
  root, which nothing populates (the refresh agent and
  `scripts/pip-wheelhouse.sh` fill only the host root), so the lane boots
  without them.
- **No age-based ccache eviction.** `gate_ccache_trim.py` trims only the host
  root's ccache (so does the lease-denial reclaim, `denial_reclaim.py`). A
  lane root's ccache relies on the per-boot ccache guard and
  `TARTCI_CCACHE_MAX_SIZE`.

**Registry tooling is not runner tooling.** A registry credential (for GHCR
push and pull) is never an Actions registration credential. A GHCR harness
should invoke `/usr/bin/curl` explicitly, because a PATH-shadowing curl wrapper
can inject a second `Authorization` header and produce a misleading 401. Keep
such a credential file-backed and mode 0600; never transfer it into a
LaunchAgent, a runner guest, or a JIT wrapper.

If GitHub rejects JIT registration with 401, 403, or 404, the macOS provider
records a keyed admission-denial receipt under its state directory. The key
binds repo, runner group, labels, and selected JIT CLI. The loop then refuses
to boot another VM for that same contract, so a bad credential cannot consume
the fleet in a retry loop. Repair the named auth route (or intentionally change
the route, which changes the key) before clearing the receipt and dispatching
another gate.

The receipt carries a `cause=` line. When the repository-access precheck itself
answered "deny" (`cause=repository_access`, for example a runner group that
disallows public repositories), the lane re-runs that read-only precheck while
the key is being served, at most every `TARTCI_JIT_DENIAL_RECHECK_SECS` seconds
(default 900; `0` turns it off), and removes the receipt only when the check
passes, logging a `jit_denial_cleared` event with the verdict. A
`cause=credential` receipt, or an older receipt with no `cause=` line, is never
cleared by the lane, unless the error file its `detail=` names shows a GitHub
rate limit; that receipt takes the same bounded recheck.

A GitHub rate limit at the JIT boundary (primary, secondary or abuse limit, HTTP
429, Retry-After) is transient and writes no receipt. The lane instead boots no
VM until a doubling backoff expires (`TARTCI_GITHUB_RATE_LIMIT_BACKOFF_SECS`,
default 120, capped by `TARTCI_GITHUB_RATE_LIMIT_BACKOFF_MAX_SECS`, default
1800, and raised to any Retry-After), logging `jit_github_rate_limited`.

If a Shipyard deployment also runs an external organization runner-group policy
verifier, the App installation needs **Self-hosted runners: Read-only** at the
organization level. Repository `Actions` access does not grant this. A host-side
verifier reads the group's repository,
workflow, and runner membership boundaries before trusting a host. Grant write
only when the controller must configure groups or remove registrations. After
changing an App permission, approve the pending installation update and mint a
fresh installation token; a cached token keeps the old permissions and returns
`403 Resource not accessible by integration`. See
[`docs/runbook.md`](runbook.md#github-app-runner-group-access) for setup and
the security rationale.

**Scan-blindness self-heal (why a rate-limited poll can't silently wedge a lane).**
Each `VM_POLL` the serve loop asks GitHub "are there queued jobs my labels can
serve?" That scan has two outcomes, and the loop keeps them distinct:

- **Normal / "not blind":** the bounded scan succeeds and returns a **count**:
  `0` means no matching job was found in the current scan window, while `>0`
  means boot a VM. A successful `0` proves the scanner and credentials worked;
  it does **not** prove the repository's complete queue is empty. The scanner
  deliberately rotates a bounded set of recent runs to control API cost, so a
  busy repository can expose an older queued job on a later poll.
- **Blind:** the `gh` scan *fails* (secondary rate-limit / API timeout / a degraded
  or expired token / a network blip). The loop must NOT read that as "no work":
  doing so is how a supervisor can sit idle for hours (`waiting queued=0`) while the
  required gate backs up, looking perfectly healthy the whole time. So a failed scan
  returns the sentinel **`ERR`** (never a bogus `0`); `--print-queue` prints `ERR`.

On a blind scan the loop logs `SCAN BLIND …`, counts consecutive blind polls, and
after ~3 minutes of *continuous* blindness **self-restarts** (`exit 75` → launchd
`KeepAlive` respawns a fresh process with fresh `gh`/App-token auth: the exact
manual `launchctl kickstart` recovery, automated). A single blip costs nothing: any
successful scan resets the counter. Tune the window with `TARTCI_SCAN_BLIND_MAX`
(polls). A *hung* (not erroring) `gh` is also covered: every poll has a
`TARTCI_GH_TIMEOUT_SECS` timeout, so a stalled call raises rather than blocking the
loop forever. This is why moving polling onto the App token (above) matters most: it
keeps scans *succeeding* so the self-heal rarely has to fire. Quick host check:
`runner.sh --print-queue` should print a number; if it prints `ERR`, that host's
`gh`/App auth is degraded: fix the token, not the runner.

**Why a scan failed, in the scan's own words.** Every scanner failure leads with
a reason code, so the supervisor publishes a cause rather than only the fact
that it is blind:

| Reason | What it means |
|---|---|
| `no_valid_credentials` | The caller is not authenticated. `gh` does not fail when its credential is missing or rejected: it falls back to **anonymous** requests, which GitHub meters at **60/hour per IP**, shared by every host behind that address. Fix the credential; adding capacity or waiting does nothing. |
| `rate_limited` | An authenticated identity spent an allowance it really was issued (5000/hour for a user credential, more for an App installation). The message names the identity and its ceiling. |
| `cli_refused` | The configured CLI declined before reaching GitHub: `ghapp` refuses an endpoint carrying no repository when its working directory is not a checkout. It is never retried, and it leaves the identity *unproven* rather than anonymous: the queue is still read. |
| `lock_contention` | Another lane held the host-global queue observation lock past the bounded wait. |
| `timeout` / `pagination` / `budget_exhausted` / `api_error` | The observation did not complete; the text says which way. |

A 403 alone cannot tell the first two apart, and reading one as the other is how
a credential fault gets diagnosed as a busy queue. So the scan proves its
identity **before** it reads the queue, by asking `rate_limit` (which costs no
quota and answers even when the allowance is gone): a 60/hour ceiling is proof
the request carried no credential and is refused by name, and a 403 that GitHub
answers with its invitation to authenticate is reported the same way. The
measurement is reused for a bounded window rather than repeated every poll, and
is discarded the moment a credential is refused. Check a host with
`gh api rate_limit --jq .resources.core.limit`; `60` means that host is
anonymous.

Use Shipyard's queue-front observation (`shipyard runner fleet-status`) when
the operational question is whether a required merge gate is making progress.
Tart CI owns disposable VM capacity and bounded job discovery; Shipyard owns
queue ordering, required-context classification, enrollment repair, and
superseded-run policy. Do not add Orchard as a second scheduler.

The Shipyard queue tick is a separate control-plane role from Tart CI runner
capacity, and it is a reaper only. It discards ship-state for pull requests
that are merged, closed, or confirmed nonexistent, and it never merges,
enqueues or arms a pull request: landing is the GitHub merge queue's job. It
requires Shipyard 0.80.0 or newer. A Shipyard merge-queue hold stops a tick
before any GitHub read. An install that still carries the retired full-live
settings (`SHIPYARD_TICK_REAP_ONLY=0`, `SHIPYARD_QUEUE_AUTHORITY=1`) keeps
running as a reaper and names `legacy_full_live_ignored` in every tick log and
in `~/Library/Logs/shipyard-queue-tick.health.json`; re-run the installer to
drop them. Every failed GitHub or Shipyard call logs its first stderr line.

To serve across reboots, install a LaunchAgent
from `launchd/` (the Shipyard macOS GUI's "Serve CI builds from this Mac" switch
toggles those agents). Emulated x86_64 stays on the on-demand `up` lane (smoke /
debug); pool jobs build whatever arch the workflow targets. The Linux, macOS,
and Windows serve loops only boot when a queued job's requested labels are
satisfiable by the configured runner labels, so a pilot agent does not boot for
unrelated queued `Build and Test` work.
For additional Apple Silicon pool members, use the generic host checklist in
`docs/runbook.md`: stable SSH alias, absolute `/opt/homebrew/bin/tart`,
absolute `$HOME/.local/bin/tartci`, home-backed `TART_HOME`, and matching
Shipyard `host_class` capacity config. If multiple hosts can serve the same
platform, do not let them race the same workflow selector. Give each host one
extra host-specific label after the shared `pulp-build-*` pool label, then let
the workflow resolver pick a selector before the job is queued. A typical policy is
one primary host label, then an overflow host label, then GitHub-hosted fallback
when each local selector is already at its configured in-progress capacity. These Linux/Windows runners are JIT
ephemeral, so the resolver checks in-progress jobs for each host label rather
than looking for idle registered GitHub runners. That avoids duplicate VM boots
and avoids queued self-hosted jobs that cannot later spill to GitHub-hosted.

Tart's maintained upstream and Homebrew channel are now `openai/tart` and
`openai/tools/tart`. New hosts use `brew install openai/tools/tart`; do not add
the retired `cirruslabs/cli` tap. Existing hosts require a one-at-a-time,
idle-boundary tap migration because Homebrew refuses same-named formulae from
both taps. Preserve fleet capacity by proving scheduler and VM idleness before
taking only one host out of participation, prefetched uninstall/install with
rollback, then a real ephemeral VM canary before moving to the next host. See
the runbook for the exact sequence. Remote health probes use
`/opt/homebrew/bin/tart` (or the host profile's explicit `tart_bin`) rather than
ambient `command -v`: a stripped SSH shell commonly omits Homebrew and must be
reported as launch-environment drift, not as an absent Tart installation.

An exception-only recovery pool may deliberately let several hosts satisfy one
shared queued-job label so an offline host cannot strand the job. Preserve a
practical host preference with the opt-in
`TARTCI_RUNNER_MIN_QUEUED_AGE_SECONDS`: use `0` on the preferred host, a bounded
delay on the first fallback, and a longer delay on the second fallback. The
scanner ignores the job until its GitHub queue timestamp reaches that age; it
does not sleep a supervisor or reserve capacity. GitHub still assigns the job
once, and any later JIT registration that loses the claim follows normal
bounded idle teardown. Do not use this for required checks that already have a
pre-queue host resolver and host-specific labels.
An event-class-V2 fallback lane may also declare `fallback_preferred_hosts`
(`TARTCI_FALLBACK_PEERS`): it then boots for a job the age rule still hides
when the preferred hosts report no free, leasable gate slot for it, and keeps
the age rule whenever their state is unknown. See
[docs/assignment-v2-rollout.md](assignment-v2-rollout.md), "Fallback lanes
without a timer".

Pulp event-class-V2 supervisors must not advertise a fixed
`TARTCI_VM_LEASE_PRIORITY`: merge-group derives priority `110`, PR-head `100`,
and the `pulp-release-pr-gate` class `115` (tagged releases `120`), so all can
use reserved gate cores while the higher classes sort and rank first.
Other required-gate supervisors may explicitly advertise `gate`; advisory
supervisors must yield to that class.
Pulp's exclusive `pulp-release-tagged` class also receives a gate-priority
lease automatically, so a queued tagged release can use the reserved capacity
while an advisory VM holds the non-gate budget. The lower-priority
`pulp-release-pr-gate` class remains ordinary VM work.
If both mutually exclusive class labels appear, the PR-gate classification
wins and the lease fails down to ordinary VM priority.
This reserves host-core leases, but it does not choose a specific GitHub job
after a runner boots. Host placement needs a label: Pulp V2 uses the exclusive
`pulp-build-merge-group` and `pulp-build-pr-head` labels and deliberately omits
the legacy `pulp-gate-fast` selector; a fallback host yields with a queue-age delay instead.
Required and advisory jobs likewise must not share an indistinguishable label
set: use separate class labels for coverage, snapshot, GPU-proof, and
example-validation jobs. Shipyard may coalesce or cancel provably redundant
workflow runs before boot, but Tart CI must never guess queue priority by PR
number or mutate the merge queue.

### Priority-aware idle gate (secondary macOS lanes)

A *secondary* macOS lane (an advisory coverage or sanitizer VM) shares a host
with the *required* build-gate lane, and macOS allows only **two running macOS
guests per host**. If the secondary lane grabs and holds a slot, it can starve
the required gate: which is exactly what forced a coverage lane to be backed
out of one downstream project. The idle gate prevents that.

Set two env vars on the secondary lane's supervisor (default unset = OFF, so
the primary gate runner and existing lanes are byte-for-byte unchanged):

- `TARTCI_YIELD_TO_WORKFLOW_NAME`: the priority workflow to defer to
  (e.g. `Build and Test`).
- `TARTCI_YIELD_TO_LABELS`: the priority lane's labels
  (e.g. `self-hosted,macOS,ARM64,pulp-build,pulp-build-vm`).

For an event-class-v2 secondary lane sharing a required-gate host, append both
`pulp-build-merge-group` and `pulp-build-pr-head`. The yield hook controls only
admission and cannot preempt an advisory VM, so yielding to both preserves a
slot when merge-group work arrives during PR validation. Using only the base
labels matches neither class because each v2 job requests its additional
mutually exclusive class label.

When set, the loop boots only when (1) this lane has queued work, (2) a VM slot
is free, and (3) the priority lane has **no** queued or in-progress work whose
requested labels are a subset of `TARTCI_YIELD_TO_LABELS`. Keep the secondary
lane on the **same `TART_HOME`** as the gate so `running_macos_vms` stays a true
host-wide 2-guest semaphore (a separate store would hide the secondary VM from
the gate's count and let total guests exceed Apple's cap). Preview the current
yield count with `serve macos --print-priority-demand` (returns 0 when OFF).

Under steady priority load that demand may never reach zero, so an unbounded
secondary lane can wait indefinitely. `TARTCI_YIELD_MAX_WAIT_SECONDS=N`
(fleet lane key `yield_max_wait_seconds`; unset or `0` = unbounded) bounds it:
while yielding, the lane rescans its own selected class with a minimum job age
of `N` seconds (from each job's `created_at`), and when any job qualifies it
takes a free slot anyway and logs `yield bound reached`. The host VM cap and
host-health yield still apply, and a failed age scan keeps yielding. Tier and
single-label lanes only. Preview with `serve macos --print-yield-bound`.

To make slower hosts prefer faster ones, `TARTCI_CLAIM_DELAY_SECONDS=N` (fleet
lane key `claim_delay_seconds`, which requires `claim_delay_peers`; unset or
`0` = off; capped at 90) makes a lane that is about to claim queued work first
read the published supply of the faster hosts in `TARTCI_CLAIM_DELAY_PEERS`
(fleet lane key `claim_delay_peers`, a list of host ids) with
`scripts/gate_supply.py`, the report the fallback lane uses. It sleeps only when
that decision is `hold` (every peer report fresh and readable, at most
`TARTCI_CLAIM_DELAY_PEER_MAX_AGE_SECS`, default 60) and the peers' free, healthy
lanes alone cover every queued job of the class; it then sleeps `N` seconds,
re-runs its own selection **once**, live, and backs off (`claim_delay_backoff`
event) if a faster host took the work. With no peers, unreadable supply, more
queued jobs than free faster slots, or every local slot already reserved, it
claims at once (`claim_delay_skipped` event, with the reason), so the delay
never idles a free slot that no faster host can fill. A failed re-scan claims
anyway (fail open). Cost per claim decision: one ssh per peer, and on an
event-class-v2 lane whose peers have a free slot one exhaustive scan for the
class magnitude, plus the live recheck after a sleep. Only tier and
event-class-v2 lanes have a class to ask about; a single-label lane never
sleeps. The delay is re-read on every decision from `TARTCI_CLAIM_DELAY_FILE`
(default `~/.config/tartci/claim-delay-seconds`) when that file holds an
integer from 0 to 90, so it can be changed or set to 0 without a pool drain;
the file cannot enable a lane that has no `TARTCI_CLAIM_DELAY_PEERS`. The cap
exists because the lane writes no heartbeat while it sleeps and readers treat a
heartbeat older than 120 s as a dead supervisor. `TARTCI_CLAIM_DELAY_SSH`
overrides the ssh client (tests). It never changes the host VM cap. Preview with
`serve macos --print-claim-delay`. Set it on the gate lanes of slower hosts
only, e.g. 0 / 15 / 30 / 60 from fastest to slowest.

Job classes on a fleet lane. Any repository's lane can split its jobs into
classes with ordered `[[lane.tier]]` entries, with no repository-specific code.
Each tier is one class label and one workflow. The lane's base `labels` carry
no class label, so a runner registers with exactly one class and can take only
a job of that class. The lane serves the first tier with queued work, falling
through to the next tier on the same scan.

The usual order:
1. a short follow-on check (for example Vellum's `vellum-sterile-consumer`,
   about 1.4 min);
2. merge-group work (`<prefix>-merge-group`);
3. the long proof class.

The repository opts each job in by naming that job's class label in its
`runs-on`, ideally through a repository variable so that unsetting it rolls
back. When a short class's jobs are created as a longer class's job ends, also
set `refresh_after_every_serve = true` (below). Roll out in this order:
1. land and deploy the tier;
2. confirm every host's installed lane declares the tier: `tartci fleet-macos
   verify-supply` reports `match` against the published supply (the lane boots
   a runner of the class only once a job requests it, so none is online before);
3. set the repository variable.

Roll back in the reverse order: unset the variable first, wait until no
queued job requests the label, then delete the tier. A job that requests a
label no lane registers queues forever.

After a lane serves a job whose class label ends in `-merge-group`, or any job
on a lane with `refresh_after_every_serve = true` (env
`TARTCI_REFRESH_AFTER_EVERY_SERVE=1`), its next selection bypasses the scan
caches once. A tier lane passes `--force-refresh` and `--priority-run <served
run id>` to `queue_scan.py`. An event-class-v2 lane skips its selection cache.
The lane logs a `scan_refresh_after_serve` event (`served_class=`, `run_id=`,
`selection=`).

A served job's run can queue a dependent job as that job ends. Vellum's
`sterile-consumer` waits on its GPU proof and is created seconds before the VM
tears down. The shared discovery snapshot can be up to
`TARTCI_QUEUE_DISCOVERY_TTL_SECS` (160 s) old, and a run as old as its proof
sits in the bounded rotation of runs whose jobs a refresh reads. Without the
refresh, the freed lane saw only proof-class work and booted it, so the
dependent job waited for another lane.

`--priority-run` reads that run's jobs first, so the dependent job is counted
on that refresh. The run takes one of the `--newest-quota` slots inside the
same `--max-job-fetches` cap. The merge-group quota, the oldest-run
reservation and the rotating slot keep theirs.

Cost: a forced selection spends one uncached discovery per workflow set, not
one per tier. Lower tiers of the same workflows read the snapshot the forced
scan just published. That is about 5 to 14 API calls per served job.

There is no refresh after a job of the lane's first class: that class is what
the refresh looks for, and nothing is queued when one of its jobs ends. The
lane with `refresh_after_every_serve` must also set `forced_discoveries_per_hour`: its repository's post-serve
discoveries an hour, fleet-wide (Vellum: 8). The lane renders it as
`TARTCI_QUEUE_FORCED_DISCOVERIES_PER_HOUR`, and `queue_scan.py` adds those
discoveries to its fleet API budget check. That check has about 136 calls, or 9
discoveries, of headroom, which every repository that sets the key shares.

The refresh reorders nothing: the tier order, the merge-group quota and the
oldest-run reservation are the same as on an unforced scan.

`refresh_after_every_serve` is valid only on a legacy `[[lane.tier]]` lane
with `min_queued_age_seconds = 0`, and the validator refuses it elsewhere:
under a minimum age a just-queued job cannot count, so the refresh would be
pure cost. Set it where one class's jobs are created when another class's
job ends.

To order a lane across hosts by speed, give the same lane id a `claim_rank` on
every host instead (0 = fastest, integers 0-9; not combined with
`claim_delay_peers`). At render time a lane with rank N > 0 gets
`TARTCI_CLAIM_DELAY_PEERS` = every other host whose same-id lane has a lower
rank, fastest first, and `TARTCI_CLAIM_DELAY_SECONDS` = `claim_delay_seconds`
if set, else 30 x N capped at 90. It then defers exactly as above: only while a
faster host has a free, healthy slot for the job's class, and never when the
faster hosts are full, blind, or do not serve the class. A host whose lane has
no rank is never waited for, so an unset rank everywhere is today's behaviour.

Install the same golden qcow2 and the same
tartci checkout/home copy on every participating Apple Silicon host, keep
Homebrew's `/opt/homebrew/bin` in the LaunchAgent `PATH`, and leave
`PULP_LOCAL_WINDOWS_RUNS_ON_JSON` unset until a Windows-native workflow has
proved the local label. The golden must contain the hosted-runner assumptions
the workflow uses: Git Bash on `PATH`, Chocolatey, `ccache` when the workflow
calls it, Visual Studio Build Tools/MSVC for C++ workflows, and `C:\tmp`. The
supervisor imports `vcvarsall` before launching the Actions runner so Bash steps
can still see `cl.exe`; override the default `arm64` target with
`TARTCI_WIN_VCVARS_ARCH` if a repo needs a different MSVC environment. Windows
preflight is fast by default (`TARTCI_WIN_PREFLIGHT_MODE=fast`); use
`TARTCI_WIN_PREFLIGHT_MODE=full` only when debugging a golden/toolchain/network
issue. QEMU sizing is tunable per host with `TARTCI_WIN_CPUS` and
`TARTCI_WIN_MEMORY_MB`; keep the template conservative and override on larger
hosts. When VM leases are enabled, `TARTCI_WIN_VM_CORES`
or the host profile's VM pool size becomes the effective QEMU `-smp` count
instead of the ungated `TARTCI_WIN_CPUS` default.
Supervisor diagnostics and rough benchmark timings are kept per job under
`TARTCI_WIN_LOGS` as `preflight.log`, `runner-output.log`, `runner-diag.log`,
`qemu.log`, and `timing.tsv`; see `docs/runbook.md` for the full setup and
proof recipe.

### Host-health auto-yield (optional)

A tartci host that also carries an interactive/RAM-heavy workload can saturate
(memory-pressure critical → jetsam → unclean reboot) and take the required gate
down mid-job. When the host publishes a shared `host_vitals` green/warn/critical
signal, the serve loop can **stop booting new VMs while the host is saturated**
and resume automatically once it recovers: automating the manual "pause the
pool during a heavy session".

Off by default (no `host_vitals` call, no behavior change). To enable on a host
that has a `host_vitals.sh` on `PATH` (exit `0`=green / `10`=warn / `20`=critical):

- `TARTCI_HOST_VITALS_YIELD=1`: turn the gate on (yields on **critical**).
- `TARTCI_HOST_VITALS_YIELD_ON_WARN=1`: also drain on **warn** (more cautious).
- `TARTCI_HOST_VITALS_BIN`: override the probe path (default `host_vitals.sh`).

Unlike the priority gate, this gate **fails open**: a missing or erroring probe
prints `0` (boot), so a broken `host_vitals` can never wedge the required
runner: host-health yield is crash-avoidance, not a correctness gate. Preview
the decision with `serve macos --print-host-health` (`0` boot / `1` yield;
returns `0` when OFF). `host_vitals.sh` is deliberately **not** shipped by
tartci: bring your own (any script matching the exit-code contract); Pulp's
lives at `tools/scripts/host_vitals.sh`.

### Runtime measurements (optional)

VM serving can emit host-local runtime records for agents and Shipyard without
changing runner behavior. Set `TARTCI_RUNTIME_MEASURE=1` on a serving
LaunchAgent or one-shot `tartci serve` invocation. When unset, no runtime store
is created and the runners behave as before.

Fleet profiles can opt a lane in without hand-editing its LaunchAgent by
setting `runtime_measure = true` in that `[[lane]]`. The renderer binds the
store to the host's `~/.tartci/runtime` and tags records with the host (or the
lane's optional `runtime_tags` value). `runtime_gh_enrich = true` is an
additional opt-in for best-effort GitHub outcome enrichment and requires
`runtime_measure = true`.

Records live under `TARTCI_RUNTIME_STORE` (default `~/.tartci/runtime`) as
append-only JSONL plus per-run summaries. They include VM boot/setup/run/cleanup
durations, runner identity, repo/run/job linkage when available, cache/golden
hints, outcome, and a runner-vs-source `failure_class`. The store is local; it
does not publish to GitHub.

Useful agent-facing queries:

```sh
tartci runtime summary --repo owner/repo --run-id 123 --json
tartci runtime recent --repo owner/repo --limit 20 --json
tartci runtime export --repo owner/repo --since-days 14
tartci runtime backfill --repo owner/repo --timing "$HOME/VMs/logs/tartci-linux"
```

Shipyard owns baselines, drift detection, and advice. tartci only emits the VM
lane truth that Shipyard can import later.

For Pulp-style required macOS gates, keep setup two-step. First serve the
non-required pilot label (`self-hosted,macOS,ARM64,pulp-build-vm`) and prove a
job can drain locally. After that, graduate by serving both labels from the VM
supervisor (`self-hosted,macOS,ARM64,pulp-build,pulp-build-vm`) and route the
workflow selector to the full label set. Keep the bare-metal `pulp-build`
runners online as rollback fallback, but excluded from the default VM route by
the extra `pulp-build-vm` label.

Keep release workflows on their own macOS VM lane. Serve
`self-hosted,macOS,ARM64,pulp-build-vm-release` from
`launchd/com.danielraffel.pulp.tart-runner-macos-release.plist.template`, then
move `PULP_RELEASE_MACOS_RUNS_ON_JSON` to that selector only after a real
release proof completes. The template's ordered
`TARTCI_RUNNER_WORKFLOW_TIERS` keeps one capped supervisor while registering
tagged `Release CLI` / `Sign and Release` runners with
`pulp-release-tagged`, ahead of `Release-path PR gate` runners registered with
`pulp-release-pr-gate`. The class labels are mutually exclusive because GitHub,
not Tart CI, assigns compatible queued jobs after registration. Do not create a
separate supervisor per workflow or share the Build and Test `pulp-build-vm`
label with release jobs.

This controller is generated from the `pulp-release` lane of a host's fleet
profile in `profiles/`. It remains repository-scoped in runner group 1
and is included in the fleet install receipt, loaded-readiness proof, and pool
on/off lifecycle. A normal generated fleet deployment retires only the prior
`com.danielraffel.pulp.tart-runner-macos-release` controller after the pool is
closed; the profile does not grant authority over unrelated auxiliary agents.

### Diagnose a fleet host
`tartci doctor fleet [--json]` answers "how is this host configured, is it
working, and if not why" in one read-only query, so the answer does not have to
be reassembled from a dozen commands and remembered context.

```bash
./tartci doctor fleet            # human-readable, with the reason each state exists
./tartci doctor fleet --json     # same findings, machine-readable
./tartci doctor fleet --no-census  # skip the GitHub runner census entirely
```

It reports five things, and reports UNKNOWN with a code whenever one cannot be
determined rather than falling back to the reassuring value:

- **Which generation the host actually execs**, read from each installed
  LaunchAgent's `ProgramArguments`, against the cohort the install receipt
  records. These diverge silently, because staging a generation writes a receipt
  and exits 0 whether or not anything execs it.
- **Whether the host can receive a generation at all.** A host whose agents exec
  a sealed Developer ID launcher bundle runs that bundle's own sealed copy of the
  cohort, so a generation stage alone changes nothing it runs.
- **Whether the host can drain.** A stock persistent Actions listener has no safe
  local drain primitive, so `tartci pool drain` refuses without an authoritative
  held-idle receipt -- after it has already written `participation=0` and
  `pool-state=draining`. Knowing this before a deploy is the only way not to
  enter that half-drained state.
- **A runner census across both registration scopes.** The repository endpoint
  omits organization-scoped runners without saying so, so a scope that cannot be
  read makes the census incomplete and no count is quoted as capacity. Runners
  here are ephemeral and minted per job, so **zero online at idle is normal** and
  the output says so.
- **Why the host is not ready**, as the machine-readable problem code, plus a
  reconciliation: readiness is computed against a support root, so a git checkout
  and the installed generation return different verdicts for the same host at the
  same instant. The installed generation's verdict is authoritative because that
  is the tree the running supervisors execute; a disagreement between the two is
  itself reported.

Exit codes: `0` healthy, `1` a problem was found, `2` something could not be
determined. Unknown is deliberately distinct from healthy.

Each reason code carries a row in `scripts/fleet_reasons.json` recording why the
state exists, the supported remedy, and -- for the states an operator is most
tempted to "fix" -- what not to do. A test asserts every code emitted has a row
and every row is cited, so the table cannot drift away from the code.

### Reap stale CI residue
`tartci doctor --reap --json` is the report-only Tier-2 janitor for tartci VM
CI hosts. It emits capacity, supervisor heartbeat, VM/overlay, GitHub runner,
problem, and fixed-action fields with exit codes suitable for launchd/cron (`0`
healthy/fixed, `1` stale or wedged, `2` unreadable). Add `--fix` only after a
clean report: VM or overlay deletion requires an allowed CI prefix plus a tartci
state-file ownership marker, and goldens/bench names/`pulp-vm`/`rosetta-probe`
stay protected. Offline GitHub runner registrations are reaped only when their
names match an owned CI prefix and no fresh live supervisor heartbeat backs
them. See `launchd/com.danielraffel.tartci.reap.plist.template` for the
periodic host-local LaunchAgent shape. macOS/Linux Tart and Windows QEMU runner
heartbeats replace their state files atomically so `doctor`, `observe`, and
fleet-level probes never need to infer health from a partially written JSON
file. `KEEP_FAILED=1` Windows inspection VMs are left alone for the configured
keep-failed window before becoming reap candidates.

A lane names each VM it boots `<runner>-<supervisor pid>-<n>`, and its state
file names only its current VM, so a VM left behind by a supervisor that died
between boot and teardown has no ownership marker. Such a VM is deleted
(`delete_orphaned_stopped_vm`) only when every one of these holds:
- the runner is a fleet lane loaded on this host;
- that supervisor pid is gone;
- no state file and no lease record (live or stale) names it;
- it is stopped;
- its bundle under `$TART_HOME/vms` is older than `--orphan-age-secs` (3600).

Anything else, including VMs of lanes this host no longer runs, is kept and
left to a person. The digest's `orphans` field lists what a pass deletes, or
in a dry run would delete, and the GB. The lane runner names come from the same
derivation the supervisor uses (`macos_runner_identity`): installed plists set
only `TARTCI_RUNNER_NAME_PREFIX` and a slot, so reading `TARTCI_RUNNER_NAME`
alone would leave every fleet VM unowned.

For a repository-scoped ephemeral lane, do not treat GitHub's `busy` bit as
proof that a worker still exists. The digest distinguishes
`offline_busy_live_local_owner`, `offline_busy_unconfirmed_local_state`, and
`offline_busy_orphaned_no_local_owner`. The last state means that no matching
TartCI state, lease, supervisor, or VM evidence was found; it is an actionable
reconciliation condition, not ordinary capacity. Agents must capture two
bounded snapshots, inspect the associated in-progress job, and preserve the
protected queue while the state is ambiguous. Only an exact documented
recovery may cancel that stale job and remove its runner registration;
`--fix` must never bulk-cancel busy runners or reset a shared runner namespace.

For Vellum, use the repository-scoped prefixes and groups from
`profiles/normal-local-fast.toml` (for example
`vellum-macos-ephemeral-`/`vellum-macos-build` or
`vellum-pr-safe-ephemeral-`/`vellum-pr-safe-build`). A fresh worktree reuses
those live identities and reconciliation rules; it does not register a new
runner merely because the checkout directory changed. After recovery, require
one real job assignment and explicit VM/lease/runner teardown before declaring
the lane healthy or switching the repository selector from its hosted
fallback.

The disposable guest egress contract must include the Actions runner control
plane, not only the repository website: `github.com`, the resolved
`pipelines*.actions.githubusercontent.com` runner endpoint, and
`broker.actions.githubusercontent.com` must be reachable over HTTPS. A guest
can successfully `curl https://github.com` while the Runner.Listener remains
offline if the broker endpoint is blocked or reset. Record both probes in a
Vellum dispatch proof; fail closed and keep the hosted fallback when the
broker probe fails.

### Observe a live macOS runner
`tartci observe macos` is the read-only operator view for macOS VM jobs. It
combines the janitor digest, matching GitHub run/job/step state, guest process
snapshots, recent CTest output, and the runner log tail. Guest process snapshots
redact GitHub runner `--jitconfig` payloads and truncate long command lines by
default; use `--process-line-width N` if a wider diagnostic view is needed. Use
`--no-guest` when the VM is already gone or SSH is not useful, `--runner NAME`
to narrow a host with multiple supervisors, and `--json` for scripts.

It reports **supervisor coverage** as `supervisors=<matched>/<expected>`, where
`matched` comes from the lanes' heartbeat state files and `expected` comes from
the fleet LaunchAgents `launchctl` reports loaded. Two sources on purpose: a
view that goes blind against the state files cannot also silence its own
denominator. Exit codes: **0** the view is trustworthy (coverage complete, or
the host genuinely runs no fleet lanes), **3** coverage shortfall: it matched
fewer supervisors than are loaded, or could not establish how many should be
there, and the output says `BLIND:` or `UNKNOWN:` rather than reporting an idle
host. Anything else is an ordinary error. This implements the standing contract
in `docs/runbook.md` ("treat an unreadable state file as a real health problem,
not as 'no active runner'"): matching nothing where lanes are loaded is a
failure to observe, never an observation that the host is idle.

### x86_64 cross / emulation (smoke, not a gate)
The guest is ARM64 (Apple Virtualization has no x86). `tartci up linux
--target-arch x86_64` cross-compiles for x64 (gcc/g++-x86-64-linux-gnu) and runs
the test subset under **Rosetta-for-Linux** (binfmt): a first line of defense for
atomics / SIMD / ISA-divergent behavior, but **not** a gate: GitHub-hosted x64
stays authoritative (sanitizers, SIMD/Highway dispatch, and RT timing are
unreliable emulated). It defaults **GPU OFF** because the prebuilt Skia maps both
Linux arches to the same `libskia.a` path (`docs/gotchas.md`); `--gpu` requires
an explicit x64 Skia tree via `--skia-dir`, else it fails loud. `--self-test`
proves just the dynamic x64 toolchain+emulator chain with a trivial binary
(golden-agnostic). The provision step installs Rosetta systemd mount/binfmt
units plus an amd64 userland so the setup survives reboot. The manifest declares
this with `target_arch`/`cross` + an `[emulation]` table: see
`manifests/example.x64.toml`.

## Per-project use
`manifests/` documents the `vm-image` manifest format (`example.toml`) and
holds Pulp's real manifests. The bake recipes in `providers/` read Pulp's
manifests today; baking a golden for another repository means adapting a
recipe. The serving lanes need no manifest: they take the repository, golden
and labels from the environment.

CI routing policy can live beside the consumer repo or in tartci `profiles/` as
commented TOML. tartci treats profiles as a read-only contract: they explain
what each repo wants for `pr`, `release`, `coverage`, `scheduled`, and
`issue_on_failure`, and they map stable target IDs to concrete GitHub
`runs-on` selectors. Shipyard can consume that contract as the router, while
tartci remains the VM/provider layer. `profiles/normal-local-fast.toml` keeps
two Linux x64 capabilities deliberately separate:

- same-repository, unprivileged PR and debug work uses the PR-safe label
  `pulp-pr-safe-linux-x64`, runner group `pulp-pr-safe-build`, and a short
  PR-specific health lease;
- protected merge-group/main work uses `pulp-auto-linux-x64`, runner group
  `pulp-trusted-build`, and its own merge-group lease.

Both selectors include `self-hosted,Linux,X64,pulp-build-linux-x64` and a host
label, but the distinct capability label is mandatory. A PR-safe runner group is restricted to the
main-owned reusable workflow; a feature-branch workflow does not gain direct
pool access. Each lane falls back to GitHub before assignment when its lease is
missing or expired. Native Intel validation prefers a native Intel Mac and
falls back to hosted Intel macOS. Use
`tartci profile explain <name> --repo OWNER/REPO --json` when an agent needs
descriptions and settings from the same parseable source of truth. See
[Shipyard profiles](https://github.com/danielraffel/Shipyard/blob/main/docs/profiles.md)
for the orchestration side.

The profile also defines the fleet naming posture and workflow-class defaults.
PR/debug work may use the PR-safe lane. Release builds, signing, deployment,
privileged, fork, untrusted, secret-bearing, and unsupported-architecture work
remain hosted-only unless they receive a separately reviewed dedicated trust
contract. A native Intel Mac is a `macos` / `x64` compatibility lane,
not a Tart VM and not a replacement for the authoritative hosted Intel check.
A missing repository stanza remains hosted-only.

Stable target IDs and `host/lane/slot` identities must not be confused with
static GitHub runner names. A disposable runner keeps the former for health and
audit, but registers with a unique per-boot GitHub name and reclaims only an
offline registration belonging to its own slot. This avoids zombie collisions
without losing fleet observability.

### Queue-head inversion diagnostics

Each lane's event log gets a `scan_demand_ids` event whenever the run and job
ids a tier scan counted as demand change (the oldest 10 per event class, so a
missing job is visible in the log). With `TARTCI_QUEUE_INVERSION=1` (default
off; `TARTCI_QUEUE_INVERSION_SECS`, default 1800) a queued `merge_group` job
older than the threshold, while a newer job with the same labels started on a
runner, also logs `queue_head_inversion` (run, job, age, the jobs that took
runners, and a `next_action`). `tartci pool status` and `--usage` show it.
Detection reads only `queue_scan.py` scans (the assignment-v2 scanner stops at
its first witness and logs neither ids nor inversions in that mode). A queued
job counts as starved only when its labels are a subset of the newer job's
labels; runner groups are not checked and are a known false-positive source.
A bad `TARTCI_QUEUE_INVERSION_SECS` falls back to 1800 with a stderr note.
This is detection only: cancelling and re-running the run ejects the merge
queue entry, which is an admission action owned by the steward.

### Queue admission is per pull request

Routing readiness must never be implemented by globally holding the merge queue
or disabling auto-merge across the repository. A routing migration may mark
only its own PRs with the Shipyard opt-out label (normally
`shipyard:no-auto-merge`) until the restricted runner-group and merge-group
proofs are complete. Shipyard then leaves those PRs out of admission while
unrelated eligible PRs continue to enter and drain the protected queue.

The local-first resolver is fail-closed: it selects a local target only when
the profile's exact label set, live online idle capacity, runner-group scope,
and health lease all agree. Otherwise it resolves to the hosted target before
GitHub assigns `runs-on`; GitHub cannot retarget an already queued job. Do not
use a global queue hold, cancel unrelated merge groups, or disable
repository-wide auto-merge as a routing safety interlock.

## Layout
```
providers/   tart-linux · tart-macos · qemu-windows  (per-OS provision + run + runner)
launchd/     LaunchAgent templates to serve the pool at boot (Pulp's concrete instance + how to genericize)
manifests/   example vm-image.toml per project profile
metrics/     dashboard.py + report.py (file-based; no server) + sample.jsonl
bench/        helper to clone a golden → open in UTM for GUI testing
scripts/     lint.sh: repo hygiene gate (shellcheck + bash -n + py_compile + TOML)
docs/        runbook.md (human from-scratch) · new-repo-agent-guide.md (agent onboarding) · gotchas.md
             proxmox-macpro.md (an x86_64 Proxmox host, not tartci-managed)
             macmini-metal.md (native Intel macOS/Metal, not a Tart VM)
```

## Contributing checks
Run `./scripts/prepush.sh` before you push. The default is fast: lint.sh,
the tomllib-less 3.9 interpreter check, py_compile under 3.9 and 3.11, the
skip-allowlist, leak-needle and public-path tests under the hosts'
`/usr/bin/python3` 3.9, and only the unit-test modules that changed against
`origin/main` plus those that import a changed module
(`scripts/prepush_select.py`). **CI is the full run**: `--full` runs the same
commands as the `lint` and `python-39-tests` jobs, including the whole suite
under 3.9. Fast mode is not a substitute for CI; it exists to catch the
failures that most often reach a PR. Both modes fail fast and name the CI job a
failure maps to. `scripts/test_prepush_matches_ci.py` fails if the full run
drifts from `ci.yml` or the fast mode stops covering those classes. The lint gate
alone is one script, portable to macOS's stock bash 3.2:
```bash
./scripts/lint.sh    # shellcheck -S warning + bash -n on every shell script
                     # (incl. the extensionless `tartci` dispatcher), py_compile
                     # on metrics/*.py, and a parse check on manifests/*.toml
```
`.github/workflows/ci.yml` runs this on every push + PR. It guards the class of
bug that only bites at run time on a CI host: e.g. a help line that executes as
a command before `set -e`.

When any job in a `ci.yml` run fails, the advisory `ci-cause` job names
each failure as a `ci.cause/v1` record. It reads the failed jobs' finished logs
and prints each record as a `::notice title=ci-cause::` annotation. The
extractor is the pinned, checksum-verified Shipyard release in
`scripts/ci_cause_notices.sh`. The job never gates a pull request.

## Metrics (file-based, no server)
Per-run build/configure/ctest times + cache-hit% land in a `metrics.jsonl` (one
JSON object per line). Two zero-dependency Python scripts read it:
```bash
python3 metrics/report.py    metrics/sample.jsonl                 # text table
python3 metrics/dashboard.py metrics/sample.jsonl index.html      # self-contained HTML
```
`sample.jsonl` carries real bring-up numbers so the dashboard renders
out-of-box (a "Last run" hero + per-OS configure/build/ctest + cache-warmth
trends). Your own `metrics.jsonl` is gitignored.

## Agent session hygiene

The fleet installer stages `scripts/agent-hygiene` with each immutable support
cohort and installs `~/.local/bin/agent-hygiene` as its wrapper. `--reap` is
human-only: it refuses non-interactive and agent contexts, ignores `--yes`, and
selects candidates from transcript modification time (`AH_TRANSCRIPT_DIRS`,
which defaults to the Claude and Codex transcript roots), never process age.
Roots with live `subagent` or `teammate` descendants are protected. Confirmed
victims are recorded in `${AH_VICTIMS_LOG:-~/.local/state/agent-hygiene/victims.log}`
with a resume command. The command is guarded by the launchd PreToolUse policy
when invoked from an agent.

## Vellum Chrome for Testing mount (opt-in per lane)

A `vellum-gate` lane may set `chrome_for_testing_dir`, `chrome_for_testing_version`
and `chrome_for_testing_sha256` (all three, Vellum lane only). The host directory
must hold exactly one `Google Chrome for Testing.app`. Before each VM boot the runner
verifies the tree digest (`scripts/cft_tree_digest.py digest DIR` prints it); a
mismatch refuses to start the lane. The directory is shared read-only. Preflight
links `/Applications/Google Chrome for Testing.app` to the mount and writes
`/Users/Shared/tartci/chrome-for-testing.env` (`TARTCI_CHROME_FOR_TESTING_PATH`,
`_VERSION`, `_SHA256`). A preflight failure discards the unregistered VM
(`cft_preflight_failed`). A lane without the keys is unchanged.
