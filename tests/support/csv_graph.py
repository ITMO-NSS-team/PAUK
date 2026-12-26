from copy import deepcopy

from pauk.graph.validation import CsvNodeError, validate_repository_name


class MemoryGraph:
    """Stateful import double retaining omitted properties and endpoint matching."""

    def __init__(self):
        self.nodes = {}
        self.edges = {}

    def key(self, labels, node_id):
        wanted = frozenset(labels.split(":"))
        return next((key for key in self.nodes if key[1] == node_id and wanted <= key[0]),
                    (wanted, node_id))

    def upsert_nodes_batch(self, labels, rows, *, csv_ordered=False):
        before = deepcopy(self.nodes) if csv_ordered else None
        try:
            for node_id, props in rows:
                key = self.key(labels, node_id)
                stored = self.nodes.setdefault(key, {"id": node_id})
                if csv_ordered and "Repository" in key[0]:
                    validate_repository_name(props.get("name", stored.get("name")))
                for name, value in props.items():
                    if name in ("id", "created_at", "updated_at"):
                        continue
                    if value is None:
                        stored.pop(name, None)
                    else:
                        stored[name] = deepcopy(value)
        except CsvNodeError:
            self.nodes = before
            raise

    def upsert_csv_node(self, labels, node_id, props):
        key = self.key(labels, node_id)
        previous = self.nodes.get(key, {})
        if "Repository" in key[0]:
            validate_repository_name(props["name"] if "name" in props else previous.get("name"))
        self.upsert_nodes_batch(labels, [(node_id, props)])

    def upsert_relationships_batch(self, src_label, tgt_label, rel_type, rows):
        count = 0
        combined = {}
        for source, target, props in rows:
            if self.key(src_label, source) not in self.nodes or self.key(tgt_label, target) not in self.nodes:
                continue
            key = (src_label, source, rel_type, tgt_label, target)
            stored = combined.setdefault(key, {})
            corresponding = stored.get("is_corresponding") or props.get("is_corresponding")
            stored.update(props)
            if rel_type == "AUTHORED":
                stored["is_corresponding"] = corresponding
            count += 1
        for key, props in combined.items():
            self.edges.setdefault(key, {}).update(props)
        return count

    def upsert_csv_relationships_batch(self, src_label, tgt_label, rel_type, rows, *, authorship_evidence=None):
        statuses = []
        accepted = []
        for source, target, props in rows:
            sources = [key for key in self.nodes
                       if key[1] == source and set(src_label.split(":")) <= key[0]]
            targets = [key for key in self.nodes
                       if key[1] == target and set(tgt_label.split(":")) <= key[0]]
            if not sources or not targets:
                statuses.append("missing")
            elif len(sources) != 1 or len(targets) != 1:
                statuses.append("ambiguous")
            else:
                statuses.append("loaded")
                accepted.append((source, target, props))
        self.upsert_relationships_batch(src_label, tgt_label, rel_type, accepted)
        return statuses

    def node(self, node_id, labels="Repository"):
        return self.nodes[self.key(labels, node_id)]
