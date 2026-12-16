"""Graph base class.

A graph = a LangGraph `StateGraph` + a name + input/output adapters. Subclass
`BaseGraph`, implement `build()` and decorate with `@register_graph`: the API
discovers it automatically and the frontend can run and trace it.
"""

from __future__ import annotations

from abc import ABC, abstractmethod
from typing import Any, ClassVar

from langchain_core.messages import AIMessage, HumanMessage
from langgraph.checkpoint.base import BaseCheckpointSaver
from langgraph.graph import StateGraph
from langgraph.graph.state import CompiledStateGraph

from backend.agentic.skills import SkillRegistry
from backend.agentic.states import BaseState
from backend.agentic.tools import ToolRegistry
from backend.schemas import GraphDescription, GraphEdge, GraphNode
from backend.utils import to_jsonable


class BaseGraph(ABC):
    name: ClassVar[str]
    description: ClassVar[str] = ""
    state_schema: ClassVar[type] = BaseState

    def __init__(self, tools: ToolRegistry, skills: SkillRegistry) -> None:
        self.tools = tools
        self.skills = skills
        self._compiled: CompiledStateGraph | None = None

    # -- to implement --------------------------------------------------------
    @abstractmethod
    def build(self) -> StateGraph:
        """Return the (uncompiled) StateGraph: add agents as nodes and wire edges."""

    # -- input / output adapters (override if your graph needs more) ---------
    def build_input(self, payload: dict[str, Any]) -> dict[str, Any]:
        """API payload -> initial state. Default: {'message': str, 'state': {...}}."""
        state = dict(payload.get("state") or {})
        if payload.get("message"):
            state["messages"] = [HumanMessage(content=str(payload["message"]))]
        return state

    def build_output(self, final_state: dict[str, Any]) -> dict[str, Any]:
        """Final state -> what is stored as the run output and shown in the UI."""
        answer = next(
            (m.content for m in reversed(final_state.get("messages", [])) if isinstance(m, AIMessage) and m.content),
            None,
        )
        return {"answer": answer, "state": to_jsonable(final_state, max_chars=5000)}

    # -- compilation -------------------------------------------------------------
    def compile(self, checkpointer: BaseCheckpointSaver | None = None) -> CompiledStateGraph:
        self._compiled = self.build().compile(checkpointer=checkpointer, name=self.name)
        return self._compiled

    @property
    def compiled(self) -> CompiledStateGraph:
        if self._compiled is None:
            raise RuntimeError(f"Graph '{self.name}' is not compiled; call compile() first.")
        return self._compiled

    # -- introspection for the frontend --------------------------------------------
    def describe(self) -> GraphDescription:
        """Describe the compiled graph (nodes, edges, mermaid) for the frontend.

        Node ids come from `get_graph(xray=True)`: subgraph nodes are prefixed with
        their parent, e.g. "researcher:tools". `backend.services.tracing` derives the
        `node_path` of trace events with the same convention (`node_path_from_ns`),
        so the frontend can map events onto this graph: keep both in sync.
        """
        g = self.compiled.get_graph(xray=True)
        self._expand_deep_agents(g)
        nodes: list[GraphNode] = []
        for node_id, node in g.nodes.items():
            kind = "start" if node_id.endswith("__start__") else "end" if node_id.endswith("__end__") else "node"
            parent = node_id.rsplit(":", 1)[0] if ":" in node_id else None
            label = node_id.rsplit(":", 1)[-1]
            nodes.append(GraphNode(id=node_id, label=label, parent=parent, kind=kind))
        edges = [
            GraphEdge(source=e.source, target=e.target, conditional=e.conditional, label=str(e.data) if e.data else None)
            for e in g.edges
        ]
        try:
            mermaid = g.draw_mermaid()
        except Exception:  # noqa: BLE001
            mermaid = None
        return GraphDescription(name=self.name, description=self.description, nodes=nodes, edges=edges, mermaid=mermaid)

    def _expand_deep_agents(self, g: Any) -> None:
        """Replace each deep agent node by its inner graph, like `xray` does for compiled subgraphs.

        A `DeepAgent` is built at every run, so `get_graph(xray=True)` only sees a function:
        its node carries the agent (`DeepAgent.as_node`), whose `preview_graph()` gives the
        structure. Its subagents are added as `<agent>:subagents:<name>` nodes, linked to the
        agent's `tools` node (they run inside the `task` tool). On any error the node stays as is.
        """
        for name, spec in self.compiled.builder.nodes.items():
            runnable = spec.runnable
            agent = getattr(getattr(runnable, "afunc", None), "agent", None) or getattr(getattr(runnable, "func", None), "agent", None)
            if agent is None or not hasattr(agent, "preview_graph") or name not in g.nodes:
                continue
            try:
                sub = agent.preview_graph()
            except Exception:  # noqa: BLE001 - keep the single node
                continue
            if len(sub.nodes) <= 1 or not sub.first_node() or not sub.last_node():
                continue
            sub.trim_first_node()
            sub.trim_last_node()
            g.nodes.pop(name)
            first, last = g.extend(sub, prefix=name)
            for idx, edge in enumerate(g.edges):
                if edge.source == name:
                    edge = edge.copy(source=last.id)
                if edge.target == name:
                    edge = edge.copy(target=first.id)
                g.edges[idx] = edge
            tools = g.nodes.get(f"{name}:tools")
            if tools is None:
                continue
            for sub_name in agent.subagent_names():
                node = g.add_node(None, f"{name}:subagents:{sub_name}")
                g.add_edge(tools, node, conditional=True)
                g.add_edge(node, tools, conditional=True)
