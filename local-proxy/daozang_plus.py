#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""daozang-plus —— 道藏 MCP 的本地增强代理（stdio JSON-RPC → 远程 HTTP）。

存在理由：上游 `search_daozang` 只返回 `count`（=本次返回条数），没有命中总数，
调用方无法区分「库里只有 4 条」与「取了前 4 条」，极易据此下错结论。
上游源码见 Godners-Code/daozang-mcp-cloudflare，根因已定位：
  mcpSearch() 返回 { count: hits.length, hits }，DO.search() 同样只回 rows.length。
本代理在不改动上游的前提下，于客户端补齐三项：

  1. total_matched / exact / matched_at_least —— 命中总数（可判「仅见于此」是否成立）
  2. 输入清洗 —— 上游 buildMatch 未转义双引号，含 " 的查询会抛 SQLITE_ERROR
  3. 采样保底 —— 一律以 top_k=50 请求上游，再按调用方要求截断，避免采样不足

判定「总数精确」的依据：上游每个分片最多返回 max(top_k,10) 条，top_k=50 时即每片 50 条；
合并后如总数 < 50，说明 6 个分片均未触及各自 LIMIT，即为穷尽，此时为真实总数。
若带 source_filter，上游是「先 LIMIT 再过滤」，故一律标记为非精确（exact=false）。
"""

import json
import os
import sys
import time
import urllib.request

UPSTREAM = "https://daozang.godners.top/mcp"
UA = {
    "User-Agent": "curl/8.9.1",
    "Content-Type": "application/json",
    "Accept": "application/json, text/event-stream",
}
PROTOCOL = "2024-11-05"
SERVER_INFO = {"name": "daozang-plus", "version": "0.1.0"}

INSTRUCTIONS = """道藏考据（DaoZang Reasoner）本地增强代理。

后方是《中华道藏》《正统道藏》全文检索服务（285,117 块，FTS5+BM25），
本代理在透传其全部工具的基础上，对 search_daozang 做了三项修正：

- 返回 total_matched（命中总数）、exact（是否精确）、matched_at_least（下限）、truncated；
- 清洗查询串中的双引号（上游未转义，会导致 SQLITE_ERROR）；
- 一律以 top_k=50 取足再截断，避免「只看到前几条就当全部」的误判。

其余工具（get_original / list_sources / read_source / search_semantic / daozang_status /
daozang_protocol）原样透传。引用经文前仍应调用 get_original 取证。"""


def upstream(method, params, rid=1, tries=3):
    body = json.dumps({"jsonrpc": "2.0", "id": rid, "method": method, "params": params},
                      ensure_ascii=False).encode("utf-8")
    last = None
    for i in range(tries):
        try:
            req = urllib.request.Request(UPSTREAM, data=body, headers=UA)
            with urllib.request.urlopen(req, timeout=75) as r:
                return json.loads(r.read().decode("utf-8"))
        except Exception as e:  # noqa: BLE001
            last = e
            if i + 1 < tries:
                time.sleep(1.5 * (i + 1))
    raise RuntimeError(f"上游不可达：{type(last).__name__}: {last}")


def clean_query(q):
    """上游 buildMatch 未转义双引号；此处仅做最小必要清洗，并报告是否发生改动。"""
    raw = (q or "").strip()
    cleaned = raw.replace('"', "").replace("“", "").replace("”", "")
    cleaned = " ".join(cleaned.split())
    return raw, cleaned, raw != cleaned


def enhance_search(args):
    """补齐 total_matched；一律取足 50 再截断。"""
    q = str(args.get("query") or "")
    want_k = int(args.get("top_k") or 5)
    sf = args.get("source_filter")
    ctx = args.get("context")
    raw_q, cq, changed = clean_query(q)
    if not cq:
        return {"query": q, "engine": "fts5-bm25", "count": 0, "returned": 0,
                "total_matched": 0, "exact": True, "truncated": False, "hits": [],
                "note": "查询串清洗后为空（仅含引号或空白）"}

    payload = {"query": cq, "top_k": 50}
    if sf:
        payload["source_filter"] = str(sf)
    if ctx is not None:
        payload["context"] = ctx
    d = upstream("tools/call", {"name": "search_daozang", "arguments": payload})
    res = d.get("result") or {}
    if res.get("isError"):
        return {"query": q, "engine": "fts5-bm25", "count": 0, "total_matched": 0,
                "exact": False, "hits": [],
                "error": (res.get("content") or [{}])[0].get("text", "")[:300]}
    body = json.loads((res.get("content") or [{}])[0].get("text", "{}"))
    hits_all = body.get("hits") or []
    n = len(hits_all)

    # 精确性判定
    if sf:
        exact = False
        total = n
        note = "带 source_filter：上游先 LIMIT 后过滤，总数不可精确判定，此处为下限"
    elif n < 50:
        exact = True
        total = n
        note = "各分片均未触及 LIMIT，总数为精确值"
    else:
        exact = False
        total = n
        note = "已触顶（每分片 50 条），真实命中数可能更多"

    hits = hits_all[:want_k]
    out = {
        "query": q,
        "query_used": cq,
        "engine": body.get("engine", "fts5-bm25"),
        "total_matched": total,
        "exact": exact,
        # 精确时：是否因 want_k 截断；非精确时：上游已触顶，一律视为可能还有未返回结果
        "truncated": (not exact) or (total > len(hits)),
        "returned": len(hits),
        "count": len(hits),
        "hits": hits,
        "note": note,
    }
    if changed:
        out["query_sanitized"] = True
        out["query_note"] = "原查询含引号，上游会抛 SQLITE_ERROR，已在代理层剥离"
    if not exact:
        out["matched_at_least"] = total
    return out


def enhance_get_original(args):
    """上游 get_original 不接受 query，⟦…⟧ 只能是块边界（mark_scope=chunk）。
    本代理剥离 query 后转发，再于窗口内自行定位，给出精确标注与命中行号。"""
    q = str(args.get("query") or "").strip()
    payload = {k: v for k, v in args.items() if k != "query"}
    d = upstream("tools/call", {"name": "get_original", "arguments": payload})
    res = d.get("result") or {}
    if res.get("isError"):
        return None, res
    try:
        body = json.loads((res.get("content") or [{}])[0].get("text", "{}"))
    except Exception:  # noqa: BLE001
        return None, res
    if not q or not body.get("located"):
        body["mark_scope"] = "chunk"
        body["mark_note"] = "未提供 query，⟦…⟧ 标的是块边界，不是命中范围；引用请以 line_start/line_end 定位"
        return body, None

    text = body.get("text") or ""
    plain = text.replace("\u27e6", "").replace("\u27e7", "")  # 剥离上游的块边界标记
    term = q.split()[0]
    at = plain.find(term)
    if at < 0:
        body["mark_scope"] = "chunk"
        body["hit_found"] = False
        body["mark_note"] = f"窗口内未找到「{term}」（可能落在窗口之外），⟦…⟧ 仍为块边界"
        return body, None

    marked = plain[:at] + "\u27e6" + term + "\u27e7" + plain[at + len(term):]
    wls = body.get("window_line_start")
    hit_line = (int(wls) + plain[:at].count("\n")) if isinstance(wls, int) else None
    body["text"] = marked
    body["mark_scope"] = "hit"
    body["hit_found"] = True
    body["hit_term"] = term
    body["hit_line_start"] = hit_line
    body["hit_line_end"] = (hit_line + term.count("\n")) if hit_line is not None else None
    body["mark_note"] = "⟦…⟧ 已由代理在窗口内精确定位；行号按窗口起始行推算"
    return body, None


def patch_tools(tools):
    """在透传的工具清单上声明代理新增的能力，否则调用方不知道有这些字段/参数。"""
    for t in tools or []:
        if t.get("name") == "search_daozang":
            t["description"] = (t.get("description") or "") + \
                " 本代理已补齐返回字段 total_matched（命中总数）/ exact（是否精确）/ truncated。"
        elif t.get("name") == "get_original":
            props = t.setdefault("inputSchema", {}).setdefault("properties", {})
            props["query"] = {
                "type": "string",
                "description": "要精确标出的命中词（通常复用 search_daozang 的 query）。本代理会在窗口内定位并用 ⟦…⟧ 标出，另返 hit_line_start/hit_line_end；不传则 ⟦…⟧ 仅为块边界",
            }
            t["description"] = ("把指定块还原成保留原文格式、带行号的窗口。传入 query 时由本代理"
                                "精确标出命中位置并给出命中行号；不传则 ⟦…⟧ 为块边界（非命中范围）。引用经文前必用。")
    return tools


def handle(req):
    method = req.get("method")
    rid = req.get("id")

    if method == "initialize":
        return {"jsonrpc": "2.0", "id": rid, "result": {
            "protocolVersion": PROTOCOL,
            "capabilities": {"tools": {"listChanged": False}},
            "serverInfo": SERVER_INFO,
            "instructions": INSTRUCTIONS,
        }}

    if method == "tools/list":
        try:
            d = upstream("tools/list", {})
            d["result"]["tools"] = patch_tools(d["result"].get("tools") or [])
            return {"jsonrpc": "2.0", "id": rid, "result": d["result"]}
        except Exception as e:  # noqa: BLE001
            return {"jsonrpc": "2.0", "id": rid,
                    "error": {"code": -32603, "message": f"上游 tools/list 失败：{e}"}}

    if method == "tools/call":
        p = req.get("params") or {}
        name = p.get("name")
        args = p.get("arguments") or {}
        try:
            if name == "search_daozang":
                out = enhance_search(args)
                return {"jsonrpc": "2.0", "id": rid, "result": {
                    "content": [{"type": "text", "text": json.dumps(out, ensure_ascii=False, indent=1)}],
                    "isError": False}}
            if name == "get_original":
                body, err = enhance_get_original(args)
                if err is not None:
                    return {"jsonrpc": "2.0", "id": rid, "result": err}
                return {"jsonrpc": "2.0", "id": rid, "result": {
                    "content": [{"type": "text", "text": json.dumps(body, ensure_ascii=False, indent=1)}],
                    "isError": False}}
            d = upstream("tools/call", {"name": name, "arguments": args})
            return {"jsonrpc": "2.0", "id": rid, "result": d["result"]}
        except Exception as e:  # noqa: BLE001
            return {"jsonrpc": "2.0", "id": rid, "result": {
                "content": [{"type": "text", "text": f"{type(e).__name__}: {e}"}],
                "isError": True}}

    if method in ("notifications/initialized", "notifications/cancelled"):
        return None
    if method == "ping":
        return {"jsonrpc": "2.0", "id": rid, "result": {}}
    if rid is None:
        return None
    return {"jsonrpc": "2.0", "id": rid,
            "error": {"code": -32601, "message": f"未实现 {method}"}}


def main():
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        try:
            req = json.loads(line)
        except json.JSONDecodeError:
            continue
        resp = handle(req)
        if resp is not None:
            sys.stdout.write(json.dumps(resp, ensure_ascii=False) + "\n")
            sys.stdout.flush()


if __name__ == "__main__":
    main()
