"""Model clients: Gemini over REST, and an offline stand-in for demos and tests."""

import re
from dataclasses import dataclass, field
from typing import Protocol

import httpx

GEMINI_URL = "https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent"


class ModelError(RuntimeError):
    """The model could not produce a usable reply."""


@dataclass(frozen=True)
class Call:
    name: str
    args: dict
    id: str | None = None


@dataclass(frozen=True)
class Reply:
    text: str
    calls: list[Call]
    content: dict  # Sent back unchanged: it carries Gemini's thought signatures.
    usage: tuple[int, int] = field(default=(0, 0))


class Model(Protocol):
    name: str

    def generate(self, system: str, contents: list[dict], tools: list[dict]) -> Reply: ...


class Gemini:
    def __init__(self, api_key: str, model: str, client: httpx.Client | None = None) -> None:
        if not re.fullmatch(r"[a-z0-9.\-]+", model):
            raise ValueError("invalid model name")
        self.name = model
        self._url = GEMINI_URL.format(model=model)
        self._headers = {"x-goog-api-key": api_key}
        self._client = client or httpx.Client(timeout=30)

    def generate(self, system: str, contents: list[dict], tools: list[dict]) -> Reply:
        body = {
            "systemInstruction": {"parts": [{"text": system}]},
            "contents": contents,
            "tools": [{"functionDeclarations": tools}],
        }
        try:
            response = self._client.post(self._url, headers=self._headers, json=body)
            response.raise_for_status()
            data = response.json()
            content = data["candidates"][0]["content"]
            parts = content["parts"]
            calls = [
                Call(p["functionCall"]["name"], _object(p["functionCall"].get("args")),
                     p["functionCall"].get("id"))
                for p in parts if "functionCall" in p
            ]
            text = "".join(p.get("text", "") for p in parts if not p.get("thought")).strip()
            counts = data.get("usageMetadata", {})
            usage = (int(counts.get("promptTokenCount", 0)),
                     int(counts.get("candidatesTokenCount", 0))
                     + int(counts.get("thoughtsTokenCount", 0)))
        except httpx.HTTPStatusError as error:
            raise ModelError(f"Gemini returned HTTP {error.response.status_code}") from None
        except (httpx.HTTPError, ValueError, LookupError, TypeError, AttributeError) as error:
            raise ModelError(f"no usable Gemini reply ({type(error).__name__})") from None
        return Reply(text, calls, content, usage)


def _object(args: object) -> dict:
    """Arguments of the wrong type become an empty object, which the tool then refuses."""
    return args if isinstance(args, dict) else {}


class Offline:
    """Keyword rules that follow the same tool protocol. It is not a language model."""

    name = "offline"

    def generate(self, system: str, contents: list[dict], tools: list[dict]) -> Reply:
        last = contents[-1]["parts"][0]
        if "functionResponse" in last:
            return self._say(_describe(last["functionResponse"]))
        message = last["text"]
        dates = re.findall(r"\d{4}-\d{2}-\d{2}", message)
        if dates and re.search(r"\b(leave|holiday|vacation|off)\b", message, re.I):
            return self._call("draft_leave_request", {"start": dates[0], "end": dates[-1]})
        if re.search(r"\b(balance|left|remaining)\b", message, re.I):
            return self._call("get_leave_balance", {})
        return self._call("search_policy", {"query": message})

    @staticmethod
    def _call(name: str, args: dict) -> Reply:
        part = {"functionCall": {"name": name, "args": args, "id": "offline"}}
        return Reply("", [Call(name, args, "offline")], {"role": "model", "parts": [part]})

    @staticmethod
    def _say(text: str) -> Reply:
        return Reply(text, [], {"role": "model", "parts": [{"text": text}]})


def _describe(result: dict) -> str:
    data = result["response"]
    if "error" in data:
        return data["error"]
    if result["name"] == "get_leave_balance":
        return f"You have {data['available']} days of annual leave available."
    if result["name"] == "draft_leave_request":
        return (f"I drafted {data['days']} days of leave from {data['start']} to {data['end']}."
                " Your manager must approve it.")
    if not data["sections"]:
        return "I could not find this in the HR policies."
    best = data["sections"][0]
    return f"{best['text']} [{best['id']}]"
