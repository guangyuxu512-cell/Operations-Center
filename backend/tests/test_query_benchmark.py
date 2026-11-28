"""Run the isolated large-data benchmark on its feature CI or by explicit opt-in."""
import os
from pathlib import Path
import subprocess
import sys

import pytest


@pytest.mark.skipif(
    os.environ.get('GITHUB_ACTIONS') != 'true'
    or not (os.environ.get('GITHUB_REF_NAME') == 'codex/operations-query-optimization-20261128'
            or os.environ.get('OPS_RUN_QUERY_BENCHMARK') == '1'),
    reason='large benchmark runs only in isolated CI with explicit opt-in',
)
def test_isolated_large_query_benchmark(capfd):
    script = Path(__file__).resolve().parents[2] / 'scripts' / 'benchmark-ops-queries.py'
    with capfd.disabled():
        subprocess.run([sys.executable, str(script)], check=True)
