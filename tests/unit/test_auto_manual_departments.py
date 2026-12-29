"""Integration test for auto/manual department separation."""
import unittest

from pauk.models import Repository


class AutoManualDepartmentTest(unittest.TestCase):
    """Test that auto departments are recomputed and manual ones are preserved."""

    def test_auto_departments_recomputed_on_first_run(self):
        """First run: auto departments derived from automatic_publication_ids."""
        repo = Repository(
            id='r1',
            name='test',
            url='https://github.com/test/test',
            github_id=123,
            automatic_publication_ids=['p1', 'p2'],
            curated_publication_ids=[],
            department_ids=['d_manual'],  # manual department added by admin
            auto_department_ids=[],
        )

        pub_departments = {'p1': ['d_auto1'], 'p2': ['d_auto2']}
        old_auto = set(repo.auto_department_ids)
        repo.recalculate_auto_departments(pub_departments)
        manual = [d for d in repo.department_ids if d not in old_auto]
        repo.department_ids = list(dict.fromkeys([*repo.auto_department_ids, *manual]))

        self.assertEqual(repo.auto_department_ids, ['d_auto1', 'd_auto2'])
        self.assertEqual(set(repo.department_ids), {'d_auto1', 'd_auto2', 'd_manual'})

    def test_auto_departments_removed_when_publication_removed(self):
        """Second run: when p2 is removed, d_auto2 should disappear."""
        repo = Repository(
            id='r1',
            name='test',
            url='https://github.com/test/test',
            github_id=123,
            automatic_publication_ids=['p1'],  # p2 removed
            curated_publication_ids=[],
            department_ids=['d_auto1', 'd_auto2', 'd_manual'],  # state after first run
            auto_department_ids=['d_auto1', 'd_auto2'],  # state after first run
        )

        pub_departments = {'p1': ['d_auto1']}  # only p1 now
        old_auto = set(repo.auto_department_ids)  # {'d_auto1', 'd_auto2'}
        repo.recalculate_auto_departments(pub_departments)  # ['d_auto1']
        manual = [d for d in repo.department_ids if d not in old_auto]  # ['d_manual']
        repo.department_ids = list(dict.fromkeys([*repo.auto_department_ids, *manual]))

        self.assertEqual(repo.auto_department_ids, ['d_auto1'])
        self.assertEqual(set(repo.department_ids), {'d_auto1', 'd_manual'})
        self.assertNotIn('d_auto2', repo.department_ids)

    def test_manual_departments_preserved_across_runs(self):
        """Manual departments added at any point should persist."""
        repo = Repository(
            id='r1',
            name='test',
            url='https://github.com/test/test',
            github_id=123,
            automatic_publication_ids=['p1'],
            curated_publication_ids=[],
            department_ids=['d_auto1', 'd_manual1', 'd_manual2'],
            auto_department_ids=['d_auto1'],
        )

        pub_departments = {'p1': ['d_auto1']}
        old_auto = set(repo.auto_department_ids)
        repo.recalculate_auto_departments(pub_departments)
        manual = [d for d in repo.department_ids if d not in old_auto]
        repo.department_ids = list(dict.fromkeys([*repo.auto_department_ids, *manual]))

        self.assertEqual(repo.auto_department_ids, ['d_auto1'])
        self.assertEqual(set(repo.department_ids), {'d_auto1', 'd_manual1', 'd_manual2'})

    def test_curated_publications_do_not_contribute_auto_departments(self):
        """Departments from curated publications should not be in auto_department_ids."""
        repo = Repository(
            id='r1',
            name='test',
            url='https://github.com/test/test',
            github_id=123,
            automatic_publication_ids=['p1'],
            curated_publication_ids=['p2'],  # curated, should not affect auto
            department_ids=[],
            auto_department_ids=[],
        )

        pub_departments = {'p1': ['d_auto1'], 'p2': ['d_curated']}
        old_auto = set(repo.auto_department_ids)
        repo.recalculate_auto_departments(pub_departments)
        manual = [d for d in repo.department_ids if d not in old_auto]
        repo.department_ids = list(dict.fromkeys([*repo.auto_department_ids, *manual]))

        self.assertEqual(repo.auto_department_ids, ['d_auto1'])
        self.assertNotIn('d_curated', repo.auto_department_ids)
        self.assertNotIn('d_curated', repo.department_ids)

    def test_merge_preserves_auto_department_ids(self):
        """When merging two repositories, auto_department_ids should be merged too."""
        repo1 = Repository(
            id='r1',
            name='test1',
            url='https://github.com/test/test1',
            github_id=123,
            automatic_publication_ids=['p1'],
            department_ids=['d1'],
            auto_department_ids=['d_auto1'],
        )
        repo2 = Repository(
            id='r2',
            name='test2',
            url='https://github.com/test/test2',
            github_id=124,
            automatic_publication_ids=['p2'],
            department_ids=['d2'],
            auto_department_ids=['d_auto2'],
        )

        repo1.merge_publication_claims(repo2)

        self.assertEqual(set(repo1.auto_department_ids), {'d_auto1', 'd_auto2'})
        # department_ids are NOT merged by merge_publication_claims - they are merged elsewhere
        self.assertEqual(repo1.department_ids, ['d1'])


if __name__ == '__main__':
    unittest.main()
