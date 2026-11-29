#!/usr/bin/env python3
"""The guest's HTTP proxy follows its vmnet gateway (guest-proxy.lib.sh).

m5 on 2026-11-28: a stale vmenet0 held bridge100, so macOS put new VMs on
bridge101 at 192.168.65.0/24 behind 192.168.65.1. Runners pinned to
http://192.168.64.1:49125 never reached GitHub and idled out with rc=124.
"""

from __future__ import annotations

import subprocess
import sys
import tempfile
import textwrap
import time
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))

import network_profile  # noqa: E402

LIB = ROOT / "providers/tart-macos/guest-proxy.lib.sh"
RUNNER = ROOT / "providers/tart-macos/runner.sh"
RELAY_TEMPLATE = ROOT / "launchd/com.danielraffel.tartci.http-connect-ssh-relay.plist.template"
CONFIGURED = "http://192.168.64.1:49125"


def lib_call(function: str, *args: str) -> subprocess.CompletedProcess:
    return subprocess.run(["bash", "-c", f'source "{LIB}"; {function} "$@"', "_", *args],
                          capture_output=True, text=True, check=False)


class DerivationTests(unittest.TestCase):
    def test_proxy_follows_the_guest_gateway(self) -> None:
        for ip, want in (("192.168.64.37", "http://192.168.64.1:49125"),
                         ("192.168.65.2", "http://192.168.65.1:49125"),
                         ("192.168.66.254", "http://192.168.66.1:49125"),
                         ("192.168.67.9", "http://192.168.67.1:49125")):
            with self.subTest(ip=ip):
                proc = lib_call("tartci_guest_proxy_for_ip", ip, CONFIGURED)
                self.assertEqual((proc.returncode, proc.stdout.strip()), (0, want))

    def test_addresses_outside_vmnet_have_no_gateway(self) -> None:
        for ip in ("192.168.63.5", "192.168.68.5", "192.168.1.5", "10.0.0.5",
                   "192.168.65.1", "192.168.65.255", "192.168.65.0", "192.168.65.07",
                   "192.168.65.300", "192.168.65.5; id", ""):
            with self.subTest(ip=ip):
                proc = lib_call("tartci_guest_proxy_for_ip", ip, CONFIGURED)
                self.assertNotEqual(proc.returncode, 0)
                self.assertEqual(proc.stdout, "")

    def test_configured_value_must_be_a_vmnet_gateway(self) -> None:
        for good in ("http://192.168.64.1:49125", "http://192.168.65.1:1",
                     "http://192.168.67.1:65535"):
            with self.subTest(good=good):
                self.assertEqual(lib_call("tartci_guest_proxy_configured_port", good).returncode, 0)
                self.assertTrue(network_profile.guest_proxy_is_valid(good))
        for bad in ("http://192.168.64.2:49125", "http://192.168.68.1:49125",
                    "http://10.0.0.1:49125", "https://192.168.64.1:49125",
                    "http://192.168.64.1:0", "http://192.168.64.1:65536",
                    "http://192.168.64.1", "http://127.0.0.1:49125", "",
                    "http://192.168.64.1:49125\n"):
            with self.subTest(bad=bad):
                self.assertNotEqual(lib_call("tartci_guest_proxy_configured_port", bad).returncode, 0)
                self.assertFalse(network_profile.guest_proxy_is_valid(bad))


class PrepareTests(unittest.TestCase):
    """Drive tartci_guest_proxy_prepare with a stub ssh standing in for the guest."""

    def prepare(self, ip: str, configured: str, ssh_rc: int = 0, ssh_sleep: int = 0,
                env: str = "") -> dict:
        with tempfile.TemporaryDirectory() as td:
            events, ssh_log = Path(td) / "events", Path(td) / "ssh"
            bindir = Path(td) / "bin"
            bindir.mkdir()
            # A real executable: the probe runs ssh under bounded_command.py, which
            # execs it, so a shell function would never be seen.
            fake = bindir / "ssh"
            fake.write_text(f"#!/bin/sh\nprintf '%s\\n' \"$*\" >> '{ssh_log}'\n"
                            f"{'exec sleep ' + str(ssh_sleep) if ssh_sleep else ''}\nexit {ssh_rc}\n")
            fake.chmod(0o755)
            prog = textwrap.dedent(f"""\
                export PATH="{bindir}:$PATH" TARTCI_ROOT="{ROOT}"
                {env}
                source "{LIB}"
                event(){{ printf '%s %s\\n' "$1" "$2" >> "{events}"; }}
                note(){{ :; }}
                SSH_OPTS=(-o BatchMode=yes); SSH_KEY_PRIV=/k; VM_USER=admin
                GUEST_HTTP_PROXY=stale
                rc=0; tartci_guest_proxy_prepare "{ip}" "{configured}" || rc=$?
                printf 'rc=%s proxy=%s\\n' "$rc" "$GUEST_HTTP_PROXY"
                """)
            started = time.monotonic()
            proc = subprocess.run(["bash", "-c", prog], capture_output=True, text=True, check=False)
            read = lambda p: p.read_text() if p.exists() else ""  # noqa: E731
            return {"out": proc.stdout.strip(), "events": read(events), "ssh": read(ssh_log),
                    "seconds": time.monotonic() - started}

    def test_a_stalled_ssh_is_bounded_on_the_host(self) -> None:
        # curl's deadlines (1 s here) only start once curl runs in the guest; the
        # stub ssh sleeps 60 s, so only the host-side bound can end this call.
        got = self.prepare("192.168.65.4", CONFIGURED, ssh_sleep=60, env=(
            "export TARTCI_GUEST_PROXY_CONNECT_TIMEOUT=1 TARTCI_GUEST_PROXY_MAX_TIME=1"))
        self.assertTrue(got["out"].startswith("rc=1 "), got["out"])
        self.assertIn("reason=probe_failed", got["events"])
        self.assertLess(got["seconds"], 30)

    def test_octal_looking_zero_and_http_overrides_are_normalized(self) -> None:
        got = self.prepare("192.168.65.4", CONFIGURED, env=(
            "export TARTCI_GUEST_PROXY_CONNECT_TIMEOUT=08 TARTCI_GUEST_PROXY_MAX_TIME=00 "
            "TARTCI_GUEST_PROXY_PROBE_URL=http://example.com/"))
        self.assertEqual(got["out"], "rc=0 proxy=http://192.168.65.1:49125")
        self.assertIn("--connect-timeout '8' --max-time '60' 'https://api.github.com/'", got["ssh"])

    def test_unsafe_urls_and_oversized_timeouts_fall_back_to_defaults(self) -> None:
        for url in ("https://user:pw@api.github.com/", "https://api.github.com/?sig=secret",
                    "https://api.github.com:8443/", "https://api.github.com:bad/"):
            with self.subTest(url=url):
                got = self.prepare("192.168.65.4", CONFIGURED, env=(
                    f"export TARTCI_GUEST_PROXY_PROBE_URL='{url}'"))
                self.assertIn("'https://api.github.com/'", got["ssh"])
        got = self.prepare("192.168.65.4", CONFIGURED, env=(
            "export TARTCI_GUEST_PROXY_MAX_TIME=9999 TARTCI_GUEST_PROXY_CONNECT_TIMEOUT=9999"))
        self.assertIn("--connect-timeout '35' --max-time '60'", got["ssh"])

    def test_overrides_that_could_alter_the_guest_command_are_ignored(self) -> None:
        got = self.prepare("192.168.65.4", CONFIGURED, env=(
            "export TARTCI_GUEST_PROXY_PROBE_URL=\"https://x/'; touch /tmp/pwn; '\" "
            "TARTCI_GUEST_PROXY_CONNECT_TIMEOUT=\"5'; id; '\" TARTCI_GUEST_PROXY_MAX_TIME=abc"))
        self.assertEqual(got["out"], "rc=0 proxy=http://192.168.65.1:49125")
        self.assertNotIn("touch", got["ssh"])
        self.assertNotIn("id;", got["ssh"])
        self.assertIn("--connect-timeout '35' --max-time '60' 'https://api.github.com/'", got["ssh"])

    def test_unconfigured_proxy_is_a_no_op(self) -> None:
        got = self.prepare("192.168.65.4", "")
        self.assertEqual((got["out"], got["events"], got["ssh"]), ("rc=0 proxy=", "", ""))

    def test_probe_goes_through_the_derived_gateway(self) -> None:
        got = self.prepare("192.168.65.4", CONFIGURED)
        self.assertEqual(got["out"], "rc=0 proxy=http://192.168.65.1:49125")
        self.assertIn("admin@192.168.65.4", got["ssh"])
        self.assertIn("--proxy 'http://192.168.65.1:49125'", got["ssh"])
        self.assertIn("--connect-timeout '35'", got["ssh"])
        self.assertIn("https://api.github.com/", got["ssh"])
        self.assertNotIn("192.168.64.1", got["ssh"])
        self.assertEqual(got["events"].strip(),
                         "guest_proxy result=ok gateway=192.168.65.1 proxy=http://192.168.65.1:49125")

    def test_unreachable_proxy_fails_fast_and_names_the_gateway(self) -> None:
        got = self.prepare("192.168.65.4", CONFIGURED, ssh_rc=7)
        self.assertTrue(got["out"].startswith("rc=1 "), got["out"])
        self.assertEqual(got["events"].strip(),
                         "guest_proxy_unreachable reason=probe_failed gateway=192.168.65.1 "
                         "proxy=http://192.168.65.1:49125 rc=7")
        self.assertLess(got["seconds"], 10)

    def test_guest_outside_vmnet_is_refused_without_a_probe(self) -> None:
        got = self.prepare("192.168.1.20", CONFIGURED)
        self.assertTrue(got["out"].startswith("rc=1 "), got["out"])
        self.assertEqual(got["ssh"], "")
        self.assertIn("guest_proxy_unreachable reason=gateway_out_of_range ip=192.168.1.20",
                      got["events"])


class RunnerWiringTests(unittest.TestCase):
    def test_probe_runs_before_the_runner_and_discards_on_failure(self) -> None:
        body = RUNNER.read_text()
        self.assertIn('source "$TARTCI_ROOT/providers/tart-macos/guest-proxy.lib.sh"', body)
        call = 'if ! tartci_guest_proxy_prepare "$ip" "$GUEST_HTTP_PROXY_CONFIGURED"; then'
        at = body.index(call)
        self.assertLess(body.index('ip="$CURRENT_IP"'), at)
        self.assertLess(at, body.index('if ! ensure_runner_version "$ip"; then'))
        branch = body[at:body.index("  fi\n", at)]
        for step in ("runtime_emit_complete fail guest_proxy_unreachable",
                     "discard_current_vm", "tartci_release_vm_lease", "return 1"):
            self.assertIn(step, branch)

    def test_startup_rejects_a_proxy_outside_vmnet(self) -> None:
        proc = subprocess.run(["bash", str(RUNNER), "--help"], capture_output=True, text=True,
                              env={"PATH": "/usr/bin:/bin", "HOME": "/nonexistent",
                                   "TARTCI_GUEST_HTTP_PROXY": "http://192.168.1.1:49125"},
                              check=False, timeout=60)
        self.assertEqual(proc.returncode, 1)
        self.assertIn("invalid TARTCI_GUEST_HTTP_PROXY", proc.stderr)

    def test_pool_usage_counts_the_discard(self) -> None:
        import pool_usage
        self.assertIn("guest_proxy_unreachable", pool_usage.DISCARD_REASONS)


class RelayRouteValidationTests(unittest.TestCase):
    def test_template_routes_are_loopback_plus_vmnet_gateways(self) -> None:
        rendered = network_profile.desired_relay_plist(
            Path("/Users/x"), network_profile.RelayProfile(enabled=True, relay_hosts=("a", "b")))
        self.assertEqual(network_profile.relay_allow_routes(rendered["ProgramArguments"]), [
            "127.0.0.0/8=127.0.0.1", "192.168.64.0/24=192.168.64.1",
            "192.168.65.0/24=192.168.65.1", "192.168.66.0/24=192.168.66.1",
            "192.168.67.0/24=192.168.67.1"])

    def test_routes_are_read_the_way_the_relay_reads_them(self) -> None:
        base = ["/bin/bash", "tartci", "network-relay", "--relay-host", "a",
                "--allow-host-suffix", "github.com"]
        attached = base + ["--allow-route=127.0.0.0/8=127.0.0.1", "--allow-route=10.0.0.0/8=10.0.0.1"]
        self.assertEqual(network_profile.relay_allow_routes(attached),
                         ["127.0.0.0/8=127.0.0.1", "10.0.0.0/8=10.0.0.1"])
        for bad in (base + ["--allow-route", "127.0.0.0/8=127.0.0.1", "--allow-route"],
                    base + ["--allow-route", "not-a-route"]):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                network_profile.relay_allow_routes(bad)

    def test_an_attached_extra_route_is_refused_in_the_rendered_plist(self) -> None:
        source = RELAY_TEMPLATE.read_text()
        mutated = source.replace(
            "<string>--allow-route</string>\n        <string>192.168.67.0/24=192.168.67.1</string>",
            "<string>--allow-route=192.168.67.0/24=192.168.67.1</string>\n"
            "        <string>--allow-route=10.0.0.0/8=10.0.0.1</string>", 1)
        self.assertNotEqual(mutated, source, "control: the route was rewritten")
        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / "relay.plist.template"
            path.write_text(mutated)
            original = network_profile.RELAY_TEMPLATE
            network_profile.RELAY_TEMPLATE = path
            try:
                with self.assertRaisesRegex(ValueError, "vmnet"):
                    network_profile.desired_relay_plist(
                        Path("/Users/x"),
                        network_profile.RelayProfile(enabled=True, relay_hosts=("a", "b")))
            finally:
                network_profile.RELAY_TEMPLATE = original

    def test_a_wider_route_is_refused(self) -> None:
        source = RELAY_TEMPLATE.read_text()
        for bad in ("192.168.0.0/16=192.168.65.1", "192.168.68.0/24=192.168.68.1"):
            mutated = source.replace("192.168.67.0/24=192.168.67.1", bad, 1)
            self.assertNotEqual(mutated, source, "control: the route was rewritten")
            with self.subTest(bad=bad), tempfile.TemporaryDirectory() as td:
                path = Path(td) / "relay.plist.template"
                path.write_text(mutated)
                original = network_profile.RELAY_TEMPLATE
                network_profile.RELAY_TEMPLATE = path
                try:
                    with self.assertRaisesRegex(ValueError, "vmnet"):
                        network_profile.desired_relay_plist(
                            Path("/Users/x"),
                            network_profile.RelayProfile(enabled=True, relay_hosts=("a", "b")))
                finally:
                    network_profile.RELAY_TEMPLATE = original

    def test_fleet_lanes_inject_the_network_profile_environment(self) -> None:
        import testing_support
        testing_support.skip_module_without_tomllib()
        import macos_fleet_lanes
        self.assertEqual(macos_fleet_lanes.NETWORK_PROXY_ENV, network_profile.PROXY_ENV)
        self.assertTrue(network_profile.guest_proxy_is_valid(
            macos_fleet_lanes.NETWORK_PROXY_ENV["TARTCI_GUEST_HTTP_PROXY"]))


if __name__ == "__main__":
    unittest.main()
