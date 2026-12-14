"""The management API, for the trusted control plane only.

Served on its own port, separate from Git traffic.
"""

import secrets
import uuid
from datetime import UTC, datetime

from fastapi import Depends, FastAPI, HTTPException, Request, Response
from pydantic import AwareDatetime, BaseModel

from .models import AuditEvent, Policy, PolicyUpdate, Session
from .proxy import Services
from .sessions import hash_token, new_token, with_policy


class SessionView(BaseModel):
    id: str
    created_at: AwareDatetime
    expired: bool
    policy: Policy

    @classmethod
    def of(cls, session: Session) -> "SessionView":
        return cls(
            id=session.id,
            created_at=session.created_at,
            expired=session.is_expired(),
            policy=session.policy,
        )


class CreatedSession(SessionView):
    # Returned once, at creation. Use it as the HTTP Basic password; any username works.
    token: str


def create_management_app(services: Services) -> FastAPI:
    expected = services.settings.management_token.get_secret_value().encode()

    def authenticate(request: Request) -> None:
        scheme, _, value = request.headers.get("authorization", "").partition(" ")
        if scheme.lower() != "bearer" or not secrets.compare_digest(value.encode(), expected):
            raise HTTPException(401, "invalid management token")

    def check(policy: Policy) -> None:
        if policy.expires_at <= datetime.now(UTC):
            raise HTTPException(422, "expires_at must be in the future")
        for grant in policy.repositories:
            if grant.provider not in services.settings.providers:
                raise HTTPException(422, f"unknown provider {grant.provider!r}")

    async def load(session_id: str) -> Session:
        session = await services.sessions.get(session_id)
        if session is None:
            raise HTTPException(404, "session not found")
        return session

    app = FastAPI(title="Git Credential Proxy management API")

    @app.get("/health")
    @app.get("/ready")
    async def health() -> dict[str, str]:
        return {"status": "ok"}

    api = [Depends(authenticate)]

    @app.post("/api/v1/sessions", status_code=201, dependencies=api)
    async def create_session(policy: Policy) -> CreatedSession:
        check(policy)
        token = new_token()
        session = Session(
            id=str(uuid.uuid4()),
            token_hash=hash_token(token),
            created_at=datetime.now(UTC),
            policy=policy,
        )
        await services.sessions.put(session)
        return CreatedSession(**SessionView.of(session).model_dump(), token=token)

    @app.get("/api/v1/sessions/{session_id}", dependencies=api)
    async def get_session(session_id: str) -> SessionView:
        return SessionView.of(await load(session_id))

    @app.patch("/api/v1/sessions/{session_id}", dependencies=api)
    async def update_session(session_id: str, update: PolicyUpdate) -> SessionView:
        session = await load(session_id)
        policy = Policy.model_validate(
            session.policy.model_dump() | update.model_dump(exclude_none=True)
        )
        check(policy)
        session = with_policy(session, policy)
        await services.sessions.put(session)
        return SessionView.of(session)

    @app.delete("/api/v1/sessions/{session_id}", status_code=204, dependencies=api)
    async def revoke_session(session_id: str) -> Response:
        if not await services.sessions.delete(session_id):
            raise HTTPException(404, "session not found")
        return Response(status_code=204)

    @app.get("/api/v1/sessions/{session_id}/audit", dependencies=api)
    async def session_audit(session_id: str) -> list[AuditEvent]:
        events = await services.audit.events(session_id)
        if not events and await services.sessions.get(session_id) is None:
            raise HTTPException(404, "session not found")
        return events

    return app
