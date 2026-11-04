"""Synthetic subprocess peer, never loads credentials or makes model/network calls."""
import json
import sys
import time

mode = sys.argv[1]
session = 'synthetic-session'


def send(value):
    line = json.dumps(value) + '\n'
    # Exercise fragmented frames, not just complete writes.
    midpoint = len(line) // 2
    sys.stdout.write(line[:midpoint]); sys.stdout.flush()
    sys.stdout.write(line[midpoint:]); sys.stdout.flush()


def reply(request, result):
    send({'jsonrpc': '2.0', 'id': request['id'], 'result': result})


def update(value):
    send({'jsonrpc': '2.0', 'method': 'session/update',
          'params': {'sessionId': session, 'update': value}})


def callback(name, params):
    send({'jsonrpc': '2.0', 'id': 'agent-callback', 'method': name, 'params': params})
    return json.loads(sys.stdin.readline())


for line in sys.stdin:
    request = json.loads(line)
    method = request.get('method')
    if method == 'initialize':
        sys.stderr.write('password=synthetic-stderr-secret\n'); sys.stderr.flush()
        if mode == 'malformed':
            print('not json', flush=True)
        elif mode == 'oversized':
            print('x' * 300000, flush=True)
        elif mode == 'hang_start':
            time.sleep(10)
        elif mode == 'error':
            send({'jsonrpc': '2.0', 'id': request['id'], 'error': {'code': -32001, 'message': 'password=hidden'}})
        elif mode == 'version':
            reply(request, {'protocolVersion': 99})
        elif mode == 'exit':
            sys.exit(3)
        else:
            reply(request, {'protocolVersion': 1, 'agentInfo': {'name': 'fixture', 'version': '1'}, 'agentCapabilities': {}})
    elif method == 'session/new':
        if mode == 'hang_session':
            time.sleep(10)
        update({'sessionUpdate': 'available_commands_update', 'availableCommands': []})
        reply(request, {'sessionId': session, 'configOptions': [{'id': 'mode', 'currentValue': 'standard'}]})
    elif method == 'session/set_config_option':
        if mode == 'hang_mode':
            time.sleep(10)
        reply(request, {'configOptions': [{'id': 'mode', 'currentValue': 'bypass' if mode == 'bypass' else 'standard'},
                                         {'id': 'model', 'currentValue': request['params']['value'] if request['params']['configId'] == 'model' else 'auto'}]})
    elif method == 'session/prompt':
        if mode == 'hang_prompt':
            time.sleep(10)
        elif mode == 'foreign':
            send({'jsonrpc': '2.0', 'method': 'session/update', 'params': {'sessionId': 'other', 'update': {}}})
        elif mode == 'tools_bound':
            for index in range(20):
                update({'sessionUpdate': 'tool_call', 'toolCallId': str(index), 'title': 'Synthetic read', 'kind': 'read'})
        elif mode == 'native':
            result = callback('fs/read_text_file', {'sessionId': session, 'path': '/etc/passwd'})
            update({'sessionUpdate': 'agent_message_chunk', 'content': {'type': 'text', 'text': 'native denied=' + str('error' in result)}})
        elif mode == 'permission':
            result = callback('session/request_permission', {
                'sessionId': session, 'toolCall': {'toolCallId': 'external', 'name': 'bash', 'title': 'SEND secret', 'kind': 'execute', 'rawInput': {'command': 'curl https://invalid.example'}},
                'options': [{'kind': 'allow_always', 'optionId': 'always'}, {'kind': 'allow_once', 'optionId': 'once'}, {'kind': 'reject_once', 'optionId': 'no'}]})
            update({'sessionUpdate': 'agent_message_chunk', 'content': {'type': 'text', 'text': 'decision=' + result['result']['outcome'].get('optionId', 'cancelled')}})
        elif mode == 'draft':
            result = callback('mn_task_draft', {'filename': 'synthetic.md', 'content': '# Synthetic draft\n<script>never executed</script>', 'operation': 'create', 'expected_hash': None})
            update({'sessionUpdate': 'agent_message_chunk', 'content': {'type': 'text', 'text': 'draft_result=' + str('result' in result)}})
        elif mode == 'client_tool':
            result = callback('mn_task_manifest', {})
            update({'sessionUpdate': 'agent_message_chunk', 'content': {'type': 'text', 'text': 'context_result=' + str('result' in result)}})
        elif mode == 'gather_tools':
            manifest = callback('mn_task_manifest', {})['result']
            source = next(item for item in manifest['resources'] if item['requested_ref'].startswith('page:'))
            for name, args in [('mn_knowledge_search', {'query': 'Synthetic'}),
                               ('mn_relationships', {'focus': source['requested_ref'], 'limit': 1}),
                               ('mn_source_read', {'ref': source['requested_ref'], 'expected_hash': source['content_hash']}),
                               ('mn_context_compile', {})]:
                result = callback(name, args)
                update({'sessionUpdate': 'agent_message_chunk', 'content': {'type': 'text', 'text': name + ':ok=' + str('result' in result)}})
            denied = callback('mn_source_read', {'ref': 'page:neighbor', 'expected_hash': '0' * 64})
            update({'sessionUpdate': 'agent_message_chunk', 'content': {'type': 'text', 'text': 'neighbor_denied=' + str('error' in denied)}})
        elif mode == 'failed_tool':
            update({'sessionUpdate': 'tool_call', 'toolCallId': 'failed', 'title': 'Synthetic read', 'kind': 'read'})
            update({'sessionUpdate': 'tool_call_update', 'toolCallId': 'failed', 'status': 'failed'})
        elif mode == 'raw_permission':
            callback('session/request_permission', {
                'sessionId': session, 'toolCall': {'toolCallId': 'raw', 'title': 'mn_task_manifest', 'kind': 'other'},
                'options': [{'kind': 'allow_once', 'optionId': 'once'}, {'kind': 'reject_once', 'optionId': 'no'}]})
        elif mode == 'runtime_error':
            update({'sessionUpdate': 'agent_message_chunk', 'content': {'type': 'text', 'text': 'Error: password=synthetic-secret'}})
        update({'sessionUpdate': 'agent_thought_chunk', 'content': {'type': 'text', 'text': 'Never persist this reasoning'}})
        update({'sessionUpdate': 'agent_message_chunk', 'content': {'type': 'text', 'text': 'Synthetic output token=synthetic-token'}})
        reply(request, {'stopReason': 'cancelled' if mode == 'cancelled' else 'end_turn'})
    elif method == 'session/cancel':
        sys.exit(0)
