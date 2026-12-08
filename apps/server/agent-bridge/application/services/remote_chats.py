"""Route retained chats to the managers on their paired Connect device."""
import hashlib
import http.client
import json
from pathlib import PurePosixPath, PureWindowsPath
import time
import uuid

from conversation_manager import ConversationError
from aixand_connect.protocol import ConnectError, ConnectHTTPError, identifier
from aixand_connect.profile_selection import validate


READ_METHODS = {
    'inspect_conversation': 'chat_state',
    'read_conversation_history': 'history_page',
    'get_conversation_result': 'turn_result',
}
MUTATIONS = {
    'send_conversation_message': ('send', {'text': 'text'}),
    'cancel_conversation_turn': ('cancel', {'turn_id': 'turnId'}),
    'answer_conversation_request': ('answer', {'request_id': 'requestId', 'response': 'response'}),
    'set_conversation_setting': ('config', {'name': 'configId', 'value': 'value'}),
    'run_conversation_command': ('command', {'name': 'name', 'arguments': 'arguments'}),
}
HELPER_MUTATIONS = {'answer': 'respond', 'config': 'set_config'}
CREATE_ARGS = frozenset({'key', 'deviceId', 'provider', 'backend', 'mode', 'profile', 'remoteProfile',
                         'profileSelection', 'cwd', 'permissionMode'})


def project_name(cwd, device_os):
    path = PureWindowsPath(cwd) if device_os == 'Windows' else PurePosixPath(cwd)
    return path.name or path.anchor


class RemoteChats:
    def __init__(self, chats, devices):
        self.chats, self.devices = chats, devices

    async def request(self, route, path, body=None, *, timeout=5, mutation=False):
        try:
            return await self.devices.remote_request(route['deviceId'], path, body,
                instance_id=route.get('deviceInstanceId'), timeout=timeout, mutation=mutation)
        except ConnectHTTPError as error:
            if error.status >= 500:
                raise ConversationError('connection_lost', 'The companion could not confirm this request', uncertain=mutation) from None
            if error.status == 401:
                raise ConversationError('authentication', 'This companion no longer accepts the saved pairing') from None
            raise ConversationError('device', str(error)) from None
        except ConnectError as error:
            raise ConversationError('device', str(error)) from None
        except (OSError, http.client.HTTPException):
            raise ConversationError('connection_lost', 'The paired companion is unavailable. Reconnect to check the same chat.', uncertain=mutation) from None

    async def inspect(self, op, args):
        if op == 'connect-managers-inspect':
            return await self.request(args, '/v1/managers', timeout=35)
        if args.get('cwd') is not None:
            return await self.request(args, '/v1/codex/directory', {'cwd': args['cwd']}, timeout=20)
        return await self.request(args, '/v1/codex/status', timeout=20)

    async def rpc(self, route, session_id, method, args=None, *, mutation=False):
        result = await self.request(route, '/v1/managers/sessions/' + identifier(session_id),
            {'method': method, 'args': args or {}}, timeout=50, mutation=mutation)
        if not isinstance(result, dict):
            raise ConversationError('integrity', 'The companion did not return a valid manager response', uncertain=mutation)
        if 'rpcError' in result:
            raise ConversationError('device', result['rpcError'], uncertain=result.get('uncertain') is True)
        if 'result' not in result:
            raise ConversationError('integrity', 'The companion did not confirm the manager operation', uncertain=mutation)
        return result['result']

    async def call(self, name, args):
        route = args['remote_route']
        session_id = args['conversation_id']
        if name in READ_METHODS:
            method = READ_METHODS[name]
            if method == 'history_page':
                values = {'cursor': args.get('cursor', 0), 'limit': min(args.get('limit', 64), 64)}
            elif method == 'turn_result':
                values = {'turnId': args['turn_id']}
            else:
                values = {}
            result = await self.rpc(route, session_id, method, values)
            if method == 'chat_state':
                self.verify_session(route, result)
            return result
        if name not in MUTATIONS:
            raise ConversationError('unsupported', 'This remote Chat operation is unavailable')
        action, fields = MUTATIONS[name]
        values = {wire: args[local] for local, wire in fields.items()}
        values['operationId'] = self.operation_id(session_id, action, args['operation_id'])
        return await self.rpc(route, session_id, HELPER_MUTATIONS.get(action, action), values, mutation=True)

    @staticmethod
    def operation_id(chat_id, action, key):
        return f'suite-{action}:{uuid.uuid5(uuid.NAMESPACE_URL, chat_id + ":" + key)}'

    @staticmethod
    def verify_session(route, state):
        if not isinstance(state, dict) or state.get('session_id') != route['remoteSessionId']:
            raise ConversationError('conflict', 'The companion returned a different managed chat')

    async def view(self, record):
        result = await self.rpc(record, record['id'], 'chat_view')
        self.verify_session(record, result['state'])
        capabilities = result['capabilities']
        capabilities.pop('background_activity_version', None)
        for name in ('queue_update', 'steer', 'restore_session', 'stop_background_process'):
            capabilities.setdefault('operations', {})[name] = {'supported': False}
        return result['state'], result['settings'], result['commands'], capabilities

    def adopt(self, record, result):
        reference = result.get('sessionRef') or {}
        if result.get('id') != record['id'] or result.get('status') != 'ready' or not reference.get('session_id'):
            raise ConversationError('uncertain', 'The companion has yet to confirm creation of this chat', uncertain=True)
        record.update(startupStatus='completed', status='ready', error=None,
                      remoteSessionId=reference['session_id'], environmentId=result['environmentId'],
                      profile=result['profile'], remoteProfile=result['profile'],
                      profileDecision=result.get('profileDecision'), cwd=result['cwd'],
                      project=project_name(result['cwd'], record.get('deviceOS')), revision=record['revision'] + 1)
        self.chats.save(record)

    async def create(self, args, *, instance_id=None, origin_chat_id=None):
        key = identifier(args['key'])
        signature = hashlib.sha256(json.dumps(args, sort_keys=True).encode()).hexdigest()
        try:
            record = self.chats.get(key)
        except ConversationError as error:
            if error.code != 'not_found':
                raise
            record = None
        if record:
            if not record.get('deviceId') or record['signature'] != signature:
                raise ConversationError('conflict', 'Creation identity already uses different arguments')
            if instance_id is not None and record['deviceInstanceId'] != instance_id:
                raise ConversationError('conflict', 'This chat belongs to a different companion instance')
            if record['startupStatus'] == 'completed':
                return await self.chats.snapshot(key)
        else:
            if (args.get('provider', 'codex') != 'codex' or args.get('backend', 'native-codex') != 'native-codex'
                    or args.get('profile') is not None or set(args) - CREATE_ARGS):
                raise ConversationError('unsupported', 'Select a companion profile and a managed Codex chat')
            if args.get('remoteProfile') and args.get('profileSelection'):
                raise ConversationError('validation', 'Choose one remote profile selection')
            try:
                selection = validate({'mode': 'specific', 'profile': args['remoteProfile']}
                                     if args.get('remoteProfile') else args.get('profileSelection'))
                device = self.devices.device(args['deviceId'])
            except ConnectError as error:
                raise ConversationError('validation', str(error)) from None
            if selection['mode'] == 'direct':
                raise ConversationError('unsupported', 'Choose an Agent Manager profile on this device')
            if not device.get('paired') or device.get('revocationPending'):
                raise ConversationError('device', 'Pair this device before starting a chat')
            if instance_id is not None and device['instanceId'] != instance_id:
                raise ConversationError('conflict', 'The copied workspace belongs to a different companion instance')
            cwd = args.get('cwd')
            if not cwd or args.get('mode') not in ('chat', 'work'):
                raise ConversationError('validation', 'Choose an allowed directory on the companion')
            permission = args.get('permissionMode', 'workspace-write')
            if permission not in ('read-only', 'workspace-write', 'workspace-auto', 'full-access'):
                raise ConversationError('validation', 'Unknown workspace access mode')
            now = time.time() * 1000
            record = dict(id=key, signature=signature, provider='codex', backend='native-codex', backendRoute='managed',
                          deviceId=device['id'], device=device['name'], deviceInstanceId=device['instanceId'], deviceOS=device.get('os'),
                          sdkExecutionId=key, startupStatus='pending', startupOperation='connect-create:' + key,
                          profile=selection.get('profile', 'auto'), profileSelection=selection, status='starting',
                          permissionMode=permission, cwd=cwd,
                          project=project_name(cwd, device.get('os')),
                          mode=args['mode'],
                          title='New conversation', model=None, revision=0, createdAt=now, updatedAt=now)
            if origin_chat_id is not None:
                record.update(originChatId=origin_chat_id, parentChatId=origin_chat_id, title='Remote project test')
            self.chats.save(record)
        try:
            result = await self.rpc(record, key, 'create', {name: record[name] for name in
                ('cwd', 'permissionMode', 'profileSelection')}, mutation=True)
            self.adopt(record, result)
        except ConversationError as error:
            state = 'uncertain' if error.uncertain else 'failed'
            record.update(startupStatus=state, status=state, error=error.message, revision=record['revision'] + 1)
            self.chats.save(record)
            raise
        snapshot = await self.chats.snapshot(key)
        self.chats.output(dict(type='chat-created', chat=snapshot))
        return snapshot

    async def reconcile_creation(self, record):
        try:
            evidence = await self.rpc(record, record['id'], 'state')
        except ConversationError:
            return
        if isinstance(evidence, dict) and evidence.get('status') == 'ready':
            self.adopt(record, evidence)
