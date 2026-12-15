#!/usr/bin/env python3
"""Price-weighted token cost of the harness, per task, from maki's own logs.

Reads `<state>/sessions/turnstats/<id>.jsonl` (one record per API request:
tokens by billing type, cache hit, tool calls) and joins `<state>/sessions/
<id>.jsonl` transcripts to attribute re-sent history to its source. Everything
is measured per task (one user-submitted turn plus its internal rounds), not
per request, because every round re-sends the whole prefix.

  harness_cost.py                     # all sections
  harness_cost.py --sections cache    # pick: overview,models,tasks,cache,static,tools,context,sources
  harness_cost.py --since 2026-11-01  # only requests received on/after this date
  harness_cost.py --model glm-5.4     # substring filter on the session model
  harness_cost.py --json out.json     # also dump the raw aggregates

Costs use `LIST_PRICES` (per 1M tokens) where the session model matches, else
the models.dev catalog the harness cached, else the cost the harness recorded.
Subscription plans record no cost, so their models are priced at the
provider's pay-as-you-go list price.
"""

import argparse
import json
import statistics
import sys
from collections import Counter, defaultdict
from collections.abc import Sequence
from datetime import datetime
from pathlib import Path
from typing import Any, TypedDict

STATE = Path.home() / ".maki"
DEFAULT_STATE_SESSIONS = STATE / "sessions"
CATALOG = STATE / "models-dev-catalog.json"
MILLION = 1_000_000

# USD per 1M tokens (uncached input, cached input, output). Matched on the
# model id's last segment. Z.AI pay-as-you-go list from
# docs.z.ai/guides/overview/pricing and the rest from OpenRouter's, both read
# 2026-12-15.
LIST_PRICES: dict[str, tuple[float, float, float]] = {
    "glm-5.4": (1.40, 0.26, 4.40),
    "glm-5.3-flash": (0.15, 0.03, 0.50),
    "glm-5.3": (1.40, 0.26, 4.40),
    "glm-5.2": (1.40, 0.26, 4.40),
    "glm-5.1": (1.40, 0.26, 4.40),
    "claude-fable-5.2": (8.0, 0.2, 40.0),
    "gpt-astra-latest": (8.0, 0.4, 40.0),
    "deepseek-v4-flash-latest": (0.06, 0.015, 0.18),
    "hy3": (0.2116, 0.0529, 0.8464),
}

# Credits per 1M tokens on the Z.AI Coding Plan (uncached input, cached
# input, output). The plan bills (tokens x multiplier) / 10,000 with
# multipliers 4.6/1.1/16 (GLM-5.4), 6.9/1.7/24 (GLM-5.3) and 2.3/0.56/8
# (GLM-5.3-Flash), at the peak-hour rate; off-peak is half.
# docs.z.ai/devpack/overview, read 2026-12-15.
PLAN_PRICES: dict[str, tuple[float, float, float]] = {
    "glm-5.4": (460.0, 110.0, 1_600.0),
    "glm-5.3": (690.0, 170.0, 2_400.0),
    "glm-5.3-flash": (230.0, 56.0, 800.0),
}
PLAN_PROVIDERS = ("zhipuai-coding-plan", "zai-coding-plan")
UNIT = "$"

# Upper edge of each idle-gap bucket, in minutes. A cache re-read after an idle
# gap is attributed to the bucket the gap falls in.
GAP_BUCKETS = (2, 5, 15, 30, 60, 180, 720, 10_000)
# A prompt smaller than this share of the previous one means history was
# replaced (compaction), not appended to.
SHRINK_RATIO = 0.6
# What a session's first request costs beyond this is user content, not the
# static prefix; see `static_prefix`.
STATIC_FLOOR = 4_000
COMPACTION_MARKER = "What did we do so far?"


class Task(TypedDict):
    """One user-submitted message and every request it triggered."""

    session: str
    model: str
    recs: list[dict[str, Any]]
    tools: Counter[str]
    errors: int

SOURCE_GROUPS = {
    "read": "file reads",
    "edit": "file edits",
    "multiedit": "file edits",
    "edit_lines": "file edits",
    "write": "file edits",
    "grep": "search results",
    "glob": "search results",
    "ast_grep": "search results",
    "ast_grep_replace": "search results",
    "outline": "search results",
    "list": "search results",
    "bash": "command output",
    "code_execution": "command output",
    "subtask": "subagents",
    "batch": "wrapped calls",
    "async": "wrapped calls",
    "webfetch": "web",
    "websearch": "web",
}


def jsonl(path: Path) -> list[dict[str, Any]]:
    rows = []
    with path.open() as fh:
        for line in fh:
            line = line.strip()
            if line:
                try:
                    rows.append(json.loads(line))
                except json.JSONDecodeError:
                    pass
    return rows


def catalog_prices() -> dict[tuple[str, str], tuple[float, float, float]]:
    """(provider, model) -> prices, from the cached models.dev catalog."""
    if not CATALOG.exists():
        return {}
    out = {}
    for slug, provider in json.loads(CATALOG.read_text()).items():
        for mid, model in provider.get("models", {}).items():
            cost = model.get("cost") or {}
            base = cost.get("input")
            if base is None:
                continue
            out[(slug, mid)] = (base, cost.get("input_cache_read") or 0.0, cost.get("output") or 0.0)
    return out


def model_key(spec: str) -> tuple[str, str]:
    provider, _, model_id = spec.partition("/")
    return provider, model_id


def table_price(spec: str, table: dict[str, tuple[float, float, float]]) -> tuple[float, float, float] | None:
    for known, price in table.items():
        if spec == known or spec.endswith("/" + known):
            return price
    return None


def prices_for(spec: str, catalog: dict[tuple[str, str], tuple[float, float, float]], pricing: str) -> tuple[float, float, float] | None:
    """Best available prices for a session model: plan credits when asked and
    the session runs on the plan, else the list table, else the catalog."""
    if pricing == "plan" and spec.startswith(PLAN_PROVIDERS):
        plan = table_price(spec, PLAN_PRICES)
        if plan:
            return plan
    _, bare = model_key(spec.removeprefix("openrouter/"))
    return table_price(bare, LIST_PRICES) or catalog.get(model_key(spec.removeprefix("openrouter/"))) or catalog.get(model_key(bare))


def stamp(value: str) -> datetime:
    return datetime.fromisoformat(value.replace("Z", "+00:00"))


def request_cost(rec: dict[str, Any], price: tuple[float, float, float] | None) -> float:
    if price is None:
        return rec.get("cost") or 0.0
    return sum(tokens * rate for tokens, rate in zip((rec["input"], rec["cache_read"], rec["output"]), price)) / MILLION


def load_sessions(root: Path, since: datetime | None, model_filter: str | None, pricing: str) -> list[dict[str, Any]]:
    catalog = catalog_prices()
    sessions = []
    for stats_path in sorted((root / "turnstats").glob("*.jsonl")):
        recs = jsonl(stats_path)
        if not recs:
            continue
        transcript_path = root / stats_path.name
        header = {}
        if transcript_path.exists():
            with transcript_path.open() as fh:
                try:
                    header = json.loads(fh.readline())
                except json.JSONDecodeError:
                    pass
        spec = header.get("model") or "?"
        if model_filter and model_filter not in spec:
            continue
        if since:
            recs = [r for r in recs if stamp(r["received_at"]) >= since]
        if not recs:
            continue
        sessions.append(
            {
                "id": stats_path.stem,
                "model": spec,
                "cwd": header.get("cwd") or "?",
                "recs": recs,
                "price": prices_for(spec, catalog, pricing),
                "transcript": transcript_path if transcript_path.exists() else None,
                "root": root,
            }
        )
    return sessions


def gap_label(minutes: float) -> str:
    for edge in GAP_BUCKETS:
        if minutes < edge:
            return f"<{edge}m"
    return "huge"


def classify(sessions: list[dict[str, Any]]) -> None:
    """Tag every request with why its uncached tokens were not served from cache.

    Sets `waste` (uncached tokens beyond newly appended content) and `waste_kind`
    on each record: new content is the growth of the prompt since the previous
    request plus that request's response; anything else uncached is a re-read.
    """
    for sess in sessions:
        recs = sess["recs"]
        for i, rec in enumerate(recs):
            rec["prompt"] = rec["input"] + rec["cache_read"]
            rec["cost"] = request_cost(rec, sess["price"]) if rec.get("cost") is None else rec["cost"]
            rec["waste"] = 0
            rec["waste_kind"] = ""
            rec["idle_min"] = 0.0
            if i == 0:
                rec["waste_kind"] = "session start"
                rec["waste"] = rec["input"]
                continue
            prev = recs[i - 1]
            rec["idle_min"] = max(0.0, (stamp(rec["received_at"]) - stamp(prev["received_at"])).total_seconds() - rec["api_duration_ms"] / 1000) / 60
            growth = rec["prompt"] - prev["prompt"] - prev["output"]
            waste = max(0, rec["input"] - max(0, growth))
            rec["waste"] = waste
            if rec["prompt"] < SHRINK_RATIO * prev["prompt"]:
                kind = "post-compaction"
            elif waste < rec["prompt"] / 20:
                kind = ""
            elif rec["idle_min"] >= GAP_BUCKETS[0]:
                kind = f"idle {gap_label(rec['idle_min'])}"
            else:
                kind = "mid-run"
            rec["waste_kind"] = kind


def new_task(sess: dict[str, Any]) -> Task:
    return Task(session=sess["id"], model=sess["model"], recs=[], tools=Counter(), errors=0)


def tasks(sessions: list[dict[str, Any]]) -> list[Task]:
    """Group requests into tasks: a human turn and the rounds it triggered."""
    out: list[Task] = []
    for sess in sessions:
        current: Task | None = None
        for rec in sess["recs"]:
            if rec["human_turn"] and (current is None or current["recs"]):
                current = new_task(sess)
                out.append(current)
            if current is None:
                current = new_task(sess)
                out.append(current)
            current["recs"].append(rec)
            for call in rec["tool_calls"]:
                current["tools"][call["tool"]] += 1
                current["errors"] += bool(call.get("is_error"))
    return out


def total(recs: list[dict[str, Any]], key: str) -> int:
    return sum(r[key] for r in recs)


def quantiles(values: Sequence[float]) -> str:
    if not values:
        return "-"
    values = sorted(values)
    pick = lambda q: values[min(len(values) - 1, int(q * len(values)))]
    return f"p50 {pick(0.5):,.0f}  p90 {pick(0.9):,.0f}  max {values[-1]:,.0f}"


def billing_table(sessions: list[dict[str, Any]]) -> dict[str, tuple[int, float]]:
    """Tokens and cost per billing type, split with each session's own prices."""
    out: dict[str, tuple[int, float]] = {"uncached input": (0, 0.0), "cached input": (0, 0.0), "output": (0, 0.0)}
    for sess in sessions:
        if sess["price"] is None:
            continue
        for rec in sess["recs"]:
            for (name, _), tokens, rate in zip(out.items(), (rec["input"], rec["cache_read"], rec["output"]), sess["price"]):
                count, cost = out[name]
                out[name] = (count + tokens, cost + tokens * rate / MILLION)
    return out


def section_overview(sessions: list[dict[str, Any]], out: dict[str, Any]) -> None:
    recs = [r for s in sessions for r in s["recs"]]
    all_tasks = tasks(sessions)
    cost = sum(r["cost"] for r in recs)
    cache_read = total(recs, "cache_read")
    print(f"sessions {len(sessions)}  requests {len(recs)}  tasks {len(all_tasks)}")
    print(f"requests/task {quantiles([len(t['recs']) for t in all_tasks])}  mean {len(recs) / max(1, len(all_tasks)):.1f}")
    print(f"prompt tokens/request {quantiles([r['prompt'] for r in recs])}")
    print(f"cache hit (cached / all input) {cache_read / max(1, cache_read + total(recs, 'input')):.1%}")
    print(f"cost {UNIT}{cost:,.0f}  per task {UNIT}{cost / max(1, len(all_tasks)):.2f}")
    unpriced = sorted({s["model"] for s in sessions if s["price"] is None})
    if unpriced:
        print("no price found (cost is what the harness recorded, possibly 0):", unpriced)
    table = billing_table(sessions)
    priced = sum(c for _, c in table.values()) or 1.0
    print(f"{'billing type':16s} {'tokens':>14} {'cost':>10} {'share':>7}")
    for name, (tokens, paid) in table.items():
        print(f"{name:16s} {tokens:14,} {paid:10.0f} {paid / priced:7.1%}")
    out["billing"] = table
    out["overview"] = {
        "sessions": len(sessions),
        "requests": len(recs),
        "tasks": len(all_tasks),
        "input": total(recs, "input"),
        "cache_read": cache_read,
        "output": total(recs, "output"),
        "cost": cost,
    }


def section_warm(sessions: list[dict[str, Any]], out: dict[str, Any]) -> None:
    """Keep-warm pings never reach the turn-stats log or the ledger; the app
    log has one line per ping with the tokens it read back."""
    pings: Counter[str] = Counter()
    cached: Counter[str] = Counter()
    with (sessions[0]["root"].parent / "maki.log").open(errors="replace") as fh:
        for line in fh:
            if '"cache keep-alive sent"' not in line:
                continue
            try:
                fields = json.loads(line)["fields"]
            except (json.JSONDecodeError, KeyError):
                continue
            pings[fields.get("model", "?")] += 1
            cached[fields.get("model", "?")] += fields.get("cache_read", 0)
    print(f"{'model':20s} {'pings':>6} {'cached tokens':>14} {'cost':>10}")
    for model, count in pings.most_common():
        price = table_price(model, PLAN_PRICES if UNIT == "cr" else LIST_PRICES)
        paid = cached[model] * price[1] / MILLION if price else 0.0
        print(f"{model:20s} {count:6d} {cached[model]:14,} {paid:10.0f}")
    print(f"total {sum(pings.values())} pings, {sum(cached.values()):,} cached tokens")
    out["warm"] = {"pings": dict(pings), "cached": dict(cached)}


def section_models(sessions: list[dict[str, Any]], out: dict[str, Any]) -> None:
    rows = []
    for model, group in sorted(defaultdict(list, {m: [s for s in sessions if s["model"] == m] for m in {s["model"] for s in sessions}}).items()):
        recs = [r for s in group for r in s["recs"]]
        n_tasks = len(tasks(group))
        cost = sum(r["cost"] for r in recs)
        rows.append((model, len(group), len(recs), n_tasks, total(recs, "input"), total(recs, "cache_read"), total(recs, "output"), cost, cost / max(1, n_tasks)))
    print(f"{'model':44s} {'sess':>4} {'req':>5} {'tasks':>5} {'uncached':>9} {'cached':>10} {'output':>8} {'cost':>9} {'$/task':>8}")
    for row in sorted(rows, key=lambda r: -r[7]):
        print(f"{row[0]:44s} {row[1]:4d} {row[2]:5d} {row[3]:5d} {row[4] / MILLION:8.2f}M {row[5] / MILLION:9.2f}M {row[6] / MILLION:7.2f}M {row[7]:9.2f} {row[8]:8.3f}")
    out["models"] = rows


def section_tasks(sessions: list[dict[str, Any]], out: dict[str, Any]) -> None:
    all_tasks = tasks(sessions)
    costs = [sum(r["cost"] for r in t["recs"]) for t in all_tasks]
    rounds = [len(t["recs"]) for t in all_tasks]
    print("cost/task", quantiles(costs), f" mean {UNIT}{statistics.mean(costs):.0f}" if costs else "")
    print("rounds/task", quantiles(rounds))
    heavy = sorted(all_tasks, key=lambda t: -sum(r["cost"] for r in t["recs"]))[:10]
    print(f"top 10 tasks hold {sum(sum(r['cost'] for r in t['recs']) for t in heavy) / max(1e-9, sum(costs)):.0%} of cost; "
          f"tasks over 50 rounds hold {sum(sum(r['cost'] for r in t['recs']) for t in all_tasks if len(t['recs']) > 50) / max(1e-9, sum(costs)):.0%}")
    out["tasks"] = {"cost": costs, "rounds": rounds}


def section_cache(sessions: list[dict[str, Any]], out: dict[str, Any]) -> None:
    waste = Counter()
    waste_cost = defaultdict(float)
    idle_hit = defaultdict(lambda: [0, 0, 0])
    for sess in sessions:
        recs = sess["recs"]
        for i, rec in enumerate(recs):
            kind = rec["waste_kind"] or "new content"
            waste[kind] += rec["input"] if kind == "new content" else rec["waste"]
            waste_cost[kind] += (rec["input"] if kind == "new content" else rec["waste"]) * (sess["price"] or (0.0, 0.0, 0.0))[0] / MILLION
            if i and rec["human_turn"] and rec["waste_kind"] != "post-compaction":
                bucket = idle_hit[gap_label(rec["idle_min"])]
                bucket[0] += 1
                bucket[1] += rec["cache_read"] >= rec["prompt"] * 0.5
                bucket[2] += rec["prompt"] - rec["cache_read"]
    print(f"{'uncached input, by cause':24s} {'tokens':>12} {'share':>7} {'at list $':>10}")
    everything = sum(waste.values()) or 1
    for kind, tokens in waste.most_common():
        print(f"{kind:24s} {tokens:12,} {tokens / everything:7.1%} {waste_cost[kind]:10.2f}")
    print(f"{'cache survival by idle gap':24s} {'turns':>6} {'hit>=50%':>9} {'avg re-read':>12}")
    for edge in GAP_BUCKETS:
        row = idle_hit.get(f"<{edge}m")
        if row:
            print(f"{'<'+str(edge)+'m':24s} {row[0]:6d} {row[1] / row[0]:9.0%} {row[2] / row[0]:12,.0f}")
    out["cache"] = {"waste": dict(waste), "idle": {k: v for k, v in idle_hit.items()}}


def static_prefix(sess: dict[str, Any]) -> int | None:
    """Tokens of the session's first request that are not the user's message."""
    first = sess["recs"][0]
    if first["prompt"] <= STATIC_FLOOR or not sess["transcript"]:
        return None
    user_tokens = 0
    for rec in jsonl(sess["transcript"])[:50]:
        if rec.get("t") == "msg":
            m = rec["d"]
            if m["role"] == "user":
                for b in m["content"]:
                    user_tokens += len(b.get("text", "").encode()) // 4
                break
    return max(0, first["prompt"] - user_tokens)


def section_static(sessions: list[dict[str, Any]], out: dict[str, Any]) -> None:
    sizes = [s for s in (static_prefix(sess) for sess in sessions) if s]
    print("static prefix (tools + system + project instructions) per session:", quantiles([float(s) for s in sizes]))
    if sizes:
        recs = sum(len(s["recs"]) for s in sessions)
        print(f"share of all input tokens: {statistics.median(sizes) * recs / max(1, sum(total(s['recs'], 'prompt') for s in sessions)):.1%}")
    out["static"] = sizes


def section_tools(sessions: list[dict[str, Any]], out: dict[str, Any]) -> None:
    calls = Counter()
    errors = Counter()
    used = defaultdict(set)
    for sess in sessions:
        for rec in sess["recs"]:
            for call in rec["tool_calls"]:
                calls[call["tool"]] += 1
                errors[call["tool"]] += bool(call.get("is_error"))
                used[call["tool"]].add(sess["id"])
    n_sessions = max(1, len(sessions))
    print(f"{'tool':22s} {'calls':>6} {'errors':>6} {'err%':>6} {'sessions':>9}")
    for tool, n in calls.most_common():
        print(f"{tool:22s} {n:6d} {errors[tool]:6d} {errors[tool] / n:6.1%} {len(used[tool]) / n_sessions:9.0%}")
    out["tools"] = {t: (calls[t], errors[t], len(used[t])) for t in calls}


def section_context(sessions: list[dict[str, Any]], out: dict[str, Any]) -> None:
    edges = (50_000, 100_000, 200_000, 400_000, 800_000)
    cached = Counter()
    for sess in sessions:
        for rec in sess["recs"]:
            for edge in edges:
                if rec["prompt"] > edge:
                    cached[edge] += rec["cache_read"] + rec["input"]
    everything = sum(total(s["recs"], "prompt") for s in sessions) or 1
    print("input tokens re-sent on requests whose prompt exceeds:")
    for edge in edges:
        print(f"  {edge:>9,}  {cached[edge] / MILLION:9.2f}M  {cached[edge] / everything:7.1%}")
    out["context"] = dict(cached)


def tokenizer():
    try:
        import tiktoken  # ty: ignore[unresolved-import]

        enc = tiktoken.get_encoding("o200k_base")
        return lambda text: len(enc.encode(text))
    except Exception:  # noqa: BLE001 - any import or download failure falls back
        return lambda text: len(text.encode()) // 4


def block_source(role: str, block: dict[str, Any], tool_of: dict[str, str]) -> tuple[str, int] | None:
    kind = block.get("type")
    text = block.get("text") or block.get("thinking") or ""
    if kind == "tool_use":
        return "assistant tool args", len(json.dumps(block.get("input", {})))
    if kind == "tool_result":
        return SOURCE_GROUPS.get(tool_of.get(block.get("tool_use_id", ""), ""), "other tools"), len(block.get("content") or "")
    if kind == "image":
        return "images", 0
    if not text:
        return None
    return (f"assistant {'thinking' if kind == 'thinking' else 'text'}" if role == "assistant" else "user messages"), len(text)


def section_sources(sessions: list[dict[str, Any]], out: dict[str, Any]) -> None:
    """Re-send-weighted tokens by source: a history item is counted once per later request."""
    count = tokenizer()
    chars: dict[str, float] = defaultdict(float)
    assistant_out: dict[str, int] = defaultdict(int)
    skipped = 0
    static_requests = 0
    static_tokens = 0.0
    for sess in sessions:
        if not sess["transcript"]:
            skipped += 1
            continue
        msgs = [r["d"] for r in jsonl(sess["transcript"]) if r.get("t") == "msg"]
        if abs(len([m for m in msgs if m["role"] == "assistant"]) - len(sess["recs"])) > 5:
            skipped += 1  # transcript no longer matches the request log
            continue
        tool_of: dict[str, str] = {}
        live: list[tuple[str, float]] = []
        per_request: list[list[tuple[str, float]]] = []
        for m in msgs:
            role = m["role"]
            if role == "assistant":
                per_request.append(list(live))
            for b in m["content"]:
                if b.get("type") == "tool_use":
                    tool_of[b["id"]] = b["name"]
                if role == "user" and b.get("type") == "text" and COMPACTION_MARKER in b.get("text", ""):
                    live = []
                    continue
                src = block_source(role, b, tool_of)
                if src is None:
                    continue
                name, size = src
                tokens = count(b.get("text") or b.get("thinking") or b.get("content") or "") if size else 0
                if b.get("type") == "tool_use":
                    tokens = count(json.dumps(b.get("input", {})))
                live.append((name, tokens))
                if role == "assistant":
                    assistant_out[name] += tokens
        static = static_prefix(sess) or 0
        for req_items, rec in zip(per_request, sess["recs"]):
            weight = rec["prompt"] / max(1, sum(t for _, t in req_items) + static) if rec["prompt"] else 0
            re_read = rec["waste_kind"] not in ("", "new content", "session start")
            static_requests += 1
            static_tokens += static * weight * (2 if re_read else 1)
            for name, tokens in req_items:
                chars[name] += tokens * weight * (2 if re_read else 1)
    everything = static_tokens + sum(chars.values()) or 1
    print(f"{'source':22s} {'re-sent tokens':>14} {'share of input':>15}")
    print(f"{'static prefix':22s} {static_tokens:14,.0f} {static_tokens / everything:15.1%}")
    for name, tokens in sorted(chars.items(), key=lambda kv: -kv[1]):
        print(f"{name:22s} {tokens:14,.0f} {tokens / everything:15.1%}")
    total_out = sum(assistant_out.values()) or 1
    print(f"{'output by kind':22s} {'tokens':>14} {'share of output':>15}")
    for name, tokens in sorted(assistant_out.items(), key=lambda kv: -kv[1]):
        print(f"{name:22s} {tokens:14,.0f} {tokens / total_out:15.1%}")
    print(f"({skipped} sessions skipped: no transcript or one that no longer matches the request log)")
    out["sources"] = {"static": static_tokens, **chars}
    out["output"] = dict(assistant_out)


SECTIONS = {
    "overview": section_overview,
    "models": section_models,
    "tasks": section_tasks,
    "cache": section_cache,
    "static": section_static,
    "tools": section_tools,
    "context": section_context,
    "sources": section_sources,
    "warm": section_warm,
}


def main() -> int:
    global UNIT
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--state", default=str(DEFAULT_STATE_SESSIONS), help="sessions directory (default ~/.maki/sessions)")
    parser.add_argument("--sections", default=",".join(SECTIONS), help="comma-separated subset of: " + ", ".join(SECTIONS))
    parser.add_argument("--since", help="only requests received on/after this date, YYYY-MM-DD")
    parser.add_argument("--model", help="only sessions whose model spec contains this")
    parser.add_argument("--pricing", choices=("list", "plan"), default="list", help="price Z.AI Coding Plan sessions per token (list, default: pay-as-you-go dollars) or in plan credits at the peak-hour rate")
    parser.add_argument("--json", help="also write the aggregates to this file")
    args = parser.parse_args()
    UNIT = "cr" if args.pricing == "plan" else "$"
    since = datetime.fromisoformat(args.since).astimezone() if args.since else None
    sessions = load_sessions(Path(args.state).expanduser(), since, args.model, args.pricing)
    if not sessions:
        print("no turn-stats logs found", file=sys.stderr)
        return 1
    classify(sessions)
    out: dict[str, Any] = {}
    for name in args.sections.split(","):
        print(f"\n== {name}")
        SECTIONS[name](sessions, out)
    if args.json:
        Path(args.json).write_text(json.dumps(out, indent=1, default=str))
    return 0


if __name__ == "__main__":
    sys.exit(main())
