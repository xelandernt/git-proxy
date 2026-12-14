"""Wire the pieces together and run the Git endpoint and the management API on separate ports."""

import asyncio

import uvicorn

from .audit import LoggingAuditSink
from .config import Settings
from .credentials import SecretsManagerCredentialStore
from .management import create_management_app
from .proxy import Services, create_git_app
from .sessions import InMemorySessionStore


def build_services(settings: Settings) -> Services:
    return Services(
        settings=settings,
        sessions=InMemorySessionStore(),
        credentials=SecretsManagerCredentialStore(
            region_name=settings.aws_region,
            cache_seconds=settings.credential_cache_seconds,
        ),
        audit=LoggingAuditSink(settings.audit_events_per_session),
    )


async def serve(settings: Settings) -> None:
    services = build_services(settings)
    servers = [
        uvicorn.Server(uvicorn.Config(app, host=host, port=port, log_config=None))
        for app, host, port in (
            (create_git_app(services), settings.git_host, settings.git_port),
            (
                create_management_app(services),
                settings.management_host,
                settings.management_port,
            ),
        )
    ]
    await asyncio.gather(*(server.serve() for server in servers))
