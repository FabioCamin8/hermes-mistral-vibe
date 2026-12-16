"""Throughput benchmark: time to first token, tokens/s and turn latency for short to long replies.

BILLABLE: every run sends prompts to the model on your Vibe subscription. It refuses to run without
``--billable``, ``HMV_OK_BILLABLE=yes`` and a ``--label``. Prints one JSON line per run (no reply text),
then a Markdown table of medians.

Paths (``--mode``):
  api  Hermes gateway OpenAI-compatible API (the plugin's real path). One conversation per size, its
       history resent each turn as a client would. Needs HMV_BENCH_API_KEY; HMV_BENCH_URL defaults to
       http://127.0.0.1:8642/v1/chat/completions (a profile path such as /p/<profile>/v1/... also works).
  acp  vibe-acp directly through vibe_core (one persistent session per size): model-side numbers.
  cli  ``vibe -p`` headless, a new process per run (Vibe's own one-shot path).
acp and cli need VIBE_HOME (the signed-in Vibe home to use).

usage: bench_tps.py --billable --label L --mode api|acp|cli [--runs 3] [--sizes 50,500,2000]
"""

from __future__ import annotations

import argparse
import json
import os
import statistics
import subprocess
import sys
import tempfile
import time
import urllib.request
from pathlib import Path

MODEL = "deepseek-v4-1-flash-1017"
AGAIN = "Again, a different text."


def prompt_for(tokens: int) -> str:
    words = max(10, round(tokens * 0.75))
    return (f"Write about {words} words of plain prose about the history of the bicycle. "
            "No title, no headings, no lists, no preamble.")


def run_api(size: int, runs: int) -> list[dict]:
    url = os.environ.get("HMV_BENCH_URL", "http://127.0.0.1:8642/v1/chat/completions")
    key = os.environ["HMV_BENCH_API_KEY"]
    history: list[dict] = []
    out = []
    for i in range(runs):
        history.append({"role": "user", "content": prompt_for(size) if i == 0 else AGAIN})
        body = json.dumps({"model": MODEL, "provider": "mistral-vibe", "messages": history, "stream": True,
                           "stream_options": {"include_usage": True}}).encode()
        req = urllib.request.Request(url, body, {"Content-Type": "application/json",
                                                 "Authorization": f"Bearer {key}"})
        began = time.monotonic()
        first, text, usage = None, [], None
        with urllib.request.urlopen(req, timeout=600) as resp:
            for raw in resp:
                line = raw.decode().strip()
                if not line.startswith("data:") or line == "data: [DONE]":
                    continue
                chunk = json.loads(line[5:])
                usage = chunk.get("usage") or usage
                for choice in chunk.get("choices") or []:
                    piece = (choice.get("delta") or {}).get("content")
                    if piece:
                        first = first if first is not None else time.monotonic() - began
                        text.append(piece)
        wall = time.monotonic() - began
        reply = "".join(text)
        history.append({"role": "assistant", "content": reply})
        tokens = (usage or {}).get("completion_tokens")
        out.append({"ttft_s": first, "wall_s": wall, "out_tokens": tokens, "reply_chars": len(reply),
                    "model_tps": None, "turn": i + 1})
    return out


def run_acp(size: int, runs: int) -> list[dict]:
    sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "hermes_plugin" / "mistral_vibe_min"))
    from vibe_core import session_pool as sp

    spec = sp.SessionSpec(vibe_home=Path(os.environ["VIBE_HOME"]), model=MODEL, timeout=600)
    session = sp.PersistentSession(spec)
    client = session.transport.client
    real_prompt = session.transport.prompt
    seen: list[tuple[str, float]] = []

    def capture(*args, **kwargs):  # snapshot update kinds and times before prompt() clears them
        result = real_prompt(*args, **kwargs)
        seen.extend((((n.get("params") or {}).get("update") or {}).get("sessionUpdate"), t)
                    for n, t in zip(client.notifications, client.notification_times, strict=False))
        return result

    session.transport.prompt = capture
    out = []
    try:
        for i in range(runs):
            seen.clear()
            began = time.monotonic()
            reply = session.prompt(prompt_for(size) if i == 0 else AGAIN, timeout=600)
            chunks = [t for kind, t in seen if kind in ("agent_message_chunk", "agent_thought_chunk")]
            tokens = reply.usage.get("outputTokens")
            span = chunks[-1] - chunks[0] if len(chunks) > 1 else None
            out.append({"ttft_s": reply.ttft_s, "wall_s": time.monotonic() - began, "out_tokens": tokens,
                        "reply_chars": len(reply.text),
                        "model_tps": tokens / span if tokens and span else None, "turn": i + 1})
    finally:
        session.close()
    return out


def run_cli(size: int, runs: int) -> list[dict]:
    out = []
    for i in range(runs):
        with tempfile.TemporaryDirectory() as tmp:
            began = time.monotonic()
            first = None
            cmd = ["vibe", "-p", prompt_for(size), "--model", MODEL,
                   "--output", "streaming", "--output-dir", tmp]
            proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                                    text=True, cwd=tmp)
            chars = 0
            for line in proc.stdout:
                try:
                    entry = json.loads(line)
                except ValueError:
                    continue
                if entry.get("role") == "assistant" and entry.get("content"):
                    first = first if first is not None else time.monotonic() - began
                    chars = len(str(entry["content"]))
            proc.wait()
            wall = time.monotonic() - began
            usage = json.loads((Path(tmp) / "export.json").read_text()).get("usage") or {}
        out.append({"ttft_s": first, "wall_s": wall, "out_tokens": usage.get("output_tokens"),
                    "reply_chars": chars, "model_tps": None, "turn": i + 1})
    return out


def median(values: list) -> float | None:
    values = [v for v in values if isinstance(v, (int, float))]
    return statistics.median(values) if values else None


def fmt(value: float | None, digits: int = 1) -> str:
    return "–" if value is None else f"{value:.{digits}f}"


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--billable", action="store_true")
    ap.add_argument("--label", default="")
    ap.add_argument("--mode", choices=("api", "acp", "cli"), required=True)
    ap.add_argument("--runs", type=int, default=3)
    ap.add_argument("--sizes", default="50,500,2000")
    args = ap.parse_args()
    if not args.billable or os.environ.get("HMV_OK_BILLABLE") != "yes" or not args.label:
        print("refused: billable run needs --billable, HMV_OK_BILLABLE=yes and --label", file=sys.stderr)
        return 2
    runner = {"api": run_api, "acp": run_acp, "cli": run_cli}[args.mode]
    rows = []
    for size in (int(s) for s in args.sizes.split(",")):
        for result in runner(size, args.runs):
            wall, tokens = result["wall_s"], result["out_tokens"]
            result.update(mode=args.mode, label=args.label, target_tokens=size,
                          e2e_tps=tokens / wall if tokens and wall else None)
            print(json.dumps({k: round(v, 2) if isinstance(v, float) else v for k, v in result.items()}),
                  flush=True)
            rows.append(result)
    print("\n| path | target tokens | output tokens | first visible token s | turn s | e2e tok/s "
          "| model tok/s |\n|---|---|---|---|---|---|---|")
    for size in sorted({r["target_tokens"] for r in rows}):
        group = [r for r in rows if r["target_tokens"] == size]
        print(f"| {args.mode} | {size} | {fmt(median([r['out_tokens'] for r in group]), 0)} "
              f"| {fmt(median([r['ttft_s'] for r in group]), 2)} "
              f"| {fmt(median([r['wall_s'] for r in group]), 2)} "
              f"| {fmt(median([r['e2e_tps'] for r in group]))} "
              f"| {fmt(median([r['model_tps'] for r in group]))} |")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
