"""Loopback-only HTTP boundary for the local desktop application.

Not authentication or a Python sandbox. Native local clients are trusted;
reject foreign Host/Origin and cross-site browser requests before routing.
"""
import re

from starlette.responses import JSONResponse

_HOST = re.compile(r"(?:127\.0\.0\.1|localhost)(?::[0-9]{1,5})?", re.IGNORECASE)


class LocalRequestGuard:
    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            return await self.app(scope, receive, send)
        headers = {}
        for key, value in scope.get("headers", []):
            headers.setdefault(key.lower(), []).append(value.decode("latin-1"))
        hosts = headers.get(b"host", [])
        origins = headers.get(b"origin", [])
        sites = headers.get(b"sec-fetch-site", [])
        if len(hosts) != 1 or not _HOST.fullmatch(hosts[0]):
            response = JSONResponse({"error": "Invalid local Host"}, status_code=400)
        elif origins and (len(origins) != 1 or origins[0].lower() != "http://" + hosts[0].lower()):
            response = JSONResponse({"error": "Cross-origin request denied"}, status_code=403)
        elif any(site.lower() in ("cross-site", "same-site") for site in sites):
            response = JSONResponse({"error": "Cross-origin browser request denied"}, status_code=403)
        else:
            return await self.app(scope, receive, send)
        await response(scope, receive, send)
