#!/usr/bin/env python3
"""Golden-sample REPLAYER: re-run recorded prompts and diff against baseline.

This is the dynamic ruler for the agentscope kernel migration. After switching
the kernel (or any risky change), run this against the dev backend; any HARD
failure is a real behavioral regression that the static import-ratchet cannot
see (dropped tool call, stream that never completes, new error).

USAGE (from repo root, HOST venv, against the dev backend):
    # replay every recorded sample
    .venv-lock/bin/python server/tests/golden/replay.py

    # replay one sample
    .venv-lock/bin/python server/tests/golden/replay.py --only qna_basic

    # save the replay streams for manual inspection
    .venv-lock/bin/python server/tests/golden/replay.py --save-replay

The bearer token is read from --token, else $COAPIS_TOKEN, else
/tmp/coapis_golden_token.txt (see record.py docstring).

EXIT CODES: 0 = all samples pass; 1 = at least one hard failure; 2 = setup error.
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
REPLAY_DIR = GOLDEN_DIR / "replays"
TOKEN_FILE = "/tmp/coapis_golden_token.txt"
DEFAULT_BACKEND = "http://127.0.0.1:4308"

sys.path.insert(0, str(GOLDEN_DIR))
from core import diff, fingerprint  # noqa: E402
from record import _build_body, _resolve_token  # noqa: E402


def load_samples():
    if not SAMPLES_DIR.exists():
        return []
    return sorted(SAMPLES_DIR.glob("*.json"))


def replay_one(prompt, backend, token, read_timeout):
    """Re-run a prompt and return (events, meta). Mirrors record.record()."""
    session_id = f"golden-replay-{uuid.uuid4().hex[:12]}"
    headers = {"Authorization": f"Bearer {token}"}
    body = _build_body(prompt, session_id, "user:admin")
    events, done, http_status = [], False, None
    t0 = time.time()
    timeout = httpx.Timeout(connect=10.0, read=read_timeout, write=10.0, pool=10.0)
    with httpx.Client(timeout=timeout) as client:
        with client.stream(
            "POST", f"{backend}/api/console/chat", headers=headers, json=body
        ) as resp:
            http_status = resp.status_code
            resp.raise_for_status()
            for line in resp.iter_lines():
                if not line or not line.startswith("data:"):
                    continue
                data = line[len("data:"):].strip()
                if data == "[DONE]":
                    done = True
                    break
                try:
                    events.append(json.loads(data))
                except json.JSONDecodeError:
                    events.append({"_unparsed": data})
    return events, {"session_id": session_id, "http_status": http_status,
                    "done": done, "elapsed": round(time.time() - t0, 2)}


def main():
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--backend", default=DEFAULT_BACKEND)
    ap.add_argument("--token", default=None)
    ap.add_argument("--only", default=None, help="replay a single sample by name")
    ap.add_argument("--read-timeout", type=float, default=300.0)
    ap.add_argument("--save-replay", action="store_true",
                    help="also write the replayed event streams to golden/replays/")
    args = ap.parse_args()

    token = _resolve_token(args.token)
    samples = load_samples()
    if args.only:
        samples = [s for s in samples if s.stem == args.only]
        if not samples:
            print(f"ERROR: no sample named '{args.only}'", file=sys.stderr)
            sys.exit(2)
    if not samples:
        print("ERROR: no samples found. Record some first (record.py).",
              file=sys.stderr)
        sys.exit(2)

    all_passed = True
    print(f"Replaying {len(samples)} sample(s) against {args.backend}\n")
    for path in samples:
        base = json.loads(path.read_text(encoding="utf-8"))
        base_fp = fingerprint(base["events"])
        prompt = base.get("prompt", "")
        try:
            events, meta = replay_one(prompt, args.backend, token, args.read_timeout)
        except Exception as exc:  # noqa: BLE001
            print(f"[FAIL] {path.stem}: replay raised {exc!r}")
            all_passed = False
            continue

        replay_fp = fingerprint(events)
        result = diff(base_fp, replay_fp)

        if args.save_replay:
            REPLAY_DIR.mkdir(parents=True, exist_ok=True)
            (REPLAY_DIR / f"{path.stem}.json").write_text(
                json.dumps({"events": events, "meta": meta}, ensure_ascii=False,
                           indent=2), encoding="utf-8")

        status = "PASS" if result["passed"] else "FAIL"
        print(f"[{status}] {path.stem}: {meta['elapsed']}s | "
              f"text_sim={result['text_similarity']} | "
              f"tools={replay_fp['tool_calls'] or '-'} | completed={replay_fp['completed']}")
        for h in result["hard_failures"]:
            print(f"        HARD: {h}")
        for s in result["soft_notes"]:
            print(f"        soft: {s}")
        if not result["passed"]:
            all_passed = False

    print("\n" + ("ALL SAMPLES PASS ✅" if all_passed else "REGRESSIONS DETECTED ❌"))
    sys.exit(0 if all_passed else 1)


if __name__ == "__main__":
    main()