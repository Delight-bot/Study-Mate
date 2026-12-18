"""Run: python -m unittest discover -s ops -p 'test_incident_monitor.py' -v"""
import json
import os
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest.mock import patch

import incident_monitor as m


class StubJira(m.Jira):
    def __init__(self, fail=False):
        super().__init__()
        self.created = []
        self.fail = fail

    def create(self, incident):
        self.created.append(incident)
        if self.fail:
            raise TimeoutError()
        return super().create(incident)


class MonitorTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.path = Path(self.tmp.name) / "state.sqlite3"
        self.db = m.connect(self.path)
        self.jira = StubJira()

    def tearDown(self):
        self.db.close()
        self.tmp.cleanup()

    def check(self, ok, service="quiz-agent"):
        m.record(self.db, self.jira, service, (ok, "http_200" if ok else "connection_error", 10))

    def rows(self):
        return self.db.execute("SELECT * FROM incidents").fetchall()

    def test_threshold_deduplicates_and_isolates_services(self):
        self.check(False)
        self.assertEqual(len(self.rows()), 0)
        self.check(False)
        for _ in range(5):
            self.check(False)
        self.assertEqual(len(self.rows()), 1)
        self.assertEqual(len(self.jira.created), 1)
        self.check(True, "notes-agent")
        self.assertIsNone(self.rows()[0]["recovered"])

    def test_recovery_requires_human_approval(self):
        self.check(False)
        self.check(False)
        self.check(True)
        self.assertIsNone(self.rows()[0]["recovered"])
        self.check(True)
        row = self.rows()[0]
        self.assertIsNotNone(row["recovered"])
        self.assertIsNone(row["reviewed"])
        with self.assertRaises(ValueError):
            m.review(self.db, self.jira, row["id"])
        m.review(self.db, self.jira, row["id"], confirm=True)
        self.assertIsNotNone(self.rows()[0]["reviewed"])

    def test_active_failure_cannot_be_closed(self):
        self.check(False)
        self.check(False)
        with self.assertRaises(ValueError):
            m.review(self.db, self.jira, self.rows()[0]["id"], confirm=True)

    def test_persistence_and_second_outage(self):
        self.check(False)
        self.check(False)
        self.db.close()
        self.db = m.connect(self.path)
        self.check(False)
        self.assertEqual(len(self.jira.created), 1)
        self.check(True)
        self.check(True)
        self.check(False)
        self.check(False)
        self.assertEqual(len(self.rows()), 2)

    def test_uncertain_post_is_not_retried(self):
        self.jira.fail = True
        self.check(False)
        self.check(False)
        self.assertEqual(self.rows()[0]["jira_state"], "needs_manual_check")
        self.check(False)
        self.assertEqual(len(self.jira.created), 1)

    def test_demo_and_dashboard(self):
        m.demo(self.db)
        self.assertEqual(len(self.rows()), 2)
        self.assertEqual(sum(r["recovered"] is not None for r in self.rows()), 1)
        path = Path(self.tmp.name) / "dashboard.html"
        m.dashboard(self.db, path, "SIMULATED DEMO")
        page = path.read_text()
        for expected in ("quiz-agent", "notes-agent", "MOCK-", "SIMULATED DEMO", "awaiting review"):
            self.assertIn(expected, page)

    def test_dashboard_escapes_ai_output(self):
        self.check(False)
        self.check(False)
        with self.db:
            self.db.execute("UPDATE incidents SET diagnosis=?", ("<script>alert(1)</script>",))
        path = Path(self.tmp.name) / "dashboard.html"
        m.dashboard(self.db, path, "MOCK")
        self.assertIn("&lt;script&gt;", path.read_text())
        self.assertNotIn("<script>", path.read_text())

    def test_live_payload_contract_and_explicit_transition(self):
        with patch.dict(os.environ, {"JIRA_BASE_URL": "https://example.atlassian.net", "JIRA_PROJECT_KEY": "STUDY",
                                     "JIRA_EMAIL": "example@example.com", "JIRA_API_TOKEN": "fake"}):
            jira = m.Jira(True)
            self.check(False)
            self.check(False)
            with patch.object(m, "request_json", return_value={"key": "STUDY-123"}) as request:
                key = jira.create(dict(self.rows()[0]))
                self.assertEqual(key, "STUDY-123")
                args = request.call_args.args
                self.assertTrue(args[0].endswith("/rest/api/3/issue"))
                fields = args[1]["fields"]
                self.assertEqual(fields["project"]["key"], "STUDY")
                self.assertEqual(fields["description"]["type"], "doc")
                self.assertIn("incident-" + self.rows()[0]["id"], fields["labels"])
                self.assertTrue(args[2]["Authorization"].startswith("Basic "))
                jira.transition(key, "31")
                self.assertEqual(request.call_args.args[1], {"transition": {"id": "31"}})

    def test_ai_fallback_and_advisory(self):
        with patch.dict(os.environ, {"OPENAI_API_KEY": "fake", "INCIDENT_AI_MODEL": "example"}):
            with patch.object(m, "request_json", side_effect=TimeoutError):
                self.assertEqual(m.triage("quiz-agent", "timeout", 100, True)[1], "Rules")
            with patch.object(m, "request_json", return_value={"choices": [{"message": {"content": "Possible startup delay. Inspect service status."}}]}) as request:
                self.assertEqual(m.triage("quiz-agent", "timeout", 100, True)[1], "AI advisory")
                sent = json.loads(request.call_args.args[1]["messages"][-1]["content"])
                self.assertEqual(set(sent), {"service", "signal", "latency_ms"})

    def test_real_http_probe(self):
        class Server(BaseHTTPRequestHandler):
            def do_GET(self):
                self.send_response(200 if self.path == "/health" else 503)
                self.end_headers()
            def log_message(self, *_):
                pass
        server = ThreadingHTTPServer(("127.0.0.1", 0), Server)
        worker = threading.Thread(target=server.serve_forever, daemon=True)
        worker.start()
        try:
            url = f"http://127.0.0.1:{server.server_port}"
            self.assertEqual(m.probe(url + "/health")[:2], (True, "http_200"))
            self.assertEqual(m.probe(url + "/failure")[:2], (False, "http_503"))
        finally:
            server.shutdown()
            server.server_close()
            worker.join()


if __name__ == "__main__":
    unittest.main()
