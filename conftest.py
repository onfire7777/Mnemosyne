"""Expensive integration results shared by the tests and eval suites."""

import pytest


@pytest.fixture(scope="session")
def quality_reports(tmp_path_factory):
    from eval.tests.test_quality_gate import report_runner

    return report_runner(tmp_path_factory.mktemp("quality-gate"))
