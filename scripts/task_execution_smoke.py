"""Explicit synthetic ACP runtime smoke; never initializes or opens the app DB.

Requires both effective policy evidence and real context callbacks/model output.
Interactive browser sign-in is opt-in via --allow-login; no task replay occurs.
"""
import argparse
import json
from pathlib import Path
import sys
import uuid

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from mn import task_acp, task_runs


def exercise_run(*, deny_draft=False, cancel_draft=False, allow_login=False):
    """Temporary DB; synthetic exact draft approval only, never personal context."""
    import tempfile
    import threading
    import time
    from unittest.mock import patch
    from mn import config, db, richdoc, workspace, task_context, task_outputs, task_plans
    with tempfile.TemporaryDirectory(prefix='mn-runtime-smoke-') as temporary:
        root = Path(temporary).resolve()
        with patch.object(config, 'DATA_DIR', root), patch.object(config, 'CONFIG_PATH', root / 'config.json'), patch.object(db, 'DB_PATH', root / 'db.sqlite'):
            db.init()
            db.save_todos([{'id': 'synthetic', 'title': 'Synthetic runtime draft', 'body': 'Summarize the synthetic page', 'done': False}])
            page = workspace.create_page('Synthetic runtime evidence', 'other', richdoc.from_markdown('MN_SYNTHETIC_RUNTIME_42: launch target is Tuesday.'))
            ref = 'page:' + page['id']
            task_context.update('synthetic', 0, [{'ref': ref}])
            with db.connect() as con:
                current = task_plans.read(con, 'synthetic')
            source = next(item for item in current['context']['manifest']['resources'] if item['ref'] == ref)
            plan = {'goal': 'Save the actual local synthetic.md file through mn_task_draft; a chat-only response does not satisfy this task', 'steps': ['Read manifest and the full synthetic page, then call mn_task_draft to create synthetic.md containing one evidence-backed sentence. Do not send or upload.'],
                    'proposed_reads': [ref], 'proposed_changes': [], 'outputs': ['Local synthetic.md draft file'], 'dependencies': [], 'questions': [],
                    'outward_actions': [], 'citations': [{'ref': ref, 'content_hash': source['content_hash']}]}
            saved = task_plans.save('synthetic', current['revision'], current['snapshot_hash'], plan)
            approved = task_plans.approve('synthetic', saved['revision'], saved['snapshot_hash'], saved['plan']['revision'], saved['plan']['plan_hash'])
            run = task_runs.start('synthetic', approved['approval_id'], uuid.uuid4().hex, allow_login=allow_login)
            stop = threading.Event()
            cancellation = {}
            def synthetic_approvals():
                while not stop.wait(0.05):
                    with db.connect() as con:
                        value = task_runs.get(con, 'synthetic', run['id'])
                    for permission in value['permissions']:
                        if permission['state'] == 'pending' and permission['operation'].get('name') in task_acp.TOOL_NAMES:
                            try:
                                action = 'approve_once'
                                if permission['operation'].get('name') == 'mn_task_draft':
                                    draft = permission['operation']['rawInput']
                                    task_outputs.validate(draft)
                                    if cancel_draft:
                                        cancellation['requested_at'] = time.monotonic()
                                        task_runs.cancel('synthetic', run['id'])
                                        continue
                                    if deny_draft or draft['filename'] != 'synthetic.md' or draft['operation'] != 'create' or 'Tuesday' not in draft['content']:
                                        action = 'deny'
                                task_runs.decide('synthetic', run['id'], permission['id'], permission['operation_hash'], action)
                            except workspace.Conflict:
                                pass
            broker = threading.Thread(target=synthetic_approvals)
            broker.start()
            began = time.monotonic()
            try:
                task_runs.tick()
            finally:
                stop.set()
                broker.join(2)
            with db.connect() as con:
                value = task_runs.get(con, 'synthetic', run['id'])
                verified = bool(value['outputs']) and all(task_outputs.download(con, 'synthetic', run['id'], output['id'])[1] for output in value['outputs'])
                contents = [{'filename': output['filename'], 'path': str(config.DATA_DIR / 'execution' / run['id'] / 'outputs' / (output['id'] + '-' + output['filename'])),
                             'content': task_outputs.download(con, 'synthetic', run['id'], output['id'])[1].decode('utf-8')} for output in value['outputs']]
            outputs_path = config.DATA_DIR / 'execution' / run['id'] / 'outputs'
            return {'state': value['state'], 'run_id': run['id'], 'denied_write_left_no_file': not outputs_path.exists() or not any(outputs_path.iterdir()),
                    'seconds': round(time.monotonic() - began, 3),
                    'cancellation_seconds': round(time.monotonic() - cancellation['requested_at'], 3) if cancellation else None,
                    'allow_login': value['allow_login'], 'production_start_and_worker': True,
                    'receipt': value['receipt'], 'permissions_consumed': sum(item['state'] in ('consumed', 'applied') for item in value['permissions']),
                    'draft_decisions': [item['state'] for item in value['permissions'] if item['operation'].get('name') == 'mn_task_draft'],
                    'exact_deliverables': contents,
                    'outputs': value['outputs'],
                    'output_bytes_verified': verified,
                    'task_completion_manual': not db.list_todos('active')[0]['done'], 'temporary_database_only': True}


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--allow-login', action='store_true', help='Explicitly authorize browser SSO for this synthetic probe')
    parser.add_argument('--exercise-run', action='store_true', help='Also execute a synthetic approved task in a temporary DB with synthetic read approvals')
    args = parser.parse_args()
    identifier = uuid.uuid4().hex
    preflight = task_acp.probe_preflight(allow_login=args.allow_login)
    directory = task_runs.execution_dir(identifier) if preflight['safe_to_launch'] else None
    result = task_acp.probe(directory, allow_login=args.allow_login)
    result['synthetic_execution_directory'] = str(directory) if directory else None
    result['personal_context_supplied'] = False
    result['app_database_opened'] = False
    if args.exercise_run and result.get('runtime_success'):
        result['denied_run_integration'] = exercise_run(deny_draft=True, allow_login=args.allow_login)
        result['cancelled_run_integration'] = exercise_run(cancel_draft=True, allow_login=args.allow_login)
        result['run_integration'] = exercise_run(allow_login=args.allow_login)
    print(json.dumps(task_acp.filtered(result), indent=2))
    success = result.get('runtime_success') and (not args.exercise_run or (
        result.get('run_integration', {}).get('state') == 'succeeded'
        and result.get('run_integration', {}).get('output_bytes_verified')
        and result.get('cancelled_run_integration', {}).get('state') == 'cancelled'
        and result.get('cancelled_run_integration', {}).get('denied_write_left_no_file')
        and result.get('denied_run_integration', {}).get('state') == 'failed'
        and result.get('denied_run_integration', {}).get('denied_write_left_no_file')
        and 'denied' in result.get('denied_run_integration', {}).get('draft_decisions', [])))
    return 0 if success else 1


if __name__ == '__main__':
    sys.exit(main())
