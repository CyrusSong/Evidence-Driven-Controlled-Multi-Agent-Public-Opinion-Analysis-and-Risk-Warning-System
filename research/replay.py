"""Replay two deterministic evidence sources through the SQLite review checkpoints."""
import asyncio
from collections import Counter
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import TypedDict

import aiosqlite
from langgraph.graph import END, START, StateGraph
from langgraph.checkpoint.sqlite.aio import AsyncSqliteSaver

from checkpoints import EVIDENCE_NODE, INITIAL_NODE, REVIEW_NODE, review_evidence, run_checkpointed_graph, workflow_status


class EvidenceState(TypedDict, total=False):
    task_id: str
    role: str
    query: str
    sections: list[dict]
    section_queries: list[str]
    section_evidence_records: list[list[dict]]
    reviewed_sources: list[str]


def make_graph(role, saver, calls):
    async def plan(state):
        return {"section_queries": [state["query"]]}

    async def retrieve(state):
        calls[role] += 1
        source = {"insight": "archived-filing", "media": "public-notice"}[role]
        return {
            "sections": [{"title": "事件背景"}],
            "section_evidence_records": [[{"document": {"source_name": source, "title": state["query"]}}]],
        }

    async def finish(state):
        return {"reviewed_sources": [record["document"]["source_name"]
                                     for group in state["section_evidence_records"] for record in group]}

    builder = StateGraph(EvidenceState)
    first, evidence = INITIAL_NODE[role], EVIDENCE_NODE[role]
    builder.add_node(first, plan)
    builder.add_node(evidence, retrieve)
    builder.add_node(REVIEW_NODE, review_evidence)
    builder.add_node("record_approval", finish)
    path = [START, first, evidence, REVIEW_NODE, "record_approval", END]
    for current, following in zip(path, path[1:]):
        builder.add_edge(current, following)
    return builder.compile(checkpointer=saver)


async def exercise(role, database, calls):
    query = "样例事件的材料范围"
    async with aiosqlite.connect(database) as connection:
        graph = make_graph(role, AsyncSqliteSaver(connection), calls)
        await run_checkpointed_graph(graph, "original", query, role, None, None)
        state = await workflow_status(graph, "original", role)
        assert state["status"] == "waiting_review"
        review_id = state["review"]["checkpoint_id"]
        initial_id = next(c["id"] for c in state["checkpoints"] if c["label"] == "重新检索证据")

    # Rebuild the graph on a fresh SQLite connection, as a restarted service would.
    async with aiosqlite.connect(database) as connection:
        graph = make_graph(role, AsyncSqliteSaver(connection), calls)
        completed = await run_checkpointed_graph(graph, "original", query, role, None, review_id)
        assert completed
        for task, source, expected_count in [("reuse", review_id, 1), ("refresh", initial_id, 2)]:
            await run_checkpointed_graph(graph, task, query, role, ("original", source), None)
            state = await workflow_status(graph, task, role)
            completed = await run_checkpointed_graph(graph, task, query, role, None, state["review"]["checkpoint_id"])
            assert completed
            assert calls[role] == expected_count
        assert (await workflow_status(graph, "original", role))["status"] == "completed"
    return f"{role}: initial 1, resume +0, reuse +0, refresh +1"


async def main():
    calls = Counter()
    with TemporaryDirectory() as directory:
        roles = ("insight", "media")
        for result in await asyncio.gather(*(
            exercise(role, Path(directory) / f"{role}.sqlite3", calls) for role in roles
        )):
            print(result)


if __name__ == "__main__":
    asyncio.run(main())
