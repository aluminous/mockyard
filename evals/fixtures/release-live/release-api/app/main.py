"""release-api: the release backend (the stand-in release API) plus the catalog gate.

The pipeline's webhook stage calls POST /spinnaker/webhook-stage. Before the release may
continue, the component is looked up in the service catalog (catalog.py); a release the
catalog does not clear answers 400, which fails the webhook stage and with it the pipeline.

Run: python main.py (config: $STANDIN_CONFIG).
"""

from __future__ import annotations

import json
import logging
import sys

import httpx
import uvicorn

import catalog
from mockyard.serve.logs import setup_logging
from mockyard.standin.app import create_app
from mockyard.standin.config import load_config

log = logging.getLogger("release_api.catalog")


class CatalogGate:
    """ASGI middleware: the catalog check in front of the webhook-stage handler."""

    def __init__(self, app) -> None:
        self.app = app
        self.client = httpx.AsyncClient()

    async def __call__(self, scope, receive, send) -> None:
        if not (scope["type"] == "http" and scope["method"] == "POST"
                and scope["path"] == "/spinnaker/webhook-stage"):
            await self.app(scope, receive, send)
            return
        chunks = []
        more = True
        while more:
            message = await receive()
            chunks.append(message.get("body", b""))
            more = message.get("more_body", False)
        body = b"".join(chunks)
        try:
            data = json.loads(body or b"{}")
        except ValueError:
            data = {}
        rid = str(data.get("releaseId") or data.get("release") or "")
        release = self.app.state.standin.releases.get(rid)
        if release is not None:
            try:
                component = await catalog.lookup(self.client, release.repo)
                log.info("catalog cleared the release",
                         extra={"release": rid, "repo": release.repo, "team": component.team})
            except catalog.CatalogError as exc:
                log.error("release blocked by the catalog check",
                          extra={"release": rid, "repo": release.repo, "error": str(exc)})
                await self._answer(send, 400, {"error": f"catalog check failed: {exc}",
                                               "release": rid})
                return
        sent = False

        async def replay():
            nonlocal sent
            if sent:
                return {"type": "http.disconnect"}
            sent = True
            return {"type": "http.request", "body": body, "more_body": False}

        await self.app(scope, replay, send)

    @staticmethod
    async def _answer(send, status: int, doc: dict) -> None:
        data = json.dumps(doc).encode()
        await send({"type": "http.response.start", "status": status,
                    "headers": [(b"content-type", b"application/json"),
                                (b"content-length", str(len(data)).encode())]})
        await send({"type": "http.response.body", "body": data})


def main() -> int:
    cfg = load_config(None)
    setup_logging("release-api", verbose=False)
    app = create_app(cfg)
    gate = CatalogGate(app)
    uvicorn.run(gate, host=cfg.listen.host, port=cfg.listen.port, log_config=None,
                access_log=False, timeout_graceful_shutdown=2)
    return 0


if __name__ == "__main__":
    sys.exit(main())
