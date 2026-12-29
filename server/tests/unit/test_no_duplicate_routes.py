# -*- coding: utf-8 -*-
"""Global ratchet: no (path, method) may be registered twice in the API tree.

2026-12-27 incident: five live duplicate route pairs were measured on dev
(``GET/PUT /api/config/security/file-guard``, ``GET /api/monitor/memory``,
``POST /api/config/reload``, ``GET /api/version``).  FastAPI matches the
first registration, so each shadowed handler was dead weight -- and the
file-guard pair was worse than dead weight: the winning handler read an
orphan JSON store while the guard engine read the YAML single source,
making the console panel a no-op control.

The guard-scoped uniqueness test (test_tool_guard_route_uniqueness.py)
existed but passed vacuously: lazy ``_IncludedRouter`` wrappers are
invisible to ``app.routes``, so its walk saw zero routes.  This test walks
the full tree and asserts the walk itself is non-empty, so a traversal
regression fails loudly instead of passing silently.
"""
from __future__ import annotations

from collections import Counter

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


def test_route_walk_is_not_empty():
    """Anti-vacuum guard: if the traversal itself breaks, fail loudly."""
    from coapis.app.routers import router as api_router

    app = FastAPI()
    app.include_router(api_router, prefix="/api")
    rows = _walk(app.routes)
    # The mounted API tree carries hundreds of endpoints; a near-empty walk
    # means the lazy-wrapper structure changed and this ratchet is blind.
    assert len(rows) > 100, f"route walk saw only {len(rows)} endpoints -- traversal is broken"


def test_no_duplicate_routes_in_mounted_tree():
    from coapis.app.routers import router as api_router

    app = FastAPI()
    app.include_router(api_router, prefix="/api")
    rows = _walk(app.routes)
    counts = Counter((path, method) for path, method, _ in rows)
    dups = {k: v for k, v in counts.items() if v > 1}
    if dups:
        detail = []
        for path, method in sorted(dups):
            owners = [n for p, m, n in rows if p == path and m == method]
            detail.append(f"{method} {path} x{dups[(path, method)]}: {owners}")
        raise AssertionError(
            "duplicate route registrations (first wins, rest are dead):\n"
            + "\n".join(detail)
        )