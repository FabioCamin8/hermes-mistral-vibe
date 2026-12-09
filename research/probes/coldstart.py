import json, os, subprocess, sys, tempfile, time, resource
exe = sys.argv[1]; res = []
for i in range(3):
    home = tempfile.mkdtemp(); env = {k: v for k, v in os.environ.items() if not k.startswith(("MISTRAL","VIBE_"))}
    env.update(VIBE_HOME=home, HOME=home, VIBE_TOKEN_STORE="memory")
    t = time.time()
    p = subprocess.Popen([exe], stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True, env=env, cwd=home, start_new_session=True)
    p.stdin.write(json.dumps({"jsonrpc":"2.0","id":1,"method":"initialize","params":{"protocolVersion":1,"clientCapabilities":{}}})+"\n"); p.stdin.flush()
    p.stdout.readline(); t1 = time.time()-t
    rss = int(open(f"/proc/{p.pid}/status").read().split("VmRSS:")[1].split()[0])//1024
    p.stdin.write(json.dumps({"jsonrpc":"2.0","id":2,"method":"session/new","params":{"cwd":home,"mcpServers":[]}})+"\n"); p.stdin.flush()
    p.stdout.readline(); t2 = time.time()-t
    os.killpg(p.pid, 15); p.wait()
    res.append((round(t1,2), round(t2,2), rss))
print("initialize_s, session/new(refused, no creds)_s, RSS_MB(after init, parent proc only):", res)
