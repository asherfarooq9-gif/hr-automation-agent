"""Generate workflows/hr-requests.json. Run after changing this file."""

import json
from pathlib import Path

TARGET = Path(__file__).parents[1] / "workflows" / "hr-requests.json"
AGENT = "http://hr-agent:8000"


def node(name, kind, version, position, parameters, **extra):
    slug = name.lower().replace(" ", "-")
    return {"id": slug, "name": name, "type": f"n8n-nodes-base.{kind}", "typeVersion": version,
            "position": position, "parameters": parameters, **extra}


def credential(slug, name):
    return {"credentials": {"httpHeaderAuth": {"id": slug, "name": name}}}


def webhook(name, path, y, who):
    return node(name, "webhook", 2, [0, y], {
        "httpMethod": "POST", "path": path, "authentication": "headerAuth",
        "responseMode": "responseNode", "options": {},
    }, webhookId=path, **who)


def call(name, url, body, y, who):
    return node(name, "httpRequest", 4.2, [240, y], {
        "method": "POST", "url": url, "authentication": "genericCredentialType",
        "genericAuthType": "httpHeaderAuth", "sendBody": True, "specifyBody": "json",
        "jsonBody": body, "options": {"timeout": 60000},
    }, onError="continueErrorOutput", **who)


def respond(name, code, y, body="={{ JSON.stringify($json) }}"):
    return node(name, "respondToWebhook", 1.1, [720, y], {
        "respondWith": "json", "responseBody": body, "options": {"responseCode": code}})


def link(*targets):
    return {"main": [[{"node": name, "type": "main", "index": 0}] for name in targets]}


intake = credential("hr-intake", "HR intake")
service = credential("hr-service", "HR agent service")
manager = credential("hr-manager", "HR manager")

ask = call("Ask HR agent", f"{AGENT}/v1/requests",
           "={{ JSON.stringify($json.body) }}", 0, service)
# Safe to retry: the agent answers a repeated request_id from its saved result.
ask |= {"retryOnFail": True, "maxTries": 3, "waitBetweenTries": 1000}

workflow = {
    "id": "hrRequests000001",
    "name": "HR requests",
    "active": False,
    "nodes": [
        webhook("Employee message", "hr-request", 0, intake),
        ask,
        node("Needs a person", "if", 2.2, [480, -80], {
            "conditions": {
                "options": {"caseSensitive": True, "leftValue": "", "typeValidation": "strict",
                            "version": 2},
                "combinator": "and",
                "conditions": [{
                    "id": "status", "leftValue": "={{ $json.status }}", "rightValue": "answered",
                    "operator": {"type": "string", "operation": "notEquals"}}],
            }, "options": {}}),
        respond("Waiting for a person", 202, -160),
        respond("Answered", 200, 0),
        respond("Agent error", 502, 160, '{"error": "The HR agent could not process this"}'),
        webhook("Manager decision", "hr-decision", 400, manager),
        call("Record decision",
             f"={AGENT}/v1/leave/{{{{ Number($json.body.leave_id) }}}}/decision",
             "={{ JSON.stringify({ manager_id: $json.body.manager_id,"
             " decision: $json.body.decision }) }}", 400, manager),
        respond("Recorded", 200, 320),
        respond("Decision error", 409, 480, '{"error": "The decision was not recorded"}'),
    ],
    "connections": {
        "Employee message": link("Ask HR agent"),
        "Ask HR agent": link("Needs a person", "Agent error"),
        "Needs a person": link("Waiting for a person", "Answered"),
        "Manager decision": link("Record decision"),
        "Record decision": link("Recorded", "Decision error"),
    },
    "settings": {"executionOrder": "v1", "saveDataSuccessExecution": "none",
                 "saveDataErrorExecution": "none"},
}

if __name__ == "__main__":
    TARGET.write_text(json.dumps(workflow, indent=2) + "\n", encoding="utf-8", newline="\n")
