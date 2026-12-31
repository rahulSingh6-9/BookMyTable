"""Single primary assistant agent.

BookMyTable runs one LangGraph workflow (no secondary/multi-agent engine).
This module exposes the agent construction entry point used by the runtime.
"""
from __future__ import annotations

from typing import Any

from app.conversational_ai.graph import build_graph
from app.conversational_ai.state import GraphDependencies


def build_primary_agent(deps: GraphDependencies, checkpointer: Any = None):
    """Compile the single primary LangGraph assistant agent."""
    return build_graph(deps, checkpointer=checkpointer)


__all__ = ["build_primary_agent"]
