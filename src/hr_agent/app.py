"""HTTP API called by n8n."""

import hashlib
import hmac
import json
import logging
import os
from datetime import UTC, datetime
from pathlib import Path
from typing import Annotated, Literal

from fastapi import Depends, FastAPI, Header, HTTPException
from fastapi import Path as PathParameter
from pydantic import BaseModel, ConfigDict, Field

from .agent import Agent
from .models import Gemini, Model, ModelError, Offline
from .policies import PolicyIndex, load_sections
from .store import Conflict, Store

log = logging.getLogger(__name__)
LeaveId = Annotated[int, PathParameter(ge=1, le=2**63 - 1)]
Identifier = Annotated[str, Field(pattern=r"^[A-Za-z0-9_\-]{1,64}$")]


class HrRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    request_id: Identifier
    employee_id: Identifier
    message: str = Field(min_length=1, max_length=2000)


class Decision(BaseModel):
    model_config = ConfigDict(extra="forbid")
    manager_id: Identifier
    decision: Literal["approve", "reject"]


def create_app(
    *, model: Model, store: Store, policies: PolicyIndex, service_key: str, manager_key: str
) -> FastAPI:
    if min(len(service_key), len(manager_key)) < 16 or service_key == manager_key:
        raise ValueError("set two different keys of at least 16 characters")
    agent = Agent(model, store, policies)

    def require(expected: str):
        def check(authorization: Annotated[str, Header()] = "") -> None:
            if not hmac.compare_digest(authorization.encode(), f"Bearer {expected}".encode()):
                raise HTTPException(401, "invalid key")
        return Depends(check)

    app = FastAPI(title="HR Automation Agent")

    @app.get("/healthz")
    def health() -> dict:
        return {"model": model.name}

    @app.post("/v1/requests", dependencies=[require(service_key)])
    def handle(request: HrRequest) -> dict:
        if not store.employee_exists(request.employee_id):
            raise HTTPException(404, "unknown employee")
        content = json.dumps([request.employee_id, request.message]).encode()
        try:
            saved = store.begin(request.request_id, hashlib.sha256(content).hexdigest())
        except Conflict as error:
            raise HTTPException(409, str(error)) from None
        if saved:
            return saved
        try:
            result = agent.handle(
                request.request_id, request.employee_id, request.message,
                datetime.now(UTC).date())
        except ModelError as error:
            store.release(request.request_id)
            log.warning("request %s failed: %s", request.request_id, error)
            raise HTTPException(502, "the model is unavailable, retry later") from None
        except Exception:
            store.release(request.request_id)
            raise
        body = {"request_id": request.request_id, **result}
        store.complete(request.request_id, body)
        return body

    @app.post("/v1/leave/{leave_id}/decision", dependencies=[require(manager_key)])
    def decide(leave_id: LeaveId, decision: Decision) -> dict:
        try:
            return store.decide(
                leave_id, approve=decision.decision == "approve", manager=decision.manager_id)
        except KeyError:
            raise HTTPException(404, "leave request not found") from None
        except Conflict as error:
            raise HTTPException(409, str(error)) from None

    @app.get("/v1/usage", dependencies=[require(manager_key)])
    def usage() -> list[dict]:
        return store.usage()

    return app


def from_environment() -> FastAPI:
    """Entry point: uvicorn --factory hr_agent.app:from_environment"""
    store = Store(Path(os.environ.get("HR_DATABASE", "data/hr.db")))
    store.add_employee("E100", "Demo Employee", 20)
    key = os.environ.get("GEMINI_API_KEY")
    model = Gemini(key, os.environ.get("GEMINI_MODEL", "gemini-3.5-flash")) if key else Offline()
    return create_app(
        model=model,
        store=store,
        policies=PolicyIndex(load_sections(Path(os.environ.get("HR_POLICIES", "policies")))),
        service_key=os.environ["HR_SERVICE_KEY"],
        manager_key=os.environ["HR_MANAGER_KEY"],
    )
