from pauk.graph.person_resolution import Decision
from pauk.graph.person_resolution_single import SingleVerdict


class FakeModels:
    def __init__(self, first=None, second=None):
        self.first = first
        self.second = second
        self.first_calls = []
        self.second_calls = []

    def first_many(self, items):
        self.first_calls.extend(items)
        return {pair_id: self.first for pair_id, _ in items}

    def second_many(self, contexts):
        self.second_calls.extend(contexts)
        return {context.pair_id: self.second for context in contexts}


class MergeJudge:
    def __init__(self):
        self.calls = []

    def single_many(self, items):
        self.calls.extend(items)
        return {context.pair_id: SingleVerdict(Decision.MERGE, 0.99, "matching names")
                for context, _ in items}
