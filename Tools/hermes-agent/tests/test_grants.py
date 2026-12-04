"""Contract tests for NOOP's category grants, T1 at source and the append-only ledger (kvnloo/noop #213-#215).

Every test fails closed: a malformed request, a declined consent, a revoked or expired grant, an out-of-scope
tool, a changed manifest or a plain-http transport off loopback is refused, and no phone call is made.
Synthetic data only; a fake phone over real loopback HTTP stands in for NOOP.
"""
import json
import os
import sqlite3
import sys
import threading
import unittest
from http.server import ThreadingHTTPServer
from pathlib import Path
from tempfile import TemporaryDirectory

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(Path(__file__).resolve().parent))
import grants as g  # noqa: E402
import noop_agent_mcp as m  # noqa: E402
from test_noop_agent_mcp import TOKEN, FakePhone  # noqa: E402

HASH = "a" * 64
YES = lambda text: True  # noqa: E731
NO = lambda text: False  # noqa: E731


def sleep_request(**over):
    req = {"categories": ["sleep"], "window_min": 60, "manifest_hash": HASH,
           "labels": {"plugin_id": "sleep-regularity", "code_sha": "recipe"}}
    req.update(over)
    return req


class LedgerContract(unittest.TestCase):
    def setUp(self):
        self.tmp = TemporaryDirectory()
        self.ledger = g.Ledger(Path(self.tmp.name) / "grants.sqlite")

    def tearDown(self):
        self.tmp.cleanup()

    def test_request_without_manifest_hash_is_refused_and_recorded(self):
        req = sleep_request()
        del req["manifest_hash"]
        with self.assertRaisesRegex(g.GrantError, "manifest_hash"):
            self.ledger.request(req, YES)
        kinds = [r[0] for r in self.ledger.db.execute("SELECT kind FROM rows")]
        self.assertEqual(kinds, ["deny"])

    def test_unknown_category_key_and_window_are_refused(self):
        for bad, reason in [(sleep_request(categories=["workouts"]), "unknown category"),
                            (sleep_request(egress=["example.com"]), "unknown request key"),
                            (sleep_request(window_min=1440), "window_min"),
                            (sleep_request(raw="yes"), "raw"),
                            (sleep_request(labels={"plugin_id": "x", "verified": "true"}), "labels")]:
            with self.subTest(reason=reason), self.assertRaisesRegex(g.GrantError, reason):
                self.ledger.request(bad, YES)

    def test_declined_consent_grants_nothing(self):
        shown = []
        with self.assertRaisesRegex(g.GrantError, "declined"):
            self.ledger.request(sleep_request(), lambda text: shown.append(text) or False)
        self.assertIn("Revoking stops future reads. Copies already made are not recalled.", shown[0])
        self.assertIn("everything running in this Hermes profile", shown[0])

    def test_rows_are_append_only(self):
        gid = self.ledger.request(sleep_request(), YES)
        with self.assertRaises(sqlite3.DatabaseError):
            self.ledger.db.execute("UPDATE rows SET kind = 'grant' WHERE kind = 'request'")
        with self.assertRaises(sqlite3.DatabaseError):
            self.ledger.db.execute("DELETE FROM rows")
        self.assertEqual([r["kind"] for r in self.ledger.rows(gid)], ["request", "grant"])

    def test_revoke_and_expiry_return_401_with_a_deny_row(self):
        gid = self.ledger.request(sleep_request(), YES, now=1000.0)
        self.assertIsInstance(self.ledger.authorize(gid, "sleep_summary", {}, now=1001.0), g.Grant)
        expired = self.ledger.authorize(gid, "sleep_summary", {}, now=1000.0 + 60 * 60)
        self.assertEqual((expired.code, expired.status), ("unauthorized", 401))
        self.ledger.revoke(gid, now=1002.0)
        revoked = self.ledger.authorize(gid, "sleep_summary", {}, now=1003.0)
        self.assertEqual((revoked.status, revoked.reason), (401, "grant revoked"))
        self.assertEqual([r["kind"] for r in self.ledger.rows(gid)], ["request", "grant", "deny", "revoke", "deny"])

    def test_changed_manifest_suspends_the_grant(self):
        gid = self.ledger.request(sleep_request(), YES)
        r = self.ledger.authorize(gid, "sleep_summary", {"manifest_hash": "b" * 64})
        self.assertEqual(r.status, 401)
        self.assertIn("manifest changed", r.reason)

    def test_unknown_grant_and_no_grant_are_401(self):
        self.assertEqual(self.ledger.authorize("g_nope", "sleep_summary", {}).status, 401)
        self.assertEqual(self.ledger.authorize(None, "sleep_summary", {}).status, 401)


class TransportContract(unittest.TestCase):
    def test_plain_http_off_loopback_is_refused(self):
        for url in ("http://100.64.0.7:8765", "http://phone.tailnet.ts.net:8765", "ftp://127.0.0.1"):
            with self.subTest(url=url), self.assertRaises(g.GrantError):
                g.check_transport(url)

    def test_loopback_http_and_https_are_allowed(self):
        for url in ("http://127.0.0.1:8765", "http://localhost:1", "http://[::1]:2", "https://phone.tailnet.ts.net"):
            self.assertEqual(g.check_transport(url), url)

    def test_client_refuses_plain_http_tailnet_url(self):
        os.environ["NOOP_AGENT_URL"] = "http://100.64.0.7:8765"
        try:
            with self.assertRaisesRegex(m.PhoneError, "refused off loopback"):
                m.phone_url({})
        finally:
            os.environ.pop("NOOP_AGENT_URL", None)


class T1Contract(unittest.TestCase):
    def test_t1_is_digit_free_and_keeps_words(self):
        out = g.to_t1({"nights": 7, "medianBedtime": "00:20", "latestDay": "2026-03-15", "spo2": {"mean": 96.5},
                       "sources": ["oura (NOOP-computed)"], "stale": False, "note": "slept 7h"})
        self.assertTrue(g.is_digit_free(out), out)
        self.assertEqual(out["sources"], ["oura (NOOP-computed)"])
        self.assertIs(out["stale"], False)
        self.assertIn("spo two", out)


class GateIntegration(unittest.TestCase):
    """The bridge end to end: grant -> tools/list -> call over real HTTP -> T1 -> ledger row."""

    def setUp(self):
        self.tmp = TemporaryDirectory()
        d = Path(self.tmp.name)
        creds = d / "credentials.json"
        creds.write_text(json.dumps({"token": TOKEN, "phone_host": "fake"}))
        os.chmod(creds, 0o600)
        m.CREDENTIALS, m.RECEIPTS = creds, d / "receipts.jsonl"
        self.srv = ThreadingHTTPServer(("127.0.0.1", 0), FakePhone)
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()
        os.environ["NOOP_AGENT_URL"] = f"http://127.0.0.1:{self.srv.server_port}"
        FakePhone.seen = []
        self.ledger = g.Ledger(d / "grants.sqlite")

    def tearDown(self):
        self.srv.shutdown(); self.tmp.cleanup(); os.environ.pop("NOOP_AGENT_URL", None)

    def gate(self, **over):
        return m.Gate(self.ledger, self.ledger.request(sleep_request(**over), YES))

    def test_sleep_grant_lists_only_sleep_tools(self):
        names = self.gate().tools()
        self.assertIn("sleep_summary", names)
        for heart_or_action in ("health_snapshot", "open_screen", "show_coach_note", "coach_dashboard"):
            self.assertNotIn(heart_or_action, names)

    def test_out_of_scope_calls_never_reach_the_phone(self):
        gate = self.gate()
        for tool, args in [("health_snapshot", {}), ("metric_series", {"key": "hrv"}), ("open_screen", {"screen": "sleep"}),
                           ("metric_series", {"key": "not_a_metric"})]:
            with self.subTest(tool=tool, args=args):
                r = gate.call(tool, args)
                self.assertTrue(r["isError"])
                self.assertEqual(r["data"]["error"], "insufficient_scope")
        self.assertEqual(FakePhone.seen, [])

    def test_default_call_is_t1_and_logged_without_values(self):
        gate = self.gate()
        r = gate.call("sleep_summary", {"days": 7})
        self.assertFalse(r["isError"], r)
        self.assertRegex(json.dumps(r), r"^[^0-9]*$")
        self.assertEqual(r["data"]["_privacy"]["tier"], "digit-free")
        rows = self.ledger.rows(gate.grant_id)
        self.assertEqual(rows[-1]["kind"], "read")
        self.assertNotIn("44", json.dumps(rows))

    def test_raw_grant_passes_values(self):
        r = self.gate(raw=True).call("sleep_summary", {"days": 7})
        self.assertEqual(r["data"]["metrics"]["hrv"]["mean"], 44)

    def test_read_after_revoke_is_401_and_recorded(self):
        gate = self.gate()
        self.ledger.revoke(gate.grant_id)
        r = gate.call("sleep_summary", {})
        self.assertEqual(r["data"]["status"], 401)
        self.assertEqual(gate.tools(), [])
        self.assertEqual(self.ledger.rows(gate.grant_id)[-1]["kind"], "deny")
        self.assertEqual(FakePhone.seen, [])

    def test_the_mcp_tools_carry_the_manifest_hash_to_the_gate(self):
        """What a Hermes plugin sends through ctx.call_mcp reaches Ledger.authorize: a changed manifest is 401."""
        tools = m.handlers(self.gate())
        changed = json.loads(tools["sleep_summary"](days=7, manifest_hash="b" * 64))
        self.assertEqual((changed["data"]["error"], changed["data"]["status"]), ("unauthorized", 401))
        self.assertEqual(FakePhone.seen, [])
        same = json.loads(tools["sleep_summary"](days=7, manifest_hash=HASH))
        self.assertFalse(same["isError"], same)


if __name__ == "__main__":
    unittest.main()
