# Copyright 2026 Dao Sy Duy Minh
# Licensed under the Apache License, Version 2.0 (see LICENSE).
"""Dev-only model proxy: serves PLE model names from the Kaggle model proxy (not part of the entry's runtime).

Plays the role of `kit/model_proxy` for `eval/run.py` (MODEL_PROXY_URL / MODEL_PROXY_KEY). Refreshes the
one-hour Kaggle proxy key, rotates identities on quota errors and logs usage and cost per call.

Environment: RELAY_KEY (the MODEL_PROXY_KEY clients send), KAGGLE_TOKENS (comma-separated Kaggle API tokens).
"""

import argparse
import hmac
import http.server
import json
import os
import re
import socketserver
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.request

ALIASES = {
    "gpt-oss-120b": "openai/gpt-oss-120b",
    "gemini-3-flash": "google/gemini-3-flash-preview",
    "gemini-3.5-flash-lite": "google/gemini-3.5-flash-lite",
    "claude-sonnet-5": "anthropic/claude-sonnet-5@default",
    "qwen3-next-80b": "qwen/qwen3-next-80b-a3b-instruct",
}
QUOTA_CODES = (402, 403, 429)
LOCK = threading.Lock()
STATE = {"i": 0, "creds": {}}
USAGE = os.environ.get("RELAY_USAGE_LOG", "relay_usage.jsonl")


def fetch_creds(token: str) -> tuple[str, str]:
    with tempfile.TemporaryDirectory() as d:
        env_file = os.path.join(d, "proxy.env")
        env = {k: v for k, v in os.environ.items() if not k.startswith("KAGGLE_")}
        env.update(KAGGLE_API_TOKEN=token, KAGGLE_CONFIG_DIR=d)
        r = subprocess.run(["kaggle", "b", "auth", "-y", "--env-file", env_file], env=env,
                           capture_output=True, text=True)
        if r.returncode != 0:
            msg = re.sub(r"KGAT_\w+", "KGAT_***", (r.stderr or r.stdout).strip())[-400:]
            raise RuntimeError(f"kaggle b auth exit {r.returncode}: {msg}")
        vals = dict(line.strip().split("=", 1) for line in open(env_file) if "=" in line and not line.startswith("#"))
    clean = {k: v.strip().strip('"').strip("'") for k, v in vals.items()}
    return clean["MODEL_PROXY_URL"].rstrip("/") + "/openapi", clean["MODEL_PROXY_API_KEY"]


def creds(i: int, tokens: list[str], refresh: bool = False) -> tuple[str, str]:
    with LOCK:
        c = STATE["creds"].get(i)
        if refresh or c is None or time.time() - c[2] > 50 * 60:
            url, key = fetch_creds(tokens[i])
            c = (url, key, time.time())
            STATE["creds"][i] = c
        return c[0], c[1]


def last_usage(tail: bytes):
    text = tail.decode("utf-8", "replace")
    for line in reversed(text.splitlines()):
        line = line.strip()
        if line.startswith("data:"):
            line = line[5:].strip()
        if '"usage"' in line:
            try:
                return json.loads(line).get("usage")
            except json.JSONDecodeError:
                continue
    return None


class Handler(http.server.BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    tokens: list[str] = []

    def log_message(self, fmt, *args):
        pass

    def authorized(self) -> bool:
        got = self.headers.get("Authorization", "").removeprefix("Bearer ").strip()
        return hmac.compare_digest(got, os.environ["RELAY_KEY"])

    def do_GET(self):
        if not self.authorized():
            return self.fail(401, "bad key")
        names = list(ALIASES) + [n + "-judge" for n in ALIASES]
        body = json.dumps({"object": "list", "data": [{"id": n, "object": "model"} for n in names]}).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_POST(self):
        raw = self.rfile.read(int(self.headers.get("Content-Length", 0)))
        if not self.authorized():
            return self.fail(401, "bad key")
        try:
            req = json.loads(raw)
        except json.JSONDecodeError:
            return self.fail(400, "bad json")
        asked = req.get("model", "")
        name = asked.removesuffix("-judge")
        req["model"] = ALIASES.get(name, name)
        if req["model"].startswith("anthropic/"):
            req.pop("temperature", None)
        if req.get("reasoning_effort") in ("max", "xhigh"):
            req["reasoning_effort"] = "high"
        path = self.path.split("/v1", 1)[-1] or "/chat/completions"
        want_stream = bool(req.get("stream"))
        if want_stream:
            req["stream"] = False
            req.pop("stream_options", None)
        n = len(self.tokens)
        for _ in range(n):
            i = STATE["i"] % n
            for refresh in (False, True):
                try:
                    url, key = creds(i, self.tokens, refresh)
                except Exception as e:  # noqa: BLE001
                    print(f"[relay] identity {i} auth failed: {e}", file=sys.stderr, flush=True)
                    break
                r = urllib.request.Request(url + path, data=json.dumps(req).encode(), method="POST",
                                           headers={"Authorization": "Bearer " + key,
                                                    "Content-Type": "application/json"})
                try:
                    resp = urllib.request.urlopen(r, timeout=1800)
                except urllib.error.HTTPError as e:
                    body = e.read()
                    if e.code == 401 and not refresh:
                        continue
                    if e.code in QUOTA_CODES:
                        print(f"[relay] identity {i} {e.code}: {body[:160]!r}", file=sys.stderr, flush=True)
                        break
                    return self.fail(e.code, body.decode("utf-8", "replace"))
                except Exception as e:  # noqa: BLE001
                    return self.fail(502, f"relay upstream error: {e}")
                if want_stream:
                    return self.synth_stream(resp, i, asked, req)
                return self.relay(resp, i, asked, req)
            with LOCK:
                STATE["i"] += 1
        return self.fail(429, "all relay identities are out of quota")

    def relay(self, resp, i, asked, req):
        self.send_response(resp.status)
        self.send_header("Content-Type", resp.headers.get("Content-Type", "application/json"))
        self.send_header("Transfer-Encoding", "chunked")
        self.end_headers()
        tail, buf = b"", b""

        def emit(data):
            if data:
                self.wfile.write(b"%x\r\n%s\r\n" % (len(data), data))
                self.wfile.flush()

        while True:
            chunk = resp.read1(65536)
            if not chunk:
                break
            tail = (tail + chunk)[-16384:]
            buf += chunk
            if b"\n" not in buf:
                continue
            done, buf = buf.rsplit(b"\n", 1)
            emit(done.replace(b'"delta":null', b'"delta":{}').replace(b'"delta": null', b'"delta": {}') + b"\n")
        emit(buf.replace(b'"delta":null', b'"delta":{}'))
        self.wfile.write(b"0\r\n\r\n")
        self.wfile.flush()
        with LOCK, open(USAGE, "a") as f:
            f.write(json.dumps({"t": time.time(), "identity": i, "asked": asked, "model": req["model"],
                                "usage": last_usage(tail)}) + "\n")

    def synth_stream(self, resp, i, asked, req):
        """The proxy's gpt-oss stream drops tool calls (every delta null), so the relay asks without streaming and
        replays the complete answer as an OpenAI SSE stream."""
        d = json.loads(resp.read())
        dump = os.environ.get("RELAY_DUMP")
        if dump:
            os.makedirs(dump, exist_ok=True)
            with LOCK:
                STATE["n"] = STATE.get("n", 0) + 1
                n = STATE["n"]
            if n <= 40:
                with open(os.path.join(dump, f"{n:03d}.json"), "w") as f:
                    json.dump({"request": req, "response": d}, f)
        choice = (d.get("choices") or [{}])[0]
        msg = choice.get("message") or {}
        base = {"id": d.get("id", "relay"), "object": "chat.completion.chunk", "created": d.get("created", int(time.time())),
                "model": d.get("model", req["model"])}
        chunks = []
        first = {"role": "assistant", "content": msg.get("content") or ""}
        for k in ("reasoning_content", "reasoning"):
            if msg.get(k):
                first[k] = msg[k]
        chunks.append({**base, "choices": [{"index": 0, "delta": first, "finish_reason": None}]})
        for n, tc in enumerate(msg.get("tool_calls") or []):
            fn = tc.get("function") or {}
            chunks.append({**base, "choices": [{"index": 0, "finish_reason": None, "delta": {"tool_calls": [
                {"index": n, "id": tc.get("id") or f"call_{n}", "type": "function",
                 "function": {"name": fn.get("name", ""), "arguments": fn.get("arguments") or "{}"}}]}}]})
        finish = choice.get("finish_reason") or ("tool_calls" if msg.get("tool_calls") else "stop")
        chunks.append({**base, "choices": [{"index": 0, "delta": {}, "finish_reason": finish}]})
        if d.get("usage"):
            chunks.append({**base, "choices": [], "usage": d["usage"]})
        body = "".join("data: " + json.dumps(c) + "\n\n" for c in chunks) + "data: [DONE]\n\n"
        raw = body.encode()
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)
        self.wfile.flush()
        with LOCK, open(USAGE, "a") as f:
            f.write(json.dumps({"t": time.time(), "identity": i, "asked": asked, "model": req["model"],
                                "usage": d.get("usage"), "tool_calls": len(msg.get("tool_calls") or []),
                                "finish": finish}) + "\n")

    def fail(self, code, msg):
        body = json.dumps({"error": {"message": msg, "type": "relay_error", "code": code}}).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


class Server(socketserver.ThreadingMixIn, http.server.HTTPServer):
    daemon_threads = True


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--port", type=int, default=4000)
    ap.add_argument("--host", default="0.0.0.0")
    ap.add_argument("--check", action="store_true", help="authenticate every identity once and exit")
    a = ap.parse_args()
    Handler.tokens = [t.strip() for t in re.split(r"[,\s]+", os.environ["KAGGLE_TOKENS"]) if t.strip()]
    if a.check:
        ok = 0
        for i, t in enumerate(Handler.tokens):
            try:
                fetch_creds(t)
                ok += 1
                print(f"[relay] identity {i} auth ok", file=sys.stderr, flush=True)
            except Exception as e:  # noqa: BLE001
                print(f"[relay] identity {i} auth failed: {e}", file=sys.stderr, flush=True)
        sys.exit(0 if ok else 1)
    print(f"[relay] :{a.port} identities={len(Handler.tokens)}", file=sys.stderr, flush=True)
    Server((a.host, a.port), Handler).serve_forever()


if __name__ == "__main__":
    main()
