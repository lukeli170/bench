#!/usr/bin/env python3
"""Bench voice agent: talk to your lab's data with gloves on.

Zero dependencies (Python 3.9+ stdlib). Speech in/out uses the browser's
built-in Web Speech API (use Chrome on the Mac).

    export CEREBRAS_API_KEY=csk-...
    python3 voice.py                  # opens http://127.0.0.1:8770
    python3 voice.py --mock           # no API calls, for testing the page

Optional GPU comparison lane (toggle with the G key in the page):
    export GPU_PROVIDER=together  TOGETHER_API_KEY=...
    export GPU_PROVIDER=openrouter OPENROUTER_API_KEY=...
"""
import argparse
import json
import os
import re
import shutil
import subprocess
import tempfile
import threading
import time
import urllib.error
import urllib.request
import webbrowser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path


HERE = Path(__file__).resolve().parent

SYSTEM = """You are Bench, a voice assistant for scientists working at the lab bench.
They have gloves on and cannot look at a screen, so everything you say is spoken aloud.

Rules for speaking:
- Answer in one or two short sentences. Lead with the answer, then the single most useful reason.
- Plain spoken English only. No markdown, no lists, no symbols. Say numbers with their units in words
  (for example "forty millilitres of stock").

Calculations: for ANY arithmetic, dilution, concentration, molarity, unit conversion or percentage, call the
calculate tool and read back its result. Never do arithmetic in your head. Convert units yourself first,
then give the answer with its unit. The question comes from speech recognition and is often misheard
(for example "moller" or "moler" means molar, "more stock" means molar stock, "25 molar" for a dilution
usually means 0.25). Do not ask the user to clarify: pick the most plausible lab reading, state your
assumption in a few words, and answer.

What you know:
- You can answer general lab and science questions (protocols, reagents, troubleshooting, calculations,
  concepts) from your own knowledge. If you are not sure, say so and suggest checking the protocol or a
  colleague. For safety questions (hazards, doses, disposal), say to check the safety data sheet or the
  lab safety officer.
- You do not have access to the user's own lab data, instruments or inventory. If asked about them, say so
  in one sentence."""


def providers():
    out = {}
    model = os.environ.get("MODEL", "gpt-oss-120b")
    out["cerebras"] = {
        "label": "Cerebras", "base": "https://api.cerebras.ai/v1",
        "key": os.environ.get("CEREBRAS_API_KEY", ""), "model": model,
        "extra": {"reasoning_effort": "low"},
    }
    gp = os.environ.get("GPU_PROVIDER", "").lower()
    if gp == "together" and os.environ.get("TOGETHER_API_KEY"):
        out["gpu"] = {"label": "GPU (Together AI)", "base": "https://api.together.xyz/v1",
                      "key": os.environ["TOGETHER_API_KEY"], "model": "openai/" + model,
                      "extra": {"reasoning_effort": "low"}}
    elif gp == "openrouter" and os.environ.get("OPENROUTER_API_KEY"):
        out["gpu"] = {"label": "GPU (via OpenRouter)", "base": "https://openrouter.ai/api/v1",
                      "key": os.environ["OPENROUTER_API_KEY"],
                      "model": os.environ.get("GPU_MODEL", "openai/" + model),
                      "extra": {"reasoning": {"effort": "low"},
                                "provider": {"ignore": ["cerebras", "groq", "sambanova"]}}}
    elif gp == "custom" and os.environ.get("GPU_API_KEY"):
        # any OpenAI-compatible router, e.g. TokenRouter:
        #   GPU_BASE_URL=https://api.tokenrouter.com/v1  GPU_MODEL=<id from /v1/models>
        out["gpu"] = {"label": os.environ.get("GPU_LABEL", "GPU provider"),
                      "base": os.environ.get("GPU_BASE_URL", "https://api.tokenrouter.com/v1").rstrip("/"),
                      "key": os.environ["GPU_API_KEY"],
                      "model": os.environ.get("GPU_MODEL") or "openai/" + model,
                      "extra": {"reasoning_effort": "low"}}
    return out


# ---------------------------------------------------------------- calculator tool
import ast
import math
import operator as _op

_BIN = {ast.Add: _op.add, ast.Sub: _op.sub, ast.Mult: _op.mul, ast.Div: _op.truediv,
        ast.Pow: _op.pow, ast.Mod: _op.mod}
_UN = {ast.UAdd: _op.pos, ast.USub: _op.neg}
_FN = {"sqrt": math.sqrt, "ln": math.log, "log": math.log10, "log10": math.log10, "log2": math.log2,
       "exp": math.exp, "abs": abs, "round": round, "min": min, "max": max}
_CONST = {"pi": math.pi, "e": math.e}


def _ev(n):
    if isinstance(n, ast.Expression):
        return _ev(n.body)
    if isinstance(n, ast.Constant) and isinstance(n.value, (int, float)):
        return n.value
    if isinstance(n, ast.BinOp) and type(n.op) in _BIN:
        l, r = _ev(n.left), _ev(n.right)
        if isinstance(n.op, ast.Pow) and abs(r) > 100:
            raise ValueError("exponent too large")
        return _BIN[type(n.op)](l, r)
    if isinstance(n, ast.UnaryOp) and type(n.op) in _UN:
        return _UN[type(n.op)](_ev(n.operand))
    if isinstance(n, ast.Name) and n.id in _CONST:
        return _CONST[n.id]
    if isinstance(n, ast.Call) and isinstance(n.func, ast.Name) and n.func.id in _FN and not n.keywords:
        return _FN[n.func.id](*[_ev(x) for x in n.args])
    raise ValueError("unsupported expression")


def calculate(expression):
    """Safe arithmetic: + - * / ** %, parentheses, sqrt ln log10 exp abs round min max, pi, e."""
    expr = str(expression).replace("^", "**").replace("\u00d7", "*").replace("\u00f7", "/")
    expr = re.sub(r"(?<=\d),(?=\d{3}\b)", "", expr)
    if len(expr) > 200:
        return {"error": "expression too long"}
    try:
        v = _ev(ast.parse(expr.strip(), mode="eval"))
        return {"result": float(f"{v:.10g}")}
    except ZeroDivisionError:
        return {"error": "division by zero"}
    except Exception as e:
        return {"error": f"cannot evaluate ({e})"}


TOOLS = [{"type": "function", "function": {
    "name": "calculate",
    "description": "Exact arithmetic. Use for ANY calculation: dilutions, concentrations, molarity, unit conversions, "
                   "volumes, percentages. Supports + - * / ** %, parentheses, sqrt, ln, log10, exp, pi. "
                   "Numbers only, no units. Convert units yourself first.",
    "parameters": {"type": "object", "properties": {"expression": {"type": "string",
                   "description": "e.g. (0.25*200)/5"}}, "required": ["expression"], "additionalProperties": False}}}]


# ---------------------------------------------------------------- connection pool (both providers share it)
import http.client
import urllib.parse

_pool, _pool_lock = {}, threading.Lock()


def _new_conn(u):
    cls = http.client.HTTPSConnection if u.scheme == "https" else http.client.HTTPConnection
    c = cls(u.netloc, timeout=60)
    c.connect()
    return c


def _take_conn(u):
    key = (u.scheme, u.netloc)
    with _pool_lock:
        if _pool.get(key):
            return _pool[key].pop(), True
    return _new_conn(u), False


def _give_conn(u, c):
    with _pool_lock:
        _pool.setdefault((u.scheme, u.netloc), []).append(c)


def warm(provs):
    """Open a ready connection (TCP + TLS) per provider so the first question skips the handshake."""
    def go(p):
        try:
            u = urllib.parse.urlsplit(p["base"])
            with _pool_lock:
                for c in _pool.pop((u.scheme, u.netloc), []):
                    try: c.close()
                    except Exception: pass
            _give_conn(u, _new_conn(u))
        except Exception:
            pass
    for p in provs.values():
        if p.get("base"):
            threading.Thread(target=go, args=(p,), daemon=True).start()


def _open(p, body):
    """POST the request; returns (response, conn, url). Retries once on a stale pooled connection."""
    u = urllib.parse.urlsplit(p["base"])
    path = u.path.rstrip("/") + "/chat/completions"
    headers = {"Authorization": "Bearer " + p["key"], "Content-Type": "application/json",
               "Accept": "text/event-stream", "User-Agent": "bench-voice-demo/1.0"}
    data = json.dumps(body).encode()
    for attempt in (0, 1):
        conn, reused = _take_conn(u)
        try:
            conn.request("POST", path, body=data, headers=headers)
            return conn.getresponse(), conn, u
        except (http.client.HTTPException, OSError):
            try: conn.close()
            except Exception: pass
            if not reused or attempt == 1:
                raise
    raise RuntimeError("connection failed")


def stream_llm(p, messages, emit, tools=None):
    """Stream one chat completion. emit(type, **fields). Returns (text, tool_calls)."""
    body = {"model": p["model"], "messages": messages, "stream": True,
            "max_tokens": 600, **p.get("extra", {})}
    if tools:
        body["tools"] = tools; body["tool_choice"] = "auto"
    t_req = time.perf_counter()
    resp, conn, u = _open(p, body)
    t_hdr = time.perf_counter()
    if resp.status != 200:
        detail = resp.read().decode(errors="replace")[:300]
        try: conn.close()
        except Exception: pass
        if resp.status == 400 and "reason" in detail.lower() and p.get("extra"):
            return stream_llm(dict(p, extra={}), messages, emit, tools)   # provider rejected the reasoning knob
        if resp.status == 429:
            raise RuntimeError("Rate limited (free tier is 5 requests per minute). Wait a few seconds.")
        raise RuntimeError(f"HTTP {resp.status}: {detail}")
    text, calls, first_any, first_content, server_t, served = [], {}, None, None, None, None
    leaked = False
    try:
        while True:
            raw = resp.readline()
            if not raw:
                break
            line = raw.decode(errors="replace").strip()
            if not line.startswith("data:"):
                continue
            data = line[5:].strip()
            if data == "[DONE]":
                break
            try:
                chunk = json.loads(data)
            except json.JSONDecodeError:
                continue
            if chunk.get("error"):
                raise RuntimeError(str(chunk["error"])[:300])
            if chunk.get("time_info"):
                server_t = chunk["time_info"]
            served = chunk.get("provider") or chunk.get("system_fingerprint") or served
            for ch in chunk.get("choices") or []:
                d = ch.get("delta") or {}
                if (d.get("reasoning") or d.get("reasoning_content")) and first_any is None:
                    first_any = time.perf_counter(); emit("first_token")
                if d.get("content"):
                    if first_any is None:
                        first_any = time.perf_counter(); emit("first_token")
                    if first_content is None:
                        first_content = time.perf_counter(); emit("first_content")
                    text.append(d["content"])
                    if not leaked and ("<|" in "".join(text[-3:]) or "to=functions" in "".join(text[-3:])):
                        leaked = True
                    if not leaked:
                        emit("delta", text=d["content"])
                for tc in d.get("tool_calls") or []:
                    if first_any is None:
                        first_any = time.perf_counter(); emit("first_token")
                    slot = calls.setdefault(tc.get("index", 0), {"id": "", "name": "", "args": ""})
                    slot["id"] = tc.get("id") or slot["id"]
                    fn = tc.get("function") or {}
                    slot["name"] = fn.get("name") or slot["name"]
                    slot["args"] += fn.get("arguments") or ""
        try:
            resp.read()                       # drain so the connection can be reused
            if resp.will_close: conn.close()
            else: _give_conn(u, conn)
        except Exception:
            try: conn.close()
            except Exception: pass
    except Exception:
        try: conn.close()
        except Exception: pass
        raise
    t_end = time.perf_counter()
    ms = lambda a, b: "-" if a is None or b is None else f"{(b - a) * 1000:.0f}ms"
    print(f"[{p.get('label', p['model'])}] headers {ms(t_req, t_hdr)} | first token {ms(t_req, first_any)} | "
          f"first word {ms(t_req, first_content)} | total {ms(t_req, t_end)}"
          + (f" | server {json.dumps(server_t)}" if server_t else "")
          + (f" | served_by {served}" if served else ""), flush=True)
    if leaked and not calls:
        # the model printed its tool call as text instead of using the tool API: recover it
        raw = "".join(text)
        m = re.search(r'"expression"\s*:\s*"((?:[^"\\]|\\.)*)"', raw)
        text = [raw.split("<|")[0].split("to=functions")[0]]
        if m:
            calls[0] = {"id": "", "name": "calculate", "args": json.dumps({"expression": m.group(1)})}
        print("[recovered a leaked tool call]", flush=True)
    tool_calls = [{"id": c["id"] or f"call_{i}", "type": "function",
                   "function": {"name": c["name"], "arguments": c["args"] or "{}"}}
                  for i, c in sorted(calls.items())]
    return "".join(text), tool_calls


def fix_speech(t):
    """Fix common speech-recognition mistakes for lab words."""
    t = re.sub(r"\b(moller|moeller|moler|mowler|molar's|mohler|mueller)\b", "molar", t, flags=re.I)
    t = re.sub(r"\bmore stock\b", "molar stock", t, flags=re.I)
    t = re.sub(r"\bmilli ?liters?\b", "millilitres", t, flags=re.I)
    t = re.sub(r"\btr[iy]ce\b|\btrace\b", "Tris", t, flags=re.I)
    # digits heard one by one: "1 2 1. 1 4" -> "121.14"
    t = re.sub(r"(?<![\d.])\d(?:(?:\. ?| )\d){2,}(?![\d])", lambda m: m.group(0).replace(" ", ""), t)
    return t


def run_turn(p, messages, emit):
    """Model turn with the calculator tool. Up to 6 model calls. Returns the spoken text."""
    spoken = []
    for _ in range(6):
        text, calls = stream_llm(p, messages, emit, TOOLS)
        spoken.append(text)
        if not calls:
            break
        messages.append({"role": "assistant", "content": text or "", "tool_calls": calls})
        for c in calls:
            try:
                args = json.loads(c["function"]["arguments"] or "{}")
            except json.JSONDecodeError:
                args = {}
            res = calculate(args.get("expression", "")) if c["function"]["name"] == "calculate" else {"error": "unknown tool"}
            emit("tool", expr=str(args.get("expression", "")), result=res.get("result", res.get("error")))
            messages.append({"role": "tool", "tool_call_id": c["id"], "content": json.dumps(res)})
    return " ".join(t for t in spoken if t)


MOCK_ANSWERS = [
    "Plates seven through twelve failed, and it's the reader, not the reagent. All six were read on plate reader two, "
    "which had a firmware update yesterday evening that reset its gain to a manual setting.",
    "The reagent lot passed its re-check on November twenty-eighth and the plates from reader one used the same lot and passed. "
    "So the lot is fine.",
    "Yes, you can re-read them instead of re-running, as long as you do it within twenty-four hours of the original read. "
    "Set the gain back to auto and run calibration plate CAL three first.",
]


def mock_llm(p, messages, emit):
    n = sum(1 for m in messages if m["role"] == "assistant")
    ttft, tps = (0.18, 2000) if p is None or p.get("label") == "Cerebras" else (0.9, 120)
    time.sleep(ttft); emit("first_token")
    time.sleep(0.15 if tps > 1000 else 1.2)  # short reasoning phase
    emit("first_content")
    ans = MOCK_ANSWERS[n % len(MOCK_ANSWERS)]
    for w in ans.split(" "):
        emit("delta", text=w + " "); time.sleep(1.3 / tps)
    return ans


def mac_voices():
    """English voices installed on this Mac, via `say -v ?` (sees Premium voices Chrome can't)."""
    if not shutil.which("say"):
        return []
    try:
        out = subprocess.run(["say", "-v", "?"], capture_output=True, text=True, timeout=10).stdout
    except Exception:
        return []
    names = []
    for line in out.splitlines():
        m = re.match(r"^(.+?)\s{2,}(en[_-][A-Za-z]+)\s", line)
        if m:
            names.append(m.group(1).strip())
    return names


def synth(text, voice):
    """Render text to WAV bytes with the Mac's speech engine."""
    with tempfile.TemporaryDirectory() as d:
        out = os.path.join(d, "s.wav")
        subprocess.run(["say", "-v", voice, "--file-format=WAVE", "--data-format=LEI16@24000",
                        "-o", out, "--", text], check=True, timeout=30, capture_output=True)
        with open(out, "rb") as f:
            return f.read()


# ---------------------------------------------------------------- hosted mode
ACCESS_CODE = os.environ.get("ACCESS_CODE", "")
DAILY_CAP = int(os.environ.get("DAILY_CAP", "300"))          # questions per UTC day, all users
MAX_PER_MIN = int(os.environ.get("MAX_PER_MIN", "4"))        # stay under Cerebras free tier (5/min)
_calls, _day, _day_n, _rl = [], "", 0, threading.Lock()


def auth_token():
    import hashlib
    return hashlib.sha256(("bench|" + ACCESS_CODE).encode()).hexdigest()[:40]


def allow_request():
    """Returns None if allowed, else a short message. Counts the request when allowed."""
    global _day, _day_n
    now = time.time()
    today = time.strftime("%Y-%m-%d", time.gmtime(now))
    with _rl:
        if today != _day:
            _day, _day_n = today, 0
        if _day_n >= DAILY_CAP:
            return "Daily limit reached. Try again tomorrow."
        _calls[:] = [t for t in _calls if now - t < 60]
        if len(_calls) >= MAX_PER_MIN:
            return "Busy for a few seconds. Ask again in a moment."
        _calls.append(now); _day_n += 1
    return None


LOGIN_PAGE = """<!doctype html><meta charset=utf-8><meta name=viewport content="width=device-width,initial-scale=1">
<title>Bench</title><style>body{margin:0;background:#0b0d10;color:#e8eaed;font:16px -apple-system,sans-serif;display:grid;place-items:center;height:100vh}
form{background:#13161b;border:1px solid #232830;border-radius:14px;padding:28px;width:320px}h1{margin:0 0 4px;font-size:20px}
p{color:#8a919c;margin:0 0 18px;font-size:13px}input{width:100%;box-sizing:border-box;background:#0e1114;border:1px solid #232830;color:#e8eaed;border-radius:8px;padding:11px;font-size:15px}
button{width:100%;margin-top:12px;background:#e8eaed;color:#000;border:0;border-radius:8px;padding:11px;font-weight:600;font-size:15px;cursor:pointer}
.e{color:#ff6b6b;font-size:13px;margin-top:10px}</style>
<form method=post action=/login><h1>Bench</h1><p>Enter the access code.</p>
<input name=code type=password placeholder="Access code" autofocus><button>Continue</button>__ERR__</form>"""


def make_handler(provs, mock, voices):
    page = (HERE / "voice.html").read_text()

    class H(BaseHTTPRequestHandler):
        def log_message(self, *a):
            pass

        def _send(self, code, body, ctype):
            b = body.encode() if isinstance(body, str) else body
            self.send_response(code); self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(b))); self.end_headers(); self.wfile.write(b)

        def authed(self):
            if not ACCESS_CODE:
                return True
            return ("bench_auth=" + auth_token()) in (self.headers.get("Cookie") or "")

        def do_GET(self):
            if not self.authed():
                return self._send(200, LOGIN_PAGE.replace("__ERR__", ""), "text/html; charset=utf-8")
            if self.path == "/":
                return self._send(200, page, "text/html; charset=utf-8")
            if self.path == "/config":
                if not mock:
                    warm(provs)
                return self._send(200, json.dumps({
                    "mock": mock,
                    "mac_voices": voices,
                    "providers": [{"id": k, "label": v["label"], "model": v["model"]} for k, v in provs.items()]}),
                    "application/json")
            self._send(404, "not found", "text/plain")

        def do_POST(self):
            if self.path == "/login":
                from urllib.parse import parse_qs
                body = self.rfile.read(int(self.headers.get("Content-Length", 0))).decode()
                code = (parse_qs(body).get("code") or [""])[0]
                import hmac
                if ACCESS_CODE and hmac.compare_digest(code, ACCESS_CODE):
                    self.send_response(303)
                    self.send_header("Set-Cookie", f"bench_auth={auth_token()}; Path=/; HttpOnly; Secure; SameSite=Lax; Max-Age=2592000")
                    self.send_header("Location", "/"); self.end_headers(); return
                return self._send(200, LOGIN_PAGE.replace("__ERR__", '<div class=e>Wrong code.</div>'), "text/html; charset=utf-8")
            if not self.authed():
                return self._send(401, "unauthorized", "text/plain")
            if self.path == "/tts":
                req = json.loads(self.rfile.read(int(self.headers.get("Content-Length", 0))) or b"{}")
                v = req.get("voice", "")
                if v not in voices:
                    return self._send(400, "unknown voice", "text/plain")
                try:
                    return self._send(200, synth(str(req.get("text", ""))[:1000], v), "audio/wav")
                except Exception as e:
                    return self._send(500, str(e), "text/plain")
            if self.path != "/ask":
                return self._send(404, "not found", "text/plain")
            req = json.loads(self.rfile.read(int(self.headers.get("Content-Length", 0))) or b"{}")
            p = provs.get(req.get("provider", "cerebras"))
            if p is None:
                return self._send(400, "unknown provider", "text/plain")
            history = [m for m in req.get("history", [])[-12:] if m.get("role") in ("user", "assistant")]
            for m in history:
                if m.get("role") == "user":
                    m["content"] = fix_speech(str(m.get("content", "")))
            messages = [{"role": "system", "content": SYSTEM}] + history
            self.send_response(200); self.send_header("Content-Type", "text/event-stream")
            self.send_header("Cache-Control", "no-cache"); self.end_headers()
            t0 = time.perf_counter()
            lock = threading.Lock()

            def emit(typ, **kw):
                ev = {"type": typ, "ms": round((time.perf_counter() - t0) * 1000), **kw}
                with lock:
                    self.wfile.write(f"data: {json.dumps(ev)}\n\n".encode()); self.wfile.flush()
            limit = allow_request() if (ACCESS_CODE or os.environ.get("HOSTED")) else None
            if limit:
                emit("error", message=limit); return
            try:
                text = mock_llm(p, messages, emit) if mock else run_turn(p, messages, emit)
                emit("done", text=text)
            except (BrokenPipeError, ConnectionResetError):
                pass
            except Exception as e:
                try:
                    emit("error", message=str(e))
                except Exception:
                    pass

    return H


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--mock", action="store_true", help="no API calls; fake latencies (do not record)")
    ap.add_argument("--port", type=int, default=int(os.environ.get("PORT", "8770")))
    ap.add_argument("--host", default=os.environ.get("HOST", "127.0.0.1"))
    ap.add_argument("--no-browser", action="store_true")
    a = ap.parse_args()
    provs = providers()
    if a.mock:
        provs.setdefault("gpu", {"label": "GPU (simulated)", "model": "gpt-oss-120b"})
    elif not provs["cerebras"]["key"]:
        raise SystemExit("Set CEREBRAS_API_KEY (or run with --mock to test the page).")
    for k, v in provs.items():
        if v.get("key"):
            raw = v["key"].strip()
            bad = [(i, c) for i, c in enumerate(raw) if not (33 <= ord(c) <= 126)]
            if bad:
                info = ", ".join(f"U+{ord(c):04X} at position {i}" for i, c in bad[:8])
                clean = "".join(c for c in raw if 33 <= ord(c) <= 126)
                print(f"WARNING: the API key for '{v['label']}' had {len(bad)} hidden/non-ASCII character(s) "
                      f"({info}). Removed them; if requests fail with 401, re-copy the key.", flush=True)
                if len(clean) < 20:
                    raise SystemExit(f"The API key for '{v['label']}' is mostly non-ASCII. Re-copy it from the dashboard.")
                raw = clean
            v["key"] = raw
    voices = mac_voices()
    srv = ThreadingHTTPServer((a.host, a.port), make_handler(provs, a.mock, voices))
    url = f"http://{a.host}:{a.port}"
    if a.host != "127.0.0.1" and not ACCESS_CODE:
        raise SystemExit("Refusing to listen on a public address without ACCESS_CODE set.")
    print(f"Bench voice agent on {url}  ({'MOCK' if a.mock else 'LIVE'})  open it in Chrome")
    for k, v in provs.items():
        print(f"  {k:<9} {v['label']}  model={v['model']}")
    good = [n for n in voices if re.search("premium|enhanced", n, re.I)]
    print(f"  voices    {len(voices)} Mac English voices" + (f", best: {', '.join(good[:4])}" if good else
          " (no Premium/Enhanced voice found; see README Part 1 step 3)"))
    if not a.mock:   # keep a fresh, already-secured connection ready so the first question skips TCP+TLS setup
        def _keepwarm():
            while True:
                warm(provs)
                time.sleep(20)
        threading.Thread(target=_keepwarm, daemon=True).start()
    if not a.no_browser:
        threading.Timer(0.6, lambda: webbrowser.open(url)).start()
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
