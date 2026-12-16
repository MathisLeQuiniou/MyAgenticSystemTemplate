import { useState } from "react";
import type { Span } from "../lib/trace";
import { formatDuration, isMiddlewareNode, subagentNode } from "../lib/trace";

interface Props {
  spans: Span[];
  selectedSpan: string | null;
  onSelectSpan: (span: Span) => void;
  /** Only show spans of this graph node (and its children). */
  nodeFilter: string | null;
  tokens: Record<string, string>;
  /** Hide the spans of middleware nodes (their children are shown in their place). */
  hideMiddleware: boolean;
}

const KIND_LABEL = { node: "NODE", llm: "LLM", tool: "TOOL", custom: "EVENT" } as const;
const SKILL_TOOLS = new Set(["load_skill", "read_skill_file"]);

/** Badge + label of a span; skill loads get their own "SKILL" badge. */
function describe(span: Span): { badge: string; badgeClass: string; label: string } {
  if (span.kind === "tool" && SKILL_TOOLS.has(span.name)) {
    const input = span.start.payload.input ?? {};
    const label = span.name === "load_skill" ? String(input.name ?? "?") : `${input.name ?? "?"}/${input.path ?? "?"}`;
    return { badge: "SKILL", badgeClass: "kind-skill", label };
  }
  const label = span.kind === "node" && span.nodePath ? span.nodePath : span.name;
  return { badge: KIND_LABEL[span.kind], badgeClass: `kind-${span.kind}`, label };
}

/** Spans to display: hidden middleware spans are replaced by their children. */
function visible(spans: Span[], hide: boolean): Span[] {
  if (!hide) return spans;
  return spans.flatMap((s) => (s.kind === "node" && s.nodePath && isMiddlewareNode(s.nodePath) ? visible(s.children, hide) : [s]));
}

/** Does this span (or a descendant) call the subagent of graph node `filter` through `task`? */
function callsSubagent(span: Span, filter: string): boolean {
  if (span.kind === "tool" && subagentNode(span.name, span.nodePath, span.start.payload) === filter) return true;
  return span.children.some((c) => callsSubagent(c, filter));
}

function matchesFilter(span: Span, filter: string | null): boolean {
  if (!filter) return true;
  if (filter.includes(":subagents:")) return callsSubagent(span, filter);
  return span.nodePath === filter || filter.startsWith(span.nodePath + ":") || !!span.nodePath?.startsWith(filter + ":");
}

function SpanRow({ span, depth, props }: { span: Span; depth: number; props: Props }) {
  const [open, setOpen] = useState(true);
  const usage = span.end?.payload?.usage;
  const live = span.kind === "llm" && span.status === "running" ? props.tokens[span.id] : undefined;
  const children = visible(span.children, props.hideMiddleware).filter(
    // Steps run inside a tool (a subagent called by `task`) stay visible with their tool.
    (c) => c.kind !== "node" || span.kind === "tool" || matchesFilter(c, props.nodeFilter),
  );
  const { badge, badgeClass, label } = describe(span);

  return (
    <>
      <div
        className={`span-row status-${span.status} ${props.selectedSpan === span.id ? "selected" : ""}`}
        style={{ paddingLeft: 8 + depth * 18 }}
        onClick={() => props.onSelectSpan(span)}
      >
        <button
          className="toggle"
          style={{ visibility: children.length ? "visible" : "hidden" }}
          onClick={(e) => {
            e.stopPropagation();
            setOpen(!open);
          }}
        >
          {open ? "▾" : "▸"}
        </button>
        <span className={`kind ${badgeClass}`}>{badge}</span>
        <span className="span-name">{label}</span>
        {span.kind === "llm" && span.start.payload.agent && <span className="muted">· {span.start.payload.agent}</span>}
        <span className="spacer" />
        {usage?.total_tokens ? <span className="muted">{usage.total_tokens} tok</span> : null}
        <span className="duration">{span.status === "running" ? <span className="spinner" /> : formatDuration(span.durationMs)}</span>
      </div>
      {live && (
        <div className="live-tokens" style={{ marginLeft: 36 + depth * 18 }}>
          {live}
        </div>
      )}
      {open && children.map((c) => <SpanRow key={c.id} span={c} depth={depth + 1} props={props} />)}
    </>
  );
}

export function Timeline(props: Props) {
  const roots = visible(props.spans, props.hideMiddleware).filter((s) => matchesFilter(s, props.nodeFilter));
  if (roots.length === 0) return <div className="empty">No steps yet.</div>;
  return (
    <div className="timeline">
      {roots.map((s) => (
        <SpanRow key={s.id} span={s} depth={0} props={props} />
      ))}
    </div>
  );
}
