"""Run the Git endpoint and the management API on separate ports."""

import asyncio

import uvicorn

from .management import create_management_app
from .proxy import Services, create_git_app


async def serve(services: Services) -> None:
    """Serve both apps until stopped.

    ``Services(settings)`` keeps repositories and tokens in memory. Pass your
    own stores to it to keep them somewhere else.
    """
    settings = services.settings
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
