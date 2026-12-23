"""Run one live LLM plan without a validation bank or relevance judgments."""

from contextlib import closing
from datetime import datetime
from pathlib import Path
from time import perf_counter

from pauk.settings import Settings

from .entities import load_department_index, load_person_index
from .llm import make_client
from .llm_baseline import Plan, plan_question
from .t2c_run import Cypher, _write_json, normalize


def retrieve(question: str, plan: Plan, config: Settings, top_k: int, folder: Path) -> dict[str, list[str]]:
    """Use the full@qwen3:hybrid:en+kw baseline, retaining only ranked IDs."""
    from pauk.rag.retrieve import Rag

    if not plan.rag:
        raise ValueError("Missing semantic request")
    keywords = plan.rag.keywords
    with closing(Rag(config)) as rag:
        hits = rag.retrieve(question, profile="full", model="qwen3", mode="hybrid", k=top_k,
                            bm25_query=keywords, dense_query=keywords)
        weak = rag.weak_labels(hits, "qwen3")
        for label in weak:
            hits[label] = []
        ids = {
            "publications": [hit.id for hit in hits.get("Publication", [])],
            "repositories": [hit.id for hit in hits.get("Repository", [])],
        }
        if "persons" in plan.rag.targets or plan.rag_param == "persons":
            ids["persons"] = [p["id"] for p in rag.experts(hits, top_n=top_k, only_itmo=True)]
    _write_json(folder / "retrieval.json", {"variant": "full@qwen3:hybrid:en+kw", "weak": weak, "ids": ids})
    return ids


def execute(question: str, plan: Plan, config: Settings, top_k: int, folder: Path) -> dict:
    params = {}
    loaders = {"person": load_person_index, "department": load_department_index}
    indexes = {}
    for entity in plan.entities:
        if entity.kind not in indexes:
            indexes[entity.kind] = loaders[entity.kind](config.search_dir)
        best = indexes[entity.kind].resolve(entity.name).best
        if best is None:
            raise ValueError(f"Entity not found: {entity.name}")
        params[entity.param] = best.id

    if plan.type in ("rag", "mixed"):
        ids = retrieve(question, plan, config, top_k, folder)
        if plan.type == "rag":
            return {target: ids[target] for target in plan.rag.targets}
        params[plan.rag_param] = ids[plan.rag_param]

    _write_json(folder / "params.json", params)
    with closing(Cypher(config, timeout=30.0)) as cypher:
        rows, _, error = cypher.run(plan.cypher, params)
    if rows is None:
        raise RuntimeError(error)
    return normalize(rows, plan.answer_type)


def ask(question: str, config: Settings, top_k: int = 50) -> dict:
    """Persist each completed stage so a failed run can also be inspected."""
    question = question.strip()
    if not question or top_k < 1:
        raise ValueError("A nonempty question and positive --top-k are required")
    start = perf_counter()
    folder = config.search_dir / "runs" / datetime.now().strftime("%Y-%m-%d_%H-%M-%S_%f")
    folder.mkdir(parents=True)
    summary = {"run": str(folder), "top_k": top_k}
    try:
        _write_json(folder / "question.json", {"question": question})
        client = make_client(config)
        summary["model"] = client.model
        result = plan_question(client, question)
        if result.plan is None:
            raise ValueError(result.error or "Invalid plan")
        plan = result.plan
        summary["type"] = plan.type
        _write_json(folder / "plan.json", plan.model_dump())
        answer = execute(question, plan, config, top_k, folder)
        _write_json(folder / "answer.json", answer)
        return {"run": str(folder), "type": plan.type, "answer": answer}
    except Exception as exc:
        summary["error"] = str(exc)
        raise RuntimeError(f"Search failed ({folder}): {exc}") from exc
    finally:
        summary["seconds"] = round(perf_counter() - start, 3)
        _write_json(folder / "run.json", summary)
