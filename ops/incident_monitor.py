"""StudyMate incident monitoring: probes → triage → Jira → human review.

Run: python ops/incident_monitor.py demo
     python ops/incident_monitor.py watch --profile local
See ops/INCIDENT_MONITOR.md for details. Python 3.10+, standard library only.
"""
import argparse
import base64
import concurrent.futures
import datetime as dt
import html
import json
import os
import re
import sqlite3
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from pathlib import Path

PORTS = {"gateway": 8080, "llm-router": 8000, "quiz-agent": 8001,
         "flashcard-agent": 8002, "notes-agent": 8003}
FAILURES = 2
RECOVERIES = 2
TIMEOUT = 5
SCHEMA = """
CREATE TABLE IF NOT EXISTS probes (
  service TEXT NOT NULL, at REAL NOT NULL, ok INTEGER NOT NULL,
  signal TEXT NOT NULL, latency_ms INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS incidents (
  id TEXT PRIMARY KEY, service TEXT NOT NULL, opened REAL NOT NULL,
  recovered REAL, reviewed REAL, signal TEXT NOT NULL, diagnosis TEXT NOT NULL,
  triage_source TEXT NOT NULL, jira_state TEXT NOT NULL, jira_key TEXT
);
CREATE UNIQUE INDEX IF NOT EXISTS one_active ON incidents(service)
WHERE recovered IS NULL;
"""


def connect(path):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    db = sqlite3.connect(path, timeout=15)
    db.row_factory = sqlite3.Row
    db.executescript(SCHEMA)
    return db


def endpoints(profile):
    if profile == "local":
        return {name: f"http://127.0.0.1:{port}/health" for name, port in PORTS.items()}
    if profile == "docker":
        return {name: f"http://{name}:{port}/health" for name, port in PORTS.items()}
    return {name: f"https://studeymate-{name}.onrender.com/health" for name in PORTS}


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


OPENER = urllib.request.build_opener(NoRedirect())


def probe(url):
    """Check the public health endpoint; do not collect response bodies or secrets."""
    start = time.monotonic()
    try:
        with OPENER.open(urllib.request.Request(url, headers={"User-Agent": "StudyMateIncidentMonitor/1.0"}), timeout=TIMEOUT) as r:
            status = r.status
            ok, signal = 200 <= status < 300, f"http_{status}"
    except urllib.error.HTTPError as e:
        ok, signal = False, f"http_{e.code}"
    except (TimeoutError, urllib.error.URLError, OSError) as e:
        reason = getattr(e, "reason", e)
        ok = False
        signal = "timeout" if isinstance(reason, TimeoutError) else "connection_error"
    return ok, signal, round((time.monotonic() - start) * 1000)


def fallback(signal):
    if signal == "timeout":
        return "Possible startup delay, saturation, or network timeout. Inspect container state and recent deploys."
    if signal == "connection_error":
        return "Possible stopped container, port mismatch, DNS, or network failure. Check service status and connectivity."
    if signal in ("http_401", "http_403"):
        return "Health endpoint may be behind authentication or access controls. Verify probe permissions."
    if signal == "http_404":
        return "Health path may be missing or incorrectly routed. Verify route and deployment configuration."
    return "Health endpoint returned a non-success status. Check service logs, dependencies, and recent deploys."


def request_json(url, payload, headers, timeout=15):
    req = urllib.request.Request(url, data=json.dumps(payload).encode(), method="POST",
                                 headers={"Content-Type": "application/json", "Accept": "application/json", **headers})
    with OPENER.open(req, timeout=timeout) as r:
        raw = r.read(65537)
        if len(raw) > 65536:
            raise ValueError("Response too large")
        return json.loads(raw) if raw else {}


def valid_diagnosis(value):
    # AI output is advisory, not an instruction or a tool call.
    return isinstance(value, str) and 10 <= len(value) <= 500 and "\n" not in value


def triage(service, signal, latency, enable_ai=False):
    """LLM receives only allowlisted monitor metadata, never raw application logs."""
    key, model = os.getenv("OPENAI_API_KEY"), os.getenv("INCIDENT_AI_MODEL")
    if enable_ai and key and model:
        try:
            result = request_json("https://api.openai.com/v1/chat/completions", {
                "model": model, "temperature": 0, "max_tokens": 150,
                "messages": [
                    {"role": "system", "content": "Write one short sentence of possible causes and one diagnostic next step. Do not claim a proven root cause. No commands, secrets, or instructions to change infrastructure."},
                    {"role": "user", "content": json.dumps({"service": service, "signal": signal, "latency_ms": latency})}
                ]}, {"Authorization": f"Bearer {key}"})
            diagnosis = result["choices"][0]["message"]["content"]
            if valid_diagnosis(diagnosis):
                return diagnosis, "AI advisory"
        except (OSError, ValueError, KeyError, IndexError, TypeError):
            pass
    return fallback(signal), "Rules"


class Jira:
    """Mock by default. Live Jira requires explicit opt-in and local credentials."""
    def __init__(self, live=False):
        self.live = live
        if not live:
            return
        self.url = os.environ.get("JIRA_BASE_URL", "").rstrip("/")
        self.project = os.environ.get("JIRA_PROJECT_KEY", "")
        email, token = os.getenv("JIRA_EMAIL"), os.getenv("JIRA_API_TOKEN")
        if not re.fullmatch(r"https://[a-zA-Z0-9-]+\.atlassian\.net", self.url):
            raise ValueError("JIRA_BASE_URL must be an HTTPS Atlassian Cloud site.")
        if not re.fullmatch(r"[A-Z][A-Z0-9_]+", self.project) or not email or not token:
            raise ValueError("Set JIRA_PROJECT_KEY, JIRA_EMAIL and JIRA_API_TOKEN locally.")
        self.headers = {"Authorization": "Basic " + base64.b64encode(f"{email}:{token}".encode()).decode()}
        self.issue_type = os.getenv("JIRA_ISSUE_TYPE", "Task")

    def create(self, incident):
        if not self.live:
            return "MOCK-" + incident["id"][:8].upper()
        body = f"Monitor incident {incident['id']}\nService: {incident['service']}\nSignal: {incident['signal']}\nTriage (unverified): {incident['diagnosis']}\nConfirm recovery and review before closing."
        result = request_json(self.url + "/rest/api/3/issue", {"fields": {
            "project": {"key": self.project},
            "issuetype": {"name": self.issue_type},
            "summary": f"StudyMate health check failure: {incident['service']}",
            "labels": ["studymate-monitor", "incident-" + incident["id"]],
            "description": {"version": 1, "type": "doc", "content": [
                {"type": "paragraph", "content": [{"type": "text", "text": line}]}
                for line in body.splitlines()
            ]},
        }}, self.headers)
        key = result["key"]
        if not re.fullmatch(r"[A-Z][A-Z0-9_]*-[0-9]+", key):
            raise ValueError("Unexpected Jira issue key")
        return key

    def transition(self, key, transition_id):
        if not self.live or not re.fullmatch(r"[0-9]+", transition_id):
            raise ValueError("A live Jira client and numeric transition ID are required.")
        if not re.fullmatch(r"[A-Z][A-Z0-9_]*-[0-9]+", key):
            raise ValueError("Invalid Jira issue key.")
        request_json(self.url + f"/rest/api/3/issue/{key}/transitions",
                     {"transition": {"id": transition_id}}, self.headers)


def record(db, jira, service, outcome, enable_ai=False, now=None):
    now = time.time() if now is None else now
    ok, signal, latency = outcome
    opened_id = None
    # IMMEDIATE protects the read/modify/write incident decision from another process.
    db.execute("BEGIN IMMEDIATE")
    try:
        db.execute("INSERT INTO probes VALUES (?,?,?,?,?)", (service, now, int(ok), signal, latency))
        active = db.execute("SELECT * FROM incidents WHERE service=? AND recovered IS NULL", (service,)).fetchone()
        needed = RECOVERIES if ok else FAILURES
        last = db.execute("SELECT ok FROM probes WHERE service=? ORDER BY rowid DESC LIMIT ?", (service, needed)).fetchall()
        threshold_met = len(last) == needed and all(r["ok"] == int(ok) for r in last)
        if threshold_met and ok and active:
            db.execute("UPDATE incidents SET recovered=? WHERE id=?", (now, active["id"]))
        elif threshold_met and not ok and not active:
            opened_id = uuid.uuid4().hex
            db.execute("INSERT INTO incidents VALUES (?,?,?,?,?,?,?,?,?,?)",
                       (opened_id, service, now, None, None, signal, fallback(signal), "Rules", "pending", None))
        db.commit()
    except Exception:
        db.rollback()
        raise
    if opened_id:
        # Save before calling Jira. Never automatically repeat an uncertain POST.
        diagnosis, source = triage(service, signal, latency, enable_ai)
        with db:
            db.execute("UPDATE incidents SET diagnosis=?,triage_source=? WHERE id=?", (diagnosis, source, opened_id))
        incident = dict(db.execute("SELECT * FROM incidents WHERE id=?", (opened_id,)).fetchone())
        try:
            key = jira.create(incident)
        except (OSError, ValueError, KeyError, TypeError):
            with db:
                db.execute("UPDATE incidents SET jira_state='needs_manual_check' WHERE id=?", (opened_id,))
        else:
            with db:
                db.execute("UPDATE incidents SET jira_state=?,jira_key=? WHERE id=?",
                           ("created" if jira.live else "mock", key, opened_id))


def review(db, jira, incident_id, confirm=False, transition_id=None):
    if not confirm:
        raise ValueError("Inspect the evidence, then pass --confirm to record human approval.")
    row = db.execute("SELECT * FROM incidents WHERE id=?", (incident_id,)).fetchone()
    if not row or row["recovered"] is None or row["reviewed"] is not None:
        raise ValueError("Incident must exist, be recovered, and not already reviewed.")
    if jira.live:
        if row["jira_state"] != "created" or not row["jira_key"] or not transition_id:
            raise ValueError("Verify the Jira ticket and supply a valid --transition-id first.")
        # No automatic retry: if the response is uncertain, verify manually in Jira.
        jira.transition(row["jira_key"], transition_id)
    with db:
        db.execute("UPDATE incidents SET reviewed=? WHERE id=?", (time.time(), incident_id))


def stamp(value):
    return dt.datetime.fromtimestamp(value, dt.timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC") if value is not None else "—"


def dashboard(db, path, mode):
    esc = lambda x: html.escape(str(x if x is not None else "—"))
    services = []
    for name in PORTS:
        p = db.execute("SELECT * FROM probes WHERE service=? ORDER BY rowid DESC LIMIT 1", (name,)).fetchone()
        stats = db.execute("SELECT COUNT(*) n, AVG(ok) rate FROM probes WHERE service=?", (name,)).fetchone()
        active = db.execute("SELECT COUNT(*) FROM incidents WHERE service=? AND recovered IS NULL", (name,)).fetchone()[0]
        services.append(f"<tr><td>{esc(name)}</td><td class={'bad' if p and not p['ok'] else 'good' if p else 'muted'}>{'UP' if p and p['ok'] else 'DOWN' if p else 'NO DATA'}</td><td>{esc(p['signal'] if p else None)}</td><td>{p['latency_ms'] if p else '—'}</td><td>{esc(stamp(p['at']) if p else None)}</td><td>{stats['rate']:.1%}</td><td>{active}</td></tr>" if stats["n"] else f"<tr><td>{esc(name)}</td><td class=muted>NO DATA</td><td>—</td><td>—</td><td>—</td><td>—</td><td>0</td></tr>")
    rows = db.execute("SELECT * FROM incidents ORDER BY opened DESC").fetchall()
    incidents = []
    for r in rows:
        status = "Reviewed" if r["reviewed"] is not None else "Recovered · awaiting review" if r["recovered"] is not None else "Open"
        duration = str(round(r["recovered"] - r["opened"])) + "s" if r["recovered"] is not None else "—"
        incidents.append("<tr>" + "".join(f"<td>{esc(v)}</td>" for v in (
            r["service"], status, r["jira_key"] or r["jira_state"], r["signal"], stamp(r["opened"]),
            duration, r["triage_source"] + ": " + r["diagnosis"], r["id"])) + "</tr>")
    active = sum(r["recovered"] is None for r in rows)
    awaiting = sum(r["recovered"] is not None and r["reviewed"] is None for r in rows)
    unresolved_jira = sum(r["jira_state"] in ("pending", "needs_manual_check") for r in rows)
    page = f"""<!doctype html><html lang="en"><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>StudyMate Incident Monitor</title><style>
body{{font:15px system-ui,sans-serif;background:#f4f7fb;color:#18253a;max-width:1420px;margin:0 auto;padding:36px 24px}}
h1{{margin:0}}p{{color:#52637a}}.cards{{display:flex;gap:12px;flex-wrap:wrap;margin:24px 0}}.card{{background:white;border:1px solid #dbe3ee;border-radius:12px;padding:18px;flex:1;min-width:140px}}.card b{{font-size:30px;display:block}}.table{{overflow:auto;background:white;border:1px solid #dbe3ee;border-radius:12px;margin-bottom:32px}}table{{border-collapse:collapse;width:100%}}th,td{{padding:12px 14px;text-align:left;border-bottom:1px solid #e6ecf3;vertical-align:top}}th{{font-size:12px;color:#53667d;text-transform:uppercase}}.bad{{color:#b42318;font-weight:700}}.good{{color:#16704a;font-weight:700}}.muted{{color:#6b7788}}td:last-child{{overflow-wrap:anywhere}}
</style><h1>StudyMate · Incident monitor</h1><p>{esc(mode)} | Updated {esc(stamp(time.time()))}. Refresh to see new checks.</p>
<div class=cards><div class=card><b>{len(PORTS)}</b>Services monitored</div><div class=card><b>{active}</b>Open incidents</div><div class=card><b>{awaiting}</b>Awaiting human review</div><div class=card><b>{unresolved_jira}</b>Jira needs verification</div></div>
<h2>Service health</h2><p>Availability is the proportion of observed successful checks, not a production uptime SLA.</p>
<div class=table><table><thead><tr><th>Service</th><th>Status</th><th>Signal</th><th>Latency (ms)</th><th>Last check</th><th>Observed availability</th><th>Open</th></tr></thead><tbody>{''.join(services)}</tbody></table></div>
<h2>Incident history</h2><p>Recovery requires two successful checks. Review IDs with the CLI. AI diagnoses are unverified suggestions.</p>
<div class=table><table><thead><tr><th>Service</th><th>Status</th><th>Jira</th><th>Signal</th><th>Opened</th><th>Observed recovery</th><th>Triage</th><th>ID</th></tr></thead><tbody>{''.join(incidents) or '<tr><td colspan=8>No incidents recorded.</td></tr>'}</tbody></table></div></html>"""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    temp = path.with_suffix(".tmp")
    temp.write_text(page, encoding="utf-8")
    temp.replace(path)


def sample(db, jira, profile, enable_ai=False):
    urls = endpoints(profile)
    with concurrent.futures.ThreadPoolExecutor(max_workers=len(urls)) as pool:
        results = list(pool.map(probe, urls.values()))
    for service, result in zip(urls, results):
        record(db, jira, service, result, enable_ai)
        print(f"{service:16} {'UP' if result[0] else 'DOWN':4} {result[1]:18} {result[2]} ms")


def demo(db):
    """Deterministic simulated outage; no browser requests or external API calls."""
    jira = Jira()
    start = time.time() - 300
    for t in range(6):
        for name in PORTS:
            fail = name == "quiz-agent" and t in (1, 2, 3) or name == "notes-agent" and t >= 4
            record(db, jira, name, (not fail, "connection_error" if fail else "http_200", 15 + t), now=start + 30*t)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("command", choices=["once", "watch", "demo", "report", "review"])
    parser.add_argument("--profile", choices=["local", "docker", "render"], default="local")
    parser.add_argument("--interval", type=int, default=30)
    parser.add_argument("--live", action="store_true", help="Enable real Jira API calls (default: mock)")
    parser.add_argument("--demo-state", action="store_true", help="Review or report on the simulated demo")
    parser.add_argument("--ai", action="store_true", help="Opt in to OpenAI triage using environment credentials")
    parser.add_argument("--state-dir", type=Path, default=Path(".incident-monitor"))
    parser.add_argument("--incident", help="Incident ID for human review")
    parser.add_argument("--confirm", action="store_true")
    parser.add_argument("--transition-id", help="Jira workflow transition ID (live review only)")
    args = parser.parse_args()
    if args.interval < 15:
        parser.error("--interval must be >= 15 seconds.")
    if args.demo_state and args.command not in ("review", "report"):
        parser.error("--demo-state is for review or report.")
    if (args.command == "demo" or args.demo_state) and (args.live or args.ai):
        parser.error("Demo is offline only.")
    if args.command == "demo" or args.demo_state:
        mode = "demo"
    else:
        mode = ("live-" if args.live else "mock-") + args.profile
    folder = args.state_dir / mode
    try:
        args.state_dir.mkdir(parents=True, exist_ok=True)
        ignore = args.state_dir / ".gitignore"
        if not ignore.exists():
            ignore.write_text("*\n", encoding="utf-8")
        jira = Jira(args.live)
        db = connect(folder / "state.sqlite3")
        label = "SIMULATED DEMO" if mode == "demo" else "LIVE JIRA" if args.live else "MOCK JIRA"
        if args.command == "demo":
            if db.execute("SELECT COUNT(*) FROM probes").fetchone()[0] == 0:
                demo(db)
        elif args.command == "review":
            review(db, jira, args.incident, args.confirm, args.transition_id)
        elif args.command in ("once", "watch"):
            while True:
                sample(db, jira, args.profile, args.ai)
                dashboard(db, folder / "dashboard.html", label)
                if args.command == "once":
                    break
                time.sleep(args.interval)
        dashboard(db, folder / "dashboard.html", label)
        print(f"Dashboard: {folder / 'dashboard.html'}")
        db.close()
    except KeyboardInterrupt:
        print("Monitor stopped.")
    except (OSError, ValueError, sqlite3.Error) as e:
        parser.exit(1, f"Monitor stopped: {type(e).__name__}: {e}\n")


if __name__ == "__main__":
    main()
