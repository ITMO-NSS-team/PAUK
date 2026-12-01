"""Descriptive scores for the retrieval and diagnostic parts of a stratified pool."""

import math
from collections import Counter


def _summary(pairs: list[dict], labels: dict[str, tuple[str, str]]) -> dict:
    judged = [pair for pair in pairs if labels[pair["pair_id"]][0]]
    eligible = [pair for pair in judged if labels[pair["pair_id"]][1] == "no"
                and labels[pair["pair_id"]][0] != "insufficient"]
    categories = Counter(labels[pair["pair_id"]][0] for pair in eligible)
    positive, count = categories["same_function"], len(eligible)
    interval = None
    if count:
        z = 1.959963984540054
        fraction = positive / count
        denominator = 1 + z * z / count
        center = (fraction + z * z / (2 * count)) / denominator
        margin = z * math.sqrt(fraction * (1 - fraction) / count + z * z / (4 * count * count)) / denominator
        interval = [max(0.0, center - margin), min(1.0, center + margin)]
    return {"pairs": len(pairs), "judged": len(judged), "unjudged": len(pairs) - len(judged),
            "awaiting_duplicate_decision": sum(labels[p["pair_id"]][1] == "" for p in judged),
            "duplicates_or_forks": sum(labels[p["pair_id"]][1] == "yes" for p in judged),
            "insufficient": sum(labels[p["pair_id"]][0] == "insufficient" for p in judged),
            "eligible": count, "same_function": positive, "complementary": categories["complementary"],
            "same_topic": categories["same_topic"], "unrelated": categories["unrelated"],
            "precision": positive / count if count else None, "wilson_95": interval}


def comparison_metrics(metadata: dict, labels: dict[str, tuple[str, str]]) -> tuple[dict, dict]:
    """Do not let manually enriched controls enter a method's retrieval precision."""
    pairs = metadata["pairs"]
    metrics = {}
    for method in metadata["methods"]:
        retrieved = [pair for pair in pairs if not pair["already_linked"]
                     and any(source["method"] == method for source in pair["sources"])]
        metrics[method] = {"new_retrieved": len(retrieved), **_summary(retrieved, labels)}
    diagnostics = {}
    for name in metadata["sampling"]["control_order"]:
        controls = [pair for pair in pairs if any(source.get("kind") == "control"
                    and source["stratum"] == name for source in pair["selection_sources"])]
        diagnostics[name] = _summary(controls, labels)
    return metrics, diagnostics
