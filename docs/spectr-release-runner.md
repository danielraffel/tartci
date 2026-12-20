# Spectr host signing

Spectr signing runs on a dedicated native Apple silicon runner. Its labels
are exactly `self-hosted,macOS,ARM64,spectr-release`. Build and gate labels
must never be registered on this runner. Guest runners carry no signing
inputs and reject Spectr release workflows before checkout.

The host launcher checks its live GitHub registration and runs the installed
`pulp ship doctor` before starting the listener. Its job-start hook repeats
these checks before any workflow step. Only `workflow_dispatch` on a protected
`release/v*` branch in `danielraffel/spectr` is accepted. Both `Spectr Release`
and `Spectr Intel installer backfill` use this route. Missing or unreadable
host, registration or signing evidence refuses the job with exit 78.

## Install on the signing host

This is a coordinated migration, not an automatic fleet-profile install.

1. Install the reviewed TartCI support generation on the signing host. Keep
   the launcher, hook, installed Pulp CLI and runner directory outside every
   guest mount and workflow checkout. Use a separate runner directory and
   service from any build or gate runner.
2. Register a repository-scoped Actions runner named `spectr-release-native`
   with the three platform labels and only `spectr-release` as a custom label.
   Use the existing host registration tooling. Do not put registration tokens
   in this repository, a plist, or a report. Do not start the unwrapped
   `svc.sh` service.
3. Render `launchd/actions.runner.danielraffel-spectr.spectr-release-native.plist.template`
   with `scripts/render_launchd_template.py`. Supply absolute `HOME`,
   `SUPPORT_ROOT`, `RUNNER_DIR`, `PULP_CLI`, `PULP_ROOT`, and `GITHUB_CLI` paths.
   `PULP_ROOT` must be a reviewed host-owned Pulp checkout, outside the
   runner workspace and guest mounts. The doctor needs a project root,
   but no build. The GitHub
   CLI must be able to read this repository's runner registration. Install
   through the host's managed LaunchAgent procedure, then declare this
   service in the host profile's `persistent_runner_labels` so pool drain
   and restore include it. Do not overwrite a service owned by another
   installer.
4. Protect the release branches and restrict who can dispatch or change
   release workflows. In Spectr, change both release workflows to
   `runs-on: [self-hosted, macOS, ARM64, spectr-release]`. Remove the build
   and VM labels rather than adding them to the host runner. Deploy the
   TartCI profile that removes `spectr-release` from the gate VM.
5. Verify one protected release dispatch reaches this native runner and that
   the job-start hook passes before checkout. Prove package signing and
   notarization on that run; unit tests do not establish host readiness.

The host uses its existing dedicated Developer ID signing keychain and
notarization configuration. No keychain, certificate, password, or notary
key is provisioned into a VM. If the host doctor fails, the owner repairs
the host configuration; do not export it to diagnose a guest.

Rollback stops admission to the native release runner through the managed
pool procedure. Keep the guest release denial and label separation in place.
