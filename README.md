# HR Automation Agent

Employees ask an HR question or request leave. An AI agent looks up the policy or checks the leave
balance, then answers or drafts a leave request. A manager makes every leave decision. n8n connects
the agent to other business systems.

```
employee -> n8n webhook -> agent (Gemini + tools) -> 200 answer with policy citation
                                                  -> 202 leave draft, waiting for a manager
manager  -> n8n webhook -> agent                  -> approved or rejected
```

## What the code controls

The model chooses which tool to call. Ordinary code decides what is allowed:

- **Identity.** The employee ID comes from the authenticated request. The model cannot act for
  someone else, even if a message tells it to.
- **Approval.** The model can only draft leave. The approval endpoint has its own key, and an
  employee cannot approve their own leave.
- **Citations.** A policy answer is released only if it cites a section the search returned.
  Leave balances use fixed wording filled
  in by code. Anything else is passed to the HR team. This checks that the source is real, not that
  the wording matches it.
- **Leave rules.** Dates, balance and overlaps are checked in one database transaction, so
  parallel requests cannot overspend the balance.
- **Safe retries.** A repeated `request_id` returns the saved result. n8n can retry without
  creating a second leave request.
- **Limits.** Five model turns per request and four tool calls per turn. Tokens, time and outcome
  are recorded for each request.

## Run it

Python 3.11+. With no Gemini key it uses an offline stand-in made of keyword rules, which is enough
to try the full flow.

```sh
pip install -e ".[dev]"
export HR_SERVICE_KEY="$(openssl rand -hex 16)"
export HR_MANAGER_KEY="$(openssl rand -hex 16)"
uvicorn --factory hr_agent.app:from_environment
```

```sh
curl localhost:8000/v1/requests -H "Authorization: Bearer $HR_SERVICE_KEY" \
  -H "Content-Type: application/json" \
  -d '{"request_id": "r1", "employee_id": "E100", "message": "How many sick days do I get?"}'
```

To use Gemini, set `GEMINI_API_KEY` and, if you want another model, `GEMINI_MODEL`. Employee
messages and tool results are then sent to Google.

## n8n workflow

Import [`workflows/hr-requests.json`](workflows/hr-requests.json) and attach three **Header Auth**
credentials: `HR intake` (your webhook key), `HR agent service` and `HR manager` (header
`Authorization`, value `Bearer <key>`). The export contains no secrets. It expects the agent at
`http://hr-agent:8000`. To notify a manager, add a Slack or email node before
**Waiting for a person**.

`bash scripts/smoke.sh` needs Docker. It starts a real n8n and the agent in containers and tests the
policy answer, a wrong key, a leave request, the approval, a second decision and an unknown
employee. GitHub Actions runs it on every push.

## Tests

`pytest -q` runs 45 tests, including prompt-injection style cases, invented citations, parallel
leave requests and broken Gemini replies.

## Limits

- **Gemini is tested only against simulated HTTP replies**, not the live service. Answer quality with
  a real model has not been measured.
- The company, employee and policies are made up. SQLite stands in for a real HR system.
- The manager ID is taken from the request body, so protect the manager key. Public holidays are not
  modelled.

Built with Claude Code as a coding assistant.
