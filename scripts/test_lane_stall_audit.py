import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import lane_stall_audit as audit


NOW = audit.T("2026-12-13T12:00:00Z")


def event(reason, stamp="2026-12-13T11:40:00Z"):
    return {"ts": stamp, "event": "admission_denied", "vm": "",
            "detail": "labels=self-hosted,macOS,ARM64 reason=" + reason}


def fixture(reason):
    return {
        "hosts": {"m3": {"vellum-gate": [
            {"ts": "2026-12-13T11:00:00Z", "event": "job_claim",
             "detail": "labels=self-hosted,macOS,ARM64,vellum-build-macos"},
            event(reason),
        ]}},
        "repos": {"danielraffel/vellum": {"jobs": {"1": [{
            "status": "queued", "created_at": "2026-12-13T11:20:00Z",
            "labels": ["self-hosted", "macOS", "ARM64"]}]}}},
        "host_leases": {"m3": {"pids": [], "leases": []}},
    }


class AdmissionReasonTests(unittest.TestCase):
    def test_queued_idle_carries_each_typed_denial_reason(self):
        for reason in ("lease_denied", "breaker_open", "no_job_match"):
            data = fixture(reason)
            findings, unknown, _ = audit.audit(data["hosts"], data["repos"], NOW, data["host_leases"])
            self.assertEqual(unknown, [])
            line = next(row for row in findings if row.startswith("QUEUED-IDLE"))
            self.assertIn("admission_reason=" + reason, line)

    def test_nested_admission_json_is_used(self):
        data = fixture("ignored")
        data["hosts"]["m3"]["vellum-gate"][1] = {
            "ts": "2026-12-13T11:40:00Z", "event": "admission_denied",
            "admission": {"reason": "lease_denied"}, "detail": "labels=self-hosted,macOS,ARM64",
        }
        findings, _, _ = audit.audit(data["hosts"], data["repos"], NOW, data["host_leases"])
        self.assertIn("admission_reason=lease_denied", findings[0])

    def test_unmatched_labels_do_not_create_a_finding(self):
        data = fixture("no_job_match")
        data["repos"]["danielraffel/vellum"]["jobs"]["1"][0]["labels"] = ["windows"]
        findings, _, _ = audit.audit(data["hosts"], data["repos"], NOW, data["host_leases"])
        self.assertFalse([row for row in findings if row.startswith("QUEUED-IDLE")])


class IncidentAndCapacityTests(unittest.TestCase):
    def test_a_teardown_incident_naming_a_vm_is_still_reported(self):
        for name in sorted(audit.INCIDENTS):
            data = fixture("lease_denied")
            data["hosts"]["m3"]["vellum-gate"].append(
                {"ts": "2026-12-13T11:50:00Z", "event": name, "vm": "gate-vm-1"})
            findings, _, _ = audit.audit(data["hosts"], data["repos"], NOW, data["host_leases"])
            self.assertTrue([row for row in findings if row.startswith("LANE-INCIDENT")
                             and "last_incident=" + name in row], msg=name)
            self.assertTrue([row for row in findings if row.startswith("QUEUED-IDLE")],
                            msg=name + " must not make its VM look live")

    def test_unreadable_capacity_is_unknown_not_queued_idle(self):
        for leases in (None, {"pids": []}, {"pids": [], "leases": "bad"},
                       {"pids": [], "leases": [None]}):
            data = fixture("lease_denied")
            data["host_leases"] = {"m3": leases}
            findings, unknown, _ = audit.audit(data["hosts"], data["repos"], NOW, data["host_leases"])
            self.assertFalse([row for row in findings if row.startswith("QUEUED-IDLE")])
            self.assertTrue([row for row in unknown if "capacity unreadable" in row])


    def test_a_full_host_with_a_stale_lease_is_not_idle_capacity(self):
        data = fixture("lease_denied")
        lease = {"command_kind": "tart-macos-vm", "heartbeat_at": "2026-12-13T11:59:30Z"}
        data["host_leases"] = {"m3": {"pids": [1, 2], "leases": [
            dict(lease, pid=1), dict(lease, pid=2),
            {"command_kind": "tart-macos-vm", "heartbeat_at": "2026-12-13T08:00:00Z", "pid": 3}]}}
        findings, _, _ = audit.audit(data["hosts"], data["repos"], NOW, data["host_leases"])
        self.assertFalse([row for row in findings if row.startswith("QUEUED-IDLE")])


if __name__ == "__main__":
    unittest.main()
