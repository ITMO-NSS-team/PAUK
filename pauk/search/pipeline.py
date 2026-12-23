"""One question end to end: plan → entry points → subgraph → ranking → answer."""

from __future__ import annotations

import json
import logging
import os
import time
from collections import Counter, defaultdict
from dataclasses import dataclass, field, replace
from datetime import datetime
from operator import eq, ge, gt, le, lt, ne
from typing import Any

from pauk.settings import Settings, settings

from . import templates
from .entities import Resolution, load_department_index, load_person_index
from .llm import LLMError, compose_answer, make_client, parse_question
from .plan import QueryPlan, fallback_plan
from .ranking import preset, rank, trim
from .reader import GraphReader
from .retrieval import Collection, Embedder, Hit, Mode

logger = logging.getLogger(__name__)
_COMPARISONS = {"eq": eq, "ne": ne, "gt": gt, "gte": ge, "lt": lt, "lte": le}
# log_file_path = os.path.join("pauk/search/logs", f"pipeline.log")
timestamp = datetime.now().strftime("%Y-%m-%d_%H-%M-%S")
log_file_path = os.path.join("pauk/search/logs", f"{timestamp}-pipeline.log")

@dataclass
class AskOptions:
    retrieval_mode: Mode = "hybrid"
    ranking: str = "graph"  # "graph" or "authorship", see ranking.PRESETS
    llm_parse: bool = True
    llm_answer: bool = True
    top_k_publications: int = 100
    top_k_repositories: int = 30
    min_score: float = 0.0  # drop entry points below this relevance
    top_n: int = 10
    plan: QueryPlan | None = None  # a ready plan skips LLM №1 (manual runs, evaluation)


@dataclass
class _Timer:
    marks: dict[str, float] = field(default_factory=dict)
    start: float = field(default_factory=time.perf_counter)

    def mark(self, name: str) -> None:
        now = time.perf_counter()
        self.marks[name] = round(now - self.start, 3)
        self.start = now


class Engine:
    def __init__(self, config: Settings | None = None) -> None:
        self.config = config or settings
        data_dir = self.config.search_dir
        if not (data_dir / "manifest.json").exists():
            raise FileNotFoundError(f"no search index in {data_dir}; build it first: pauk search build-index")
        self.manifest = json.loads((data_dir / "manifest.json").read_text(encoding="utf-8"))
        self.graph = GraphReader(self.config)
        self.publications = Collection.load(data_dir, "publications")
        self.repositories = Collection.load(data_dir, "repositories")
        self.pub_titles = {
            row["id"]: row.get("title")
            for row in json.loads((data_dir / "publications.json").read_text(encoding="utf-8"))
        }
        self.persons = load_person_index(data_dir)
        self.departments = load_department_index(data_dir)
        self.embedder = Embedder(self.manifest["embedding_model"])
        self.llm = make_client(self.config)

    def close(self) -> None:
        self.graph.close()

    def ask(
        self, question: str, options: AskOptions | None = None, *, expected_template: str | None = None,
    ) -> dict[str, Any]:
        options = options or AskOptions()
        timer = _Timer()
        notes: list[str] = []
        trace: dict[str, Any] = {}

        if options.plan is not None:
            plan = options.plan
        elif options.llm_parse:
            plan, trace["parse"] = parse_question(self.llm, question)
            if "fallback" in trace["parse"]:
                notes.append("LLM не разобрала вопрос, выполнен поиск по теме всего вопроса.")
        else:
            plan = fallback_plan(question)
        timer.mark("parse")

        resolutions = [self._resolve(entity.kind, entity.name) for entity in plan.entities]
        anchor = next((r for r in resolutions if r.best), None)
        for resolution in resolutions:
            if not resolution.best:
                notes.append(f"Не найдено в графе: «{resolution.query}».")
            elif resolution.ambiguous:
                options_text = "; ".join(c.label for c in resolution.candidates[:5])
                notes.append(f"Имя «{resolution.query}» неоднозначно, выбран «{resolution.best.label}». "
                             f"Другие варианты: {options_text}.")
        timer.mark("entities")

        counts: dict[str, Any] = {}
        hits: list[Hit] = []
        data: dict[str, Any] = {}
        pub_rel: dict[str, float] = {}
        repo_rel: dict[str, float] = {}

        logger.info("Resolved entities: %s",  resolutions)
        if any(not res.candidates for res in resolutions):
            logger.error("One or more resolutions have empty candidates list" )
            raise ValueError("One or more resolutions have empty candidates list.")

        logger.info("Complete parsed plan: %s", plan)
        if expected_template is not None and plan.template != expected_template:
            logger.error("Parse to not expected template")
            notes.append(f"Parsed not to expected template={expected_template}, LLM suggested template={plan.template}")
            raise ValueError(f"Parsed not to expected template={expected_template}, LLM suggested template={plan.template}")


        if plan.template in ("1", "2", "3", "4", "5"):
            # logger.info(plan)
            timer.mark("graph")
            answer_data, counts = self._execute_graph_template(plan, resolutions)
            timer.mark("ranking")

            answer = counts if counts is not None or plan.params.get("metric") == "ratio" else answer_data
            # if options.llm_answer:
            #     try:
            #         answer = compose_answer(self.llm, question, sections, notes)
            #     except LLMError as exc:
            #         notes.append(f"Текстовый ответ не получен: {exc}")
            timer.mark("answer")
            return self._result(question, plan, options, resolutions, hits, counts, answer, notes, trace,
                                timer)
        else:
            if anchor is None and (plan.type == "graph" or plan.template == "8"):
                return self._result(question, plan, options, resolutions, [], {}, None, notes, trace, timer)

            if plan.type == "graph":
                data, pub_rel, repo_rel, counts = self._profile(anchor, plan)
            else:
                if options.retrieval_mode != "bm25" and not self.embedder.available:
                    notes.append("Модель эмбеддингов не установлена (pip extra `search`), поиск выполнен только BM25.")
                    options = replace(options, retrieval_mode="bm25")
                mixed_template = plan.template in ("8", "9", "10")
                allowed = self._anchor_publications(anchor) if plan.type == "mixed" and not mixed_template else None
                hits = self.publications.search(options.retrieval_mode, plan.core, self.embedder,
                                                options.top_k_publications, allowed)
                repo_hits = [] if mixed_template or allowed is not None else self.repositories.search(
                    options.retrieval_mode, plan.core, self.embedder, options.top_k_repositories)
                pub_rel = {h.id: h.score for h in hits if h.score >= options.min_score}
                repo_rel = {h.id: h.score for h in repo_hits if h.score >= options.min_score}
                timer.mark("retrieval")
                trace["repository_hits"] = [{"id": h.id, "score": round(h.score, 4)} for h in repo_hits[:10]]
                if mixed_template:
                    dept_id = anchor.best.id if anchor and plan.template in ("8", "9") else None
                    data = templates.mixed_topic_subgraph(self.graph, plan, list(pub_rel), dept_id)
                else:
                    data = templates.topic_subgraph(self.graph, list(pub_rel), list(repo_rel))
            timer.mark("graph")

        ranking = preset(options.ranking)
        sections = trim(rank(data, pub_rel, repo_rel, plan, ranking), plan, options.top_n)
        if counts and (
                "counts" in plan.expected_values or plan.template in ("1", "2", "3", "4", "5") or plan.type == "graph"):
            sections["counts"] = counts
        timer.mark("ranking")

        # 5. Генерация текстового ответа через LLM №2[cite: 5, 11]
        answer = None
        if options.llm_answer:
            try:
                answer = compose_answer(self.llm, question, sections, notes)
            except LLMError as exc:
                notes.append(f"Текстовый ответ не получен: {exc}")
            timer.mark("answer")

        return self._result(question, plan, options, resolutions, hits, counts, answer, notes, trace, timer,
                            sections=sections)

    # resolves only 1-5 templates (only graph search)
    def _execute_graph_template(self, plan: QueryPlan, resolutions: list[Resolution]) -> tuple[
        dict[str, Any], int | float | dict | None]:
        logger.info("Executing graph template %s (subtype %s) with params %s", plan.template, plan.subtype,
                    plan.params)

        # 1. Получаем шаблон или словарь шаблонов из TEMPLATE_QUERIES
        template_def = templates.TEMPLATE_QUERIES.get((plan.template, plan.subtype))
        # if isinstance(template_def, dict): template_def = template_def.get([0])
        dept_resolution = next((res for res in resolutions if res.kind == 'department'), None)
        dept_flag = False

        person_resolution = next((res for res in resolutions if res.kind == 'person'), None)
        if (plan.template in {"1", "2", "4", "5"} or
                (plan.template == "3" and plan.subtype == "3e")):
            if ('by_dept' in plan.params or 'by_dept' in plan.params.values()) or dept_resolution:
                dept_flag = True
                template_def = template_def.get("by_dept")
                # logger.info("We're here, template_def: %s", template_def)
            else:
                template_def = template_def.get("itmo")

        logger.info("Template resolved: %s", template_def)
        if not template_def:
            logger.error("couldn't resolve template")
            raise ValueError(f"No cypher template found for template={plan.template}, subtype={plan.subtype}")

        # 3. Выбираем конкретный Cypher-запрос (by_dept или itmo)
        # if isinstance(template_def, dict):
        #     if dept_resolution and "by_dept" in template_def:
        #         cypher_query = template_def["by_dept"]
        #     else:
        #         cypher_query = template_def.get("itmo") or list(template_def.values())[0]
        # else:
        #     cypher_query = template_def
        # 4. Формируем словарь параметров для Cypher-запроса, учитывая фильтры и ID сущностей
        query_params: dict[str, Any] = {}
        # Прокидываем фильтры дат из плана
        if plan.filter:
            query_params["year_from"] = plan.filter.year_from
            query_params["year_to"] = plan.filter.year_to
        if plan.template == "4":
            query_params["person_id"] = None
        if plan.template == "3" and plan.subtype in {"3a", "3c", "3d"}:
            slots = plan.entity_slots()
            resolved_ids = {
                (entity.kind, entity.name): resolution.candidates[0].id
                for entity, resolution in zip(plan.entities, resolutions, strict=True)
            }
            person_ids = [resolved_ids[person.kind, person.name] for person in slots.person_ids]
            if plan.subtype == "3a":
                query_params["person_ids"] = person_ids
            else:
                query_params["partner_dept_id"] = resolved_ids["department", slots.partner_dept_id.name]
                if plan.subtype == "3c":
                    query_params["dept_id"] = resolved_ids["department", slots.dept_id.name]
                else:
                    query_params["person_id"] = person_ids[0]
        else:
            if dept_flag and dept_resolution.candidates:
                best_candidate = max(dept_resolution.candidates, key=lambda c: c.score)
                query_params["dept_id"] = best_candidate.id
            if person_resolution and person_resolution.candidates:
                best_candidate = max(person_resolution.candidates, key=lambda c: c.score)
                query_params["person_id"] = best_candidate.id

        # 5. Выполняем запрос через GraphReader
        # logger.info(f"template_def type = {type(template_def)}, value = {template_def}")
        logger.info("Running Cypher query:\n%s\nwith params: %s", template_def, query_params)
        raw_results = self.graph.read(template_def, **query_params)
        logger.info("Obtained raw results:\n%s\n", raw_results)
        filters = plan.params.get("filters", [])
        # Repository conditions must select contribution rows before deduplicating their people.
        if filters:
            raw_results = [row for row in raw_results if self._matches_filters(row, filters)]

        data = {
            "persons": {},
            "publications": {},
            "repositories": {},
            "departments": {}
        }

        contribution_keys = set()
        for row in raw_results:
            match row:
                case {"person_id": person_id, "repo_id": repo_id} if plan.template == "4":
                    person = data["persons"].setdefault(person_id, {
                        "person_id": person_id, "name_en": row.get("name_en"), "name_ru": row.get("name_ru"),
                        "repository_ids": [], "departments": row.get("departments") or [],
                    })
                    if repo_id not in data["repositories"]:
                        data["repositories"][repo_id] = {
                            key: value for key, value in row.items()
                            if key not in {"person_id", "name_en", "name_ru", "role", "departments"}
                        }
                        data["repositories"][repo_id]["contributors"] = []
                        data["repositories"][repo_id]["departments"] = []
                    role = row.get("role")
                    contribution = (person_id, repo_id, role)
                    if contribution not in contribution_keys:
                        contribution_keys.add(contribution)
                        repository = data["repositories"][repo_id]
                        repository["contributors"].append({"person_id": person_id, "role": role})
                        repository["departments"] = list(dict.fromkeys(
                            repository["departments"] + person["departments"],
                        ))
                        if repo_id not in person["repository_ids"]:
                            person["repository_ids"].append(repo_id)

                case {"person_id": p_id}:
                    data["persons"][p_id] = row

                case {"publication_id": p_id}:
                    data["publications"][p_id] = row

                case {"department_id": d_id}:
                    data["departments"][d_id] = row

                case _:
                    pass

        logger.info("Structured data: \n%s\n", data)
        return data, self._graph_result(plan, data)

    @staticmethod
    def _matches_filters(row: dict[str, Any], filters: list[dict[str, Any]]) -> bool:
        for condition in filters:
            field, op = condition["field"], condition["op"]
            actual = row.get(field, row.get("stars") if field == "stars_num" else None)
            expected = condition.get("value")
            if op == "is_null":
                matches = actual is None
            elif op == "not_null":
                matches = actual is not None
            elif actual is None:
                matches = False
            elif op == "in":
                matches = actual in expected
            else:
                try:
                    matches = _COMPARISONS[op](actual, expected)
                except TypeError:
                    matches = False
            if not matches:
                return False
        return True

    @staticmethod
    def _group_rows(rows: dict[str, dict], field: str) -> dict[Any, list[dict]]:
        groups = defaultdict(list)
        for row in rows.values():
            keys = (row.get("departments") or []) if field == "dept" else [row.get(field)]
            for key in dict.fromkeys(keys):
                groups[key].append(row)
        return dict(groups)

    def _graph_result(self, plan: QueryPlan, data: dict[str, Any]) -> int | float | dict | None:
        params = plan.params
        target = params["target"]
        rows = data[target]
        order, limit = params.get("order"), params.get("limit")
        group_by, metric = params.get("group_by"), params.get("metric")

        if group_by:
            groups = self._group_rows(rows, group_by)
            if metric in ("count", "ratio"):
                metrics = {key: self._graph_metric(metric, items, params) for key, items in groups.items()}
                return self._ordered_rows(metrics, order, limit, value=lambda value: value)
            data[target] = self._ordered_rows(groups, order, limit, value=len)
        elif metric in ("count", "ratio"):
            return self._graph_metric(metric, list(rows.values()), params)
        elif order:
            data[target] = self._ordered_rows(rows, order, limit, value=lambda row: self._graph_sort_key(plan, row))
        return None

    def _graph_metric(self, metric: str, rows: list[dict], params: dict[str, Any]) -> int | float | None:
        if metric == "count":
            return len(rows)
        if not rows:
            return None
        return sum(self._matches_filters(row, params["ratio_filters"]) for row in rows) / len(rows)

    @staticmethod
    def _ordered_rows(rows, order, limit, *, value):
        items = list(rows.items())
        if order:
            decorated = [(key, row, value(row)) for key, row in items]
            known = [item for item in decorated if item[2] is not None]
            missing = [item for item in decorated if item[2] is None]
            known.sort(key=lambda item: item[2], reverse=order == "desc")
            items = [(key, row) for key, row, _ in known + missing]
        return dict(items[:limit])

    @staticmethod
    def _graph_sort_key(plan: QueryPlan, row: dict[str, Any]) -> str | int | None:
        if plan.params["target"] == "publications":
            return row.get("year")
        if plan.params["target"] == "repositories":
            return row.get("repo_name")
        if plan.template == "3":
            field = plan.params.get("rank_by") or {
                "3a": "shared_with_count", "3b": "joint_publications", "3e": "distinct_coauthors",
            }.get(plan.subtype)
            return row.get(field)
        return row.get("name_en") or row.get("name_ru")

    def _resolve(self, kind: str, name: str) -> Resolution:
        index = self.persons if kind == "person" else self.departments
        return index.resolve(name)

    def _anchor_publications(self, anchor: Resolution) -> set[str]:
        if anchor.kind == "person":
            return set(templates.person_publication_ids(self.graph, anchor.best.id))
        units = templates.department_units(self.graph, anchor.best.id)
        return set(templates.department_publication_ids(self.graph, units))

    def _profile(self, anchor: Resolution, plan: QueryPlan):
        if anchor.kind == "person":
            data = templates.person_profile(self.graph, anchor.best.id)
        else:
            data = templates.department_profile(self.graph, anchor.best.id)
        pub_rel = {row["id"]: 1.0 for row in data["publications"]}
        repo_rel = {row["id"]: 1.0 for row in data["repositories"]}
        years = [row.get("year") for row in data["publications"]]
        in_range = [
            y for y in years
            if (plan.filter.year_from is None or (y and y >= plan.filter.year_from))
            and (plan.filter.year_to is None or (y and y <= plan.filter.year_to))
        ]
        counts = {
            "entity": anchor.best.label,
            "publications": len(in_range),
            "publications_total": len(years),
            "by_year": dict(sorted(Counter(y for y in in_range if y).items())),
            "repositories": len(data["repositories"]),
        }
        if anchor.kind == "person":
            counts["coauthors"] = len({row["person"] for row in data["authorship"]} - {anchor.best.id})
        else:
            counts["members"] = len(data.get("members") or [])
            counts["units"] = len(data.get("units") or [])
        return data, pub_rel, repo_rel, counts

    def _result(self, question, plan, options, resolutions, hits, counts, answer, notes, trace, timer, *,
                sections=None):
        return {
            "question": question,
            "plan": plan,
            "options": {
                "retrieval_mode": options.retrieval_mode, "ranking": options.ranking,
                "llm_parse": options.llm_parse, "llm_answer": options.llm_answer, "top_n": options.top_n,
            },
            "entities": [
                {"query": r.query, "kind": r.kind, "ambiguous": r.ambiguous,
                 "candidates": [c.__dict__ for c in r.candidates[:5]]}
                for r in resolutions
            ],
            "entry_points": [
                {"id": h.id, "title": self.pub_titles.get(h.id), "score": round(h.score, 4),
                 "dense": None if h.dense is None else round(h.dense, 4),
                 "bm25": None if h.bm25 is None else round(h.bm25, 3)}
                for h in hits[:20]
            ],
            "answer": answer,
            "sections": sections if sections is not None else {},
            "counts":counts,
            "notes": notes,
            "trace": trace,
            "timings": timer.marks,
        }
