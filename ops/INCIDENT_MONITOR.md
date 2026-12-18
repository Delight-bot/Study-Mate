# StudyMate incident monitor

A small operational workflow for the five existing StudyMate FastAPI services. Uses the repository's Docker Compose ports and Kubernetes /health endpoints; no application changes required.

## Quick start (no Jira or credentials)

At the repository root, with Python 3.10+:

```sh
python ops/incident_monitor.py demo
python -m unittest discover -s ops -p 'test_incident_monitor.py' -v
```

Open `.incident-monitor/demo/dashboard.html`. The demo simulates a recovering quiz-agent outage and an ongoing notes-agent outage. All tickets start with `MOCK-`; no network requests are made. Copy a recovered incident's ID from the dashboard, then:

```sh
python ops/incident_monitor.py review --demo-state --incident YOUR_ID --confirm
```

Refresh the dashboard. This approves the simulated recovery; it does not contact Jira.

## Monitor the actual services

Start StudyMate normally (`docker compose up -d`), then run from the host:

```sh
python ops/incident_monitor.py watch --profile local --interval 30
```

Use `once` for a single round. Use `--profile docker` if the Python process runs on the Compose network, or `--profile render` for the Render hostnames declared in render.yaml. Verify that those hosts are deployed first; free-tier cold starts can cause timeouts. Monitoring the Render profile can wake sleeping services.

Open `.incident-monitor/mock-local/dashboard.html` (or the corresponding profile). Refresh to see current results. Stop with Ctrl+C.

| Service | Local endpoint | Owner to confirm |
|---|---|---|
| Gateway | localhost:8080/health | Gateway maintainer |
| LLM router | localhost:8000/health | Backend maintainer |
| Quiz agent | localhost:8001/health | Quiz maintainer |
| Flashcard agent | localhost:8002/health | Flashcard maintainer |
| Notes agent | localhost:8003/health | Notes maintainer |

Two consecutive failures open one incident per service. A persistent SQLite database prevents repeat notifications across restarts. Two consecutive successes record observed recovery; a person must approve closure. A new outage creates a new incident. This monitors HTTP reachability, not database readiness, model correctness, or full user journeys.

## Optional AI triage

Without AI, deterministic rules suggest next checks. To enable the optional OpenAI API integration, set `OPENAI_API_KEY` and `INCIDENT_AI_MODEL` in your local environment, then pass `--ai`. Only service name, health signal and measured latency are sent; no app logs, credentials, student information or response bodies. AI text is advisory only, with no action permissions. If the API fails, rule-based guidance still runs. Verified root cause requires manual log investigation.

## Optional real Jira integration

Create a Jira Cloud project (e.g. STUDY) and an account/API token with only the necessary project permissions. Configure the following **locally**, preferably via a secret manager; do not commit values or put them in screenshots.

- `JIRA_BASE_URL`: your HTTPS *.atlassian.net site
- `JIRA_PROJECT_KEY`: your project key
- `JIRA_EMAIL`: account email
- `JIRA_API_TOKEN`: API token
- `JIRA_ISSUE_TYPE`: defaults to Task; select an issue type allowed in your project

```sh
python ops/incident_monitor.py watch --profile local --live
```

The monitor uses Jira Cloud REST API v3, with one issue per detected outage and an incident-specific label. Live and mock databases are separate. If an issue creation returns an uncertain result, the dashboard shows needs_manual_check; search Jira by the incident label and reconcile manually. Do not blindly retry.

Recovery never changes Jira automatically. Inspect the ticket and service evidence, then find the allowed workflow transition ID in Jira. Only if you intentionally approve transition:

```sh
python ops/incident_monitor.py review --profile local --live --incident YOUR_ID --transition-id YOUR_TRANSITION_ID --confirm
```

If the transition response is uncertain, inspect Jira before retrying. Live endpoints, permissions and workflow transitions require validation against the actual workspace. Do not publish the dashboard or SQLite state; these are operational records.

## Acceptance criteria and handoff

- Detect a failure after two consecutive non-2xx/connection/timeout checks.
- Create one ticket per outage, even if failures repeat or the process restarts.
- Detect recovery after two successful checks and keep the incident open for human review.
- Display latest status, last probe, latency, sampled success ratio, ticket and incident history.
- Send narrowly scoped metadata to AI only when explicitly enabled; fall back on error.
- Safely handle ambiguous Jira creation without blindly retrying.

Run the unit tests before changing monitor behavior. Pilot with mock mode, manually stop/restart one local service during a controlled test, verify the dashboard and gather maintainer feedback. Review the two-check thresholds for your environment, then validate live Jira in a test project before production. Track detection delay, duplicate issue rate, observed time to recovery and reviewer feedback. Assign a real maintainer and service ownership before operational rollout. The dashboard's availability is the observed successful check ratio, not an uptime guarantee. The monitor has no automatic restarts or production deployment side effects.

State is local, not a centralized monitoring service. Run one long-lived watcher per environment on a machine that can reach all five targets. Periodically archive the database and manage its retention; a watcher on the same failed host cannot detect host loss.
