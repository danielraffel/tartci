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
                    "http://192.168.64.1", "http://127.0.0.1:49125", ""):
            with self.subTest(bad=bad):
                self.assertNotEqual(lib_call("tartci_guest_proxy_configured_port", bad).returncode, 0)
                self.assertFalse(network_profile.guest_proxy_is_valid(bad))


class PrepareTests(unittest.TestCase):
    """Drive tartci_guest_proxy_prepare with a stub ssh standing in for the guest."""

    def prepare(self, ip: str, configured: str, ssh_rc: int | str = 0, streak: int = 0) -> dict:
        """ssh_rc: one exit code, or space-separated codes for successive calls."""
        with tempfile.TemporaryDirectory() as td:
            events, ssh_log = Path(td) / "events", Path(td) / "ssh"
            prog = textwrap.dedent(f"""\
                source "{LIB}"
                TARTCI_GUEST_PROXY_RETRY_PAUSE=0
                GUEST_PROXY_PROBE_FAILURES={streak}
                event(){{ printf '%s %s\\n' "$1" "$2" >> "{events}"; }}
                note(){{ :; }}
                SSH_RCS=({ssh_rc}); SSH_CALL=0
                ssh(){{ printf '%s\\n' "$*" >> "{ssh_log}"
                       local r="${{SSH_RCS[$SSH_CALL]:-${{SSH_RCS[${{#SSH_RCS[@]}}-1]}}}}"
                       SSH_CALL=$((SSH_CALL + 1)); return "$r"; }}
                SSH_OPTS=(-o BatchMode=yes); SSH_KEY_PRIV=/k; VM_USER=admin
                GUEST_HTTP_PROXY=stale
                rc=0; tartci_guest_proxy_prepare "{ip}" "{configured}" || rc=$?
                printf 'rc=%s proxy=%s streak=%s\\n' "$rc" "$GUEST_HTTP_PROXY" "$GUEST_PROXY_PROBE_FAILURES"
                """)
            started = time.monotonic()
            proc = subprocess.run(["bash", "-c", prog], capture_output=True, text=True, check=False)
            read = lambda p: p.read_text() if p.exists() else ""  # noqa: E731
            return {"out": proc.stdout.strip(), "events": read(events), "ssh": read(ssh_log),
                    "calls": len(read(ssh_log).splitlines()),
                    "seconds": time.monotonic() - started, "stderr": proc.stderr}

    def test_unconfigured_proxy_is_a_no_op(self) -> None:
        got = self.prepare("192.168.65.4", "")
        self.assertEqual((got["out"], got["events"], got["ssh"]),
                         ("rc=0 proxy= streak=0", "", ""))

    def test_probe_goes_through_the_derived_gateway(self) -> None:
        got = self.prepare("192.168.65.4", CONFIGURED, streak=2)
        self.assertEqual(got["out"], "rc=0 proxy=http://192.168.65.1:49125 streak=0")
        self.assertIn("admin@192.168.65.4", got["ssh"])
        self.assertIn("--proxy 'http://192.168.65.1:49125'", got["ssh"])
        self.assertIn("--connect-timeout '35' --max-time '50'", got["ssh"])
        self.assertIn("'https://api.github.com/rate_limit'", got["ssh"])
        self.assertNotIn("192.168.64.1", got["ssh"])
        self.assertEqual(got["events"].strip(),
                         "guest_proxy result=ok gateway=192.168.65.1 proxy=http://192.168.65.1:49125")

    def test_one_failed_probe_is_retried(self) -> None:
        got = self.prepare("192.168.65.4", CONFIGURED, ssh_rc="56 0")
        self.assertEqual(got["out"], "rc=0 proxy=http://192.168.65.1:49125 streak=0")
        self.assertEqual(got["calls"], 2)

    def test_unreachable_proxy_fails_fast_and_names_the_gateway(self) -> None:
        got = self.prepare("192.168.65.4", CONFIGURED, ssh_rc=7)
        self.assertEqual(got["out"], "rc=1 proxy=stale streak=1")
        self.assertEqual(got["calls"], 2)
        self.assertEqual(got["events"].strip(),
                         "guest_proxy_unreachable reason=probe_failed gateway=192.168.65.1 "
                         "proxy=http://192.168.65.1:49125 rc=7 attempts=2 streak=1")
        self.assertLess(got["seconds"], 10)

    def test_ssh_failure_is_not_blamed_on_the_proxy(self) -> None:
        got = self.prepare("192.168.65.4", CONFIGURED, ssh_rc=255)
        self.assertEqual(got["out"], "rc=2 proxy=stale streak=0")
        self.assertEqual(got["calls"], 1)
        self.assertEqual(got["events"].strip(),
                         "guest_probe_ssh_failed gateway=192.168.65.1 "
                         "proxy=http://192.168.65.1:49125 rc=255")
        self.assertNotIn("guest_proxy_unreachable", got["events"])

    def test_guest_outside_vmnet_is_refused_without_a_probe(self) -> None:
        got = self.prepare("192.168.1.20", CONFIGURED)
        self.assertEqual(got["out"], "rc=1 proxy=stale streak=1")
        self.assertEqual(got["ssh"], "")
        self.assertIn("guest_proxy_unreachable reason=gateway_out_of_range ip=192.168.1.20",
                      got["events"])


class BackoffTests(unittest.TestCase):
    def backoff(self, streak: int, poll: int = 20) -> int:
        proc = subprocess.run(
            ["bash", "-c", f'source "{LIB}"; GUEST_PROXY_PROBE_FAILURES={streak}; '
                           f'tartci_guest_proxy_backoff_secs {poll}'],
            capture_output=True, text=True, check=True)
        return int(proc.stdout)

    def test_repeated_probe_failures_escalate_and_cap(self) -> None:
        self.assertEqual([self.backoff(n) for n in range(6)], [20, 20, 60, 300, 300, 300])

    def test_never_shorter_than_poll(self) -> None:
        self.assertEqual(self.backoff(0, poll=45), 45)
        self.assertEqual(self.backoff(1, poll=45), 45)
        self.assertEqual(self.backoff(2, poll=45), 60)

    def test_supervisor_sleeps_the_backoff(self) -> None:
        body = RUNNER.read_text()
        self.assertIn('heartbeat backoff; sleep "$(tartci_guest_proxy_backoff_secs "$POLL")"', body)
        self.assertNotIn('heartbeat backoff; sleep "$POLL"', body)


class SlowRelayTests(unittest.TestCase):
    """Real curl, the lib's own probe command, a CONNECT proxy that answers in 7 s.

    m5's relay takes over 5 s for every CONNECT while its first relay host is
    down; a 5 s --connect-timeout (which covers the proxy CONNECT and TLS)
    failed those with rc 28.
    """

    DELAY = 7

    def setUp(self) -> None:
        import shutil
        import ssl
        import threading
        import socket
        if not shutil.which("curl") or not shutil.which("openssl"):
            self.skipTest("needs curl and openssl")
        self._tmp = tempfile.TemporaryDirectory()
        tmp = Path(self._tmp.name)
        self.cert, key = tmp / "cert.pem", tmp / "key.pem"
        subprocess.run(["openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", "1",
                        "-subj", "/CN=localhost", "-addext", "subjectAltName=DNS:localhost",
                        "-keyout", str(key), "-out", str(self.cert)],
                       check=True, capture_output=True)
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        context.load_cert_chain(str(self.cert), str(key))
        self.listener = socket.socket()
        self.listener.bind(("127.0.0.1", 0))
        self.listener.listen(4)
        self.port = self.listener.getsockname()[1]
        delay = self.DELAY

        def serve() -> None:
            try:
                conn, _ = self.listener.accept()
            except OSError:
                return
            with conn:
                request = b""
                while b"\r\n\r\n" not in request:
                    chunk = conn.recv(4096)
                    if not chunk:
                        return
                    request += chunk
                if not request.startswith(b"CONNECT "):
                    return
                time.sleep(delay)  # the relay opening its SSH bridge
                conn.sendall(b"HTTP/1.1 200 Connection Established\r\n\r\n")
                try:
                    with context.wrap_socket(conn, server_side=True) as tls:
                        data = b""
                        while b"\r\n\r\n" not in data:
                            chunk = tls.recv(4096)
                            if not chunk:
                                return
                            data += chunk
                        tls.sendall(b"HTTP/1.1 200 OK\r\nContent-Length: 2\r\n"
                                    b"Connection: close\r\n\r\n{}")
                except (OSError, ssl.SSLError):
                    return

        self.thread = threading.Thread(target=serve, daemon=True)
        self.thread.start()

    def tearDown(self) -> None:
        self.listener.close()
        self.thread.join(timeout=5)
        self._tmp.cleanup()

    def test_a_slow_but_working_relay_passes(self) -> None:
        proxy = f"http://127.0.0.1:{self.port}"
        command = subprocess.run(
            ["bash", "-c", f'source "{LIB}"; '
                           f'TARTCI_GUEST_PROXY_PROBE_URL=https://localhost:443/rate_limit; '
                           f'tartci_guest_proxy_probe_command "{proxy}"'],
            capture_output=True, text=True, check=True).stdout
        self.assertIn("--connect-timeout '35'", command)
        started = time.monotonic()
        proc = subprocess.run(["bash", "-c", command], capture_output=True, text=True,
                              env={"PATH": "/usr/bin:/bin", "CURL_CA_BUNDLE": str(self.cert),
                                   "SSL_CERT_FILE": str(self.cert)},
                              check=False, timeout=60)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertGreaterEqual(time.monotonic() - started, self.DELAY)


class RunnerWiringTests(unittest.TestCase):
    def test_probe_runs_before_the_runner_and_discards_on_failure(self) -> None:
        body = RUNNER.read_text()
        self.assertIn('source "$TARTCI_ROOT/providers/tart-macos/guest-proxy.lib.sh"', body)
        call = 'tartci_guest_proxy_prepare "$ip" "$GUEST_HTTP_PROXY_CONFIGURED" || proxy_rc=$?'
        at = body.index(call)
        self.assertLess(body.index('ip="$CURRENT_IP"'), at)
        self.assertLess(at, body.index('if ! ensure_runner_version "$ip"; then'))
        branch = body[at:body.index("\n  fi\n", at)]
        for step in ("runtime_emit_complete fail guest_proxy_unreachable",
                     "runtime_emit_complete fail guest_probe_ssh_failed",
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
        self.assertIn("guest_probe_ssh_failed", pool_usage.DISCARD_REASONS)

    def test_stale_boot_recovery_covers_the_probe(self) -> None:
        import tartci_launchd_watchdog
        self.assertIn("guest-proxy-probe", tartci_launchd_watchdog.STALE_BOOT_PHASES)


class RelayRouteValidationTests(unittest.TestCase):
    def test_template_routes_are_loopback_plus_vmnet_gateways(self) -> None:
        rendered = network_profile.desired_relay_plist(
            Path("/Users/x"), network_profile.RelayProfile(enabled=True, relay_hosts=("a", "b")))
        self.assertEqual(network_profile.relay_allow_routes(rendered["ProgramArguments"]), [
            "127.0.0.0/8=127.0.0.1", "192.168.64.0/24=192.168.64.1",
            "192.168.65.0/24=192.168.65.1", "192.168.66.0/24=192.168.66.1",
            "192.168.67.0/24=192.168.67.1"])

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
