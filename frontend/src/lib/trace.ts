import type { GraphDescription, TraceEvent } from "../api/types";

export type SpanKind = "node" | "llm" | "tool" | "custom";
export type SpanStatus = "running" | "ok" | "error";

export interface Span {
  id: string;
  kind: SpanKind;
  name: string;
  nodePath: string | null;
  status: SpanStatus;
  start: TraceEvent;
  end?: TraceEvent;
  children: Span[];
  durationMs: number | null;
}

const kindOf = (type: string): SpanKind | null => {
  if (type.startsWith("node_")) return "node";
  if (type.startsWith("llm_")) return "llm";
  if (type.startsWith("tool_")) return "tool";
  if (type === "custom") return "custom";
  return null;
};

/** Rebuild the span tree (node > llm/tool/custom) from the flat event list. */
export function buildSpanTree(events: TraceEvent[]): Span[] {
  const spans = new Map<string, Span>();
  const roots: Span[] = [];

  for (const ev of events) {
    const kind = kindOf(ev.type);
    if (!kind || !ev.span_id) continue;
    const isStart = ev.type.endsWith("_started") || kind === "custom";
    if (isStart) {
      const span: Span = {
        id: ev.span_id,
        kind,
        name: ev.name,
        nodePath: ev.node_path,
        status: kind === "custom" ? "ok" : "running",
        start: ev,
        children: [],
        durationMs: null,
      };
      spans.set(ev.span_id, span);
      const parent = ev.parent_span_id ? spans.get(ev.parent_span_id) : undefined;
      (parent ? parent.children : roots).push(span);
    } else {
      const span = spans.get(ev.span_id);
      if (!span) continue;
      span.end = ev;
      span.status = ev.type.endsWith("_failed") ? "error" : "ok";
      span.durationMs = ev.duration_ms;
    }
  }
  return roots;
}

/** Middleware nodes of `create_agent` / deep agents are named `<Middleware>.before_model`, etc. */
export const isMiddlewareNode = (id: string) => /\.(before|after)_(agent|model)$/.test(id);

/**
 * The graph without its middleware nodes: each one is removed and its predecessors are
 * linked straight to its successors (e.g. `__start__ -> model`, `tools -> model`).
 */
export function hideMiddleware(graph: GraphDescription): GraphDescription {
  const hidden = graph.nodes.filter((n) => isMiddlewareNode(n.id)).map((n) => n.id);
  if (hidden.length === 0) return graph;
  let edges = graph.edges;
  for (const id of hidden) {
    const ins = edges.filter((e) => e.target === id && e.source !== id);
    const outs = edges.filter((e) => e.source === id && e.target !== id);
    edges = edges.filter((e) => e.source !== id && e.target !== id);
    for (const i of ins)
      for (const o of outs)
        if (i.source !== o.target)
          edges.push({ source: i.source, target: o.target, conditional: i.conditional || o.conditional, label: o.label ?? i.label });
  }
  const seen = new Set<string>();
  edges = edges.filter((e) => !seen.has(`${e.source}->${e.target}`) && !!seen.add(`${e.source}->${e.target}`));
  const hiddenSet = new Set(hidden);
  return { ...graph, nodes: graph.nodes.filter((n) => !hiddenSet.has(n.id)), edges };
}

/**
 * Graph node of the subagent called by a `task` tool span of a deep agent:
 * `task` run by "deep_researcher:tools" with `subagent_type: "fact_checker"`
 * -> "deep_researcher:subagents:fact_checker" (see `BaseGraph.describe()`).
 */
export function subagentNode(name: string, nodePath: string | null, payload: Record<string, any> | undefined): string | null {
  const type = payload?.input?.subagent_type;
  if (name !== "task" || !nodePath || !type) return null;
  const idx = nodePath.lastIndexOf(":");
  return idx < 0 ? null : `${nodePath.slice(0, idx)}:subagents:${type}`;
}

export interface NodeVisit {
  nodeId: string;
  order: number[]; // 1-based positions in the path
  status: SpanStatus;
}

/**
 * Ordered path of *leaf* graph nodes visited by the run, as ids of the graph
 * description ("router", "researcher:agent", ...). Container nodes of
 * subgraphs ("researcher") are skipped since their inner nodes are shown, and
 * so are nodes absent from the graph (inner steps of deep agent subagents,
 * hidden middleware). A subagent call (`task` tool) is a step on its subagent node.
 */
export function computePath(events: TraceEvent[], graph: GraphDescription | null) {
  const containers = new Set((graph?.nodes ?? []).map((n) => n.parent).filter(Boolean) as string[]);
  const path: string[] = [];
  const visits = new Map<string, NodeVisit>();
  const known = graph ? new Set(graph.nodes.map((n) => n.id)) : null;
  const subagentSpans = new Map<string, string>(); // `task` span -> subagent node

  const start = (nodeId: string) => {
    path.push(nodeId);
    const v = visits.get(nodeId) ?? { nodeId, order: [], status: "running" as SpanStatus };
    v.order.push(path.length);
    v.status = "running";
    visits.set(nodeId, v);
  };
  const end = (nodeId: string, failed: boolean) => {
    const v = visits.get(nodeId);
    if (v) v.status = failed ? "error" : "ok";
  };

  for (const ev of events) {
    if (ev.type === "tool_started") {
      const sub = subagentNode(ev.name, ev.node_path, ev.payload);
      if (sub && known?.has(sub) && ev.span_id) {
        subagentSpans.set(ev.span_id, sub);
        start(sub);
      }
      continue;
    }
    if (ev.type === "tool_completed" || ev.type === "tool_failed") {
      const sub = ev.span_id ? subagentSpans.get(ev.span_id) : undefined;
      if (sub) end(sub, ev.type === "tool_failed");
      continue;
    }
    if (!ev.node_path || containers.has(ev.node_path) || (known && !known.has(ev.node_path))) continue;
    if (ev.type === "node_started") start(ev.node_path);
    else if (ev.type === "node_completed" || ev.type === "node_failed") end(ev.node_path, ev.type === "node_failed");
  }
  return { path, visits };
}

/**
 * Edges traversed between consecutive nodes of the path. Transitions may go
 * through the implicit __start__/__end__ nodes of (sub)graphs, so we search
 * the shortest route whose intermediate nodes are only start/end nodes.
 */
export function traversedEdges(path: string[], graph: GraphDescription | null, finished: boolean): Set<string> {
  const result = new Set<string>();
  if (!graph || path.length === 0) return result;
  const kind = new Map(graph.nodes.map((n) => [n.id, n.kind]));
  const out = new Map<string, string[]>();
  for (const e of graph.edges) out.set(e.source, [...(out.get(e.source) ?? []), e.target]);

  const link = (from: string, to: string) => {
    const prev = new Map<string, string>([[from, ""]]);
    const queue = [from];
    while (queue.length) {
      const cur = queue.shift()!;
      if (cur === to) break;
      if (cur !== from && kind.get(cur) === "node") continue; // only pass through start/end
      for (const nxt of out.get(cur) ?? []) {
        if (!prev.has(nxt)) {
          prev.set(nxt, cur);
          queue.push(nxt);
        }
      }
    }
    if (!prev.has(to)) return;
    for (let cur = to; cur !== from; cur = prev.get(cur)!) result.add(`${prev.get(cur)}->${cur}`);
  };

  // A subagent returns to the `tools` node that called it (see `subagentNode`).
  const from = (node: string) => {
    const i = node.indexOf(":subagents:");
    if (i < 0) return node;
    const tools = `${node.slice(0, i)}:tools`;
    result.add(`${node}->${tools}`);
    return tools;
  };
  link("__start__", path[0]);
  for (let i = 1; i < path.length; i++) link(from(path[i - 1]), path[i]);
  if (finished) link(path[path.length - 1], "__end__");
  return result;
}

export function formatDuration(ms: number | null | undefined): string {
  if (ms == null) return "–";
  if (ms < 1000) return `${Math.round(ms)} ms`;
  if (ms < 60_000) return `${(ms / 1000).toFixed(1)} s`;
  return `${Math.floor(ms / 60_000)} min ${Math.round((ms % 60_000) / 1000)} s`;
}

export function formatTime(iso: string): string {
  return new Date(iso).toLocaleTimeString("en-GB", { hour: "2-digit", minute: "2-digit", second: "2-digit" });
}

export function timeAgo(iso: string): string {
  const s = (Date.now() - new Date(iso).getTime()) / 1000;
  if (s < 60) return "just now";
  if (s < 3600) return `${Math.floor(s / 60)} min ago`;
  if (s < 86400) return `${Math.floor(s / 3600)} h ago`;
  return new Date(iso).toLocaleDateString("en-GB");
}
