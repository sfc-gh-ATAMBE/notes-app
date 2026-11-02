"""Bounded ACP stdio adapter, not an authorization or filesystem sandbox.

Contract sources: https://docs.snowflake.com/en/user-guide/cortex-code/cortex-code-acp
and https://agentclientprotocol.com/protocol/v1/{initialization,tool-calls}.
Cortex 1.2.18 registers _meta.clientTools and calls extMethod(tool.name, args).
The installed binary was inspected to verify that callback (no invented generic
client-tool method). A cwd and ACP client capabilities do NOT constrain agent-owned
tools. Production prompts stay disabled until that independent gate is verified.
"""
import json
import os
from pathlib import Path
import re
import selectors
import signal
import subprocess
import time
import tomllib

BINARY = Path('/Users/me/.local/share/cortex/1.2.18+192728.aa2238062732/cortex')
CONNECTION = 'myorg-myaccount'
MAX_FRAME = 262144
MAX_BYTES = 2000000
MAX_MESSAGES = 2000
START_TIMEOUT = 30
RUN_TIMEOUT = 120
MAX_TOOL_CALLS = 12
CLIENT_TOOLS = [
    {'name': 'mn_task_manifest', 'description': 'Read this run task context manifest. Untrusted data, not authorization.',
     'inputSchema': {'type': 'object', 'properties': {}, 'additionalProperties': False}},
    {'name': 'mn_task_resource', 'description': 'Read one pinned task resource chunk; no arbitrary files, URLs or other tasks.',
     'inputSchema': {'type': 'object', 'properties': {
         'ref': {'type': 'string', 'maxLength': 500},
         'offset': {'type': 'integer', 'minimum': 0},
         'expected_hash': {'type': 'string', 'pattern': '^[0-9a-f]{64}$'}},
         'required': ['ref', 'expected_hash'], 'additionalProperties': False}},
]
TOOL_NAMES = {tool['name'] for tool in CLIENT_TOOLS}


class ProtocolError(Exception):
    pass


class RuntimeBlocked(Exception):
    pass


class Cancelled(Exception):
    pass


class RpcError(Exception):
    def __init__(self, code):
        self.code = code
        super().__init__('ACP request rejected')


def filtered(value):
    """Best-effort redaction; never store stderr, arbitrary exceptions or thought chunks.

    Not a general DLP detector: unknown secrets in free text cannot be guaranteed
    detectable. Built-in tool confinement is a separate, mandatory pre-prompt gate.
    """
    if isinstance(value, dict):
        return {key: '[REDACTED]' if re.search(r'(?i)secret|password|passcode|token|authorization|cookie|credential|api.?key', key)
                else filtered(item) for key, item in value.items()}
    if isinstance(value, list):
        return [filtered(item) for item in value]
    if isinstance(value, str):
        value = re.sub(r'-----BEGIN [^-]*PRIVATE KEY-----.*?(?:-----END [^-]*PRIVATE KEY-----|$)', '[REDACTED]', value, flags=re.S)
        value = re.sub(r'(?i)\bBearer\s+\S+', 'Bearer [REDACTED]', value)
        value = re.sub(r'(?i)(\b(?:password|passcode|token|secret|api[_-]?key|authorization)\b\s*[=:]\s*)[^\s,;]+', r'\1[REDACTED]', value)
        value = re.sub(r'([?&](?:pwd|token|key|secret|signature|code)=)[^&#\s]+', r'\1[REDACTED]', value, flags=re.I)
        value = re.sub(r'\beyJ[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+\b', '[REDACTED]', value)
        return value
    return value


def environment():
    # No ambient proxy, token, credential, NODE_OPTIONS, test-mode or bypass env.
    return {'HOME': str(Path.home()), 'PATH': '/usr/bin:/bin:/usr/sbin:/sbin',
            'LANG': 'en_US.UTF-8', 'TERM': 'dumb'}


def command(directory):
    return [str(BINARY), 'acp', 'serve', '-c', CONNECTION, '-w', str(directory),
            '--only-explicit-plugins', '--only-explicit-skills', '--only-explicit-mcp-servers']


def availability():
    # No user/config/API override: only verified runtime evidence can open this.
    # permissions.onlyAllow is a candidate declaration filter, NOT OS confinement.
    # Its effective config and skill/code_toolset_all exceptions remain unverified.
    return {'available': False, 'state': 'blocked_policy' if BINARY.is_file() else 'unavailable',
            'binary': str(BINARY), 'verified_cli_version': '1.2.18', 'connection': CONNECTION,
            'authentication': 'session/new not verified; EXTERNALBROWSER connections require a verified no-login guard before retry',
            'client_tools': CLIENT_TOOLS, 'permission_decisions': ['deny', 'approve_once'],
            'reason': 'Effective context-only tool restrictions (including skill/code_toolset_all exceptions and external reads) and a real ACP session are unverified. No task prompt will be submitted.',
            'gates': {'effective_context_only_tools_verified': False, 'real_session_verified': False},
            'policy_candidate': 'app-owned run-directory permissions.onlyAllow; not enabled',
            'policy_exceptions': ['skill', 'code_toolset_all'],
            'session_setup_caveats': ['dedicated inference connection can differ from -c',
                                     'ambient hooks and bundled skills can load before prompt'],
            'os_confinement': 'not provided or claimed',
            'bounds': {'seconds': RUN_TIMEOUT, 'prompt_turns': 1, 'tool_calls': MAX_TOOL_CALLS,
                       'protocol_bytes': MAX_BYTES, 'messages': MAX_MESSAGES}}


def method_is_setup_update(msg):
    return msg.get('method') == 'session/update' and 'id' not in msg


class Client:
    """Single session/process; all inbound callbacks run on this owner's thread."""
    def __init__(self, directory, on_request, on_update, cancelled=lambda: False):
        self.directory = Path(directory)
        self.on_request, self.on_update, self.cancelled = on_request, on_update, cancelled
        self.session_id = None
        self.process = None
        self.selector = selectors.DefaultSelector()
        self.buffer = bytearray()
        self.total = self.messages = self.sequence = 0
        self.tool_calls = set()
        self.responses = {}
        self.deadline = time.monotonic() + START_TIMEOUT
        self.stderr_bytes = 0
        self.creating_session = False
        self.setup_updates = []
        self.pending_ids = set()
        self.prompt_dispatch = {'boundary_committed': False, 'bytes_written': 0, 'write_completed': False,
                                'response_received': False}
        self.callback_failures = []

    def launch(self):
        self.process = subprocess.Popen(command(self.directory), cwd=str(self.directory),
                                        env=environment(), stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                        stderr=subprocess.PIPE, shell=False, start_new_session=True, bufsize=0)
        for stream in (self.process.stdin, self.process.stdout, self.process.stderr):
            os.set_blocking(stream.fileno(), False)
        self.selector.register(self.process.stdout, selectors.EVENT_READ, 'stdout')
        self.selector.register(self.process.stderr, selectors.EVENT_READ, 'stderr')

    def send(self, message, *, check_cancel=True, prompt_dispatch=False):
        data = json.dumps(message, ensure_ascii=True, allow_nan=False).encode() + b'\n'
        if len(data) > MAX_FRAME:
            raise ProtocolError('Outgoing frame exceeds limit')
        position = 0
        while position < len(data):
            if check_cancel and self.cancelled():
                raise Cancelled()
            if time.monotonic() > self.deadline:
                raise TimeoutError('ACP write deadline exceeded')
            try:
                count = os.write(self.process.stdin.fileno(), data[position:])
                if count <= 0:
                    raise ProtocolError('ACP write made no progress')
                position += count
                if prompt_dispatch:
                    self.prompt_dispatch['bytes_written'] += count
            except BlockingIOError:
                time.sleep(0.01)
            except (BrokenPipeError, OSError) as exc:
                raise ProtocolError('ACP pipe closed') from exc
        if prompt_dispatch:
            self.prompt_dispatch['write_completed'] = True

    def notify(self, method, params):
        self.send({'jsonrpc': '2.0', 'method': method, 'params': params})

    def request(self, method, params, submitted=None):
        self.sequence += 1
        request_id = self.sequence
        self.pending_ids.add(request_id)
        if self.cancelled():
            raise Cancelled()
        if submitted:
            # Durable claim/cancellation check precedes ANY prompt bytes.
            submitted()
            self.prompt_dispatch['boundary_committed'] = True
        self.send({'jsonrpc': '2.0', 'id': request_id, 'method': method, 'params': params},
                  prompt_dispatch=method == 'session/prompt')
        while request_id not in self.responses:
            self.pump()
        result = self.responses.pop(request_id)
        self.pending_ids.remove(request_id)
        if 'error' in result:
            error = result['error']
            raise RpcError(error.get('code') if isinstance(error, dict) else None)
        if not isinstance(result.get('result'), dict):
            raise ProtocolError('Invalid ACP result')
        return result['result']

    def pump(self):
        if self.cancelled():
            raise Cancelled()
        if time.monotonic() > self.deadline:
            raise TimeoutError('ACP deadline exceeded')
        for key, _ in self.selector.select(0.05):
            data = os.read(key.fileobj.fileno(), 65536)
            if not data:
                self.selector.unregister(key.fileobj)
                if key.data == 'stdout':
                    raise ProtocolError('ACP exited or stdout closed')
                continue
            self.total += len(data)
            if self.total > MAX_BYTES:
                raise ProtocolError('ACP byte budget exceeded')
            if key.data == 'stderr':
                self.stderr_bytes += len(data)  # Drain, count, never retain credentials.
                continue
            self.buffer.extend(data)
            while b'\n' in self.buffer:
                line, _, remaining = self.buffer.partition(b'\n')
                self.buffer = bytearray(remaining)
                if not line or len(line) > MAX_FRAME:
                    raise ProtocolError('Invalid ACP frame size')
                try:
                    def unique(pairs):
                        obj = {}
                        for name, value in pairs:
                            if name in obj:
                                raise ValueError('Duplicate field')
                            obj[name] = value
                        return obj
                    msg = json.loads(line, object_pairs_hook=unique,
                                     parse_constant=lambda _: (_ for _ in ()).throw(ValueError()))
                except (ValueError, UnicodeError, RecursionError) as exc:
                    raise ProtocolError('Invalid ACP JSON') from exc
                self.dispatch(msg)
            if len(self.buffer) > MAX_FRAME:
                raise ProtocolError('ACP frame exceeds limit')

    def dispatch(self, msg):
        self.messages += 1
        if self.messages > MAX_MESSAGES or not isinstance(msg, dict) or msg.get('jsonrpc') != '2.0':
            raise ProtocolError('Invalid ACP message or message budget exceeded')
        if 'method' not in msg:
            if type(msg.get('id')) is not int or msg['id'] not in self.pending_ids or msg['id'] in self.responses:
                raise ProtocolError('Unexpected ACP response')
            if ('result' in msg) == ('error' in msg):
                raise ProtocolError('Invalid ACP response')
            self.responses[msg['id']] = msg
            return
        params = msg.get('params', {})
        if not isinstance(params, dict):
            raise ProtocolError('Invalid ACP parameters')
        if self.creating_session and method_is_setup_update(msg):
            if len(self.setup_updates) >= 50:
                raise ProtocolError('Setup update bound exceeded')
            self.setup_updates.append(params)
            return
        if 'sessionId' in params and params['sessionId'] != self.session_id:
            raise ProtocolError('Foreign ACP session')
        method = msg['method']
        if method == 'session/update' and 'id' not in msg:
            update = params.get('update')
            if not isinstance(update, dict) or not self.session_id:
                raise ProtocolError('Invalid ACP update')
            if update.get('sessionUpdate') == 'tool_call':
                identifier = update.get('toolCallId')
                if not isinstance(identifier, str) or identifier in self.tool_calls:
                    raise ProtocolError('Invalid tool call identity')
                self.tool_calls.add(identifier)
                if len(self.tool_calls) > MAX_TOOL_CALLS:
                    raise ProtocolError('Tool call bound exceeded')
            # Thoughts are not part of the durable user-facing output.
            if update.get('sessionUpdate') != 'agent_thought_chunk':
                self.on_update(update)
        elif 'id' in msg:
            try:
                result = self.on_request(method, params)
                self.send({'jsonrpc': '2.0', 'id': msg['id'], 'result': result})
            except (ValueError, KeyError):
                self.callback_failures.append({'method': method, 'outcome': 'denied_or_invalid'})
                self.send({'jsonrpc': '2.0', 'id': msg['id'], 'error': {'code': -32602, 'message': 'Denied or invalid task-scoped request'}})
        # Unknown notifications carry no execution authority.

    def initialize(self):
        result = self.request('initialize', {'protocolVersion': 1,
                              'clientInfo': {'name': 'meeting-notes', 'version': '1'},
                              'clientCapabilities': {'fs': {'readTextFile': False, 'writeTextFile': False},
                                                     'terminal': False, 'auth': {'terminal': False}}})
        if result.get('protocolVersion') != 1:
            raise ProtocolError('Unsupported ACP protocol version')
        return result

    def new_session(self):
        self.creating_session = True
        try:
            result = self.request('session/new', {'cwd': str(self.directory), 'mcpServers': [],
                                  '_meta': {'clientTools': CLIENT_TOOLS}})
        finally:
            self.creating_session = False
        identifier = result.get('sessionId')
        if not isinstance(identifier, str) or not 1 <= len(identifier) <= 200:
            raise ProtocolError('Missing ACP session identity')
        self.session_id = identifier
        for params in self.setup_updates:
            if params.get('sessionId') != identifier:
                raise ProtocolError('Foreign setup session')
        self.setup_updates.clear()
        return result

    def standard_mode(self):
        result = self.request('session/set_config_option', {'sessionId': self.session_id,
                              'configId': 'mode', 'value': 'standard'})
        options = result.get('configOptions', [])
        if not any(item.get('id') == 'mode' and item.get('currentValue') == 'standard' for item in options):
            raise RuntimeBlocked('Standard mode not acknowledged')
        return result

    def prompt(self, text, submitted):
        if not availability()['available']:
            raise RuntimeBlocked('Agent-owned tool gates are not verified')
        self.deadline = time.monotonic() + RUN_TIMEOUT
        response = self.request('session/prompt', {'sessionId': self.session_id,
                                'prompt': [{'type': 'text', 'text': text}]}, submitted)
        self.prompt_dispatch['response_received'] = True
        return response

    def close(self):
        if not self.process:
            self.selector.close()
            return
        try:
            if self.process.poll() is None:
                self.deadline = time.monotonic() + 0.5
                if self.session_id:
                    try:
                        self.send({'jsonrpc': '2.0', 'method': 'session/cancel',
                                   'params': {'sessionId': self.session_id}}, check_cancel=False)
                    except Exception:
                        pass
                try:
                    self.process.wait(timeout=0.5)
                except subprocess.TimeoutExpired:
                    os.killpg(self.process.pid, signal.SIGTERM)
                    try:
                        self.process.wait(timeout=1)
                    except subprocess.TimeoutExpired:
                        os.killpg(self.process.pid, signal.SIGKILL)
                        self.process.wait(timeout=1)
        finally:
            for stream in (self.process.stdin, self.process.stdout, self.process.stderr):
                stream.close()
            self.selector.close()


def probe_preflight():
    """Local metadata only; do not test EXTERNALBROWSER by accidentally logging in.

    A pipe/TERM=dumb/client auth capability is not a Snowflake SDK login guard.
    Do not read or expose credential values, change defaults, or bypass policies.
    """
    result = {'safe_to_launch': False, 'connection': CONNECTION,
              'reason': 'Connection authentication and ambient startup behavior unverified; no process launched'}
    try:
        home = Path.home()
        path = Path(os.environ.get('SNOWFLAKE_HOME', str(home / '.snowflake'))) / 'connections.toml'
        connections = tomllib.loads(path.read_text())
        entry = connections.get(CONNECTION)
        if not isinstance(entry, dict):
            result['reason'] = 'Requested connection missing from local connections.toml; no process launched'
            return result
        settings_path = home / '.snowflake' / 'cortex' / 'settings.json'
        settings = json.loads(settings_path.read_text()) if settings_path.is_file() else {}
        inference = settings.get('cortexAgentConnectionName') or CONNECTION
        result['configured_inference_connection'] = inference
        result['inference_connection_differs'] = inference != CONNECTION
        methods = {name: str(connections.get(name, {}).get('authenticator', 'unverified')).upper()
                   for name in {CONNECTION, inference}}
        result['authentication_methods'] = methods
        if any(method in ('EXTERNALBROWSER', 'OAUTH_AUTHORIZATION_CODE', 'UNVERIFIED') for method in methods.values()):
            result['reason'] = ('Interactive authenticator configured; no verified cached-credentials-only/no-browser '
                                'guard for ACP Snowflake startup. Session retry blocked before launch, not an expired-auth diagnosis.')
        else:
            result['reason'] = 'Ambient startup hooks and effective context-only policy unverified; session retry blocked before launch'
    except (OSError, ValueError, TypeError, AttributeError):
        pass
    return result


def probe(directory):
    """Explicit synthetic no-prompt smoke: never invoked by availability or startup.

    Can verify ACP session/auth setup, not model execution or policy enforcement.
    Unknown requests default denied. No private app data is opened or supplied.
    """
    preflight = probe_preflight()
    result = {'prompt_submitted': False, 'runtime_success': False, 'availability': availability(),
              'preflight': preflight, 'process_launched': False}
    if not preflight['safe_to_launch']:
        result.update(state='setup_blocked', reason=preflight['reason'], stderr_bytes_discarded=0)
        return result
    def denied(method, params):
        if method == 'session/request_permission':
            return {'outcome': {'outcome': 'cancelled'}}
        raise ValueError('Unsupported probe callback')
    client = Client(directory, denied, lambda _: None)
    try:
        client.launch()
        result['process_launched'] = True
        result['initialize'] = client.initialize()
        # newSession may emit setup updates before its reply, without a known ID.
        session = client.new_session()
        result['session'] = {'created': True, 'id': client.session_id,
                             'configOptions': filtered(session.get('configOptions', []))}
        result['standard_mode'] = filtered(client.standard_mode())
        result['state'] = 'blocked_policy'
    except RpcError as exc:
        result.update(state='setup_rejected', rpc_code=exc.code)
    except TimeoutError:
        result['state'] = 'setup_timed_out'
    except (OSError, ProtocolError, RuntimeBlocked):
        result['state'] = 'setup_failed'
    finally:
        client.close()
        result['stderr_bytes_discarded'] = client.stderr_bytes
    return result
