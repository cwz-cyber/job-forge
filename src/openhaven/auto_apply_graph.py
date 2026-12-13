from __future__ import annotations

from typing import Any, Callable, TypedDict

from langgraph.graph import END, START, StateGraph


class AutoApplyState(TypedDict, total=False):
    prepared: bool
    flow: dict[str, Any]
    result: dict[str, str]


def build_auto_apply_graph(
    check_cancelled: Callable[[], None],
    parse_flow: Callable[[], dict[str, Any]],
    apply: Callable[[], dict[str, str]],
):
    def prepare(_: AutoApplyState) -> AutoApplyState:
        check_cancelled()
        return {"prepared": True}

    def parse(_: AutoApplyState) -> AutoApplyState:
        return {"flow": parse_flow()}

    def run(_: AutoApplyState) -> AutoApplyState:
        return {"result": apply()}

    graph = StateGraph(AutoApplyState)
    graph.add_node("prepare", prepare)
    graph.add_node("parse_flow", parse)
    graph.add_node("apply", run)
    graph.add_edge(START, "prepare")
    graph.add_edge("prepare", "parse_flow")
    graph.add_edge("parse_flow", "apply")
    graph.add_edge("apply", END)
    return graph.compile()
