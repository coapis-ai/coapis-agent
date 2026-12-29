# -*- coding: utf-8 -*-
"""Route registration hygiene + restored-route contract (2026-12-27 round 2).

Three guards born from the contract-audit sweep:

1. Shadow ratchet: a literal route registered AFTER a param route that
   matches it is unreachable (FastAPI matches first registration).
   Measured offenders that day: ``PUT /workspace/agents/reorder`` behind
   ``PUT /workspace/agents/{agent_id}`` and ``GET /workspace/skills/pool``
   behind ``GET /workspace/skills/{skill_id}`` -- both fixed by moving the
   literal handlers earlier in their modules.

2. qrcode pair stays registered: moved from the disabled legacy config.py
   into config_router.py (console ChannelDrawer QR binding for
   DingTalk/WeCom/WeChat called them; the migration had dropped them).

3. signed-url stays registered: restored in external_auth.py after being
   silently dropped in 285bec1 while client/src/utils/externalNav.ts kept
   calling it (outbound identity assertion degraded to bare redirects).
"""
from __future__ import annotations

import re

from fastapi import FastAPI

_HTTP_METHODS = ("GET", "POST", "PATCH", "PUT", "DELETE")


def _walk(routes, prefix=""):
    """Flatten the router tree, resolving lazy ``_IncludedRouter`` wrappers."""
    out = []
    for r in routes:
        ctx = getattr(r, "include_context", None)
        orig = getattr(r, "original_router", None)
        sub = getattr(r, "routes", None)
        if ctx is not None and orig is not None:
            out.extend(_walk(orig.routes, prefix + (getattr(ctx, "prefix", "") or "")))
        elif orig is not None:
            out.extend(_walk(orig.routes, prefix))
        elif sub is not None:
            out.extend(_walk(sub, prefix + str(getattr(r, "path", "") or "")))
        elif getattr(r, "methods", None):
            for m in r.methods:
                if m in _HTTP_METHODS:
                    out.append((
                        prefix + str(getattr(r, "path", "") or ""),
                        m,
                        getattr(getattr(r, "endpoint", None), "__name__", "?"),
                    ))
    return out


def _live_rows():
    from coapis.app.routers import router as api_router

    app = FastAPI()
    app.include_router(api_router, prefix="/api")
    rows = _walk(app.routes)
    assert len(rows) > 100, f"route walk saw only {len(rows)} endpoints -- traversal is broken"
    return rows


def _segs(path):
    return [s for s in path.split("/") if s]


def _param_regex(param_path):
    """Starlette-style compile: ``{name}`` -> ``[^/]+``, literals escaped.

    Segment-suffixed params like ``{date}.md`` only match values ending in
    ``.md`` -- a naive "any {segment} matches anything" check produces false
    positives (measured 2026-12-27: /workspace/memory/{date}.md does NOT
    shadow /workspace/memory/content).
    """
    out = "^"
    i = 0
    n = len(param_path)
    while i < n:
        ch = param_path[i]
        if ch == "{":
            j = param_path.index("}", i)
            out += "[^/]+"
            i = j + 1
        else:
            out += re.escape(ch)
            i += 1
    return re.compile(out + "$")


def test_no_literal_route_shadowed_by_earlier_param_route():
    rows = _live_rows()
    offenders = []
    for idx, (path, method, name) in enumerate(rows):
        sp = _segs(path)
        if any("{" in s for s in sp):
            continue
        for path0, method0, name0 in rows[:idx]:
            if method0 != method or "{" not in path0:
                continue
            if len(_segs(path0)) != len(sp):
                continue
            if _param_regex(path0).match(path):
                offenders.append(
                    f"{method} {path} ({name}) unreachable behind earlier "
                    f"{method0} {path0} ({name0})"
                )
    if offenders:
        raise AssertionError(
            "literal routes shadowed by earlier param routes (dead handlers):\n"
            + "\n".join(offenders)
        )


def test_qrcode_routes_registered():
    rows = {(p, m) for p, m, _ in _live_rows()}
    assert ("/api/config/channels/{channel}/qrcode", "GET") in rows, (
        "qrcode route missing -- console ChannelDrawer QR binding would 404"
    )
    assert ("/api/config/channels/{channel}/qrcode/status", "GET") in rows, (
        "qrcode status route missing -- QR polling would 404"
    )


def test_signed_url_route_registered():
    rows = {(p, m) for p, m, _ in _live_rows()}
    assert ("/api/auth/external/signed-url", "GET") in rows, (
        "signed-url route missing -- externalNav.ts outbound jumps would "
        "silently degrade to bare URLs without caid/cas"
    )