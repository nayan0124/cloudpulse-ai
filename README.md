# CloudPulse AI · Evidence Gap Triage

**An incident brief that says what you don’t know yet.** An outage alert tells you the API failed, not whether a new deployment or a downstream service caused it. CloudPulse AI cites the observed probe, shows two plausible explanations, and suggests one read-only check that can distinguish them. It never executes a runbook or declares an unproven root cause.

## Run on Windows

Install Python 3.12 or newer, extract the ZIP, open PowerShell inside the `CloudPulse` folder, and run:

```powershell
py -3.12 cloudpulse.py
```

Open **http://127.0.0.1:8080**. If newer Python is installed, use `py -3 cloudpulse.py`. If port 8080 is taken, append `--port 8081` and open that port. Use Ctrl+C to stop. No pip installs, credentials, or network dependencies are required for the local demo. For macOS/Linux, run `python3 cloudpulse.py`.

## 60-second demo

1. Let two checks pass. Notice the **UP** state.
2. Switch to **Outage**. Wait for two HTTP 503 responses and the **HIGH** triage report. A single failed check does not flip the state.
3. Open the evidence gap: the failed probe is evidence that the API returned 503. It is **not** evidence that either hypothesis is true. The next check is to inspect one failed request trace and see where its first error appeared.
4. Switch to **Slow** to see HTTP 200 responses with artificial delay. Switch back to **Healthy** to recover. The previous incident reports remain in SQLite even after a restart.

The chart uses the latest 60 probes. Availability is the share returning HTTP 200 (so a slow success still counts). P95 is the nearest-rank percentile among successful probes in that window. The probe only contacts the app’s own loopback demo API. Local reports use deterministic rules and do not pretend to be AI output.

To use Docker instead (Docker Desktop must be running):

```powershell
docker build -t cloudpulse-ai .
docker run --rm -p 127.0.0.1:8080:8080 -v cloudpulse-data:/data cloudpulse-ai
```

## AWS architecture

```text
Synthetic event producer → EventBridge rule → Python Lambda → DynamoDB report
                                              ↓
                             Optional Amazon Bedrock Converse summary
```

The **same triage rules** run locally and in Lambda. The AWS path receives event details rather than running the dashboard or doing any probes. IAM scopes writes to the reports table. An event ID key and conditional write prevent duplicate saved reports, though a replay can invoke Bedrock again before the write is rejected. The portfolio demo is separate from the AWS runtime; it does not deploy a website or expose a public write API.

Severity, evidence gaps and next tests are controlled by code. Bedrock sees sanitized synthetic telemetry only and, if enabled, drafts a short summary. Treat model prose as unverified; the tracked severity, evidence and next action remain deterministic. If Bedrock is disabled or fails, the report contains a rules summary and records its source. Suggested actions require human judgment and are never executed.

### Optional deployment

Not needed for the demo. Requires a separate authorized AWS account, AWS CLI and SAM CLI, credentials configured out of band, and an understanding of AWS charges. The default does not use Bedrock, but AWS resources may still incur cost.

```powershell
sam validate --lint
sam build
sam deploy --guided
aws events put-events --entries file://examples/eventbridge.json
aws dynamodb scan --table-name YOUR_REPORTS_TABLE_NAME
sam delete
```

Use the same region for deployment and both AWS CLI commands. Replace the table name with the stack output `ReportsTableName`. The supplied event ID can be used once per table; change it for another independent incident. To enable Bedrock, set the `BedrockModelId` deployment parameter to a **regional foundation model ID** that supports Converse and is accessible to you. The template’s IAM policy is scoped to that foundation model in the stack region; it does not grant cross-region inference profile access. No cloud resources were provisioned in developing this starter.

References: [AWS SAM and EventBridge](https://docs.aws.amazon.com/eventbridge/latest/userguide/eb-use-sam.html) · [Amazon Bedrock Converse API](https://docs.aws.amazon.com/bedrock/latest/userguide/conversation-inference.html)

## Tests and portfolio next steps

```powershell
py -3.12 -m unittest -v
```

Tests start the app as a separate process, exercise the real HTTP endpoints and verify restart persistence. Other tests cover malformed input, evidence-gap logic, Bedrock success/fallback and DynamoDB duplicate handling with test doubles. These are not live AWS or Docker tests.

The second AWS fixture, `examples/eventbridge-with-trace.json`, adds a synthetic trace that changes the recommended check. To make it yours, add another scenario (for example, distinguishing a slow database from an overloaded application), then record a demo explaining **why HTTP 503 alone is insufficient**. That gives you a concrete design decision to discuss in an interview. Keep AWS, Docker, and model claims on your Resume aligned with what you personally ran and can explain.

## Incident replay and operational limits

- **Inspect a transition** in the dashboard to review a previous outage even after the demo service has recovered. **Export JSON** saves the selected incident, including its evidence and next check.
- `GET /api/incidents?state=DOWN&limit=20` filters persisted incidents. Pass the returned `next_before` as `before` to fetch the next page without repeating the boundary event.
- SQLite uses write-ahead logging. During temporary write contention, the dashboard reports degraded evidence storage; the probe retries and resumes without restarting. A periodic cleanup keeps about 7,200 samples and 1,000 events, plus pending cleanup.
- The public repository's **Python tests** workflow runs the local tests. Its demo job uses a real headless Chromium browser against the Python app, verifies an outage, recovers the service, replays the prior incident, and tests the JSON export. It saves screenshots and a short recording as workflow artifacts; no AWS account or paid service is involved.
