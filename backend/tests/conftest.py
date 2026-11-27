import os
from pathlib import Path


def pytest_terminal_summary(terminalreporter):
    if os.environ.get('GITHUB_REF_NAME') != 'codex/ops-query-benchmark-20261128':
        return
    path = Path(__file__).resolve().parents[2]/'benchmark-results.json'
    if path.exists():
        terminalreporter.write_line('FINAL_BENCHMARK ' + path.read_text(encoding='utf8'))
