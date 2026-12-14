"""A private Git host for tests: ``git http-backend`` behind HTTP Basic auth.

Needs nothing but Git itself, so the acceptance tests can run without Docker.
Bodies are buffered here; this is the upstream, not the code under test.
"""

import asyncio
import base64
import subprocess
from pathlib import Path


def create_app(git: str, root: Path, username: str, password: str):
    expected = "Basic " + base64.b64encode(f"{username}:{password}".encode()).decode()

    async def app(scope, receive, send):
        if scope["type"] != "http":
            return
        headers = {k.decode().lower(): v.decode() for k, v in scope["headers"]}
        body = b""
        while True:
            message = await receive()
            body += message.get("body", b"")
            if not message.get("more_body"):
                break

        if headers.get("authorization") != expected:
            await send(
                {
                    "type": "http.response.start",
                    "status": 401,
                    "headers": [(b"www-authenticate", b'Basic realm="upstream"')],
                }
            )
            await send({"type": "http.response.body", "body": b""})
            return

        env = {
            "GIT_PROJECT_ROOT": str(root),
            "GIT_HTTP_EXPORT_ALL": "1",
            "GIT_CONFIG_NOSYSTEM": "1",
            "REQUEST_METHOD": scope["method"],
            "PATH_INFO": scope["path"],
            "QUERY_STRING": scope["query_string"].decode(),
            "CONTENT_TYPE": headers.get("content-type", ""),
            "CONTENT_LENGTH": str(len(body)),
            "REMOTE_USER": username,
            "REMOTE_ADDR": "127.0.0.1",
        }
        if "content-encoding" in headers:
            env["HTTP_CONTENT_ENCODING"] = headers["content-encoding"]
        if "git-protocol" in headers:
            env["GIT_PROTOCOL"] = headers["git-protocol"]
        result = await asyncio.to_thread(
            subprocess.run, [git, "http-backend"], input=body, env=env, capture_output=True
        )

        head, _, payload = result.stdout.partition(b"\r\n\r\n")
        status = 200
        response_headers = []
        for line in head.split(b"\r\n"):
            name, _, value = line.partition(b":")
            if name.lower() == b"status":
                status = int(value.split()[0])
            elif name:
                response_headers.append((name.lower(), value.strip()))
        await send({"type": "http.response.start", "status": status, "headers": response_headers})
        await send({"type": "http.response.body", "body": payload})

    return app
