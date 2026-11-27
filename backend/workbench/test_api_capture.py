"""End-to-end checks for the local HTTP capture proxy and its redaction boundary."""

import http.client
import json
import os
import socket
import tempfile
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.test import TestCase

from . import api_capture
from .api_capture import cancel_api_capture, finish_api_capture, start_api_capture
from .models import ApiCaptureSession, Artifact, AuditEvent, Project


def _available_port():
    with socket.socket() as listener:
        listener.bind(('127.0.0.1', 0))
        return listener.getsockname()[1]


class _JsonTargetHandler(BaseHTTPRequestHandler):
    def do_POST(self):
        self.rfile.read(int(self.headers.get('Content-Length', '0')))
        body = json.dumps({'ok': True, 'token': 'response-secret'}).encode()
        self.send_response(200)
        self.send_header('Content-Type', 'application/json')
        self.send_header('Content-Length', str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        if self.path.endswith('.js'):
            body, content_type = b'window.fixture = true;', 'application/javascript'
        else:
            body, content_type = b'{"ok":true}', 'application/json'
        self.send_response(200)
        self.send_header('Content-Type', content_type)
        self.send_header('Content-Length', str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, _format, *_args):
        return


class ApiCaptureIntegrationTests(TestCase):
    """Exercise the actual proxy against a loopback-only test HTTP server."""

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.target = ThreadingHTTPServer(('127.0.0.1', 0), _JsonTargetHandler)
        cls.target_port = cls.target.server_address[1]
        cls.target_thread = threading.Thread(target=cls.target.serve_forever, daemon=True)
        cls.target_thread.start()

    @classmethod
    def tearDownClass(cls):
        cls.target.shutdown()
        cls.target.server_close()
        cls.target_thread.join(timeout=2)
        super().tearDownClass()

    def setUp(self):
        self.owner = get_user_model().objects.create_user(username='capture-owner')
        self.project = Project.objects.create(name='API Capture Test', key='APICAPTURE', owner=self.owner)
        self.temp_dir = tempfile.TemporaryDirectory(prefix='testpilot-api-capture-test-')
        self.capture_root_patch = patch.object(api_capture, '_capture_root', Path(self.temp_dir.name) / 'captures')
        self.capture_root_patch.start()
        self.addCleanup(self.capture_root_patch.stop)
        self.addCleanup(self.temp_dir.cleanup)
        self.proxy_port = _available_port()
        self.target_authority = f'127.0.0.1:{self.target_port}'
        self.session = None
        self.addCleanup(self._cancel_unfinished_session)

    def _start(self, resource_filter='api-only'):
        env_patch = patch.dict(os.environ, {
            'TESTPILOT_ALLOWED_TARGETS': self.target_authority,
            'TESTPILOT_RECORDING_PROXY_PORT': str(self.proxy_port),
        })
        env_patch.start()
        self.addCleanup(env_patch.stop)
        self.session = start_api_capture(self.owner, self.project, [self.target_authority], resource_filter)
        return self.session

    def _request_through_proxy(self, port, method, path, body=None, headers=None):
        connection = http.client.HTTPConnection('127.0.0.1', self.proxy_port, timeout=5)
        target_url = f'http://127.0.0.1:{port}{path}'
        request_headers = {'Host': f'127.0.0.1:{port}', **(headers or {})}
        connection.request(method, target_url, body=body, headers=request_headers)
        response = connection.getresponse()
        result = (response.status, response.read())
        connection.close()
        return result

    def _cancel_unfinished_session(self):
        if self.session:
            active = ApiCaptureSession.objects.filter(pk=self.session['id'], status='recording').first()
            if active:
                cancel_api_capture(active, self.owner)

    def test_proxy_records_allowlisted_api_and_saves_redacted_artifact(self):
        session_data = self._start()
        secret_values = ('query-secret', 'header-secret', 'body-secret', 'response-secret')
        status, body = self._request_through_proxy(
            self.target_port,
            'POST',
            '/login?token=query-secret',
            body=b'{"username":"tester","password":"body-secret"}',
            headers={'Authorization': 'Bearer header-secret', 'Content-Type': 'application/json'},
        )
        self.assertEqual(status, 200)
        self.assertIn(b'"ok": true', body)

        saved_status, _ = self._request_through_proxy(self.target_port, 'GET', '/app.js')
        self.assertEqual(saved_status, 200)
        blocked_status, _ = self._request_through_proxy(_available_port(), 'GET', '/')
        self.assertEqual(blocked_status, 403)

        session = ApiCaptureSession.objects.get(pk=session_data['id'])
        result = finish_api_capture(session, self.owner)
        self.session = None
        self.assertEqual(result['session']['status'], 'saved')
        self.assertEqual(result['request_count'], 1)
        self.assertIsNone(result['entity'])
        artifact = Artifact.objects.get(capture_session=session, name='raw01.json')
        self.assertIsNone(artifact.entity_id)
        captured = artifact.file.read().decode('utf-8')
        for secret in secret_values:
            self.assertNotIn(secret, captured)
        self.assertIn('[REDACTED]', captured)
        self.assertTrue(AuditEvent.objects.filter(project=self.project, action='api.recording_finish').exists())

    def test_cancel_stops_proxy_and_discards_unsaved_capture(self):
        session_data = self._start(resource_filter='off')
        session = ApiCaptureSession.objects.get(pk=session_data['id'])
        capture_directory = api_capture._session_directory(session)
        self.assertTrue(capture_directory.exists())

        cancel_api_capture(session, self.owner)
        self.session = None
        session.refresh_from_db()
        self.assertEqual(session.status, 'cancelled')
        self.assertFalse(capture_directory.exists())
