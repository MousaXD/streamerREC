"""Settings CAS and persistence, exercised through the actual ASGI route."""
import asyncio
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import main
import state_store


class SettingsApiTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        root = Path(directory.name)
        self.path = root / 'state.json'
        self.settings = {'monitor_interval': 60, 'record_on_add': False, 'auto_retry': True,
                         'retry_delay': 15, 'minimum_free_gib': 5, 'default_format': 'mp4',
                         'cookies_file': '', 'backup_auto': False, 'proxy': 'fixture-private'}
        for key, value in [('STATE_FILE', self.path), ('COOKIES_DIR', root / 'cookies'),
                           ('settings', self.settings), ('channels', {}), ('recordings', {}),
                           ('_state_load_failed', False), ('_state_export_current', False),
                           ('_maintenance_state', {'enabled': False, 'generation': 0}), ('HARDENED', True)]:
            p = patch.object(main, key, value)
            p.start(); self.addCleanup(p.stop)
        main.COOKIES_DIR.mkdir()
        for p in (patch.object(main, '_load_account', return_value={'username': 'fixture'}),
                  patch.object(main, '_is_valid_session', side_effect=lambda token: token == 'fixture-session')):
            p.start(); self.addCleanup(p.stop)
        self.assertTrue(main._save_state_sync(durable=True))

    async def request(self, body=None, *, method='PATCH', path='/api/settings', authenticated=True):
        payload = json.dumps(body).encode() if body is not None else b''
        headers = [(b'host', b'localhost'), (b'content-type', b'application/json')]
        if authenticated:
            headers.append((b'authorization', b'Bearer fixture-session'))
        scope = {'type': 'http', 'asgi': {'version': '3.0', 'spec_version': '2.4'},
                 'http_version': '1.1', 'method': method, 'scheme': 'http', 'path': path,
                 'raw_path': path.encode(), 'query_string': b'', 'headers': headers,
                 'server': ('localhost', 80), 'client': ('127.0.0.1', 1234), 'root_path': ''}
        sent, received = [], False

        async def receive():
            nonlocal received
            if not received:
                received = True
                return {'type': 'http.request', 'body': payload, 'more_body': False}
            await asyncio.Event().wait()

        async def send(message):
            sent.append(message)

        await asyncio.wait_for(main.app(scope, receive, send), 3)
        status = next(m['status'] for m in sent if m['type'] == 'http.response.start')
        response = b''.join(m.get('body', b'') for m in sent if m['type'] == 'http.response.body')
        return status, json.loads(response)

    async def test_cas_commits_only_changed_fields_and_preserves_unrelated_updates(self):
        # A change to an unrelated field is not a conflict.
        self.assertEqual((await self.request({'auto_retry': False}))[0], 200)
        with patch.object(main, '_save_state_sync', wraps=main._save_state_sync) as save:
            status, response = await self.request({'monitor_interval': 90, 'record_on_add': True,
                                                   'expected': {'monitor_interval': 60, 'record_on_add': False}})
        save.assert_called_once_with(durable=True)
        self.assertEqual(status, 200)
        self.assertEqual((response['monitor_interval'], response['record_on_add'], response['auto_retry']), (90, True, False))
        self.assertNotIn('expected', response)
        self.assertEqual(state_store.load(self.path)['settings'], self.settings)
        self.assertEqual(json.loads(self.path.read_text())['settings'], self.settings)
        self.assertEqual(self.settings['proxy'], 'fixture-private')
        self.assertFalse(self.settings['backup_auto'])
        status, version = await self.request(method='GET', path='/api/version', authenticated=False)
        self.assertEqual(status, 200)
        self.assertEqual(type(version['settings_cas_version']), int)
        self.assertEqual(version['settings_cas_version'], 1)

    async def test_conflict_is_atomic_and_does_not_expose_values(self):
        original = dict(self.settings)
        with patch.object(main, '_save_state_sync') as save:
            status, response = await self.request({'monitor_interval': 90, 'record_on_add': True,
                                                   'expected': {'monitor_interval': 61, 'record_on_add': False}})
        self.assertEqual(status, 409)
        self.assertEqual(response, {'detail': 'Saved settings changed; reload before retrying'})
        save.assert_not_called()
        self.assertEqual(self.settings, original)
        self.assertEqual(state_store.load(self.path)['settings'], original)

    async def test_concurrent_same_field_cas_cannot_both_win(self):
        replies = await asyncio.gather(*(self.request({'monitor_interval': n, 'expected': {'monitor_interval': 60}})
                                         for n in (90, 120)))
        self.assertEqual(sorted(status for status, _ in replies), [200, 409])
        winner = next(response['monitor_interval'] for status, response in replies if status == 200)
        self.assertEqual(self.settings['monitor_interval'], winner)
        self.assertEqual(state_store.load(self.path)['settings']['monitor_interval'], winner)

    async def test_invalid_cas_is_rejected_without_mutation_or_echo(self):
        requests = [
            {'expected': None}, {'expected': {}}, {'expected': []},
            {'monitor_interval': 90, 'expected': {}},
            {'monitor_interval': 90, 'expected': {'monitor_interval': 60, 'auto_retry': True}},
            {'monitor_interval': '90', 'expected': {'monitor_interval': 60}},
            {'monitor_interval': 90, 'expected': {'monitor_interval': '60'}},
            {'monitor_interval': 90.0, 'expected': {'monitor_interval': 60}},
            {'monitor_interval': True, 'expected': {'monitor_interval': 60}},
            {'monitor_interval': 9, 'expected': {'monitor_interval': 60}},
            {'monitor_interval': 90, 'expected': {'monitor_interval': 9999}},
            {'record_on_add': 1, 'expected': {'record_on_add': False}},
            {'record_on_add': None, 'expected': {'record_on_add': False}},
            {'default_format': 'avi', 'expected': {'default_format': 'mp4'}},
            {'minimum_free_gib': 1025, 'expected': {'minimum_free_gib': 5}},
            {'cookies_file': 'x' * 256, 'expected': {'cookies_file': ''}},
        ]
        for key in ('proxy', 'extra_args', 'webhook_url', 'backup_auto', '_maintenance_drain', 'unknown'):
            requests.append({key: 'fixture-private', 'expected': {key: 'fixture-private'}})
        original = dict(self.settings)
        with patch.object(main, '_save_state_sync') as save:
            for request in requests:
                with self.subTest(request=request):
                    status, response = await self.request(request)
                    self.assertEqual(status, 400)
                    self.assertEqual(response, {'detail': 'Invalid expected settings fields or values'})
            save.assert_not_called()
        self.assertEqual(self.settings, original)
        self.assertEqual(state_store.load(self.path)['settings'], original)

    async def test_cookie_selection_uses_existing_path_policy(self):
        for name in ('../private.txt', 'not-text.json', 'x\0.txt'):
            status, _ = await self.request({'cookies_file': name, 'expected': {'cookies_file': ''}})
            self.assertEqual(status, 400)
        # The selector persists a filename reference, never cookie contents.
        status, response = await self.request({'cookies_file': 'fixture.txt', 'expected': {'cookies_file': ''}})
        self.assertEqual(status, 200)
        self.assertEqual(response['cookies_file'], 'fixture.txt')

    async def test_sqlite_failure_rolls_back_touched_values_and_missing_keys(self):
        original = dict(self.settings)
        original_export = self.path.read_bytes()
        with patch.object(state_store, 'save', side_effect=OSError('fixture commit failure')):
            status, response = await self.request({'monitor_interval': 90, 'record_on_add': True,
                                                   'expected': {'monitor_interval': 60, 'record_on_add': False}})
            self.assertEqual((status, response), (507, {'detail': 'Could not persist settings changes'}))
            # Legacy callers may set a field previously absent from a snapshot.
            self.assertEqual((await self.request({'max_duration': 30}))[0], 507)
        self.assertEqual(self.settings, original)
        self.assertEqual(state_store.load(self.path)['settings'], original)
        self.assertEqual(self.path.read_bytes(), original_export)

    async def test_json_export_failure_does_not_undo_authoritative_commit(self):
        original_export = self.path.read_bytes()
        with patch.object(main, '_export_state_json', side_effect=OSError('fixture export failure')):
            status, response = await self.request({'monitor_interval': 90, 'expected': {'monitor_interval': 60}})
        self.assertEqual(status, 200)
        self.assertEqual(response['monitor_interval'], 90)
        self.assertEqual(state_store.load(self.path)['settings']['monitor_interval'], 90)
        self.assertEqual(self.settings['monitor_interval'], 90)
        self.assertEqual(self.path.read_bytes(), original_export)
        self.assertFalse(main._state_export_current)

    async def test_legacy_patch_still_accepts_coercion_null_and_ignored_extra_fields(self):
        status, response = await self.request({'monitor_interval': '90', 'record_on_add': 'true',
                                               'auto_retry': None, 'unknown': 'ignored'})
        self.assertEqual(status, 200)
        self.assertEqual((response['monitor_interval'], response['record_on_add'], response['auto_retry']), (90, True, True))
        self.assertNotIn('unknown', response)
        self.assertEqual(state_store.load(self.path)['settings'], self.settings)
        self.assertEqual((await self.request({'proxy': 'fixture-new'}))[0], 400)
        self.assertEqual((await self.request({'minimum_free_gib': 1025}))[0], 400)

    async def test_cas_numeric_comparison_accepts_legacy_integral_float_but_not_bool(self):
        self.settings['retry_delay'] = 15.0  # legacy import represents delay as float
        status, response = await self.request({'retry_delay': 20, 'expected': {'retry_delay': 15}})
        self.assertEqual(status, 200)
        self.assertEqual(response['retry_delay'], 20)
        self.settings['monitor_interval'] = True  # corrupt/legacy input is not an integer
        status, _ = await self.request({'monitor_interval': 90, 'expected': {'monitor_interval': 10}})
        self.assertEqual(status, 409)
        self.settings['record_on_add'] = 0
        status, _ = await self.request({'record_on_add': True, 'expected': {'record_on_add': False}})
        self.assertEqual(status, 409)

    async def test_cas_uses_existing_authentication(self):
        status, _ = await self.request({'monitor_interval': 90, 'expected': {'monitor_interval': 60}}, authenticated=False)
        self.assertEqual(status, 401)
        self.assertEqual(self.settings['monitor_interval'], 60)
