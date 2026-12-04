"""Synthetic device-flow parsing; never invokes a real provider login."""
import io
import json
import subprocess
import sys
import unittest
from unittest.mock import Mock
from unittest.mock import patch

from test_shared_board import load_window
import test_workbench_p2_api as api_fixtures


class LoginCaptureTests(unittest.TestCase):
    _start_server = api_fixtures.WorkbenchP2ApiTests._start_server
    _req = api_fixtures.WorkbenchP2ApiTests._req

    @classmethod
    def setUpClass(cls):
        cls.window = load_window()

    def test_exact_kimi_labels_and_safe_urls(self):
        capture = self.window._LoginCapture(Mock(stdout=None, stderr=None))
        capture._parse(b'Opening browser for Kimi device login: https://kimi.com/device')
        capture._parse(b'If the browser did not open, paste the URL above and enter code: AB12-CD34')
        self.assertEqual(capture.snapshot(), ('AB12-CD34', 'https://kimi.com/device', False))
        for url in ('http://kimi.com/device', 'https://kimi.com.evil.test/device',
                    'https://evil@kimi.com/device', 'https://kimi.com:443/device',
                    'https://kimi.com/device?redirect=https://evil.test',
                    'https://kimi.com/device#fragment', 'https://kimi.com/%2fsecret',
                    'https://kimi.com/redirect/evil'):
            with self.subTest(url=url):
                self.assertIsNone(capture._safe_url(url))
        self.assertEqual(capture._safe_url('https://kimi.ai/device'), 'https://kimi.ai/device')
        self.assertEqual(capture._safe_url('https://www.kimi.com/code'), 'https://www.kimi.com/code')
        self.assertEqual(capture._safe_url('https://www.kimi.ai/code'), 'https://www.kimi.ai/code')

    def test_url_user_code_must_match_and_is_removed(self):
        capture = self.window._LoginCapture(Mock(stdout=None, stderr=None))
        capture._parse(b'Opening browser for Kimi device login: https://www.kimi.com/code/authorize_device?user_code=AB12-CD34')
        self.assertIsNone(capture.snapshot()[1])
        capture._parse(b'If the browser did not open, paste the URL above and enter code: AB12-CD34')
        self.assertEqual(capture.snapshot()[:2], ('AB12-CD34', 'https://www.kimi.com/code/authorize_device'))
        for url in ('https://www.kimi.com/code/authorize_device?user_code=ZZZZ',
                    'https://www.kimi.com/code/authorize_device?user_code=AB12-CD34&user_code=AB12-CD34',
                    'https://www.kimi.com/code/authorize_device?user_code=AB12-CD34&redirect=https://evil.test',
                    'https://www.kimi.com/code/authorize_device?token=secret',
                    'https://www.kimi.com/code/authorize_device?user_code=AB12-CD34#x',
                    'https://www.evil.kimi.com/code?user_code=AB12-CD34'):
            with self.subTest(url=url):
                capture._parse(('Opening browser for Kimi device login: ' + url).encode())
                self.assertIsNone(capture.snapshot()[1])

    def test_arbitrary_secrets_are_never_returned(self):
        capture = self.window._LoginCapture(Mock(stdout=None, stderr=None))
        capture._parse(b'token=SECRET email=user@example.com enter code: SECRET')
        capture._parse(b'Invalid configuration: config.toml token=SECRET user@example.com')
        code, url, config_error = capture.snapshot()
        self.assertIsNone(code)
        self.assertIsNone(url)
        self.assertEqual(self.window._login_failure('kimicode', config_error), {
            'errorCode': 'kimi_config_invalid',
            'errorMessage': 'Kimi Code 本机配置校验失败，请运行 kimi doctor config 检查配置后重试。',
        })
        for role in ('codex', 'opencode', 'antigravity', 'zcode'):
            self.assertEqual(self.window._login_failure(role)['errorCode'], 'login_process_failed')

    def test_streams_are_drained_concurrently_and_oversized_lines_discarded(self):
        script = ("import sys; "
                  "sys.stdout.buffer.write(b'x'*100000+b'\\n'); sys.stdout.flush(); "
                  "sys.stderr.write('Opening browser for Kimi device login: https://kimi.ai/device\\n'"
                  "+'If the browser did not open, paste the URL above and enter code: AB12-CD34\\n'); "
                  "sys.stderr.flush()")
        child = subprocess.Popen([sys.executable, '-c', script], stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        capture = self.window._LoginCapture(child)
        self.assertEqual(child.wait(timeout=10), 0)
        self.assertEqual(capture.snapshot(finished=True), ('AB12-CD34', 'https://kimi.ai/device', False))

    def test_malicious_long_code_or_unlabelled_code_not_accepted(self):
        capture = self.window._LoginCapture(Mock(stdout=None, stderr=None))
        for value in (b'enter code: abcdef', b'enter code: SECRETSECRETSECRETSECRETSECRET',
                      b'noise enter code: AB12-CD34', b'enter code: AB12-CD34 token'):
            capture._parse(value)
        self.assertIsNone(capture.snapshot()[0])

    def test_http_active_and_failure_do_not_leak_output(self):
        child = Mock(stdout=io.BytesIO(), stderr=io.BytesIO(
            b'Opening browser for Kimi device login: https://kimi.com/device\n'
            b'If the browser did not open, paste the URL above and enter code: AB12-CD34\n'
            b'Invalid configuration token=secret user@example.com\n'))
        child.poll.side_effect = [None, 1]
        window = self.window
        with (patch('test_workbench_p2_api.load_window', return_value=window),
              patch.object(window, '_start_official_login', return_value=child)):
            server, origin, _, _ = self._start_server(quota_pools_provider=lambda **opts: {
                'pools': {'kimi': {'reauthRole': 'kimicode'}}})
            headers = {'Origin': origin, 'Content-Type': 'application/json'}
            path = '/api/ops/credential-dialog'
            status, raw, _ = self._req(server.server_port, 'POST', path,
                                       body={'role': 'kimicode', 'poolId': 'kimi'}, headers=headers)
            self.assertEqual(status, 202)
            query = path + '?receipt=' + json.loads(raw)['loginReceipt']
            status, raw, _ = self._req(server.server_port, 'GET', query, headers=headers)
            active = json.loads(raw)
            self.assertEqual(active['state'], 'active')
            self.assertEqual(active['userCode'], 'AB12-CD34')
            self.assertEqual(active['verificationUrl'], 'https://kimi.com/device')
            status, raw, _ = self._req(server.server_port, 'GET', query, headers=headers)
            failed = json.loads(raw)
            self.assertEqual(failed['state'], 'failed')
            self.assertEqual(failed['errorCode'], 'kimi_config_invalid')
            self.assertNotIn('secret', raw.decode().lower())
            self.assertNotIn('user@example.com', raw.decode().lower())

    def test_active_kimi_flow_is_reused_only_for_the_same_pool_and_region(self):
        child = Mock(stdout=None, stderr=None)
        child.poll.return_value = None
        window = self.window
        with (patch('test_workbench_p2_api.load_window', return_value=window),
              patch.object(window, '_start_official_login', return_value=child) as login):
            server, origin, _, _ = self._start_server(quota_pools_provider=lambda **opts: {
                'pools': {'local': {'reauthRole': 'kimicode'}, 'other': {'reauthRole': 'kimicode'}}})
            headers = {'Origin': origin, 'Content-Type': 'application/json'}
            path = '/api/ops/credential-dialog'
            body = {'role': 'kimicode', 'poolId': 'local', 'region': 'mainland-cn'}
            status, raw, _ = self._req(server.server_port, 'POST', path, body=body, headers=headers)
            self.assertEqual(status, 202)
            receipt = json.loads(raw)['loginReceipt']
            for different in ({'region': 'global'}, {'poolId': 'other'}):
                status, raw, _ = self._req(server.server_port, 'POST', path, body={**body, **different}, headers=headers)
                self.assertEqual(status, 409)
                self.assertEqual(json.loads(raw)['code'], 'credential_dialog_busy')
                self.assertNotIn('loginReceipt', json.loads(raw))
            status, raw, _ = self._req(server.server_port, 'POST', path, body=body, headers=headers)
            self.assertEqual(status, 202)
            self.assertEqual(json.loads(raw)['loginReceipt'], receipt)
            login.assert_called_once()


if __name__ == '__main__':
    unittest.main()
