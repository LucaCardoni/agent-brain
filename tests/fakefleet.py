# Writes fake Claude Code transcripts into a test root: two busy sessions and one idle one.
# Usage: fakefleet.py ROOT SECONDS
import json, os, random, sys, time
root = sys.argv[1]; secs = float(sys.argv[2])
def w(path, rec):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "a") as f: f.write(json.dumps(rec) + "\n")
def ts(): return time.strftime("%Y-%m-%dT%H:%M:%S.000Z", time.gmtime())
S = {"shop": (f"{root}/-home-dev-shop-api/s-shop-1111.jsonl", "/home/dev/shop-api", "Fix checkout tax rounding"),
     "blog": (f"{root}/-home-dev-blog/s-blog-2222.jsonl", "/home/dev/blog", "Draft the release notes post"),
     "ml":   (f"{root}/-home-dev-ml-lab/s-ml-3333.jsonl", "/home/dev/ml-lab", "Tune the learning rate sweep")}
for k, (p, cwd, title) in S.items():
    w(p, {"type": "custom-title", "customTitle": title, "sessionId": os.path.basename(p)[:-6]})
    w(p, {"type": "user", "timestamp": ts(), "cwd": cwd, "gitBranch": "main", "message": {"content": "start: " + title}})
os.utime(S["ml"][0], (time.time() - 1800, time.time() - 1800))
files = {"shop": ["src/cart.ts", "src/tax.ts", "test/tax.test.ts"], "blog": ["posts/release.md", "README.md"]}
tools = [("Read", True), ("Grep", False), ("Edit", True), ("Bash", False)]
n, ctx, end = 0, {"shop": 40000, "blog": 30000}, time.time() + secs
while time.time() < end:
    for k in ("shop", "blog"):
        p, cwd, _ = S[k]; n += 1; ctx[k] += random.randint(300, 2000)
        name, isfile = random.choice(tools)
        inp = {"file_path": f"{cwd}/{random.choice(files[k])}"} if isfile else ({"pattern": "TODO"} if name == "Grep" else {"description": "Run the tests", "command": "npm test"})
        w(p, {"type": "assistant", "timestamp": ts(), "cwd": cwd, "message": {"usage": {"input_tokens": 5, "cache_read_input_tokens": ctx[k], "output_tokens": 50},
              "content": [{"type": "thinking", "thinking": ""}, {"type": "tool_use", "id": f"t{n}", "name": name, "input": inp}]}})
        time.sleep(0.4)
        w(p, {"type": "user", "timestamp": ts(), "message": {"content": [{"type": "tool_result", "tool_use_id": f"t{n}", "is_error": random.random() < 0.1, "content": "x"}]}})
    time.sleep(1.2)
