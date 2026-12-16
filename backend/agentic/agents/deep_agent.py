"""Deep agent: a `deepagents.create_deep_agent()` graph used as a node of a template graph.

    agent = DeepAgent("deep_researcher", prompt="deep_researcher", tools=[...], skills=["/skills/"])
    builder.add_node(agent.name, agent.as_node())

The deep agent is built at the start of every run (~10 ms), from the run's
config: this is how the backend gets the run's `thread_id`, which is not known
when the graph is compiled.

- Filesystem (`backend=`): a backend instance, or a function `(thread_id) -> backend`.
  Default: `default_backend` = virtual files in the graph state + `backend/skills/`
  under `/skills/` (read-only). `partial(default_backend, workspace="/workspace/")`
  adds real files in `tmp/agents_fs/{thread_id}`; `StateBackend()` keeps only the state.
  See `deep_agent_backends.py`.
- Middleware (`middleware=`): instances or factories (`TodoListMiddleware`,
  `lambda: MyMiddleware(...)`). Factories give each run fresh instances: use them
  for middleware that keep state.
- Interpreter (`interpreter=True`): `langchain_quickjs.CodeInterpreterMiddleware`
  (`eval` tool running JavaScript), or pass your own instance / factory.
- Subagents (`subagents=`): native `deepagents` specs (`SubAgent` dicts,
  `CompiledSubAgent`, `AsyncSubAgent`) or `DeepAgent` instances. In a `SubAgent`
  dict, `system_prompt` can name a `prompts/<name>.md` file and `middleware` can
  hold factories. `subagent_defaults` pre-fills the native keys of every subagent
  (see `DeepAgent`).
- Prompt: `format_prompt(state)` fills `{placeholders}` from the state.
- Model: the run's `model_profile` (UI / API) > the agent's `model_profile` > default.
  Subagents without their own `model` use the same one.
"""

from __future__ import annotations

import re
from collections.abc import Callable, Mapping, Sequence
from typing import Any, Union

from deepagents import CompiledSubAgent, FilesystemPermission, SubAgent, create_deep_agent
from deepagents.backends import CompositeBackend, StateBackend
from deepagents.backends.protocol import BackendProtocol
from deepagents.middleware.async_subagents import AsyncSubAgent
from langchain.agents.middleware import AgentMiddleware, TodoListMiddleware
from langchain_core.runnables import RunnableConfig
from langchain_core.tools import BaseTool
from langgraph.graph.state import CompiledStateGraph
from langchain_quickjs import CodeInterpreterMiddleware

from backend.agentic.agents.base import BaseAgent, load_prompt
from backend.agentic.agents.deep_agent_backends import SKILLS_ROUTE, default_backend

_PLACEHOLDER_RE = re.compile(r"\{([A-Za-z_]\w*)\}")

BackendSpec = Union[BackendProtocol, Callable[[Union[str, None]], BackendProtocol]]
MiddlewareSpec = Union[AgentMiddleware, Callable[[], AgentMiddleware]]
SubAgentSpec = Union[SubAgent, CompiledSubAgent, AsyncSubAgent, "DeepAgent"]

READ_ONLY_SKILLS = [FilesystemPermission(operations=["write"], paths=[f"{SKILLS_ROUTE}**"], mode="deny")]

# `subagent_defaults` keys that a `DeepAgent` used as a subagent passes to `create_deep_agent()`.
_DEEP_AGENT_DEFAULT_KWARGS = ("permissions", "interrupt_on", "response_format")

_TODOS_SYSTEM_PROMPT = """\
## `write_todos``
Use for complex multi-step objectives only. Break the objectives into steps, \
track progress, and mark each todo as completed immediatly when done. Do not batch completions.\

DO NOT USE for simple few-step objectives - complete them directly. Writing todos costs time/tokens.

### Usage notes
- Call once at a time, never in parallel
- Revise the list as needed when new info appears

### Finishing
When all work is done, make your last write_todos call, then in the next message give the final answer. \
Start the final message with the substantive result, not a completion confirmation.
"""


def make_middleware(spec: MiddlewareSpec) -> AgentMiddleware:
    """An instance is returned as is; a factory (class, function, lambda) is called."""
    if isinstance(spec, AgentMiddleware):
        return spec
    if callable(spec):
        middleware = spec()
        if isinstance(middleware, AgentMiddleware):
            return middleware
    raise TypeError(f"expected an AgentMiddleware or a factory returning one, got {spec!r}")


def merge_middleware(*groups: Sequence[MiddlewareSpec]) -> list[AgentMiddleware]:
    """Instantiate and concatenate; on a name clash the first one wins (`create_agent` refuses duplicates)."""
    merged: dict[str, AgentMiddleware] = {}
    for group in groups:
        for spec in group:
            middleware = make_middleware(spec)
            merged.setdefault(middleware.name, middleware)
    return list(merged.values())


def thread_id_of(config: RunnableConfig | None) -> str | None:
    return ((config or {}).get("configurable") or {}).get("thread_id")

def _code_interpreter() -> AgentMiddleware:
    """`eval` tool (JavaScript in QuickJS). `mode="turn"`: the deep agent runs as a node and its
    private state (where the interpreter snapshot lives) does not reach the parent graph, so the
    interpreter is reset at each turn of the thread."""
    try:
        interpreter = CodeInterpreterMiddleware(mode="turn")
    except ImportError as exc:  # pragma: no cover - optional dependency
        raise ImportError('interpreter=True needs langchain-quickjs: pip install "deepagents[quickjs]"') from exc
    return interpreter


class DeepAgent(BaseAgent):
    """A deep agent (`deepagents`) built from the template's prompts, tools and model profiles.

    Args:
        name: node name in the parent graph (and subagent name when used as one).
        prompt: system prompt, `prompts/<name>.md` or plain text (`{placeholders}` filled from the state).
        tools: extra tools (local / MCP), added to the deep agent's built-in ones.
        skills: skill source folders in the agent's filesystem (e.g. `["/skills/"]`).
        subagents: called through the `task` tool. Native `deepagents` specs
            (`SubAgent` dict, `CompiledSubAgent`, `AsyncSubAgent`) or `DeepAgent` instances
            (built for each run, with the same thread). In a `SubAgent` dict, `system_prompt`
            goes through `load_prompt()` and `middleware` accepts factories.
        subagent_defaults: native `SubAgent` keys applied to every subagent of this agent
            (`SubAgent` dicts and `DeepAgent` instances; not to compiled, async or `fork`
            subagents, nor to the automatic `general-purpose` one).
            `middleware` is added to the subagent's own (the subagent wins on a name clash);
            other keys (`skills`, `permissions`, `interrupt_on`, `model`...) are only set
            when the subagent doesn't define them.
        middleware: extra agent middleware, instances or factories.
        planning: add `TodoListMiddleware` (`write_todos`), not a default of `create_deep_agent`.
        interpreter: `True` adds `CodeInterpreterMiddleware(mode="turn")` from `langchain-quickjs`
            (`eval` tool); pass an instance or a factory to configure it.
        backend: backend instance, or `(thread_id) -> backend` called at the start of each run.
            Default: `default_backend` (state + read-only `/skills/`).
        **deep_agent_kwargs: any other `create_deep_agent()` argument
            (`permissions`, `memory`, `interrupt_on`, `response_format`...).
    """

    def __init__(
        self,
        name: str,
        prompt: str,
        tools: Sequence[BaseTool] = (),
        *,
        skills: Sequence[str] = (),
        subagents: Sequence[SubAgentSpec] = (),
        subagent_defaults: Mapping[str, Any] | None = None,
        middleware: Sequence[MiddlewareSpec] = (),
        planning: bool = True,
        interpreter: bool | MiddlewareSpec = False,
        backend: BackendSpec = default_backend,
        description: str = "",
        model_profile: str | None = None,
        **deep_agent_kwargs: Any,
    ) -> None:
        super().__init__(name, description, model_profile)
        self.prompt_template = load_prompt(prompt)
        self.tools = list(tools)
        self.skills = list(skills)
        self.subagents = list(subagents)
        self.subagent_defaults = dict(subagent_defaults or {})
        self.middleware = list(middleware)
        self.planning = planning
        self.interpreter = interpreter
        self.backend = backend
        self.deep_agent_kwargs = deep_agent_kwargs
        for sub in self.subagents:
            if isinstance(sub, DeepAgent) and not sub.description:
                raise ValueError(f"DeepAgent '{sub.name}' is used as a subagent: give it a `description`")

    def format_prompt(self, state: dict[str, Any]) -> str:
        """Replace `{key}` with `state[key]` (unknown placeholders are left as is)."""
        return _PLACEHOLDER_RE.sub(lambda m: str(state.get(m.group(1), m.group(0))), self.prompt_template)

    # -- building ------------------------------------------------------------------
    def resolve_backend(self, thread_id: str | None) -> BackendProtocol:
        if isinstance(self.backend, BackendProtocol):
            return self.backend
        return self.backend(thread_id)

    def build(
        self,
        state: dict[str, Any],
        config: RunnableConfig | None = None,
        *,
        defaults: Mapping[str, Any] | None = None,
        backend: BackendProtocol | None = None,
    ) -> CompiledStateGraph:
        """Build the deep agent for one run. `defaults`: `subagent_defaults` of a parent `DeepAgent`.
        `backend`: overrides `self.backend` (used by `preview_graph()`)."""
        defaults = defaults or {}
        backend = backend or self.resolve_backend(thread_id_of(config))

        kwargs = dict(self.deep_agent_kwargs)
        for key in _DEEP_AGENT_DEFAULT_KWARGS:
            if key in defaults:
                kwargs.setdefault(key, defaults[key])
        if "permissions" not in kwargs and isinstance(backend, CompositeBackend) and SKILLS_ROUTE in backend.routes:
            kwargs["permissions"] = READ_ONLY_SKILLS

        return create_deep_agent(
            model=self.get_model(config),
            tools=self.tools,
            system_prompt=self.format_prompt(state),
            skills=(self.skills or defaults.get("skills")) or None,
            subagents=[self._subagent(spec, state, config) for spec in self.subagents],
            middleware=self._middleware(defaults.get("middleware", ())),
            backend=backend,
            name=self.name,
            **kwargs,
        )

    def _middleware(self, inherited: Sequence[MiddlewareSpec] = ()) -> list[AgentMiddleware]:
        builtin: list[MiddlewareSpec] = [TodoListMiddleware(system_prompt=_TODOS_SYSTEM_PROMPT)] if self.planning else []
        if self.interpreter:
            builtin.append(self.interpreter if self.interpreter is not True else _code_interpreter)
        # Order: built-in, own, inherited. On a name clash the agent's own middleware wins.
        own = merge_middleware(self.middleware)
        own_names = {m.name for m in own}
        builtin_mw = [m for m in merge_middleware(builtin) if m.name not in own_names]
        return merge_middleware(builtin_mw, own, inherited)

    def _subagent(self, spec: SubAgentSpec, state: dict[str, Any], config: RunnableConfig | None) -> Any:
        if isinstance(spec, DeepAgent):
            runnable = spec.build(state, config, defaults=self.subagent_defaults)
            return CompiledSubAgent(name=spec.name, description=spec.description, runnable=runnable)
        if "runnable" in spec or "graph_id" in spec:  # CompiledSubAgent / AsyncSubAgent: used as is
            return spec

        sub: dict[str, Any] = dict(spec)
        if isinstance(sub.get("system_prompt"), str):
            sub["system_prompt"] = load_prompt(sub["system_prompt"])
        own_middleware = sub.get("middleware", [])
        if sub.get("mode") == "fork":  # a fork already inherits the parent's middleware and skills
            inherited: Sequence[MiddlewareSpec] = ()
        else:
            inherited = self.subagent_defaults.get("middleware", ())
            for key, value in self.subagent_defaults.items():
                if key != "middleware":
                    sub.setdefault(key, value)
        if own_middleware or inherited:
            sub["middleware"] = merge_middleware(own_middleware, inherited)
        return sub

    # -- LangGraph node --------------------------------------------------------------
    async def run(self, state: dict[str, Any], config: RunnableConfig) -> dict[str, Any]:
        return await self.build(state, config).ainvoke(state, config)

    def as_node(self) -> Any:
        node = super().as_node()
        node.agent = self  # lets `BaseGraph.describe()` show the deep agent's inner graph
        return node

    # -- introspection for the frontend -------------------------------------------------
    def preview_graph(self) -> Any:
        """Inner graph of the deep agent (model, tools, middleware nodes) for `BaseGraph.describe()`.

        The real agent is built per run; this one is built without a run (empty state, no
        thread), with a state backend: the backend doesn't change the graph structure.
        """
        return self.build({}, None, backend=StateBackend()).get_graph(xray=True)

    def subagent_names(self) -> list[str]:
        """Names of the subagents callable through `task` (incl. the automatic `general-purpose`)."""
        names = [sub.name if isinstance(sub, DeepAgent) else sub["name"] for sub in self.subagents]
        if "general-purpose" not in names:
            names.insert(0, "general-purpose")
        return names
