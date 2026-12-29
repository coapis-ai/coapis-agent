#!/usr/bin/env python3
"""Golden-sample recorder for the CoApis agentscope kernel migration.

WHY (the missing "ruler"):
    The agentscope migration (vendored v1 ReActAgent -> 2.x native kernel) is
    high-risk. The static allowlist ratchet (test_as2_v1_surface_ratchet.py)
    tracks *import* progress, but it cannot catch *behavioral* regressions: a
    migrated kernel can pass every import check yet still drop a tool call,
    reorder events, or lose the final answer. This recorder builds the missing
    dynamic safety net -- record the current kernel's full SSE event stream for
    a set of representative prompts; after the switch, replay and diff.

WHAT IT RECORDS:
    - every SSE `data:` payload for one prompt (parsed JSON, in order)
    - a structural signature (event-type counts, tool calls, completion flag)
      that is robust to LLM non-determinism
    - metadata for reproducibility (prompt, agent_id, backend, timestamp)

USAGE (from repo root, HOST venv -- the recorder runs on the host against the
dev backend, NOT inside the container):
    .venv-lock/bin/python server/tests/golden/record.py \
        --name qna_basic --prompt "1+1 等于几？"

    The bearer token is read from --token, else $COAPIS_TOKEN, else
    /tmp/coapis_golden_token.txt. Generate one with:
        docker exec coapis-server-dev python -c \
          "from coapis.app.auth import create_token; print(create_token('admin',3600))" \
          > /tmp/coapis_golden_token.txt

OUTPUT:
    server/tests/golden/samples/<name>.json
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import time
import uuid
from pathlib import Path

import httpx

GOLDEN_DIR = Path(__file__).resolve().parent
SAMPLES_DIR = GOLDEN_DIR / "samples"
TOKEN_FILE = "/tmp/coapis_golden_token.txt"
DEFAULT_BACKEND = "http://127.0.0.1:4308"
DEFAULT_AGENT = "user:admin"


def _resolve_token(cli_token):
    tok = cli_token or os.environ.get("COAPIS_TOKEN")
    if tok:
        return tok.strip()
    if Path(TOKEN_FILE).exists():
        return Path(TOKEN_FILE).read_text(encoding="utf-8").strip()
    sys.exit(
        "ERROR: no bearer token. Pass --token, set $COAPIS_TOKEN, or write one "
        f"to {TOKEN_FILE} (see module docstring for the docker exec one-liner)."
    )


def _build_body(prompt, session_id, agent_id):
    # Shape matches _extract_native_payload() in routers/console.py.
    return {
        "input": [{"role": "user", "content": [{"type": "text", "text": prompt}]}],
        "session_id": session_id,
        "channel": "console",
        "stream": True,
        "biz_params": {"agent_id": agent_id},
    }


def _blocks_of(msg):
    """Return the content-block list of a message/event dict (never None)."""
    c = msg.get("content")
    return c if isinstance(c, list) else []


def _signature(events):
    """Structural summary robust to LLM non-determinism (for quick diffing)."""
    sig = {
        "event_type_counts": {},
        "tool_calls": [],
        "tool_outputs": [],
        "completed": False,
        "error": None,
    }

    # Counts + tool names, using the *event* type to disambiguate call vs
    # output (the data block itself does not say which it is).
    for ev in events:
        if not isinstance(ev, dict):
            continue
        obj = str(ev.get("object") or ev.get("type") or "unknown")
        etype = str(ev.get("type") or "")
        sig["event_type_counts"][obj] = sig["event_type_counts"].get(obj, 0) + 1

        if obj == "message" and etype == "plugin_call":
            for blk in _blocks_of(ev):
                if isinstance(blk, dict) and blk.get("type") == "data":
                    name = (blk.get("data") or {}).get("name")
                    if name:
                        sig["tool_calls"].append(str(name))
        if obj == "message" and etype == "plugin_call_output":
            for blk in _blocks_of(ev):
                if isinstance(blk, dict) and blk.get("type") == "data":
                    name = (blk.get("data") or {}).get("name")
                    if name:
                        sig["tool_outputs"].append(str(name))

        status = str(ev.get("status") or "")
        if obj == "response" and status.lower() == "completed":
            sig["completed"] = True
        if ev.get("error"):
            sig["error"] = str(ev["error"])
    return sig


def record(prompt, backend, token, agent_id, read_timeout):
    session_id = f"golden-{uuid.uuid4().hex[:12]}"
    headers = {"Authorization": f"Bearer {token}"}
    body = _build_body(prompt, session_id, agent_id)

    events = []
    done_received = False
    http_status = None
    t0 = time.time()
    timeout = httpx.Timeout(connect=10.0, read=read_timeout, write=10.0, pool=10.0)

    with httpx.Client(timeout=timeout) as client:
        with client.stream(
            "POST", f"{backend}/api/console/chat", headers=headers, json=body
        ) as resp:
            http_status = resp.status_code
            resp.raise_for_status()
            for line in resp.iter_lines():
                if not line:
                    continue
                if not line.startswith("data:"):
                    continue
                data = line[len("data:"):].strip()
                if data == "[DONE]":
                    done_received = True
                    break
                try:
                    events.append(json.loads(data))
                except json.JSONDecodeError:
                    events.append({"_unparsed": data})

    elapsed = time.time() - t0
    return {
        "prompt": prompt,
        "agent_id": agent_id,
        "backend": backend,
        "session_id": session_id,
        "http_status": http_status,
        "recorded_at": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
        "elapsed_seconds": round(elapsed, 2),
        "done_received": done_received,
        "event_count": len(events),
        "signature": _signature(events),
        "events": events,
    }


def main():
    ap = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    ap.add_argument("--name", required=True, help="sample name (filename stem)")
    ap.add_argument("--prompt", required=True, help="user prompt to record")
    ap.add_argument("--backend", default=DEFAULT_BACKEND)
    ap.add_argument("--agent-id", default=DEFAULT_AGENT)
    ap.add_argument("--token", default=None)
    ap.add_argument("--read-timeout", type=float, default=300.0)
    args = ap.parse_args()

    token = _resolve_token(args.token)
    SAMPLES_DIR.mkdir(parents=True, exist_ok=True)
    sample = record(args.prompt, args.backend, token, args.agent_id, args.read_timeout)
    out = SAMPLES_DIR / f"{args.name}.json"
    out.write_text(json.dumps(sample, ensure_ascii=False, indent=2), encoding="utf-8")

    sig = sample["signature"]
    print(
        f"[OK] '{args.name}': {sample['event_count']} events | "
        f"done={sample['done_received']} completed={sig['completed']} | "
        f"tools={sig['tool_calls'] or '-'} | err={sig['error'] or '-'} | "
        f"{sample['elapsed_seconds']}s"
    )
    print(f"     -> {out}")
    if not sample["done_received"] and not sig["completed"]:
        print(
            "WARNING: no [DONE] and no completed response -- sample may be "
            "truncated or the run errored. Inspect before treating as baseline.",
            file=sys.stderr,
        )


if __name__ == "__main__":
    main()