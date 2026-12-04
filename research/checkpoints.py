"""LangGraph checkpoints and the human review boundary for research roles."""
from typing import Any, Literal

from langgraph.types import Command, StateSnapshot, interrupt

ResearchRole = Literal["insight", "media"]

REVIEW_NODE = "review_evidence"
INITIAL_NODE = {"insight": "retrieve_evidence", "media": "plan_search"}
EVIDENCE_NODE = {"insight": "prepare_sections", "media": "search"}


def checkpoint_config(task_id: str, role: ResearchRole, checkpoint_id: str | None = None) -> dict:
    config = {"thread_id": f"research-v1:{task_id}:{role}"}
    if checkpoint_id is not None:
        config["checkpoint_id"] = checkpoint_id
    return {"configurable": config}


async def review_evidence(state: dict[str, Any]) -> dict:
    """Pause before the first chapter writes any output or notifies Host."""
    evidence_groups = state["section_evidence_records"]
    sections = []
    for section, evidence in zip(state["sections"], evidence_groups, strict=True):
        sources = []
        for record in evidence:
            document = record["document"]
            label = document.get("source_name") or document.get("platform")
            reference = document.get("title") or document.get("url")
            source = " · ".join(value for value in (label, reference) if value)
            source = " ".join(source.split())[:240]
            if source and source not in sources:
                sources.append(source)
            if len(sources) == 5:
                break
        sections.append({
            "title": section["title"],
            "evidence_count": len(evidence),
            "sources": sources,
        })
    if interrupt({"sections": sections}) is not True:
        raise ValueError("证据确认需要明确批准")
    return {}


def checkpoint_id(snapshot: StateSnapshot) -> str | None:
    return snapshot.config.get("configurable", {}).get("checkpoint_id")


def _history_label(snapshot: StateSnapshot, role: ResearchRole) -> str | None:
    if snapshot.next == (INITIAL_NODE[role],):
        return "重新检索证据"
    if snapshot.next == (REVIEW_NODE,):
        return "复用已检索证据"
    return None


async def workflow_status(graph, task_id: str, role: ResearchRole) -> dict:
    config = checkpoint_config(task_id, role)
    snapshot = await graph.aget_state(config)
    current_id = checkpoint_id(snapshot)
    status = "queued"
    review = None
    if current_id is not None:
        status = "running" if snapshot.next else "completed"
    if snapshot.interrupts and snapshot.next == (REVIEW_NODE,):
        status = "waiting_review"
        review = {"checkpoint_id": current_id, **snapshot.interrupts[0].value}

    history = []
    async for prior in graph.aget_state_history(config):
        label = _history_label(prior, role)
        if label is not None:
            history.append({"id": checkpoint_id(prior), "label": label, "created_at": prior.created_at})
    return {"status": status, "review": review, "checkpoints": history}


async def fork_snapshot(graph, task_id: str, role: ResearchRole, source_checkpoint_id: str) -> StateSnapshot:
    snapshot = await graph.aget_state(checkpoint_config(task_id, role, source_checkpoint_id))
    if checkpoint_id(snapshot) != source_checkpoint_id or not _history_label(snapshot, role):
        raise ValueError("当前检查点无法用于重新分析")
    return snapshot


async def run_checkpointed_graph(
    graph,
    task_id: str,
    query: str,
    role: ResearchRole,
    fork: tuple[str, str] | None,
    resume_checkpoint_id: str | None,
) -> bool:
    """Run only the active checkpoint and report whether it reached the end."""
    config = checkpoint_config(task_id, role)
    snapshot = await graph.aget_state(config)
    current_id = checkpoint_id(snapshot)
    if current_id is None:
        if resume_checkpoint_id is not None:
            return False
        initial = {"task_id": task_id, "query": query, "role": role}
        if fork is not None:
            parent = await fork_snapshot(graph, fork[0], role, fork[1])
            if parent.next == (REVIEW_NODE,):
                fields = ["sections", "section_evidence_records"]
                if role == "media":
                    fields.append("section_queries")
                seed = {**initial, **{field: parent.values[field] for field in fields}}
                await graph.aupdate_state(config, seed, as_node=EVIDENCE_NODE[role])
                initial = None
        graph_input = initial
    elif snapshot.interrupts:
        if snapshot.next != (REVIEW_NODE,) or resume_checkpoint_id != current_id:
            return False
        graph_input = Command(resume=True)
    elif snapshot.next:
        graph_input = None
    else:
        return False

    result = await graph.ainvoke(graph_input, config, durability="sync")
    return not result.get("__interrupt__")
