"""Example graph: a deep agent (`deepagents`) used as a node.

    START -> deep_researcher[model <-> tools (+ middleware nodes)] -> END

- `deep_researcher`: `DeepAgent` with the knowledge base tool only, plus the
  deep agent's built-in tools: files (`ls`, `read_file`, `write_file`,
  `edit_file`, `glob`, `grep`) and subagents (`task`). No planning
  (`write_todos`): its prompt (`prompts/deep_researcher.md`) fixes the
  procedure, research -> draft in `/outputs/draft.md` -> `fact_checker` ->
  final answer. Keeping the tool set small helps small local models follow it.
- Filesystem: virtual files in the state, `backend/skills/` under `/skills/`
  (read-only) and, opted in here, real files under `/outputs/` stored in
  `tmp/agents_fs/{thread_id}` (deleted with the last run of the thread).
- Subagent `fact_checker` (native `deepagents` `SubAgent` dict): checks the
  draft against the knowledge base and writes `/outputs/fact_check.md`. Its own
  tools are limited to the knowledge base (plus the built-in file tools); it
  gets the skills and the tool-call limit of `subagent_defaults`. Its
  description says it is mandatory: the main agent picks subagents from it.
- `DeepAgentHostState` keeps the deep agent's virtual `files` in the graph state (visible in `/state` and in the run output).

The deep agent is a node like any other: add routers, writers or other agents
around it with regular edges.
"""

from __future__ import annotations

from functools import partial

from langchain.agents.middleware import ToolCallLimitMiddleware
from langgraph.graph import END, START, StateGraph
from deepagents.backends import CompositeBackend, StateBackend
from deepagents.middleware.skills import SkillsMiddleware

from backend.agentic.agents import DeepAgent, default_backend
from backend.agentic.agents.deep_agent_backends import skills_backend
from backend.agentic.graphs.base import BaseGraph
from backend.agentic.graphs.graphs_registry import register_graph
from backend.agentic.states import DeepAgentHostState

FACT_CHECKER_PROMPT = """\
You are a fact checker. You receive the path of a draft answer (for example `/outputs/draft.md`).

1. Read the draft with `read_file`.
2. For each factual claim of the draft, call `search_knowledge_base` to verify it.
3. Save your report with `write_file` to `/outputs/fact_check.md`: one line per claim,
   `- <claim> | supported / contradicted / not found | <source>`.
4. Return the same report as your final message.

Never rewrite the draft yourself and never answer from your own knowledge.
"""

_SKILLS_SYSTEM_PROMPT = """\
## DeepResearcher Skills
{skills_locations}, {skills_load_warnings}
{skills_list}
"""


@register_graph
class DeepResearchAssistantGraph(BaseGraph):
    name = "deep_research_assistant"
    description = "Deep agent that researches the knowledge base, saves a draft, has it fact-checked by a subagent, then answers."
    state_schema = DeepAgentHostState

    def build(self) -> StateGraph:
        # subagents
        fact_checker = {
            "name": "fact_checker",
            "description": (
                "MANDATORY before every final answer. Give it the path of the saved draft "
                "(e.g. /outputs/draft.md): it checks each claim against the knowledge base, "
                "saves a report to /outputs/fact_check.md and returns it."
            ),
            "system_prompt": FACT_CHECKER_PROMPT,
            "tools": self.tools.get("search_knowledge_base"),
        }

        # backend
        graph_backend = partial(default_backend, workspace="/outputs/")

        # skills
        graph_skills =  SkillsMiddleware(
            backend=CompositeBackend(default=StateBackend(), routes={"/skills/": skills_backend()}),
            sources=["/skills/"],
            system_prompt=_SKILLS_SYSTEM_PROMPT,
        )

        # deep agent
        researcher = DeepAgent(
            "deep_researcher",
            prompt="deep_researcher",
            tools=self.tools.get("search_knowledge_base"),
            planning=False,
            middleware=[graph_skills],
            backend=graph_backend,
            subagents=[fact_checker],
            subagent_defaults={
                "middleware": [lambda: ToolCallLimitMiddleware(run_limit=10), graph_skills],
            },
        )

        # graph
        builder = StateGraph(self.state_schema)
        builder.add_node(researcher.name, researcher.as_node())
        builder.add_edge(START, researcher.name)
        builder.add_edge(researcher.name, END)
        return builder
