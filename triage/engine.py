"""Incident policy. The model may explain facts, never choose severity or act."""
import json
import re

POLICY = {
    "DOWN": ("HIGH", "Review service logs and recent changes before approving remediation."),
    "SLOW": ("MEDIUM", "Review latency metrics and check dependency health."),
    "UP": ("INFO", "Verify recovery remains stable, then close the incident if appropriate."),
}


def triage(event, client=None, model_id=None):
    event_id, state, status, latency = (event[k] for k in ("event_id", "state", "http_status", "latency_ms"))
    if not isinstance(event_id, str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,80}", event_id):
        raise ValueError("Invalid event ID")
    if state not in POLICY or (status is not None and (type(status) is not int or not 100 <= status <= 599)):
        raise ValueError("Invalid service state or HTTP status")
    if type(latency) is not int or not 0 <= latency <= 30000:
        raise ValueError("Invalid latency")
    if (state == "DOWN") == (status == 200) or (state == "SLOW" and latency < 500):
        raise ValueError("HTTP status or latency conflicts with service state")
    severity, action = POLICY[state]
    evidence = {"id": event_id, "state": state, "http_status": status, "latency_ms": latency}
    summary = f"Demo API reported {state}; status {status if status is not None else 'unavailable'}, {latency} ms."
    result = {"event_id": event_id, "severity": severity, "evidence": evidence,
              "next_action": action, "requires_human_review": True,
              "summary": summary, "summary_source": "rules"}
    if state == "DOWN":
        result["evidence_gap"] = {
            "conclusion": "Root cause unconfirmed: a failed health probe alone cannot separate the hypotheses.",
            "hypotheses": [
                {"label": "Application failure after a deployment", "evidence_ids": [event_id],
                 "limitation": "No version or error trace was supplied."},
                {"label": "Downstream dependency failure", "evidence_ids": [event_id],
                 "limitation": "No downstream response was supplied."}
            ],
            "next_test": "Inspect one failed request trace: did it fail before a downstream call, "
                         "or does the downstream span show the first error?",
            "mode": "read-only recommendation",
        }
        trace = event.get("trace")
        if trace is not None:
            if (not isinstance(trace, dict) or not isinstance(trace.get("id"), str)
                    or not re.fullmatch(r"[A-Za-z0-9_-]{1,80}", trace["id"])
                    or trace.get("first_error") not in ("application_before_dependency", "dependency")):
                raise ValueError("Invalid trace evidence")
            gap = result["evidence_gap"]
            focus = 0 if trace["first_error"] == "application_before_dependency" else 1
            gap["hypotheses"][focus]["evidence_ids"].append(trace["id"])
            gap["hypotheses"][focus]["limitation"] = "The trace locates the first error but does not confirm root cause."
            gap["conclusion"] = (
                "Root cause unconfirmed. The supplied trace favors checking the application first."
                if focus == 0 else
                "Root cause unconfirmed. The supplied trace favors checking the downstream dependency first."
            )
            gap["next_test"] = (
                "Compare the failed request's application version with one successful request."
                if focus == 0 else
                "Check whether another service saw the same downstream error in the same period."
            )
            evidence["trace"] = {"id": trace["id"], "first_error": trace["first_error"]}
    if client is not None and model_id:
        try:
            response = client.converse(
                modelId=model_id,
                system=[{"text": "Write one short incident summary using only the supplied facts. "
                         "Do not invent causes, recommend commands, or request actions."}],
                messages=[{"role": "user", "content": [{"text": json.dumps(evidence)}]}],
                inferenceConfig={"maxTokens": 100},
            )
            parts = response["output"]["message"]["content"]
            generated = " ".join(p["text"] for p in parts if "text" in p).strip()
            if not 1 <= len(generated) <= 500:
                raise ValueError("Invalid Bedrock summary")
            result.update(summary=generated, summary_source="bedrock")
        except Exception:
            result["summary_source"] = "rules_fallback"
    return result
