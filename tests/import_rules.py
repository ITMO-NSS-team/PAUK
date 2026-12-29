"""Import Linter rules for both top-level and in-package test suites."""

from importlinter import Contract, ContractCheck, output


class TestBoundaries(Contract):
    def check(self, graph, verbose, **kwargs) -> ContractCheck:
        violations = []
        for module in graph.modules:
            if "tests" not in module.split("."):
                continue
            scenario = module.rsplit(".", 1)[-1].startswith("test_")
            for importer in graph.find_modules_that_directly_import(module):
                if scenario or "tests" not in importer.split("."):
                    violations.append(f"{importer} -> {module}")
        return ContractCheck(kept=not violations, metadata={"violations": sorted(violations)})

    def render_broken_contract(self, check: ContractCheck) -> None:
        for violation in check.metadata["violations"]:
            output.print_error(violation)
