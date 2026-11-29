# launchd templates — serve the GitHub Actions pool at boot

These are LaunchAgent templates that run the per-job ephemeral runner supervisors
(`providers/tart-linux/runner.sh`, `providers/qemu-windows/runner.sh`, and the
macOS provider as it graduates from the Pulp script) under
`launchd` so a host serves the pool across reboots. They are the persistent
counterpart of `tartci serve <os> --loop`.

## Generic toolkit vs. Pulp's concrete instance

The **runner scripts are project-agnostic** — repo, golden, labels, and the
"is there queued work?" workflow name or names are all env-driven
(`TARTCI_RUNNER_REPO`, `TARTCI_LINUX_GOLDEN` / `TARTCI_MACOS_GOLDEN` /
`TARTCI_WIN_GOLDEN`, `TARTCI_RUNNER_LABELS`,
`TARTCI_RUNNER_WORKFLOW_NAME`, `TARTCI_RUNNER_WORKFLOW_NAMES`).

Runtime measurement is also env-driven and optional. Add these only to hosts
where you want local timing history for agents or Shipyard import:

```text
TARTCI_RUNTIME_MEASURE=1
TARTCI_RUNTIME_STORE=$HOME/.tartci/runtime
TARTCI_RUNTIME_GH_ENRICH=1
TARTCI_RUNTIME_TAGS=macstudio
```

With the switch unset, the supervisors create no runtime store and serving
behavior is unchanged.

The **templates here are Pulp's concrete instance** — the first consumer.
Their `Label`s are `com.danielraffel.pulp.tart-runner-macos-gate`,
`com.danielraffel.pulp.tart-runner-macos-release`,
`com.danielraffel.pulp.tart-runner-linux`, and
`com.danielraffel.pulp.qemu-runner-windows` because the
[shipyard-macos-gui](https://github.com/danielraffel/shipyard-macos-gui) "Serve
CI builds from this Mac" switch hard-codes those labels (its
`CIServingLane.known`) to `launchctl load/unload` them. Keep the known labels
exactly as-is when serving Pulp; add new labels to Shipyard before expecting its
GUI to toggle them.

## macOS launchd rule

The macOS lane must not point launchd at a `/Volumes` checkout or VM store. On
2026-06-09 the Studio proof showed the existing Pulp plist crash-looping with
exit 126 because launchd could not `getcwd` under `/Volumes/<data-volume>/Code/pulp`
or read `/Volumes/<data-volume>/Code/pulp/tools/ci/tart-runner.sh`. The green proof
used `WorkingDirectory=$HOME`, a wrapper under `$HOME/.local/bin`, and
`TART_HOME=$HOME/VMs`; launchd booted a macOS clone and exited 0.

Use `com.danielraffel.pulp.tart-runner-macos.plist.template` as the replacement
shape: install tartci with `./tartci setup`, which puts the
`$HOME/.local/bin/tartci` entry point on the installed generation that
self-update keeps current, and keep macOS goldens under `$HOME/VMs`. Never run
an agent from a hand-copied checkout: nothing refreshes it.
Only use `/Volumes` for macOS launchd through the opt-in, receipt-bound native
launcher described below. Do not grant broad access to Bash, Node, Python, or
`env`: those interpreter identities are shared by unrelated tools and produce
repeated privacy prompts.
Never point a LaunchAgent's program at a per-generation path (a generation or
auth-generations digest, a Homebrew Cellar version, a venv, a `current` link)
or at an ad-hoc or unsigned binary. TCC records a bare executable by its path
and an ad-hoc one by its code hash, so each install or rebuild is a new
identity and a new consent alert; an unanswered alert on an unattended host
blocks every ungranted launchd open of an external volume (tartci#840).
`scripts/lint.sh` runs `scripts/launchd_identity_lint.py --templates` over
every template here; `python3 scripts/launchd_identity_lint.py --installed
~/Library/LaunchAgents` lists a host's installed agents by identity class.
Shipyard fleet probes should point `host_class.<name>.tartci_bin` at that same
wrapper and `host_class.<name>.tart_home` at the same `$HOME/VMs` store; otherwise
capacity and supervisor health will be read from different Tart homes.

### External-volume responsible process (Daniel's M3 and m5studio profiles)

`profiles/m3-macos-fleet.toml` deliberately keeps its 4 TiB Tart store at
`/Volumes/<data-volume>/VMs`, and `profiles/m5studio-macos-fleet.toml` keeps its
store at `/Volumes/<data-volume>/VMs`. The volume name is the profile's, not the
code's: the build seals the profile's own `tart_home` into the bundle
(`bundle.json`), the launcher probes and enforces that store, and each host has
its own approval digest (`~/.config/tartci/<host>-launcher-approved.sha256`).
Their managed LaunchAgents therefore start the stable
Developer-ID-signed `TartCILauncher.app` at
`~/.local/libexec/TartCILauncher.app`. Its signature seals the exact TartCI
support cohort and that host's rendered lane environments. The resident launcher
accepts only `--lane <sealed-enum>` or the fixed `--probe-store`, spawns no
caller-selected executable or arguments, owns the child process group, and
bounds TERM-to-KILL cleanup inside launchd's 30-second exit window. It contains
no scheduler, queue, GitHub, listener, or capacity policy.

Build/sign the artifact on a controlled signing surface, never during fleet
installation. Set `TARTCI_PYTHON` to the pinned Python 3.11+ interpreter; the
explicit option keeps this manual build aligned with the installed launchd path:

```sh
scripts/build_macos_launcher.sh \
  --output /absolute/staging/TartCILauncher.app \
  --approval-output /absolute/staging/TartCILauncher.sha256 \
  --identity '<Developer ID Application identity>' \
  --support-root /absolute/immutable/tartci-generation \
  --profile profiles/m3-macos-fleet.toml \
  --python "${TARTCI_PYTHON:?set TARTCI_PYTHON to a Python 3.11+ interpreter}"
# Use `profiles/m5studio-macos-fleet.toml` in both profile arguments when signing m5studio.
scripts/macos_launcher_identity.py verify /absolute/staging/TartCILauncher.app \
  --identifier com.danielraffel.tartci.launcher \
  --team-id 95CX6P84C4 --sha256 <profile-pinned-sha256> \
  --tart-home <the profile's tart_home>
```

Each such profile pins path, identifier, Team ID, exact profile policy, and the
path to an owned mode-0600 approval digest produced by the signing build.
The bundle binds the same exact TartCI source commit as the installed support
cohort. The installer accepts it with `--launch-helper-source`, atomically
publishes it, and binds path, owner, mode, realized bundle digest, designated
requirement, and hardened-runtime status into the fleet receipt. Unsigned, ad-hoc, Apple
Development, wrong-Team, wrong-identifier, symlinked, or changed binaries fail
closed. M1, M5, and public home-backed profiles do not declare this helper and
retain the ordinary launch path.

`tartci pool on` runs a one-shot LaunchAgent probe through this same identity
before loading any fleet supervisor or opening participation. The probe must
write, read back, and delete a temporary file in the declared Tart store. Its
first run on each host may require one explicit Removable Volumes consent; TartCI never
edits TCC databases or invokes `tccutil`. Denial, timeout, signature drift, or
digest drift leaves the pool off. `$HOME/VMs` is the safe rollback while the
external-volume identity is unavailable.

The bare `com.danielraffel.pulp.tart-runner` label is retired. Never load it
beside the replacement: both can resolve to the same runner name and state
file. Run `scripts/migrate_macos_gate_agent.sh` to inspect the exact plan, then
re-run with `--apply --attest-external-gui-label-updated` only after the
external `shipyard-macos-gui` deployment knows the replacement label. The
helper bootouts/removes only that
legacy label and installs the
guarded `com.danielraffel.pulp.tart-runner-macos-gate` replacement. Its
pre-start uniqueness check refuses to serve if any other loaded Tart macOS
agent resolves to the same runner name or state file.

### Managed second macOS gate slot

Hosts whose governed CPU and memory budgets admit two 6-core, 8-GiB guests may
install one additional Pulp gate supervisor with the canonical
`com.danielraffel.pulp.tart-runner-macos-gate-slot2` label. Render and validate
the profile without changing launchd:

```sh
tartci gate-slot2 render --home "$HOME" --tart-home "$TART_HOME" --output /tmp/gate-slot2.plist
tartci gate-slot2 validate /tmp/gate-slot2.plist \
  --sibling "$HOME/Library/LaunchAgents/com.danielraffel.pulp.tart-runner-macos-gate.plist"
tartci gate-slot2 install
```

The install command is dry-run by default. At a terminal pool-drain/off
boundary, `tartci gate-slot2 install --apply` atomically installs the plist but
does not load it. A later `tartci pool on` loads both managed gate supervisors.
The slot has its own launchd label, runner-name prefix, state directory, queue
lane ID, event/job logs, and `--slot 2`, while intentionally sharing the host's
`TART_HOME` and artifact cache. Its event-class-v2 profile serves merge groups
before PR heads and never advertises the legacy `pulp-gate-fast` selector.

The `com.danielraffel.pulp.tart-runner-*` name makes the slot visible to
`tartci pool status/on/off`, the launchd watchdog, and Shipyard's dynamically
discovered CI-serving lanes. Do not hand-launch a duplicate provider process or
copy an older generic slot plist; the renderer and sibling validator are the
ownership boundary.

When more than one Mac serves the same pool selector, keep the workflow selector
shared but make each runner name unique. The macOS runner derives its default
name from the last `pulp-build-*` label, so a host may add an extra host-specific
label after the shared pool label. A job requiring
`self-hosted,macOS,ARM64,pulp-build,pulp-build-vm` still matches a runner that
advertises that full set plus one extra label.

### Reload rule: always bootout+bootstrap, never kickstart alone

launchd caches a job's spec in memory. `KeepAlive` respawn and
`launchctl kickstart -k` both re-run the CACHED spec — **neither re-reads the
plist from disk.** So if you edit a plist (a routing / label change) or move the
tartci tree (a reinstall) and then only `kickstart`, launchd keeps running the
STALE spec. When that stale spec resolves to a now-unreadable path (the
`/Volumes` no-Full-Disk-Access case above, or a moved `~/.local` generation),
every respawn exits 126 *before the script runs* — nothing is logged, the log
freezes, and `runs=` climbs into the thousands while `KeepAlive` respawns it
forever. On 2026-07-06 this had silently taken the required macOS gate offline
for ~2 weeks. Only `bootout` (drop the cached spec) + `bootstrap` (re-read the
plist) heals it.

Use the wrapper instead of raw `launchctl` so you can never get this wrong:

```
tartci launchd reload com.danielraffel.pulp.tart-runner-macos-gate
tartci launchd status                                     # health of every tartci agent
```

The wrapper treats `bootout` as asynchronous: before mutation it reads the
loaded job's effective `exit timeout` from `launchctl print`, adds a five-second
termination margin, and waits for that job to become absent before
bootstrapping the replacement plist.
Bootstrapping immediately after `bootout` can otherwise fail while teardown is
still in progress and leave the host with no runner. A teardown that exceeds
its own declared allowance fails closed without attempting bootstrap. An
A loaded job with an infinite or unknown timeout is refused before `bootout`.
An already-absent job has no teardown risk and is bootstrapped directly.

### Host and Tart-guest HTTP relay routing

Do not give a host-side controller Tart's bridge address. On a host whose
direct GitHub TLS path is measurably unreliable, render that host's controller
with an explicit loopback HTTP CONNECT proxy and give only disposable guests
the bridge address:

The durable source is the opt-in host file
`~/.config/tartci/network-profile.toml` (copy the commented shape from
`docs/examples/host-network-profile.toml`). `tartci network-profile status`
shows its intended relay and controller drift;
`tartci network-profile reconcile` renders the existing restricted relay
template, proves an authenticated GitHub request through loopback, injects the
fixed host/guest addresses into every installed macOS controller, and applies
changed plists with a full bootout/bootstrap. It refuses controller reloads
while any Tart VM is running and records the exact successfully loaded plist
generation so an interrupted reload is retried. An absent profile is a no-op
until it has owned relay state, so this does not impose a fleet-wide proxy.
Both uppercase and lowercase proxy variables are owned, and `NO_PROXY` plus
`no_proxy` are constrained to loopback; stale controller environment cannot
bypass the measured relay path. The host address remains
`http://127.0.0.1:49125`, while only guests receive a guest address. The
configured `http://192.168.64.1:49125` carries the port: each guest is pointed at
the `.1` gateway of the vmnet `/24` it booted on, anywhere in `192.168.64.0/22`.
When `bridge100` is held, macOS puts new VMs on `192.168.65.0/24` behind
`192.168.65.1`, and the relay admits each of the four `/24`s only on its own
gateway.
After first apply, removing or disabling the profile fails pool admission rather
than silently leaving unprobed proxy state. Supported rollback is explicit and
idle: `tartci pool off`, remove/disable the profile, then run
`tartci network-profile rollback`. Rollback refuses running VMs or loaded
controllers, restores pre-profile environment/relay state, and removes the
ownership receipt only after convergence.

`tartci pool on` runs that reconciliation before reopening admission. The
launchd watchdog does the same on every heal pass, covering reboot and offline
rejoin. If the relay or authenticated probe is unhealthy, both paths fail
closed instead of loading a scan-blind controller. Pool admission preserves the
network-profile tool's exact refusal cause; it does not replace an unavailable
Tart inventory with the false claim that a VM is running. Tart inventory is
tri-state (`running`, `idle`, or `unavailable`) and resolves
`TARTCI_TART_CLI`, PATH, then the canonical Homebrew locations. It preserves an
explicit `TART_HOME` or derives `[host].tart_home` from the installed fleet
profile; it never treats Tart's unrelated default store as authoritative. The
watchdog refuses both alive-but-frozen and crash-loop recovery when inventory is
unavailable, so this diagnostic distinction does not weaken the long-build
guard. That refusal is only as good as the rendered `TART_HOME`: a LaunchAgent
inherits no login shell, so an agent installed without it reads Tart's default
store, reports an empty inventory, and reads every long build as an idle host.
An empty inventory therefore reads as unavailable, not idle: a real Tart store
always lists its base images. When it is empty while live `tart-macos-vm`
leases exist, the pass logs one `inventory-mismatch: TART_HOME=<path>` line.
Independently of the inventory, every unattended heal first asks the lane
itself (`lane_busy`: a `tart run` or `tart clone` descendant, a held VM lease,
or a busy heartbeat) and reads the lane's `events.jsonl` for a `job_assigned`
with no later teardown, signal, terminal receipt or new cycle. A busy or
unknown answer logs `heal-deferred: mid-job (<evidence>)` and does not count
toward the heal rate limit. A stale-boot heal skips the `lane_busy` question,
because that verdict already proves the lane has no run or job identity.
Do not put relay hostnames,
GitHub tokens, or proxy variables in shell startup files; the profile records
only non-secret per-host intent, and `ghapp` supplies short-lived App auth.
While pool participation is off, reconciliation loads and proves only the
relay, writes controller intent to disk, and records it as staged; it never
starts a disabled controller. `pool on` then bootstraps those exact files.
A pool transition stops only the services its receipt can restore, so on a
receipted host an unreceipted legacy controller stays loaded through `pool off`
and staging refuses with `pool-off controller is still loaded`, naming it.
Stop that controller under its own authority (`launchctl bootout` its exact
service target) rather than widening the pool transition, which would disable
services nothing re-enables.

```sh
python3 scripts/render_launchd_template.py \
  launchd/com.danielraffel.pulp.tart-runner-macos-release.plist.template \
  --set "TART_HOME=$TART_HOME" --set "HOME=$HOME" \
  --environment "HTTP_PROXY=http://127.0.0.1:49125" \
  --environment "HTTPS_PROXY=http://127.0.0.1:49125" \
  --environment "TARTCI_GUEST_HTTP_PROXY=http://192.168.64.1:49125" \
  > "$HOME/Library/LaunchAgents/com.danielraffel.pulp.tart-runner-macos-release.plist"
```

`providers/tart-macos/runner.sh` writes the guest's derived proxy into the
ephemeral Actions runner's `.env`; it never copies the host loopback address.
Before installing the runner it sends one request through that proxy to
`api.github.com` from inside the guest. When that fails it logs
`guest_proxy_unreachable` with the gateway and proxy and discards the VM at once,
instead of letting the runner idle out.
Reload the controller with `bootout` plus `bootstrap`, then confirm its live
`launchctl print` environment. `kickstart` retains the old environment.

The Pulp release supervisor yields its shared Apple VM slot whenever required
`Build and Test` PR-head or merge-group work is queued or running. Its
unassigned JIT timeout is intentionally 60 seconds, bounding the case where a
release job disappears after boot but before assignment. A tagged release that
has already claimed the runner remains non-preemptive.

The optional `com.danielraffel.network.http-connect-ssh-relay` agent runs a
restricted CONNECT listener for loopback and Tart's bridge subnet. Each allowed
client CIDR is paired with the exact local destination address, so a matching
physical LAN cannot enter through the host's LAN interface. Render both
relay hosts so loss of one Mac fails over before accepting a CONNECT request:

```sh
python3 scripts/render_launchd_template.py \
  launchd/com.danielraffel.tartci.http-connect-ssh-relay.plist.template \
  --set "HOME=$HOME" \
  --set "TARTCI_HTTP_RELAY_PRIMARY=macmini" \
  --set "TARTCI_HTTP_RELAY_SECONDARY=m1" \
  > "$HOME/Library/LaunchAgents/com.danielraffel.network.http-connect-ssh-relay.plist"
```

Its non-tartci label intentionally keeps this silent network service outside
the runner stale-log watchdog. The relay opens the requested public endpoint
through SSH and waits for a positive ready marker before acknowledging CONNECT,
then uses a fresh SSH transport per request. Do not add a persistent
ControlMaster: a live but wedged multiplex socket can accept local connections
while preventing every controller and guest from completing TLS. Before
deployment, require repeated bounded `curl` and App-authenticated GitHub calls
through `127.0.0.1:49125`; test the guest's gateway (`192.168.64.1:49125`, or
`192.168.65.1:49125` when vmnet moved to `bridge101`) from inside a disposable
guest. Keep this opt-in and measured per host rather than exporting proxy
variables globally or applying it fleet-wide.

## LaunchAgent self-heal watchdog

`com.danielraffel.tartci.launchd-watchdog.plist.template` runs
`tartci launchd heal` on a `StartInterval` (default 300s). Because the
exit-126 wedge above logs nothing (the script never runs), no in-agent logging
can catch it — recovery must live outside the wedged agent. The watchdog
(`scripts/tartci_launchd_watchdog.py`) discovers every tartci LaunchAgent, and
for each reads `launchctl print` (`last exit code`, `state`) plus the log mtime.
It heals crash-looping agents when they **exited non-zero AND their log has gone
stale AND no VM is running** (the first two together distinguish the invisible
crash-loop from a healthy between-jobs idle, whose "waiting" log is always
fresh; the third separates it from a supervisor that is simply quiet inside a
long build). The VM condition is load-bearing rather than belt-and-braces: a
`serve --loop` exits `EX_TEMPFAIL` by design and launchd reports that non-zero
code for the whole life of the respawned job, so a supervisor that writes
nothing for the 30-minute stale threshold while a required gate job builds is
indistinguishable from a crash-loop on exit code and log age alone. Healing it
boots out the supervisor under that live job and takes its guest with it. An
inventory that cannot be read is reported `unknown` and never healed. Healing is the same full
bootout+bootstrap+kickstart, rate-limited (default: max 3 heals per label per
hour) so a genuinely broken plist logs loudly to
`~/Library/Logs/tartci/tartci-launchd-watchdog.log` instead of thrashing. It
never heals itself. Decision logic is covered hermetically by
`scripts/test_tartci_launchd_watchdog.py` (no launchd needed). Install:

The same pass reconciles durable pool intent. When
`~/.config/tartci/native-build-participation` is absent or `1`, every discovered Pulp or
Forge `tart-runner` / `qemu-runner` plist is expected to be loaded; an absent
job is bootstrapped through the normal rate-limited heal path. When the flag is
`false`, unloaded runners remain intentionally offline and are never
resurrected. This closes the gap where a host retained an ON flag while its
runner jobs had disappeared from launchd.

The watchdog also recognizes the supervisor's explicit GitHub-auth refresh
contract. A pool-enabled `serve --loop` process exits `EX_TEMPFAIL` (75) after
sustained queue-scan blindness and expects launchd to respawn it. If the loaded
job remains `not running` or `spawn scheduled` beyond the bounded restart grace
(default 60 seconds), the watchdog reloads it on its next five-minute pass
instead of waiting for the generic 30-minute stale-log threshold. Participation
OFF remains authoritative, and other nonzero exit classes retain the conservative
stale-log rule.

An interval agent is quiet by design between runs, so the shared 30-minute
stale-log threshold would call an hourly agent frozen on every other pass and
boot out an agent that is working. The watchdog reads `StartInterval` from each
agent's own plist and widens that agent's bound to twice its interval. The bound
never shortens: a one-minute agent keeps the 30-minute floor, and only a slower
agent widens past it. Two intervals is the smallest bound that survives one
skipped run. An absent, zero, negative, or non-integer `StartInterval` yields no
bound rather than a zero one, because a zero would collapse the threshold and
make every agent read as wedged.

A reload is also refused outright for a `running` agent named in
`UNINTERRUPTIBLE_AGENTS`. Such an agent is running one job that cannot be cut
anywhere: the reclaimer is mid-`rmtree`, and booting it out there leaves a
half-deleted tree no later pass can classify. The watchdog logs the refusal and
lets the next interval start it cleanly. Membership is declared rather than
inferred from the plist carrying a `StartInterval`, because every supervisor
tick on these hosts is an interval agent too and those are safe to cut -
inferring it would retire the alive-but-frozen heal for all of them.

Not every nonzero exit is a wedge. Some agents exit with a code that reports an
application condition: the program ran to completion and is naming something a
reload cannot fix. The reclaimer's 2 (unusable scan root), 3 (still below the
free-space floor), and 4 (process table unreadable, so nothing could be proven
idle) are those. Treating them as the crash-loop signature boots out a working
agent every hour and buries the condition it was reporting, so they get their
own verdict, `attention`: it is reported, `--status` exits non-zero on it, and
it is marked `!` rather than a tick, but it is never healed. Everything not
listed stays on the wedge path on purpose. 126 and 127 (not executable, not
found) and signal-derived exits are exactly the no-Full-Disk-Access wedge class
this watchdog exists to recover.

Per-lane launchd enablement is also authoritative. A host may participate while
legacy, release, sanitizer, Linux, or Windows plists remain explicitly disabled.
The watchdog reads `launchctl print-disabled` once per pass and never reloads an
exact disabled label. If that enablement map cannot be read, automatic recovery
fails closed for pool-controlled lanes instead of guessing that every discovered
plist should be active.

```
mkdir -p "$HOME/Library/Logs/tartci"
: "${TART_HOME:?declare this host's Tart VM store}"
python3 scripts/render_launchd_template.py \
  launchd/com.danielraffel.tartci.launchd-watchdog.plist.template \
  --set "TART_HOME=$TART_HOME" --set "HOME=$HOME" \
  > "$HOME/Library/LaunchAgents/com.danielraffel.tartci.launchd-watchdog.plist"
launchctl bootstrap "gui/$(id -u)" "$HOME/Library/LaunchAgents/com.danielraffel.tartci.launchd-watchdog.plist"
launchctl kickstart -k "gui/$(id -u)/com.danielraffel.tartci.launchd-watchdog"
```

### Persistent Actions runner install missing

The watchdog also audits `actions.runner.*` LaunchAgents. If a plist survives
but its absolute `Program` or first `ProgramArguments` executable is gone,
status is `broken`, not `wedged`. A full reload cannot recreate a deleted runner
tree, so the watchdog deliberately does not thrash `launchctl`.

Recover only after GitHub proves the exact runner is absent or `offline` and
not busy. Reinstall the reviewed Actions runner archive at the exact directory
reported by the watchdog, verify the release SHA-256, and re-register the exact
name and role labels with `config.sh --unattended --replace --disableupdate`.
Then use the runner's supported service lifecycle rather than editing launchd
state by hand:

```sh
cd /absolute/runner/directory/from-the-watchdog
./svc.sh uninstall 2>/dev/null || true
./svc.sh install
./svc.sh start
./svc.sh status
```

Require all three postconditions: `runsvc.sh` exists, `launchctl print
gui/$(id -u)/<exact-label>` is running, and the GitHub runners API reports the
exact name online with the intended role label (for example `pulp-preamble`).
Use the GitHub App wrapper for API and registration-token calls so a stripped
SSH shell or personal-token quota cannot create a false diagnosis. If GitHub
reports busy or returns unknown state, stop; do not replace the registration.

## Disk write-latency watchdog

`com.danielraffel.tartci.disk-watchdog.plist.template` runs `tartci disk watch`
every 60 s. On m5studio on 2026-10-12 every create on `/Volumes/<data-volume>`
stalled about 6 s for hours while reads stayed instant, and the kernel log
had rotated before anyone looked (outage O10). Each pass:

- probes every watched path (`TARTCI_DISK_WATCH_PATHS`, rendered from the
  profile's `host.tart_home` and `host.cache_root`) with a create, a one-byte
  write, `fsync` and `unlink`, in a child process it waits on for at most
  10 s. The pass itself never touches the volume. A probe that outlives
  SIGKILL is in the kernel; it is recorded as outstanding, and no second probe
  starts on that path while it lives;
- treats a write over 1 s, or one that does not finish, as the start or
  continuation of an episode. Once per episode it saves
  `~/.tartci/state/disk-watchdog/evidence/<path>-<start>/`: `log-show.txt`
  (`/usr/bin/log show --last 5m`, APFS and kernel), `ps-blocked.txt`
  (processes in state D or U), `sample-<pid>.txt` for the stuck probe and up
  to five blocked processes, and `evidence.json` naming the ones whose stack
  is in `open()`. Every capture is bounded and abandoned, never waited on;
- reports through the host-off alert path: a `disk_latency_slow` event in
  `~/.tartci/state/disk-watchdog/events.jsonl` and one GitHub issue per
  episode, closed with `disk_latency_recovered` after three fast probes in a
  row. `TARTCI_DISK_WATCH_ISSUE=0` keeps the evidence and the event but opens
  no issue.

The same pass checks Xcode's device filesystem. CoreDevice mounts a
network-paired iPhone at `~/Library/Developer/CoreDevice/DeviceFS` (type
`devicefs`); when its DeviceFS helper wedges, every stat of the mount blocks in
the kernel for good, so `rg`/`find` over `$HOME`, `lsof` with a path and `du`
leak unkillable processes (m3 from 2026-10-18; m5studio on 2026-10-22, where it
read as an external-volume failure). Each pass lists devicefs mounts from the
kernel mount table and stats each in a bounded child probe. A wedge is
confirmed by a probe the kernel keeps past SIGKILL, or by no answer on two
passes in a row; one slow listing is never acted on. On a confirmed wedge the
pass saves evidence first, then SIGKILLs only the DeviceFS helpers `ps` shows
stuck in the kernel (state U), force-unmounts the wedged mount (never starting
a second `umount -f` while an earlier one is stuck), and opens one
`devicefs_wedged` episode, closed after three healthy passes. Processes
blocked on the mount are released once the stuck helper is killed (a SIGKILL
to its pid freed a 19 h `rg` on m5studio with no reboot); any still stuck after
that need a reboot, and the issue counts them. Once three probes
are stuck the pass stops probing: it takes no action, keeps the episode open
and says a reboot is needed. A `mount` that does not answer counts as unknown,
never healthy. `TARTCI_DEVICEFS_REMEDIATE=0` reports without acting.

The pass also alarms on free space. The floors are the fleet manifest's
`kind = "disk_floor_gb"` keys under `[hosts.<host.id>]`, read from the file
named by `TARTCI_FLEET_MANIFEST` or the profile's `[disk_watch] fleet_manifest`
(nothing is hardcoded). A work volume once fell to 96 GiB free against a
200 GiB floor while only the slow-write alarm fired. Below a floor the pass
opens one `disk_free_low` episode and one GitHub issue per volume, naming the
free space, the floor and the five largest directories (depth-1 `du`, bounded
by `TARTCI_DISK_DU_TIMEOUT_S`, 20 s, per root) under the work roots on that
volume: `TARTCI_DISK_WORK_ROOTS`, else `[disk_watch] work_roots`, else the
profile's `host.tart_home`, `host.cache_root` and `[reclaim]` worktree roots.
Free space is read in a bounded child (`TARTCI_DISK_FREE_TIMEOUT_S`), like the
write probe. The episode closes (`disk_free_recovered`) after three passes at or
above the floor plus 10%. With no manifest, no entry for the host, no floors or
no tomllib the check is off, and the pass says why on stderr once per change.
It never deletes anything.

`tartci disk status [--json]` prints each path's last probe stamped with its
own time, its open episode and its evidence directory, and the device
filesystem's last check. A last probe older than 10 minutes
(`TARTCI_DISK_STALE_S`) is marked STALE: the agent is not running, and the
reading is history, not a current fault. The agent is a support agent: declare
`disk-watchdog` in the host profile's `[support_agents] declared` list to
install it through `support_agents`.

## Pool-status log

`com.danielraffel.tartci.pool-log.plist.template` runs `tartci pool log` every
300 s. `tartci pool status` says what a host is doing now and keeps no
history, so a watcher that reads it could only be judged live; this log lets
host signals be scored against what actually happened. Each pass:

- reads this generation's `tartci pool status --json` in a child it waits on
  for at most 60 s, and nothing else (no ssh, no GitHub);
- condenses it to what a host reader classifies: `host`, `state`,
  `participating` and `problems` (each `fleet.config` section's problem, first
  500 characters);
- appends one record to `~/.tartci/state/pool-log/events.jsonl` when that
  changed, a `"heartbeat": true` record once an hour when it did not (so a gap
  means the agent was down), and `{"at", "error"}` once per distinct read
  failure;
- rotates the log at 2 MiB (`TARTCI_POOL_LOG_MAX_BYTES`) to `events.jsonl.1`,
  so a host keeps at most two files.

`tartci pool log --status [--json]` prints the log's sizes, its last record and
the age of the last write. Declare `pool-log` in the host profile's
`[support_agents] declared` list to install it through `support_agents`;
dropping the declaration boots it out and keeps the log.

## GitHub-hosted queue-saturation detector

`com.danielraffel.pulp.queue-saturation.plist.template` runs
`scripts/gh_queue_saturation.py` (as `tartci queue-saturation`, from the
installed generation) on a `StartInterval` (default 300s). It catches both
queue starvation and the earlier routing-preamble failure: queued
`resolve-provider` or `classify` jobs in a Build and Test run are sampled and a
job older than the grace window is reported as `preamble_starved`, even when
the Tart macOS census is empty. This prevents a supervisor's `queued=0` from
being mistaken for end-to-end health while the preamble is still pinned to a
hosted label. The original triad remains: deep repo-wide queue **and** idle
required-gate capacity **and** a required check pending past grace reports
GitHub-hosted starvation. The detector runs on the always-on Mac because a
scheduled workflow on `ubuntu-latest` would queue behind the saturation it is
meant to report. Dry-run is the default (`PULP_SAT_APPLY=0`); set
`PULP_SAT_APPLY=1` to open/update a tracking issue for either condition.
Decision logic is covered hermetically by `scripts/test_gh_queue_saturation.py`
(no network, no `gh`, no clock); live sampling is bounded to eight queued Build
and Test runs, uses at most four concurrent API calls, and ignores API failures
fail-closed. Design:
`planning/2026-07-06-ci-queue-saturation-watchdog.md` in the pulp repo. Install:

```
mkdir -p "$HOME/Library/Logs"
sed -e "s|\$HOME|$HOME|g" \
  launchd/com.danielraffel.pulp.queue-saturation.plist.template \
  > "$HOME/Library/LaunchAgents/com.danielraffel.pulp.queue-saturation.plist"
launchctl bootstrap "gui/$(id -u)" "$HOME/Library/LaunchAgents/com.danielraffel.pulp.queue-saturation.plist"
launchctl kickstart -k "gui/$(id -u)/com.danielraffel.pulp.queue-saturation"
```

After install, the launchd watchdog keeps a loaded copy rendered from this
template (keeping the host's `PULP_SAT_*` values), so a template change reaches
the host on its next self-update without a hand re-render.

## Schedule backstop for throttled safety-net crons

GitHub delays `schedule` events under load and drops the ones that pile up. On
Generous-Corp/pulp every hourly-or-faster cron fires about once every five
hours (7 or 8 runs in 41 h for a `*/15` or `*/30` workflow), while daily crons
still fire daily, five to seven hours late. Run numbers stay contiguous, so the
runs are never created; nothing in the repository disables them.

`com.danielraffel.pulp.schedule-backstop.plist.template` runs
`scripts/schedule_backstop.py` every 300 s. It reads the repository's
`.github/schedule-backstop.json` (kept consistent with each workflow's cron,
dispatch inputs, concurrency group, and hosted runner by the repository's
`schedule_backstop_check.py`) and calls `workflow_dispatch` on a listed
workflow when the newest run on `main`, from any event, is at least
`cadence_minutes` old, none is queued or running, and this agent has not
dispatched it within the cadence. It only dispatches: runs stay on
GitHub-hosted runners and the crons stay as a backstop, so off, erroring, or
host-down means exactly today's behaviour.

Run reads deliberately omit the server-side `branch=` filter: a cold
`branch=main` read intermittently returns a page weeks old, which would read as
overdue. The ref is selected client-side from an unfiltered page instead.

Install on exactly one always-on host, chosen by the fleet profile's top-level
`schedule_backstop` key (above the first table):

| value | agent installed by `tartci setup` |
|---|---|
| `"live"` | yes, `TARTCI_BACKSTOP_APPLY=1` and `TARTCI_BACKSTOP_AUTHORITY=1` |
| `"dry-run"` | yes, both `0`: logs `would_dispatch`, paced as apply would pace it |
| `"off"` (default, key unset) | nothing |

Only `profiles/m3-macos-fleet.toml` says `"live"`; there is no standby host, so
with m3 down the crons carry on alone. `tartci setup` runs
`scripts/install_schedule_backstop_agent.sh --install` (non-fatal; `--plan`
shows what it would do and writes nothing). It reads the installed profile
snapshot (`~/.config/tartci/macos-fleet-profile.toml`, or
`TARTCI_FLEET_PROFILE`), renders the template so the agent runs
`~/.local/bin/tartci schedule-backstop` (the installed generation, so a
self-update carries the script), and bootstraps and kickstarts it only when the
rendered agent differs or is not loaded. It refuses a temporary HOME before any
launchctl call. When the profile says `"off"` but an agent is present it is
reported and left alone, because a profile snapshot older than the key reads as
off; a mode it cannot read (no tomllib, an invalid value) changes nothing and
exits 5. The backstop's state, `~/.local/state/tartci/schedule-backstop.json`,
is never touched, so its own-dispatch pacing survives a reinstall. The launchd
watchdog also re-renders a loaded agent that drifted from the template, keeping
its `TARTCI_BACKSTOP_*` switches.

Steady state is about 50 App API calls per hour. Decision logic is covered
hermetically by `scripts/test_schedule_backstop.py`, the installer and profile
gate by `scripts/test_install_schedule_backstop_agent.py`.

Undo on a host:

```
scripts/install_schedule_backstop_agent.sh --uninstall
# equivalently:
launchctl bootout "gui/$(id -u)/com.danielraffel.pulp.schedule-backstop"
rm "$HOME/Library/LaunchAgents/com.danielraffel.pulp.schedule-backstop.plist"
```

then set `schedule_backstop = "off"` (or remove the key) in that host's profile
so the next `tartci setup` does not reinstall it.

A daily workflow is listed with `cadence_minutes` 1440 (the only value
allowed above 60): it is dispatched only when no run on the ref is a day old,
so a check that counts consecutive days, such as the read audit's Stage 0
streak, cannot lose a day to a dropped cron. Its late cron can still fire
right after such a dispatch; the workflow's concurrency group keeps that to
one run.

Judge it by runs per listed workflow per day against `1440 / cadence_minutes`,
with total Actions runs and minutes as the control.

## Declared support agents

The fleet profile names the support LaunchAgents a host carries:

```toml
[support_agents]
declared = ["reclaim", "artifact-cache-refresh", "keychain-unlock", "launchd-watchdog", "reap"]
bootstrap = ["reap"]
```

`scripts/support_agents.py` holds the registry of declarable agents (today the
disk reclaimer, the artifact-cache refresher, the keychain unlocker, the
schedule backstop, the reuse canary, the launchd self-heal watchdog and the
Tier-2 reaper). The watchdog and the reaper render with `TART_HOME` from the
profile's `[host].tart_home`, so each host's agent reads its own Tart store;
they used to be rendered by hand from this file, which is how m5studio was
brought up serving gate VMs with no watchdog (no heal pass, no skew or tool
freshness refresh). Every shipped profile declares both, so a host missing one
reads `missing` in the plan receipt and `tartci doctor fleet` reports
`host_agents_missing`. Each with an install script renders with exactly the `render_launchd_template.py`
arguments its `install_*_agent.sh` uses, so a host those scripts installed
reads byte-identical; `scripts/test_support_agents.py` proves that per agent.
An agent's own settings stay where they are (`schedule_backstop`, `[reclaim]`);
this table only says which agents the host carries. `schedule-backstop` must be
declared exactly when `schedule_backstop` is `live` or `dry-run`, and
`reuse-canary` exactly when `[reuse_canary] enabled = true`.

The watchdog's frozen-lane threshold comes from the profile too:

```toml
[launchd_watchdog]
stale_log_seconds = 4500   # 600-14400; absent = the watchdog's 1800 default
```

It renders as `TARTCI_WATCHDOG_STALE_LOG_SECONDS` in the watchdog's
environment, which `tartci launchd heal` reads as its `--stale-log-seconds`
default (an explicit flag still wins). Every shipped profile sets 4500. Before
this, m1, m5 and m5studio carried `--stale-log-seconds 4500` only in
hand-edited plists, so any re-render from this file restored the 1800 default
and the heals that #191 diagnosed (#195).

The same table carries the host's TCC context probe, which the silent-wedge
classifier in `scripts/tcc_wedge.py` needs before it may run the root heal:

```toml
[launchd_watchdog]
tcc_context_probe = ["/usr/bin/ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=5",
                     "localhost", "/usr/bin/python3 -c '...os.open(...)' /Volumes/Example/VMs"]
```

It renders as `TARTCI_TCC_CONTEXT_PROBE` (the argv joined with shell quoting,
which `tcc_wedge` splits back to the same list). The validator refuses a value
that is not an argv list of non-empty strings, whose program is not an absolute
path, or none of whose words (shell-split, so the remote command of an `ssh`
counts) names `host.tart_home` or a path below it: the reading must open the
store itself, because a probe that only reaches the host or does not name the
store would approve a root heal for a slow or broken volume. Absent, nothing renders
and the classifier records the reading as not configured. Validate a new value
from both contexts before declaring it: a plain shell, and a `launchctl submit`
job (removed afterwards), which is the context the watchdog runs in. A
launchd job opening the store directly is refused by TCC, so a probe that
answers there proves it reached the granted context.

After self-update verifies the lanes it runs `tartci fleet-macos support-agents
auto`. With `bootstrap = false` that is a plan: it compares each declared
agent's installed plist with its render (`match_bytes`, `match_plist` for key
order only, `differs` with each key path named, `missing`), lists every agent
under the `com.danielraffel.tartci.` and `com.danielraffel.tmp.` prefixes that
is neither declared, a lane, nor owned by another named installer, and writes
`~/.tartci/state/support-agents/last.json`. Nothing on the host changes. With
`bootstrap = true` it renders every declared agent first (one failing render
changes nothing in the pass), then writes and (re)bootstraps what is missing or
differs, kickstarting only agents whose template has `RunAtLoad`, and leaves a
matching, loaded agent alone. A declaration dropped from a present table, that
the previous receipt shows declared under a present table, is booted out and its
plist moved to `~/.local/share/tartci-support-agents.retired-<date>/`; its log
stays. An absent table manages and removes nothing.

`bootstrap` may also be a list of declared names: only those agents are
written and (re)bootstrapped, every other declared agent is planned and
reported exactly as with `false`, and a list never drops an agent. Every
shipped profile uses `bootstrap = ["reap"]`. On 2026-10-09 every profile
declared the VM janitor and only m3 had it, because `false` kept the step to a
plan; the list installs the janitor on the next self-update without touching
the other agents. `tartci doctor fleet` reports `vm_janitor_missing` (PROBLEM)
while the janitor is undeclared, missing or not loaded, and `vm_janitor_loaded`
once it is.

Taking an agent out of a `bootstrap` list does not unload it: the agent goes
back to plan-only, and a host that already has it keeps it loaded and running
the plist it was last given. To remove it from a host, drop it from `declared`
(the next apply boots it out and retires its plist, as above), or `launchctl
bootout gui/$(id -u)/<label>` by hand.

The step never fails the update: a failure is a receipt step with `ok=false`
and a `tartci doctor fleet` finding (`support_agents_pending`,
`support_agents_drift`, `undeclared_fleet_agent`). Before draining, self-update
refuses a target whose checkout cannot render a declared agent. The
`install_*_agent.sh` scripts and their `tartci setup` calls remain until
`bootstrap = true` is proven across the fleet.

## Reuse canary for Shipyard's bindable mac records

Shipyard binds a pull request's mac validation to an earlier run of the same
tree only when a bindable record for that tree exists on a host whose Shipyard
runs in `shadow_compare` mode. Pull requests run only the fast tier, so nothing
else writes one.

`com.danielraffel.tartci.reuse-canary.plist.template` runs
`scripts/reuse_canary.py` every 6 h (`RunAtLoad` off: a pass builds Pulp for up
to three hours, so loading the agent must not start one). Each pass:

- does nothing when another pass holds its lock;
- refuses, touching nothing, when pool participation is off or draining (which
  covers a self-update in progress);
- reads origin/main's head with `git ls-remote` and skips it when today's
  ledger holds a completed (`ran`) pass for that SHA or two starts of it; a
  failed, timed-out or unrecorded pass, or a half-run, may retry within that cap;
- refuses unless `shipyard --json reuse records` reports
  `changed_surface_execution_mode` = `shadow_compare`;
- checks out a dedicated worktree, `<worktrees_root>/pulp-reuse-canary`, at the
  SHA (lineage-marked active; never another disk when the root's volume is not
  mounted);
- runs `shipyard run --targets mac` there with `PULP_BUILD_CLASS=background`,
  in its own process group, bounded at three hours, with a progress line in
  `~/Library/Logs/tartci/reuse-canary.log` every two minutes;
- records `shipyard --json reuse records` for the SHA verbatim. Only that
  output says whether the pass is bindable; an empty list after a pass means
  the store filed nothing;
- writes a receipt under `~/.tartci/state/reuse-canary/attempts/` and one
  terminal event in `events.jsonl` beside it.

It is enabled per host by the fleet profile:

```toml
[reuse_canary]
enabled = true
repo = "/Volumes/<data-volume>/Code/pulp"
worktrees_root = "/Volumes/<data-volume>/Code/agent-worktrees"
```

Only the m3 and m1 profiles enable it, and declare `reuse-canary` in their
`[support_agents]` table; it is installed through that declaration (there is no
separate install script), so it reaches a host only once that host's
`bootstrap` is on.

The agent is in `UNINTERRUPTIBLE_AGENTS`: a `shipyard run` cut mid-way leaves a
half-run no later pass can classify. The interval guard kicks it like any fleet
timer when launchd stops starting timers, so a stalled host still runs it within
12 h. `tartci doctor fleet` reports `reuse_canary_stale` when no pass has been
recorded for 13 h and `reuse_canary_no_bindable` when no pass has produced a
bindable record for 36 h. Tests: `scripts/test_reuse_canary.py`.

## Release CLI macOS launchd rule

`Release CLI` is a different workload from `Build and Test`, so serve it with a
different Tart VM label and LaunchAgent. Use
`com.danielraffel.pulp.tart-runner-macos-release.plist.template`, which uses
ordered `TARTCI_RUNNER_WORKFLOW_TIERS` entries for `Release CLI`, `Sign and
Release`, and `Release-path PR gate`. Every runner advertises the shared pool:

```text
self-hosted,macOS,ARM64,pulp-build-vm-release
```

Keep `PULP_RELEASE_MACOS_RUNS_ON_JSON` on the existing fallback lane until a
real Release CLI proof claims `pulp-build-vm-release` and completes. After that,
the intended selector is:

```json
["self-hosted","macOS","ARM64","pulp-build-vm-release","pulp-release-tagged"]
```

Route the PR-time gate through its separate selector:

```json
["self-hosted","macOS","ARM64","pulp-build-vm-release","pulp-release-pr-gate"]
```

Do not switch either workflow selector until the tier-capable supervisor is
deployed on every host; otherwise newly queued jobs request labels no runner
advertises.

Each tier line is `class-label|exact workflow display name`. First-seen class
labels define priority; workflows sharing the same label form one
GitHub FIFO class. The Pulp template assigns tagged workflows
`pulp-release-tagged` and the PR gate `pulp-release-pr-gate`. The JIT runner
advertises only the selected class, preventing an older lower-tier job from
claiming tagged-release capacity. It still boots through one supervisor and the
same host-wide VM cap. Existing single-name and plural-name
agents need no migration.

The M5 host obtains this lane from `profiles/m5-macos-fleet.toml`, rendered as
`com.danielraffel.tartci.tart-runner-macos-fleet.m5.pulp-release`. The generated
agent preserves the contract above while bringing the controller under the
fleet receipt, readiness, and pool-lifecycle gates. Its replacement list names
only the legacy `com.danielraffel.pulp.tart-runner-macos-release` label; retire
that label through the normal generated installer only after this source change
has merged. Do not manually load either controller during source preparation.

On a host not managed by a generated fleet profile, migrate an installed
release agent by rendering the current template over its plist (preserving that
host's `TART_HOME` substitution), then drain/reload the single
`com.danielraffel.pulp.tart-runner-macos-release` LaunchAgent. Do not load one
release agent per workflow.

## Windows QEMU launchd rule

The Windows lane uses QEMU directly, so every participating Apple Silicon host
needs Homebrew QEMU on the service PATH, the same Windows qcow2 golden in a
local golden store, and tartci installed with `./tartci setup`. The qemu
template runs `$HOME/.local/bin/tartci serve windows`, the installed
generation, rather than a mounted workspace.

Leave `TARTCI_RUNNER_QUEUE_MATCH_LABELS=1` unless you are debugging the queue
poller. With that default, the supervisor only boots QEMU when a fresh queued
job's requested labels can be satisfied by the configured runner labels, for example
`self-hosted,Windows,ARM64,pulp-build-windows`. That makes it safe to keep the
LaunchAgent loaded while a repo still defaults ordinary Windows jobs to
GitHub-hosted `windows-latest`.

Per-job diagnostics are separate from the disposable overlay. The template
writes them under `TARTCI_WIN_LOGS`. `preflight.log` records `vcvarsall`
discovery and `cl.exe` visibility, and `runner-output.log` records the same
MSVC environment import immediately before the Actions agent starts. Override
the default `arm64` `vcvarsall` target with `TARTCI_WIN_VCVARS_ARCH` when a repo
needs a different Visual Studio environment:

```sh
tartci timings "$HOME/VMs/logs/tartci-win"
tail -F "$HOME/Library/Logs/tartci/qemu-runner-windows.log"
```

Use a Windows-native workflow for proof runs before setting a repo-level
Windows `runs-on` variable. A Unix shell smoke can prove assignment, but it will
fail on Windows if the step assumes tools like `chmod`.

## Janitor

`com.danielraffel.tartci.reap.plist.template` runs the Phase-4 Tier-2 janitor:

```sh
tartci doctor --reap --json --fix
```

It is safe-by-construction rather than denylist-only. VM or overlay deletion
requires both an allowed CI prefix (`pulp-`, `linux-ephr-`, `win-ephr-`, and
`tartci-` by default) and a tartci state-file ownership marker. Goldens,
`pulp-vm`, `rosetta-probe`, and bench names remain protected. Offline GitHub
runner registrations are removed only when they match an owned CI prefix and no
fresh live supervisor heartbeat backs them. Windows `KEEP_FAILED=1` inspection
VMs are held for the configured keep-failed window before they become reap
candidates. Run it report-only first:

```sh
TART_HOME="$HOME/VMs" "$HOME/.local/bin/tartci" doctor --reap --json
```

Then install the LaunchAgent once the report is clean. Logs land in
`~/Library/Logs/tartci/tartci-reap.log`. A pass whose stdout is that file
renames it aside once it reaches 8 MiB and keeps 3 generations
(`tartci-reap.log.1` is the newest), as the reclaim log does.

### Disk reclaimer

`com.danielraffel.tartci.reclaim.plist.template` runs the second janitor:

```sh
tartci reclaim --json --fix
```

The reap agent above frees the VM store; this one frees the volume underneath
it. They are separate because they protect different things: reap keys off a
tartci ownership marker on a VM, and no such marker exists on a developer's
build directory.

It exists because the disk axis of a lease is fatal rather than degrading. A
host whose data volume fills denies EVERY lease `disk_capacity_exceeded` and
stops serving, while its share of the load moves silently to whatever host is
left. m5 reached 14 GiB free on a 3.6 TiB volume, with 488 build directories
totalling 1.32 TB and no cleanup agent of any kind, and refused 276 leases
before anyone noticed the gate was dead rather than slow.

Deletion is safe-by-construction in the same shape as reap. A directory is
removed only when every positive check passes: its basename is a build-directory
name (`build`, `build-<key>`, `build-cov*`, `build-coverage*`), it carries a
generated-tree marker (`CMakeCache.txt`, `build.ninja`, `CMakeFiles/`), it
carries no source marker (`.git`, `CMakeLists.txt`, `Cargo.toml`,
`package.json`) of its own, no live build process names its path, and nothing
inside it changed inside the age gate. A directory that merely has the name is
skipped, and the report says which check rejected it.

Be precise about what the liveness check is worth, because it is the one gate
that sounds stronger than it is. It compares each candidate's path against the
command lines of live build processes, both as spelled and resolved through
realpath, so a build invoked with a relative path from inside its own tree can
name a directory the scan cannot match. It is a cheap first filter, not a proof
of idleness. The gate that actually carries the weight is the age re-check: the
mtime is read a second time immediately before `shutil.rmtree`, so a tree that
was touched between the scan and the delete is kept and reported as
`touched_during_pass`. The window that matters is the one between deciding and
deleting, and that is the window the re-check closes.

A candidate whose age cannot be measured is never deleted. `EACCES`, `EPERM`,
`EIO`, and `ELOOP` while walking a tree mean the janitor could not see it, and
it is kept with the reason `unmeasured`. A vanished entry (`ENOENT`) is
deliberately not in that set: it is a normal, constant event on a live build
tree, and it is positive evidence the tree is busy rather than a failure to
measure.

A `--fix` pass writes a bounded heartbeat to stderr, which the plist points at
the same log file as stdout, so the JSON document on stdout stays parseable. It
announces the pass start and the candidate count, then at most one line every
five minutes as it works, and one line naming each tree immediately before it
is removed. That last line is never rate limited. Two reasons: the watchdog reads this agent's
liveness from its log mtime, so a long working pass must not look frozen, and if
the process is killed mid-unlink that last line is the only record of which tree
was left half deleted.

Two age tiers, so an idle host keeps recent build dirs warm and a full host
reclaims harder: `TARTCI_RECLAIM_MIN_AGE_DAYS` (30) always applies, and the
shorter `TARTCI_RECLAIM_PRESSURE_MIN_AGE_DAYS` (7) applies as well once free
space drops below `TARTCI_RECLAIM_PRESSURE_FREE_GB` (200).

`TARTCI_RECLAIM_FAIL_BELOW_GB` (60) closes the escalation half. A host still
below the floor after a pass exits 3 with a named reason on stderr, so launchd
records a failing janitor and a supervisor sees a full disk rather than only
seeing refused leases. That gap is why the m5 outage ran for days.

Exit 4 is the separate case, and the distinction matters to whoever reads the
recorded status: 3 means the pass measured the host and it is genuinely still
full, while 4 means a measurement the decision depends on could not be taken at
all (the process table, or free space with a floor set), so nothing was deleted
and nothing was certified. Both are failures, but 3 asks for disk and 4 asks why
the janitor cannot see. Exit 2 means no scan root resolved, and 0 means the pass
ran and the host is above its floor.

The boot data volume (`/System/Volumes/Data`) has its own floor,
`TARTCI_RECLAIM_BOOT_FLOOR_GB` (30), judged whenever the lease floor above does
not already cover that volume. That is m3, whose Tart store is on Workshop:
judging the lease floor on the Tart store's volume is right for leases, but it
left nothing watching m3's boot disk, which went from 57 GiB free to 2 GiB on
2026-10-01. A pass that leaves the boot volume below its floor exits 5 (the
lease volume wins with 3 when both are low), status reports `boot_low`, and the
doctor reports `reclaim_boot_low`. On hosts whose Tart store is on the boot
disk the lease floor already judges it, and the receipt says `lease_floor`.

The same pass removes test and validation scratch from the two temp roots on
the boot volume, which no scan root reaches (`scripts/scratch_dirs.py`, opt-in
with `[reclaim] scratch_dirs = true`): Shipyard's per-run
`/private/tmp/shipyard-validation-*`, the Pulp test prefixes it names in the
per-user temp dir, and Chrome's `code_sign_clone.*` app-bundle copies. Only
named patterns are examined; an entry goes only when it is ours, nothing has a
file open in it, no process command line or environment names it, and nothing
in it changed for `scratch_idle_hours` (12; 4 while the boot volume is below its
floor). Directories a test left read-only are made writable first, which is
what every earlier cleanup lacked.

It also reaps regenerable build output that agent lane worktrees leave behind
(`scripts/worktree_outputs.py`, opt-in with `[reclaim] worktree_roots = [...]`,
default empty). Under each root, to depth 4, a `target`, `build`, `.build` or
`node_modules` directory whose parent holds a `.git` goes when nothing in it
changed for `worktree_output_idle_days` (3; 7 under `w-*` lanes and
`.fleet-pass-*` dirs) and no live pid or lock file or running command names it.
Nothing is removed while the volume is at or under
`worktree_output_target_used_pct` (85); above it the oldest go until it is back
under; at or above `worktree_output_pressure_used_pct` (92) every eligible one
goes. Each pass is niced and capped (`worktree_output_max_dirs` 25,
`worktree_output_max_gib` 150, `worktree_output_budget_seconds` 900). The
`reclaim_pass` event's `worktree_outputs` field lists what was removed and kept.

This agent prevents a slow fill; it does not rescue a host that filled today.
The age gates are the binding constraint, by design: measured against m5's real
tree on 2026-09-10, right after the outage was cleared by hand, a 30-day pass
found 128 candidates and would have deleted none, and even the 7-day pressure
tier reclaimed only 1.6 GiB, because nearly every surviving build directory had
been written in the preceding week. The same scan at a 12-hour gate would have
deleted 98 directories totalling 616 GiB, which is the measure of how much the
gate is holding back rather than failing to see. A host that fills with work
genuinely younger than the pressure gate is meant to exit 3 and escalate to a
human, never to delete a build somebody is still using.

Run it report-only first. Without `--fix` the pass is a dry run and prints what
it would remove:

```sh
"$HOME/.local/bin/tartci" reclaim
```

A dry run reports the bytes a `--fix` pass would free, both in the summary line
("would reclaim N GiB") and in the JSON `reclaimed_bytes`, so the report-only
step tells you what the rollout is actually worth on that host. Under `--fix`
the same figure is what was freed.

Scan roots are discovered rather than declared: the janitor keeps whichever of
`~/Code` and the installed fleet profile's `[reclaim]` code root (the parent
of `repo` / `worktrees_root`, e.g. `/Volumes/<data-volume>/Code` on m3,
`/Volumes/<data-volume>/Code` on m5studio) the host actually has, and measures free
space on every volume those roots span. The `TARTCI_RECLAIM_FAIL_BELOW_GB`
floor is judged against the tightest of those volumes, so a healthy disk cannot
certify a full one. Pressure is scoped per volume instead: only candidates on a
volume under `TARTCI_RECLAIM_PRESSURE_FREE_GB` take the shorter
`TARTCI_RECLAIM_PRESSURE_MIN_AGE_DAYS` gate, because failing more is safe and
deleting more is not.
`TARTCI_RECLAIM_ROOTS` still overrides with a colon-separated list, but reach
for it only for a one-off run. A declared root that exists on the wrong volume
is the one fault nothing downstream can catch: the pass reports a clean exit 0
forever while the volume it was installed to protect fills up, which is what
`$HOME/Code` did on a host that keeps its code on Workshop.

The scan depth is 5, raised from an earlier 3. Depth 3 reached
`Code/<repo>/build` and `Code/agent-worktrees/<worktree>/build-cov`, but it
could not see `<root>/<repo>/.claude/worktrees/<worktree>/build`, a nest that
sits five levels below the scan root and now holds the largest single
reclaimable tree on the fleet. On m3 that blind spot was 14.86 GiB of the
1020.17 GiB reclaimable under Workshop, and 14.64 GiB of it was one directory.
Depth is the right knob rather than a per-host list of nests, because one
number names the same pattern on m3, m5 and m1, while a nest list rots the next
time a worktree root moves.

Scanning deeper does not weaken the guards, since the marker, source-marker,
live-process and age tests are all depth independent. A build tree is removed
whole, so the source-marker test is asked twice: once about the directory
itself, and once about everything up to four levels below it. A build tree that
fetched its dependencies holds real checkouts at `_deps/<name>-src/.git`, and
one carrying local edits - or one with no `.git` of its own - does not come
back. A subtree that cannot be read counts as a possible checkout, not as an
absent one, so the tree is kept. Measured on m3's Workshop
root, depth 5 exposes 94 build-named directories that depth 3 never saw, and 88
of them are refused for carrying no generated-tree marker: that is precisely
what `external/skia-build/build`, cargo `target/debug/build`, and
`node_modules/*/build` are. The 6 that pass the marker gates are regenerable
CMake trees, and they still face the live-process and age gates before anything
is removed.

Stop at 5. Deeper scans surface no further reclaimable bytes and only cost walk
time, so 5 is the smallest depth that misses nothing. Depth is also not what
decides whether a host reclaims anything: on a host whose build trees are
rebuilt daily, the age gate is the binding constraint, and lowering that gate to
chase the bytes would delete trees that are still live.

Logs land in
`~/Library/Logs/tartci/tartci-reclaim.log`. The agent runs hourly rather than
the reap agent's five minutes: a pass walks the scan roots and sizes
candidates, and a disk fills over days.

That log is bounded, because it lives on the volume the janitor exists to
protect and launchd appends every pass to it forever. Nothing used to truncate
it: m3 was carrying 368 MiB of tartci logs when the bound was written. Each
pass renames the log aside at startup once it reaches
`TARTCI_RECLAIM_LOG_MAX_BYTES` (8 MiB) and keeps `TARTCI_RECLAIM_LOG_GENERATIONS`
(5) of it. `TARTCI_RECLAIM_LOG` must name the same path as `StandardOutPath`,
which is what the template does; leaving it unset disables rotation entirely.

It renames rather than truncates, because launchd opens `StandardOutPath` fresh
on every spawn of a `StartInterval` job. That was measured on a throwaway job
rather than assumed, and it has a visible consequence: the descriptor a pass
inherited still points at the inode it just renamed, so the pass that triggers a
rotation writes into generation 1 and the new file starts collecting at the next
spawn. The worst case on disk is therefore generations x (max bytes + one
pass's output), roughly 40 MiB, not generations x max bytes exactly.

`tartci status` reports whether this host has the agent, whether launchd holds
it, when it last wrote its log, and the free space on each volume the janitor
scans. Ask it before assuming a host is protected: the failure it exists to
catch is silent, because a host that never got the agent looks exactly like a
host whose passes are all finding nothing.

It reports both janitors on their own lines, the disk reclaimer above and the
VM reaper from the Janitor section, because a host can carry either, both, or
neither: m3 has the VM reaper and no disk reclaimer, while m1 and m5 have no VM
reaper at all. A single collapsed line would have read as healthy on exactly
the host that is half covered.

It reads the roots from `disk_reclaim` itself rather than keeping its own list,
so status cannot disagree with the janitor about which volumes are scanned, and
it prints `unknown` rather than a figure when a volume cannot be read. An
unreadable volume is not a healthy one.

With the fleet profile's `[reclaim] pulp_worktree_builds` on, the pass also
runs Pulp's own reapers from a fresh origin/main (`scripts/pulp_reapers.py`):
`clean_build_cov.sh` every pass over `worktrees_root`, and
`clean_worktree_builds.sh` there only under pressure. The cheap coverage reaper
additionally runs, every pass, over each discovered scan root that holds
worktrees of any clone of this repository: a direct child whose `.git` is a
gitdir file and whose repository's `remote.origin.url` normalizes to the
configured repo's (`git@host:path`, `ssh://`, and `https://` forms compare equal).
The pass warns `worktrees_outside_profile_root root=… count=N` for each. m5studio's
boot volume filled to 99% on 2026-10-04 with coverage dirs in `~/Code` worktrees
while the reaper ran only over its Atelier root, and those worktrees belong to a
second clone (`~/Code/pulp`), so matching the configured clone alone missed them.
If the configured repo's origin cannot be read, nothing outside the profile root
is scanned and the receipt says `configured_origin_unreadable`; a child whose
origin cannot be read is never counted. The receipt's `pulp_reapers.discovery`
records the roots scanned and the children seen, so "scanned N, matched 0" reads
differently from "did not run", and `outside_profile_roots` plus each run's
`reason` and `worktrees_root` are kept in `last-run.json`. A clone's in-repo
agent worktrees (`<clone>/.claude/worktrees`) lie under none of those roots, the
configured clone's included (the reaper's own repo root is the materialized
checkout), so where that directory exists the same script runs once more over
it (`configured_clone_agent_worktrees` / `discovered_clone_agent_worktrees`). The heavier reaper never
follows a discovered root. The root-level check is not a per-child filter:
`clean_build_cov.sh` removes `build-cov*` under any direct child of a root it
runs over, as it always has for `worktrees_root`.

Pulp ships its own `tools/scripts/clean_build_cov.sh`, which covers only
`build-cov*` inside one checkout. That stays: it is the repo-local convenience
for an external cloner who has no tartci. This agent is the fleet-wide job, and
it covers the ordinary `build/` and `build-<key>/` directories that were the
bulk of m5's 1.32 TB.

All unattended macOS, macOS-release, Linux, Windows, and reap agents explicitly
set `TARTCI_GH_CLI=ghapp`. Install the wrapper in the LaunchAgent `PATH` on
every host; no token or secret belongs in a plist. After rendering/loading each
installed agent, verify launchd received the wrapper selection (examples):

```sh
launchctl print "gui/$(id -u)/com.danielraffel.pulp.tart-runner-linux" |
  grep -A1 TARTCI_GH_CLI
launchctl print "gui/$(id -u)/com.danielraffel.tartci.reap" |
  grep -A1 TARTCI_GH_CLI
command -v ghapp
ghapp api repos/Generous-Corp/pulp --jq .full_name
```

A missing wrapper is a deployment failure; do not let the unattended process
fall back to ambient `gh`.

## Shipyard queue tick (ship-state reaper)

`com.danielraffel.shipyard.queue-tick.plist.template` runs
`scripts/shipyard_queue_tick.sh` every 5 min so leaked ship-state gets cleaned
up **independent of any interactive session**. Per ship-state record whose
worker is not live, it reads the pull request's state from GitHub and discards
the record (`shipyard ship-state discard`) when the pull request is merged or
closed, or after three consecutive explicit not-found reads. It keeps OPEN
records and never merges, enqueues or arms a pull request: landing is the
GitHub merge queue's job.

On a host that activated `ShipyardLauncher.app` (Shipyard's
`tools/shipyard-launcher`), every Shipyard call the tick makes runs through the
launcher, so macOS privacy consent judges the launcher's stable bundle identity
rather than the release's per-install `auth-generations/<id>/shipyard` path.
That path is a new identity after each release, and its first run from the
Removable Volumes repo root raised an unanswered consent alert (tartci#920). The
launcher's own `--launcher-active` verdict decides, bounded by
`SHIPYARD_QUEUE_LAUNCHER_TIMEOUT_S` (default 45 s). A host without an
activation record runs Shipyard directly as before. An activated launcher that
does not answer active also runs directly, and logs a
`launcher-fallback ... FINDING` line. `SHIPYARD_QUEUE_LAUNCHER=off` turns
routing off. Each tick logs `launcher=app` or `launcher=direct`.

It never edits state files, fails closed on any GitHub read error, skips
live/fresh workers, and logs the first stderr line of every failed GitHub or
Shipyard call. It defaults to **DRY-RUN** (`SHIPYARD_TICK_APPLY=0`); watch
`~/Library/Logs/shipyard-queue-tick.log`, then install in reap mode:

```sh
scripts/install_shipyard_queue_tick.sh \
  --gh-cli /absolute/path/to/ghapp \
  --mode dry-run
# Re-run with --mode reap --install after reviewing the plan.
```

The installer removes any previous health verdict before kickstart and succeeds
only after the newly started tick publishes a fresh healthy verdict. It waits
for that tick to finish however long it runs (a tick reads every open pull
request), up to `SHIPYARD_QUEUE_INSTALL_TICK_MAX_SECS` (default 3600). It
fails after `SHIPYARD_QUEUE_INSTALL_HEALTH_WAIT_SECS` (default 120) only when
the tick is not running and has published nothing. A failed install restores
the prior files and re-bootstraps the prior agent, retrying the bootstrap
that races launchd's asynchronous bootout. If the agent still is not loaded,
the installer says `ROLLBACK FAILED … NOT LOADED`, writes an `unhealthy`
`agent_unloaded` health verdict, and exits 4, so the host is never left
without a tick in silence. The launchd watchdog reinstalls a loaded tick
whose copy differs from the running tartci (`scripts/queue_tick_refresh.py`),
and never switches an unloaded one back on. Every mode
requires `--gh-cli` pointing to an executable GitHub App wrapper; unattended
operation never falls back to ambient `gh`. `--repo-root` sets the checkout
the merge-queue hold check and the superseded merge-group reaper run from. The
reaper needs it (Shipyard resolves its GitHub credential from that checkout's
remote), so without it the reaper is skipped and says so. `--mode live` and
`--authority` are retired and refused. Never hand-edit the installed plist;
re-run the installer.

An install from before the reaper-only tick may still set
`SHIPYARD_TICK_REAP_ONLY=0` or `SHIPYARD_QUEUE_AUTHORITY=1`. The tick accepts
them, reaps only, and writes `legacy_full_live_ignored` into every tick log
line and health verdict until the installer is re-run. This integration
requires Shipyard 0.80.0 or newer. The last machine verdict is written to
`~/Library/Logs/shipyard-queue-tick.health.json`, and its reason says what the
tick did (`mode=reap reaped=N open=N stalled=N live=N errs=N`); inability to
write that verdict is itself loud and nonzero. Unreadable or malformed queue
control and ship-state observations are unhealthy rather than successful
no-ops. Re-bootstrap after changing the installed plist.
Design + adversarial review: pulp
`planning/2026-06-30-ship-queue-resilience-design.md`.

### Superseded merge-group runs

Each tick also runs `shipyard rescue --superseded-merge-group --repo <repo>
--json` for every repository in `SHIPYARD_QUEUE_REAP_REPOS` (default
`Generous-Corp/pulp`). A `merge_group` run whose `gh-readonly-queue/*` ref no
longer exists validates a batch the queue already dropped, and holds a gate VM
until it ends. Shipyard decides which runs those are: it trusts only a ref
listing that includes `HEAD`, keeps any run whose ref is live, and skips runs
that hold no runner. The tick only runs it.

- It cancels only while `~/.config/tartci/reap-superseded-merge-groups.enabled`
  exists (`SHIPYARD_QUEUE_REAP_OPT_IN` names another path). Without the file
  it only reports. Remove the file to roll back.
- Each cancelled run (or, when reporting, each run it would cancel) is one
  tab-separated line in `~/Library/Logs/tartci/superseded-merge-groups.log`:
  time, host, repository, run id, ref, status and reason.
- It never fails the tick. A Shipyard error, unreadable output or a run past
  `SHIPYARD_QUEUE_REAP_TIMEOUT_SECS` (default 60) is one line in the tick log,
  and the rest of the tick goes on. A held merge queue skips it with the rest
  of the tick.

Enable it on the host whose queue tick runs, with the tick installed from
a checkout of the reaped repository:

```sh
scripts/install_shipyard_queue_tick.sh --gh-cli "$HOME/.local/bin/ghapp" \
  --mode reap --repo-root <checkout of Generous-Corp/pulp> --install
touch ~/.config/tartci/reap-superseded-merge-groups.enabled
```

Without `--repo-root`, each tick logs `reap-superseded <repo>: skipped: no
repo root configured` and never runs Shipyard. An install from before the
reaper ran from the repo root has none, so it skips every tick until the
operator reinstalls it with `--repo-root`; that reinstall is a required step,
not something self-update does. One root serves one repository: with more than
one in `SHIPYARD_QUEUE_REAP_REPOS` the tick skips the reaper and says so.

## Retire Orchard on upgrades

Deleting the old templates from a checkout does not stop an already-loaded
KeepAlive LaunchAgent. Every upgraded host must first preview and then apply the
idempotent cleanup:

```sh
scripts/disable_orchard.sh
scripts/disable_orchard.sh --apply
```

The apply step boots out the two retired controller/worker labels, removes only
their exact installed user plists, and fails unless both labels and both plists
are absent. It is safe to repeat and must be run on every former shadow host.

## Serving a different repo

1. Copy a template to `com.<you>.<repo>.<provider>.plist.template`.
2. Change the `<Label>` and the `--labels` argument to your repo's runner labels.
3. Point `TARTCI_RUNNER_REPO` (and golden/labels) at your repo via the plist's
   `EnvironmentVariables` or the `runner.sh` env defaults.
4. If you drive it from the Shipyard macOS GUI, add a matching row to that app's
   `CIServingLane.known` with your new label.

## Install (Pulp)

See the header comment in each `.plist.template` for the exact `sed` install
recipe (launchd does **not** expand `$HOME`/`$TARTCI_REPO` — the install `sed`
must write absolute paths). Logs land in `~/Library/Logs/tartci/`.
