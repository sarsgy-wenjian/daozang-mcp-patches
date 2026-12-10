# daozang-mcp 缺陷清单与补丁

针对 [`Godners-Code/daozang-mcp-cloudflare`](https://github.com/Godners-Code/daozang-mcp-cloudflare)（部署实例 `https://daozang.godners.top/mcp`）的缺陷记录与修复补丁。

全部结论来自对该服务端的实测（HTTP JSON-RPC 直调）与源码审阅（`src/index.ts`，32 KB），非推测。

---

## 一、缺陷清单

### P0 — `search_daozang` 不返回命中总数

```ts
// src/index.ts, mcpSearch() 结尾
return { ..., count: hits.length, hits };
// DaozangIndex.search()
return { count: rows.length, rows };
```

`count` 是**本次返回条数**（受 `top_k` 截断），不是命中总数。调用方无法区分「库里只有 4 条」与「取了前 4 条」。

**实测后果**：查询「紫光夫人」

| 调用 | 返回 |
|---|---|
| `top_k=4`（默认逻辑下被截断） | `count: 4` |
| `top_k=50` | `count: 22`，涉及 9 部经 |

同一查询，4 与 22 相差 5.5 倍。若据前者下「仅见于某经」的结论，直接成孤证误判。

对照同一 MCP 的 `list_sources`，其写法是正确的：`{ count: Math.min(matched.length, limit), total_matched: matched.length }` —— 说明该模式已知，`search_daozang` 属遗漏。

### P1 — 查询串含双引号导致 SQLite 崩溃

`buildMatch()` 用模板拼 FTS5 phrase，未转义 `"`：

```ts
const terms = q.trim().split(/\s+/).filter(Boolean).map((t) => `"${zhSplit(t)}"`);
```

**实测**：

```
query="紫光"夫人  →  Error: unterminated string: SQLITE_ERROR
query="           →  Error: unterminated string: SQLITE_ERROR
```

任何含半角双引号的查询都会导致工具报错返回。

### P1 — `get_original` 的 `⟦…⟧` 不是命中位置，而是块边界

`getOriginal(source, chunkIndex, raw, context)` **签名中没有 query 参数**，它只能算出整块的起止：

```ts
const s = cleaned.indexOf(chunkText);
const e = s + chunkText.length;
const rs = org[s];
const re = org[e - 1] + 1;   // ← 块首 / 块尾
```

因此 `⟦…⟧` 包住的必然是**整块范围**，与查询词无关。而工具描述写的是「用 ⟦…⟧ 标出精确命中范围」——文档与实现不符。

**实测**：查询「天地悉皆归」（5 字），`⟦…⟧` 标出了约 60 字的区间，起点落在目标句之前的另一个句号处。

**影响**：考据引用时若直接采信 `⟦…⟧` 的位置，会把块边界误当命中范围。`line_start`/`line_end` 作为块级定位是可靠的，但不能当作命中行号。

### P1 — `context` 参数完全无效

`schema` 声明「附带原文窗口时每侧扩展字符数」，`mcpSearch(env, q, topK, sf, context)` 也接收了该参数，但函数体从未使用它。

**实测**：`context=0` 与 `context=2000` 返回的 `text` 长度完全相同（均为 293 字符，即整块原文）。

### P2 — 召回天花板与近似归并

```ts
const per = Math.min(Math.max(topK, 10), 50);
```

每分片最多返回 50 条，6 分片并集 ≤300，再做全局 BM25 排序。热词（如「道」）`top_k=50` 时必然触顶，真实命中数不可知。同时，若相关结果在某分片内排名超过 `per`，永不进入候选池——全局排序是近似的。

### P3 — 布尔语法不可用且不报错

`AND`/`OR` 会被 `zhSplit` 拆成字级 phrase：

```
query="紫光 AND 夫人"  →  count=0
```

不报错、返回 0 条，易被误读为「无记载」。

### P3 — 文档描述的语料范围有误

上游 `INSTRUCTIONS` 与多处描述均称「在《中华道藏》全文中检索」。实测并非如此：

```
list_sources("正统道藏") → 1,720 篇
list_sources("中华道藏") → 1,432 篇
合计 3,152 = n_files（全库）
```

**正统道藏反而比中华道藏多 288 篇**，两套底本并存。这一条直接影响考据：它决定能否做异文对校，也决定「仅见于」类结论的适用范围。若误以为只有中华道藏，会白白放弃 55% 的语料。

### 边界检查（无问题）

`get_original` 对 `chunk_index` 越界（9999）与源文件不存在均优雅返回 `located:false`，不抛异常。此项无需修。

---

## 二、补丁内容

`patches/total-matched-and-hit-anchor.diff`（222 行，9 处变更，针对 `src/index.ts`）：

1. **`buildMatch()`** — 双引号转义为 `""`（FTS5 规则），并丢弃纯标点词避免空 phrase；清洗后为空时由 `mcpSearch` 直接返回空集。
2. **`DaozangIndex.search()`** — 增 `COUNT(*)` 查询得真实命中数；`sourceFilter` 从「先 LIMIT 后过滤」下推为 SQL `WHERE source LIKE ?`，同时消除该路径的召回丢失；返回 `{count, total, rows}`。
3. **`mcpSearch()`** — 各分片 `total` 求和得 `total_matched`；新增 `returned` / `truncated`；用源码中已有的 `extractWindow` / `renderWindow` 让 `context` 真正生效（围绕命中位置截取并以 `⟦…⟧` 标注）。
4. **`getOriginal()`** — 新增可选 `query` 参数。原 `line_start`/`line_end` 保持块级语义（向后兼容），另返回 `hit_found` / `hit_term` / `hit_line_start` / `hit_line_end` / `mark_scope`；`⟦…⟧` 改为标注命中词（`mark_scope=hit`），未传 query 时为 `mark_scope=chunk`。
5. **`tools/call` 分发** — `get_original` 透传 `query`。
6. **schema 与 `INSTRUCTIONS`** — 修正语料描述为「中华道藏 1,432 + 正统道藏 1,720」；`get_original` 增 `query` 参数说明；`search_daozang` 描述补 `total_matched`/`truncated`。

补丁后返回体示例：

```json
{
  "query": "紫光夫人",
  "engine": "fts5-bm25",
  "total_matched": 22,
  "returned": 3,
  "truncated": true,
  "count": 3,
  "hits": [ ... ]
}
```

---

## 三、验证

`verify/probe_daozang.py` 可对任一部署实例复现上述全部结论：

```
python verify/probe_daozang.py
```

覆盖：`top_k` 截断对照、`source_filter` 子集校验、`context` 长度对比、引号注入、越界返回。

### 未验证项

本补丁**未经过 `tsc` 编译与 `wrangler deploy` 验证**——修改环境不具备 Cloudflare 构建条件。逻辑已逐行审阅，但上生产前应自行执行 `tsc --noEmit` 或 `wrangler deploy --dry-run`。

---

## 四、若不改服务端的替代方案

`local-proxy/daozang_plus.py` 是一个 stdio MCP 代理：透传上游全部工具，仅对 `search_daozang` 与 `get_original` 在客户端补齐上述能力（`total_matched`、`exact`、引号清洗、命中精确定位与命中行号）。

其 `exact` 的判定依据：`top_k=50` 时每分片取 50 条，若合并总数 < 50 则六片均未触及 LIMIT，即为真实总数；等于 50 则只报下限 `matched_at_least`。

适合不便重新部署服务端的场景。
