"""Progress and cancellation between and within enrichment stages."""

import unittest
from unittest.mock import patch

import mongomock

from pauk.pipeline import enrich
from pauk.pipeline.enrich import Enricher, _inside
from pauk.pipeline.stages.base import EnrichmentStage
from pauk.settings import Settings
from pauk.storage import PreparedStore, RawStore


def stage(stage_name: str):
    """A stage that does nothing but answer to its name."""
    return type(f"Fake{stage_name}", (), {
        "name": stage_name,
        "__init__": lambda self, *args, **kwargs: None,
        "run": lambda self: {stage_name: 1},
    })


class OnStageTest(unittest.TestCase):
    def setUp(self):
        db = mongomock.MongoClient()["pauk_test"]
        self.enricher = Enricher(PreparedStore(db, "sample"), RawStore(db, "sample"),
                                 Settings())
        self.stages = (stage("persons"), stage("code_links"), stage("dedup"))
        self.seen = []

    def run_all(self, on_stage=None):
        with patch.object(enrich, "ALL_STAGES", self.stages):
            return self.enricher.run(on_stage=on_stage)

    def test_every_stage_announces_itself_before_it_runs(self):
        self.run_all(lambda name, done, total: self.seen.append(name))
        self.assertEqual(self.seen, ["persons", "code_links", "dedup"])

    def test_the_count_says_how_far_along_the_run_is(self):
        self.run_all(lambda name, done, total: self.seen.append((done, total)))
        self.assertEqual(self.seen, [(0, 3), (1, 3), (2, 3)])

    def test_a_run_nobody_is_watching_still_works(self):
        # The hook is optional: the CLI passes nothing.
        self.assertEqual(self.run_all(), {"persons": 1, "code_links": 1, "dedup": 1})

    def test_one_named_stage_counts_only_itself(self):
        seen = []
        with patch.object(enrich, "ALL_STAGES", self.stages):
            self.enricher.stages = {s.name: s for s in self.stages}
            self.enricher.run("dedup", on_stage=lambda name, done, total: seen.append(
                (name, done, total)))
        self.assertEqual(seen, [("dedup", 0, 1)])


class StoppedFromOutsideError(Exception):
    """Stands in for the worker's own Cancelled, which lives a layer away."""


class CountingStage(EnrichmentStage):
    """A stage that does nothing but walk a list through `progress`."""

    name = "counting"

    def run(self) -> dict[str, int]:
        self.seen = []
        for item in self.progress(range(5), total=5, label="считает"):
            self.seen.append(item)
        return {"seen": len(self.seen)}


class StageProgressTest(unittest.TestCase):
    """A run has to say where it is and stop when it is asked to.

    The seam has to exist inside a stage, not only between stages: one stage
    can take an hour.
    """

    def setUp(self):
        db = mongomock.MongoClient()["pauk_test"]
        self.prepared = PreparedStore(db, "sample")
        self.raw = RawStore(db, "sample")
        self.told: list[tuple[str, int, int]] = []

    def stage(self, **kwargs):
        return CountingStage(self.prepared, self.raw, Settings(),
                             on_progress=lambda *row: self.told.append(row), **kwargs)

    def test_it_says_how_far_it_has_got(self):
        stage = self.stage()
        stage.REPORT_SECONDS = 0
        stage.run()
        self.assertEqual(self.told,
                         [("считает", 1, 5), ("считает", 2, 5), ("считает", 3, 5),
                          ("считает", 4, 5), ("считает", 5, 5)])

    def test_a_fast_loop_does_not_say_it_five_thousand_times(self):
        # Every word costs two round trips to Mongo, and a stage can walk
        # thousands of cheap rows a second.
        self.stage().run()
        self.assertEqual(len(self.told), 1)

    def test_a_stage_stops_where_it_was_asked_to(self):
        def refuse(label, done, total):
            raise StoppedFromOutsideError(label)

        stage = CountingStage(self.prepared, self.raw, Settings(), on_progress=refuse)
        with self.assertRaises(StoppedFromOutsideError):
            stage.run()
        # The row it was holding is finished; the next one was never begun.
        self.assertEqual(stage.seen, [0])

    def test_a_stage_nobody_is_watching_runs_as_before(self):
        stage = CountingStage(self.prepared, self.raw, Settings())
        self.assertEqual(stage.run(), {"seen": 5})


class StageProgressReachesThePageTest(unittest.TestCase):
    """What the page is told while a stage is running."""

    def test_the_counts_still_mean_stages_not_rows(self):
        # The page reads them as "stage 3 of 10". A stage counting its own
        # rows into the same two numbers would have said "stage 501 of
        # 20000", so its progress goes into the label instead.
        told = []
        inside = _inside(lambda *row: told.append(row), 2, 10)
        inside("персоны", 501, 20000)
        self.assertEqual(told, [("персоны 501/20000", 2, 10)])

    def test_a_stage_that_cannot_count_is_named_alone(self):
        told = []
        _inside(lambda *row: told.append(row), 0, 10)("персоны", 0, 0)
        self.assertEqual(told, [("персоны", 0, 10)])

    def test_nobody_watching_means_no_hook_at_all(self):
        self.assertIsNone(_inside(None, 0, 10))


if __name__ == "__main__":
    unittest.main()


if __name__ == "__main__":
    unittest.main()
