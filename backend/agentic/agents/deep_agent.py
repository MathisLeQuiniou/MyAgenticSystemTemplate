"""Deep agent: a `deepagents.create_deep_agent()` graph used as a node of a template graph.

    agent = DeepAgent("deep_researcher", prompt="deep_researcher", tools=[...], skills=["/skills/"])
    builder.add_node(agent.name, agent.as_node())

- Filesystem: virtual files in the graph state (`StateBackend`), and the
  `backend/skills/` folder mounted read-only under `/skills/`. Pass your own
  `backend=` / `permissions=` to change it.
- Prompt: `format_prompt(state)` fills `{placeholders}` from the state.
- Model: the run's `model_profile` (UI / API) > the agent's `model_profile` > default.
  Subagents without their own `model` use the same one.
- The compiled agent is cached and rebuilt only when the prompt or the model changes.
"""

from __future__ import annotations

import re
from collections.abc import Sequence
from typing import Any

from deepagents import FilesystemPermission, SubAgent, create_deep_agent
from deepagents.backends import CompositeBackend, FilesystemBackend, StateBackend
from langchain.agents.middleware import AgentMiddleware, TodoListMiddleware
from langchain_core.runnables import RunnableConfig
from langchain_core.tools import BaseTool
from langgraph.graph.state import CompiledStateGraph

from backend.agentic.agents.base import BaseAgent, load_prompt
from backend.config import SKILLS_DIR

_PLACEHOLDER_RE = re.compile(r"\{([A-Za-z_]\w*)\}")

# Virtual files in the state, skills folder on disk (read-only) under /skills/.
DEFAULT_BACKEND = CompositeBackend(
    default=StateBackend(),
    routes={"/skills/": FilesystemBackend(root_dir=SKILLS_DIR, virtual_mode=True)},
)
READ_ONLY_SKILLS = [FilesystemPermission(operations=["write"], paths=["/skills/**"], mode="deny")]


class DeepAgent(BaseAgent):
    """A deep agent (`deepagents`) built from the template's prompts, tools and model profiles.

    Args:
        name: node name in the parent graph.
        prompt: system prompt, `prompts/<name>.md` or plain text (`{placeholders}` filled from the state).
        tools: extra tools (local / MCP), added to the deep agent's built-in ones.
        skills: skill source folders in the agent's filesystem (e.g. `["/skills/"]`).
        subagents: `deepagents.SubAgent` specs, called through the `task` tool.
        middleware: extra LangChain agent middleware.
        planning: add `TodoListMiddleware` (`write_todos`), not a default of `create_deep_agent`.
        **deep_agent_kwargs: any other `create_deep_agent()` argument
            (`backend`, `permissions`, `memory`, `interrupt_on`, `response_format`...).
    """

    def __init__(
        self,
        name: str,
        prompt: str,
        tools: Sequence[BaseTool] = (),
        *,
        skills: Sequence[str] = (),
        subagents: Sequence[SubAgent] = (),
        middleware: Sequence[AgentMiddleware] = (),
        planning: bool = True,
        description: str = "",
        model_profile: str | None = None,
        **deep_agent_kwargs: Any,
    ) -> None:
        super().__init__(name, description, model_profile)
        self.prompt_template = load_prompt(prompt)
        self.tools = list(tools)
        self.skills = list(skills)
        self.subagents = list(subagents)
        self.middleware = [*([TodoListMiddleware()] if planning else []), *middleware]
        self.deep_agent_kwargs = {"backend": DEFAULT_BACKEND, "permissions": READ_ONLY_SKILLS, **deep_agent_kwargs}
        self._agent: CompiledStateGraph | None = None
        self._agent_key: tuple[str, str | None] | None = None

    def format_prompt(self, state: dict[str, Any]) -> str:
        """Replace `{key}` with `state[key]` (unknown placeholders are left as is)."""
        return _PLACEHOLDER_RE.sub(lambda m: str(state.get(m.group(1), m.group(0))), self.prompt_template)

    def build(self, system_prompt: str, config: RunnableConfig | None = None) -> CompiledStateGraph:
        return create_deep_agent(
            model=self.get_model(config),
            tools=self.tools,
            system_prompt=system_prompt,
            skills=self.skills or None,
            subagents=self.subagents,
            middleware=self.middleware,
            name=self.name,
            **self.deep_agent_kwargs,
        )

    async def run(self, state: dict[str, Any], config: RunnableConfig) -> dict[str, Any]:
        system_prompt = self.format_prompt(state)
        key = (system_prompt, (config.get("configurable") or {}).get("model_profile"))
        if self._agent is None or key != self._agent_key:
            self._agent, self._agent_key = self.build(system_prompt, config), key
        return await self._agent.ainvoke(state, config)
