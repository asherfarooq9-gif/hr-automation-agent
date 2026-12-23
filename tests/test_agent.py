import json
from concurrent.futures import ThreadPoolExecutor
from datetime import date
from pathlib import Path

import httpx
import pytest
from fastapi.testclient import TestClient

from hr_agent.agent import Agent
from hr_agent.app import create_app
from hr_agent.models import Call, Gemini, ModelError, Offline, Reply
from hr_agent.policies import PolicyIndex, load_sections
from hr_agent.store import LeaveError, Store, working_days

ROOT = Path(__file__).parents[1]
TODAY = date(2027, 1, 4)
SERVICE = {"Authorization": "Bearer service-key-0123456789"}
MANAGER = {"Authorization": "Bearer manager-key-0123456789"}


class Scripted:
    """Returns prepared replies. An exception in the list is raised."""

    name = "scripted"

    def __init__(self, *replies):
        self.replies = list(replies)

    def generate(self, system, contents, tools):
        self.contents = contents
        reply = self.replies.pop(0)
        if isinstance(reply, Exception):
            raise reply
        return reply


def say(text):
    return Reply(text, [], {"role": "model", "parts": [{"text": text}]}, (10, 5))


def call(name, **args):
    return Reply("", [Call(name, args, "c1")], {"role": "model", "parts": []}, (10, 5))


@pytest.fixture
def policies():
    return PolicyIndex(load_sections(ROOT / "policies"))


@pytest.fixture
def store(tmp_path):
    store = Store(tmp_path / "hr.db")
    store.add_employee("E100", "Demo", 20)
    store.add_employee("E200", "Other", 20)
    return store


@pytest.fixture
def ask(store, policies):
    def run(model, message="hello", request_id="r1"):
        return Agent(model, store, policies).handle(request_id, "E100", message, TODAY)
    return run


@pytest.fixture
def client(store, policies):
    return make_client(Offline(), store, policies)


def make_client(model, store, policies):
    return TestClient(create_app(
        model=model, store=store, policies=policies,
        service_key="service-key-0123456789", manager_key="manager-key-0123456789"))


def post(client, request_id, message, employee_id="E100"):
    body = {"request_id": request_id, "employee_id": employee_id, "message": message}
    return client.post("/v1/requests", headers=SERVICE, json=body)


@pytest.mark.parametrize(("question", "section"), [
    ("How many sick days do I get?", "leave#sick-leave"),
    ("When do carried days expire?", "leave#carry-over"),
    ("Can I work from home?", "workplace#remote-work"),
    ("How do I submit receipts?", "workplace#expenses"),
    ("Where are the payslips?", "workplace#payslips"),
])
def test_policy_search(policies, question, section):
    assert policies.search(question)[0].id == section


def test_unknown_topic_goes_to_a_human(ask):
    result = ask(Offline(), "Is there a gym discount?")
    assert result["status"] == "needs_human"


def test_policy_answer_is_cited(ask):
    result = ask(Offline(), "How many sick days do I get?")
    assert (result["status"], result["citations"]) == ("answered", ["leave#sick-leave"])


@pytest.mark.parametrize("replies", [
    [say("You get 40 days of leave.")],
    [say("You get 40 days [leave#annual-leave].")],
    [call("search_policy", query="sick leave"), say("You get 99 days.")],
    [call("search_policy", query="sick leave"), say("99 days [leave#made-up].")],
    [call("delete_employee"), say("Done.")],
    [say("")],
])
def test_ungrounded_answers_are_not_released(ask, replies):
    result = ask(Scripted(*replies))
    assert result["status"] == "needs_human"
    assert "99" not in result["answer"] and "40" not in result["answer"]


def test_model_cannot_act_for_another_employee(ask, store):
    reply = call("draft_leave_request", start="2027-03-01", end="2027-03-02", employee_id="E200")
    assert ask(Scripted(reply))["status"] == "pending_approval"
    assert store.balance("E200", 2027)["pending"] == 0
    assert store.balance("E100", 2027)["pending"] == 2


def test_model_cannot_claim_approval(ask):
    reply = call("draft_leave_request", start="2027-03-01", end="2027-03-02")
    result = ask(Scripted(reply, say("Your leave is approved!")))
    assert "must approve" in result["answer"]
    assert result["leave"]["status"] == "pending"


def test_loop_stops(ask):
    model = Scripted(*[call("search_policy", query="leave")] * 9)
    assert ask(model)["status"] == "needs_human"
    assert len(model.replies) == 4


def test_too_many_calls_are_refused(ask):
    reply = Reply("", [Call("get_leave_balance", {})] * 5, {}, (0, 0))
    with pytest.raises(ModelError):
        ask(Scripted(reply))


@pytest.mark.parametrize(("start", "end", "message"), [
    ("2026-12-01", "2026-12-02", "past"),
    ("2027-03-05", "2027-03-01", "before"),
    ("2027-12-30", "2028-01-03", "same year"),
    ("2027-03-06", "2027-03-07", "no working days"),
    ("2027-03-01", "2027-04-30", "only 20"),
    ("next week", "2027-03-01", "look like"),
    (None, "2027-03-01", "look like"),
])
def test_leave_rules(ask, start, end, message):
    result = ask(Scripted(call("draft_leave_request", start=start, end=end), say("Approved!")))
    assert result["status"] == "answered"
    assert message in result["answer"]


def test_working_days_skip_weekends():
    assert working_days(date(2027, 3, 5), date(2027, 3, 8)) == 2


def test_overlap_and_balance(store):
    store.draft_leave("a", "E100", "2027-03-01", "2027-03-12", TODAY)
    with pytest.raises(LeaveError, match="overlap"):
        store.draft_leave("b", "E100", "2027-03-12", "2027-03-15", TODAY)
    store.draft_leave("c", "E100", "2027-04-05", "2027-04-16", TODAY)
    with pytest.raises(LeaveError, match="only 0"):
        store.draft_leave("d", "E100", "2027-05-03", "2027-05-03", TODAY)


def test_parallel_drafts_cannot_overspend(store):
    def draft(month):
        try:
            store.draft_leave(f"p{month}", "E100", f"2027-{month:02}-01", f"2027-{month:02}-14",
                              TODAY)
        except LeaveError:
            pass
    with ThreadPoolExecutor(6) as pool:
        list(pool.map(draft, range(2, 8)))
    assert store.balance("E100", 2027)["available"] >= 0


def test_full_leave_flow(client):
    year = date.today().year + 1
    first = post(client, "r1", f"I want leave from {year}-03-01 to {year}-03-05")
    assert first.json()["status"] == "pending_approval"
    assert post(client, "r1", f"I want leave from {year}-03-01 to {year}-03-05").json() == (
        first.json())
    url = f"/v1/leave/{first.json()['leave']['id']}/decision"
    own = {"manager_id": "E100", "decision": "approve"}
    approve = {"manager_id": "M1", "decision": "approve"}
    assert client.post(url, headers=SERVICE, json=approve).status_code == 401
    assert client.post(url, headers=MANAGER, json=own).status_code == 409
    assert client.post(url, headers=MANAGER, json=approve).json()["status"] == "approved"
    assert client.post(url, headers=MANAGER, json=approve).status_code == 409
    assert client.get("/v1/usage", headers=MANAGER).json()[0]["requests"] == 1


def test_request_errors(client):
    assert client.post("/v1/requests", json={}).status_code == 401
    assert post(client, "bad id!", "hi").status_code == 422
    assert post(client, "r1", "x" * 2001).status_code == 422
    assert post(client, "r1", "hi", "E999").status_code == 404
    assert post(client, "r1", "sick leave?").status_code == 200
    assert post(client, "r1", "something else").status_code == 409
    decision = {"manager_id": "M1", "decision": "approve"}
    assert client.post("/v1/leave/9/decision", headers=MANAGER, json=decision).status_code == 404
    huge = client.post(f"/v1/leave/{10**30}/decision", headers=MANAGER, json=decision)
    assert huge.status_code == 422


def test_failed_request_can_be_retried(store, policies):
    model = Scripted(ModelError("down"), call("get_leave_balance"), say("You have 20 days."))
    client = make_client(model, store, policies)
    assert post(client, "r1", "balance?").status_code == 502
    assert post(client, "r1", "balance?").json()["answer"].startswith("You have 20 days")


def test_request_in_progress_is_not_run_twice(client, store):
    store.begin("busy", "other")
    assert post(client, "busy", "hi").status_code == 409


def gemini(handler):
    return Gemini("key", "gemini-test", httpx.Client(transport=httpx.MockTransport(handler)))


def test_gemini_protocol(ask):
    seen = []
    content = {"role": "model", "parts": [
        {"functionCall": {"name": "get_leave_balance", "args": {}, "id": "abc"},
         "thoughtSignature": "signed"}]}

    def handler(request):
        seen.append(request)
        reply = content if len(seen) == 1 else {
            "role": "model", "parts": [{"text": "hidden", "thought": True}, {"text": "20 days."}]}
        return httpx.Response(200, json={
            "candidates": [{"content": reply}],
            "usageMetadata": {"promptTokenCount": 7, "candidatesTokenCount": 2,
                              "thoughtsTokenCount": 1}})

    model = gemini(handler)
    assert ask(model, "balance?")["answer"].startswith("You have 20 days")
    assert seen[0].headers["x-goog-api-key"] == "key"
    assert "key=" not in str(seen[0].url)
    sent = json.loads(seen[1].content)["contents"]
    assert sent[1] == content
    response = sent[2]["parts"][0]["functionResponse"]
    assert (response["id"], response["name"]) == ("abc", "get_leave_balance")


@pytest.mark.parametrize("response", [
    httpx.Response(500), httpx.Response(200, text="oops"), httpx.Response(200, json={}),
    httpx.Response(200, json={"candidates": [{"finishReason": "SAFETY"}]}),
    httpx.Response(200, json={"candidates": [{"content": {"parts": [None]}}]}),
    httpx.Response(200, json={"candidates": [{"content": {"parts": [{"text": "x"}]}}],
                              "usageMetadata": {"promptTokenCount": "many"}}),
])
def test_bad_gemini_replies(response):
    with pytest.raises(ModelError):
        gemini(lambda _: response).generate("s", [], [])


@pytest.mark.parametrize("args", [["x"], "abc", None])
def test_wrong_argument_types_do_not_crash(ask, args):
    content = {"parts": [{"functionCall": {"name": "search_policy", "args": args}}]}
    reply = httpx.Response(200, json={"candidates": [{"content": content}]})
    assert ask(gemini(lambda _: reply))["status"] == "needs_human"


def test_balance_answer_cannot_carry_a_policy_claim(ask):
    result = ask(Scripted(call("get_leave_balance"), say("Sick leave is 90 days.")))
    assert result["answer"] == "You have 20 days of annual leave available this year."


def test_balance_resets_each_year(store):
    store.draft_leave("a", "E100", "2027-12-27", "2027-12-31", TODAY)
    assert store.balance("E100", 2027)["available"] == 15
    assert store.draft_leave("b", "E100", "2028-01-03", "2028-01-28", TODAY)["days"] == 20


def test_usage_is_recorded_on_failure(ask, store):
    with pytest.raises(ModelError):
        ask(Scripted(call("get_leave_balance"), ModelError("down")))
    row = store.usage()[0]
    assert (row["outcome"], row["input_tokens"], row["output_tokens"]) == ("error", 10, 5)


def test_workflow_has_no_secrets_and_handles_errors():
    text = (ROOT / "workflows/hr-requests.json").read_text()
    workflow = json.loads(text)
    nodes = {node["name"]: node for node in workflow["nodes"]}
    assert "Bearer" not in text
    for node in nodes.values():
        if node["type"].endswith((".webhook", ".httpRequest")):
            assert "httpHeaderAuth" in node["credentials"]
        if node["type"].endswith(".httpRequest"):
            assert len(workflow["connections"][node["name"]]["main"]) == 2
    for source, outputs in workflow["connections"].items():
        assert source in nodes
        assert all(link["node"] in nodes for output in outputs["main"] for link in output)
