"""Explicit synthetic ACP setup smoke; never initializes or opens the app DB.

No task prompt is permitted while the independent built-in-tool gate is blocked.
This establishes only real subprocess/initialize/session/mode evidence, not a
successful execution. Run manually; never from app startup or availability.
"""
import json
from pathlib import Path
import sys
import uuid

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from mn import task_acp, task_runs


def main():
    identifier = uuid.uuid4().hex
    preflight = task_acp.probe_preflight()
    directory = task_runs.execution_dir(identifier) if preflight['safe_to_launch'] else None
    result = task_acp.probe(directory)
    result['synthetic_execution_directory'] = str(directory) if directory else None
    result['personal_context_supplied'] = False
    result['app_database_opened'] = False
    print(json.dumps(task_acp.filtered(result), indent=2))
    return 0 if result.get('session', {}).get('created') else 1


if __name__ == '__main__':
    sys.exit(main())
