"""Serves the Live Worksheets pages on the short addresses (ws.ppi.school, ppis-ws.fly.dev).

  /                 -> Maker page          /make?id=..&key=..  -> teacher's edit link
  /review?key=..    -> review page         /<name>             -> student worksheet (name or id)
Files (logo, scripts) come from the GitHub Pages copy and are cached for a few minutes.
"""
from __future__ import annotations

import re
import time

import httpx
from starlette.middleware.base import BaseHTTPMiddleware
from starlette.requests import Request
from starlette.responses import Response

from app.routes.live_worksheet import PAGES, SHORT_HOSTS

PAGE_FOR = {"": "worksheet-maker.html", "make": "worksheet-maker.html", "review": "worksheet-review.html"}
FILE = re.compile(r"^[a-z0-9][a-z0-9_-]*(?:/[a-z0-9][a-z0-9_.-]*)*\.[a-z0-9]+$")
NAME = re.compile(r"^[a-z0-9][a-z0-9-]{0,79}$")
TTL = 300
_cache: dict[str, tuple[float, int, bytes, str]] = {}


async def fetch_page(path: str) -> tuple[int, bytes, str]:
    hit = _cache.get(path)
    if hit and time.time() - hit[0] < TTL:
        return hit[1:]
    try:
        async with httpx.AsyncClient(timeout=15, follow_redirects=True) as c:
            r = await c.get(PAGES + path)
        got = (r.status_code, r.content, r.headers.get("content-type", "application/octet-stream"))
    except httpx.HTTPError:
        if hit:
            return hit[1:]
        return 502, b"The school server could not load this page. Please try again.", "text/plain"
    if got[0] == 200 or not hit:
        _cache[path] = (time.time(), *got)
    return got if got[0] == 200 or not hit else hit[1:]


def page_for(path: str) -> str | None:
    path = path.strip("/").lower()
    if path in PAGE_FOR:
        return PAGE_FOR[path]
    if ".." not in path and FILE.match(path):
        return path
    if NAME.match(path):
        return "worksheet.html"
    return None


class ShortHostMiddleware(BaseHTTPMiddleware):
    async def dispatch(self, request: Request, call_next):
        # the ppis-ws.fly.dev proxy passes the address the visitor typed in X-LW-Host
        host = (request.headers.get("x-lw-host") or request.headers.get("host", "")).split(":")[0].lower()
        if host not in SHORT_HOSTS or request.url.path.startswith("/api/"):
            return await call_next(request)
        if request.method not in ("GET", "HEAD"):
            return Response(status_code=405)
        file = page_for(request.url.path)
        if file is None:
            return Response("Page not found.", status_code=404, media_type="text/plain")
        code, body, ctype = await fetch_page(file)
        return Response(body, status_code=code, media_type=ctype.split(";")[0],
                        headers={"Cache-Control": "public, max-age=300"})
