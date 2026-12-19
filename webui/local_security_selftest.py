"""Offline tests for the loopback browser boundary; no CAD or MCP needed."""
import asyncio

import httpx
from starlette.responses import JSONResponse
from local_security import LocalRequestGuard


async def test():
    seen = []

    async def target(scope, receive, send):
        seen.append(scope["method"])
        await JSONResponse({"ok": True})(scope, receive, send)

    cases = [
        ("POST", {}, 200),  # trusted native batch client
        ("POST", {"origin": "http://127.0.0.1:8756", "sec-fetch-site": "same-origin"}, 200),
        ("GET", {"host": "localhost:8756"}, 200),
        ("POST", {"origin": "https://evil.example"}, 403),
        ("DELETE", {"origin": "null"}, 403),
        ("GET", {"host": "evil.example:8756"}, 400),
        ("GET", {"sec-fetch-site": "cross-site"}, 403),
        ("POST", {"sec-fetch-site": "same-site"}, 403),
        ("POST", {"origin": "http://127.0.0.1:9999"}, 403),
        ("GET", {"host": "localhost.evil.example"}, 400),
    ]
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=LocalRequestGuard(target)),
                                 base_url="http://127.0.0.1:8756") as client:
        for method, headers, expected in cases:
            before = len(seen)
            response = await client.request(method, "/api/test", headers=headers)
            assert response.status_code == expected, (headers, response.status_code)
            assert len(seen) - before == int(expected == 200), headers
    print(f"{len(cases)} ok, 0 failed")


if __name__ == "__main__":
    asyncio.run(test())
