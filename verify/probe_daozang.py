import json
import sys
import time
import urllib.request

UA = {"User-Agent": "curl/8.9.1",
      "Content-Type": "application/json",
      "Accept": "application/json, text/event-stream"}
URL = "https://daozang.godners.top/mcp"


def call(name, args, rid=1, tries=3):
    body = json.dumps({"jsonrpc": "2.0", "id": rid, "method": "tools/call",
                       "params": {"name": name, "arguments": args}},
                      ensure_ascii=False).encode("utf-8")
    last = None
    for k in range(tries):
        try:
            req = urllib.request.Request(URL, data=body, headers=UA)
            with urllib.request.urlopen(req, timeout=70) as r:
                return json.loads(r.read().decode("utf-8"))
        except Exception as e:
            last = e
            time.sleep(2)
    raise last


def q(args, label):
    try:
        d = json.loads(call("search_daozang", args)["result"]["content"][0]["text"])
    except Exception as e:
        print(f"{label}: FAILED {type(e).__name__}: {e}")
        return -1
    hits = d.get("hits") or []
    srcs = {}
    for h in hits:
        srcs[h["source"]] = srcs.get(h["source"], 0) + 1
    print(f"{label}: count={d.get('count')} 涉及经数={len(srcs)}")
    for s, c in sorted(srcs.items(), key=lambda x: -x[1]):
        print(f"    {c:>2} 块  {s[:66]}")
    return d.get("count")


a = q({"query": "紫光夫人", "top_k": 50}, "全库 top_k=50")
b = q({"query": "紫光夫人", "top_k": 50, "source_filter": "道法会元"}, "限《道法会元》")
c = q({"query": "紫光夫人", "top_k": 50, "source_filter": "本生真经"}, "限《本生真经》")
d = q({"query": "紫光夫人", "top_k": 5}, "top_k=5")
print(f"\n校验：全库 {a} vs 子集 {b}+{c}={b+c}；top_k=5 仅回 {d} 条 => count 为返回数，非总数")
