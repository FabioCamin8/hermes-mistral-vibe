"""Non-billable stock vibe-acp probe: initialize, session/new, _account/read, _identity/read.

No credentials are provided; outbound network to Mistral is not reachable from this
workspace. Nothing here can start a turn (no session/prompt is ever sent).
"""
import json, os, subprocess, sys, tempfile, threading, time, queue

VIBE_ACP = sys.argv[1]
home = tempfile.mkdtemp(prefix="vibehome-")
work = tempfile.mkdtemp(prefix="vibework-")
env = {k: v for k, v in os.environ.items() if not k.startswith(("MISTRAL", "VIBE_"))}
env.update(VIBE_HOME=home, VIBE_TOKEN_STORE="memory", VIBE_ENABLE_TELEMETRY="false", HOME=home)
p = subprocess.Popen([VIBE_ACP], stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                     text=True, bufsize=1, env=env, cwd=work, start_new_session=True)
q: "queue.Queue[dict]" = queue.Queue()
def pump():
    for line in p.stdout:
        line = line.strip()
        if line:
            try: q.put(json.loads(line))
            except ValueError: q.put({"raw": line[:300]})
threading.Thread(target=pump, daemon=True).start()
errlog = []
threading.Thread(target=lambda: errlog.extend(p.stderr), daemon=True).start()

nid = 0
def req(method, params, timeout=60):
    global nid
    nid += 1; my = nid
    p.stdin.write(json.dumps({"jsonrpc": "2.0", "id": my, "method": method, "params": params}) + "\n"); p.stdin.flush()
    deadline = time.time() + timeout
    notes = []
    while time.time() < deadline:
        try: m = q.get(timeout=1)
        except queue.Empty: continue
        if m.get("id") == my and ("result" in m or "error" in m):
            return m, notes
        if "method" in m and "id" in m:  # server->client request: refuse
            p.stdin.write(json.dumps({"jsonrpc": "2.0", "id": m["id"], "error": {"code": -32601, "message": "probe"}}) + "\n"); p.stdin.flush()
        notes.append(m.get("method") or m)
    return {"timeout": True}, notes

def show(tag, r):
    s = json.dumps(r, default=str)
    print(f"--- {tag}: {s[:1500]}")

r, n = req("initialize", {"protocolVersion": 1, "clientCapabilities": {"fs": {"readTextFile": False, "writeTextFile": False}, "terminal": False},
                          "clientInfo": {"name": "acp-probe", "version": "0.0.1"}})
show("initialize", r)
r, n = req("session/new", {"cwd": work, "mcpServers": []}, timeout=90)
show("session/new", r); print("notifications:", n[:10])
sid = (r.get("result") or {}).get("sessionId")
if sid:
    for m in ("_identity/read", "_account/read"):
        r, _ = req(m, {"sessionId": sid}, timeout=30); show(m, r)
    r, _ = req("session/set_config_option", {"sessionId": sid, "configId": "model", "value": "definitely-not-a-model"}, timeout=30)
    show("set_config_option(bad model)", r)
r, _ = req("_auth/status", {}, timeout=30); show("_auth/status", r)
os.killpg(p.pid, 15)
time.sleep(1)
print("stderr tail:", "".join(errlog)[-800:])
print("VIBE_HOME files:", [os.path.relpath(os.path.join(d, f), home) for d, _, fs in os.walk(home) for f in fs][:30])
