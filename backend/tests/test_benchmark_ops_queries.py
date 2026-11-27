import os
from pathlib import Path
import subprocess
import sys

import pytest


@pytest.mark.skipif(os.environ.get('GITHUB_ACTIONS') != 'true'
                    or os.environ.get('GITHUB_REF_NAME') != 'codex/ops-query-benchmark-20261128',
                    reason='one-off isolated benchmark branch only')
def test_synthetic_500k_http_queries():
    root = Path(__file__).resolve().parents[2]
    subprocess.run([sys.executable, str(root/'scripts/benchmark-ops-queries.py')], cwd=root, check=True, timeout=1200)
