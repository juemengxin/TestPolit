"""Supervise Mobile MCP and expose an authenticated host-gateway control server.

Run this script on the host and leave it running. TestPilot's Docker backend can then
request fixed Mobile MCP and Huace UI test operations through the Docker host gateway.
"""
import errno
import hmac
import ipaddress
import json
import os
import re
import secrets
import shutil
import signal
import socket
import subprocess
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.request import ProxyHandler, Request, build_opener
try:
    from .huace_android_ui_runner import HuaceAndroidUiRunner
except ImportError:  # Direct script execution places this directory on sys.path.
    from huace_android_ui_runner import HuaceAndroidUiRunner


ROOT = Path(__file__).resolve().parents[1]
DATA_DIR = ROOT / 'backend'
MCP_TOKEN_PATH = DATA_DIR / '.mobile-mcp-auth'
CONTROL_TOKEN_PATH = DATA_DIR / '.mobile-mcp-control-auth'
MCP_HOST = '0.0.0.0'
MCP_PROBE_HOST = '127.0.0.1'
MCP_PORT = 8933
CONTROL_HOST = '0.0.0.0'
CONTROL_PORT = 8934
MCP_PACKAGE = '@mobilenext/mobile-mcp@1.0.4'


def read_or_create_control_token():
    """Keep the local control credential private and stable across restarts."""
    if not CONTROL_TOKEN_PATH.exists():
        CONTROL_TOKEN_PATH.write_text(secrets.token_urlsafe(48))
        CONTROL_TOKEN_PATH.chmod(0o600)
    token = CONTROL_TOKEN_PATH.read_text().strip()
    if not token:
        raise RuntimeError('Mobile MCP 控制密钥文件为空')
    return token


class MobileMcpSupervisor:
    """Start only the pinned Mobile MCP package; never accept arbitrary commands."""

    def __init__(self):
        self.process = None
        self.lock = threading.Lock()
        self.recording_directory = DATA_DIR / '.mobile-recordings'
        self.recording_directory.mkdir(mode=0o700, parents=True, exist_ok=True)
        self.huace_ui_runner = HuaceAndroidUiRunner(DATA_DIR)
        if not MCP_TOKEN_PATH.is_file() or not MCP_TOKEN_PATH.read_text().strip():
            raise RuntimeError('缺少 Mobile MCP 私有访问密钥文件')
        self.environment = {
            **os.environ,
            'MOBILEMCP_AUTH': MCP_TOKEN_PATH.read_text().strip(),
            'MOBILEMCP_DISABLE_TELEMETRY': '1',
        }
        # Upstream traces may include typed passwords and screen text.
        self.environment.pop('LOG_FILE', None)

    @staticmethod
    def _port_is_open():
        try:
            with socket.create_connection((MCP_PROBE_HOST, MCP_PORT), timeout=0.35):
                return True
        except OSError:
            return False

    def status(self):
        running = self._port_is_open()
        managed = bool(self.process and self.process.poll() is None)
        return {'controller_available': True, 'running': running, 'managed': managed,
                'recording_directory': str(self.recording_directory)}

    def start(self):
        """Start once and wait for the MCP listener without exposing process output."""
        with self.lock:
            if self._port_is_open():
                return self.status()
            if self.process and self.process.poll() is not None:
                self.process = None
            npx_path = shutil.which('npx')
            if not npx_path:
                raise RuntimeError('宿主机未安装 Node.js / npx')
            self.process = subprocess.Popen(
                [npx_path, '-y', MCP_PACKAGE, '--listen', f'{MCP_HOST}:{MCP_PORT}'],
                cwd=ROOT,
                env=self.environment,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                start_new_session=True,
            )
            deadline = time.monotonic() + 25
            while time.monotonic() < deadline:
                if self.process.poll() is not None:
                    self.process = None
                    raise RuntimeError('Mobile MCP 进程已退出，请检查 Node.js、网络和 npm 源')
                if self._port_is_open():
                    return self.status()
                time.sleep(0.25)
            self._stop_managed_process()
            raise RuntimeError('Mobile MCP 启动超时，未监听 8933 端口')

    def _stop_managed_process(self):
        """Stop only the child process created by this supervisor."""
        process = self.process
        self.process = None
        if not process or process.poll() is not None:
            return
        try:
            os.killpg(process.pid, signal.SIGTERM)
            process.wait(timeout=3)
        except (OSError, subprocess.TimeoutExpired):
            try:
                os.killpg(process.pid, signal.SIGKILL)
            except OSError:
                pass


def make_handler(supervisor, control_token):
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, _format, *_args):
            # Avoid writing request headers or credentials to a shared log.
            return

        def _authorized(self):
            try:
                address = ipaddress.ip_address(self.client_address[0])
            except ValueError:
                return False
            if not (address.is_loopback or address.is_private):
                return False
            supplied = self.headers.get('Authorization', '')
            expected = f'Bearer {control_token}'
            return hmac.compare_digest(supplied.encode(), expected.encode())

        def _respond(self, status, payload):
            body = json.dumps(payload, ensure_ascii=False).encode('utf-8')
            self.send_response(status)
            self.send_header('Content-Type', 'application/json; charset=utf-8')
            self.send_header('Content-Length', str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def _read_json_body(self):
            try:
                length = int(self.headers.get('Content-Length', '0'))
            except ValueError:
                raise ValueError('请求长度无效')
            if not 1 <= length <= 8 * 1024 * 1024:
                raise ValueError('Huace CLI 请求不得超过 8 MB')
            try:
                payload = json.loads(self.rfile.read(length))
            except (UnicodeDecodeError, json.JSONDecodeError) as error:
                raise ValueError('请求 JSON 格式无效') from error
            return payload

        def do_GET(self):
            if not self._authorized():
                self._respond(401, {'detail': '未授权'})
                return
            if self.path == '/status':
                self._respond(200, supervisor.status())
                return
            match = re.fullmatch(r'/huace-ui-tests/([a-f0-9]{32})', self.path)
            if match:
                result = supervisor.huace_ui_runner.status(match.group(1))
                self._respond(200 if result else 404, result or {'detail': 'Huace CLI 任务不存在'})
                return
            self._respond(404, {'detail': 'Not found'})

        def do_POST(self):
            if not self._authorized():
                self._respond(401, {'detail': '未授权'})
                return
            if self.path == '/start':
                try:
                    self._respond(200, supervisor.start())
                except RuntimeError as error:
                    self._respond(503, {'detail': str(error)})
                return
            if self.path == '/huace-ui-tests':
                try:
                    task = supervisor.huace_ui_runner.start(self._read_json_body())
                    self._respond(202, task)
                except ValueError as error:
                    self._respond(400, {'detail': str(error)})
                except RuntimeError as error:
                    self._respond(503, {'detail': str(error)})
                return
            match = re.fullmatch(r'/huace-ui-tests/([a-f0-9]{32})/(cancel|cleanup)', self.path)
            if match:
                task_id, action = match.groups()
                if action == 'cancel':
                    cancelled = supervisor.huace_ui_runner.cancel(task_id)
                    self._respond(200 if cancelled else 404,
                                  {'status': 'cancelling' if cancelled else 'missing'})
                else:
                    supervisor.huace_ui_runner.cleanup(task_id)
                    self._respond(200, {'status': 'cleaned'})
                return
            self._respond(404, {'detail': 'Not found'})

    return Handler


def request_existing_controller(control_token, action='status'):
    """Reuse the project's active controller instead of binding its port twice."""
    headers = {'Authorization': f'Bearer {control_token}'}
    data = None
    if action == 'start':
        headers['Content-Type'] = 'application/json'
        data = b'{}'
    request = Request(f'http://127.0.0.1:{CONTROL_PORT}/{action}', data=data, headers=headers,
                      method='POST' if data is not None else 'GET')
    opener = build_opener(ProxyHandler({}))
    try:
        with opener.open(request, timeout=5) as response:
            result = json.load(response)
    except HTTPError as error:
        raise RuntimeError('Mobile MCP 控制端口已被其他服务占用，请检查 8934 端口') from error
    except URLError as error:
        if isinstance(error.reason, OSError) and error.reason.errno == errno.ECONNREFUSED:
            return None
        raise RuntimeError('无法读取已运行的 Mobile MCP 控制器状态') from error
    if not isinstance(result, dict) or result.get('controller_available') is not True:
        raise RuntimeError('Mobile MCP 控制器返回了无效状态')
    return result


def main():
    control_token = read_or_create_control_token()
    existing = request_existing_controller(control_token)
    if existing is not None:
        if not existing.get('running'):
            existing = request_existing_controller(control_token, 'start')
        print('Mobile MCP 本机控制器已运行；服务状态：' + ('运行中' if existing.get('running') else '未运行'))
        return

    supervisor = MobileMcpSupervisor()
    server = ThreadingHTTPServer(
        (CONTROL_HOST, CONTROL_PORT), make_handler(supervisor, control_token)
    )
    try:
        # Preserve the previous startup behavior, while keeping a controller alive
        # so the platform can restart the service later if it exits.
        try:
            initial_status = supervisor.start()
        except RuntimeError as error:
            initial_status = {'running': False, 'detail': str(error)}
        print('Mobile MCP 本机控制器已就绪；服务状态：' + ('运行中' if initial_status['running'] else '未运行'))
        server.serve_forever(poll_interval=0.5)
    except KeyboardInterrupt:
        pass
    finally:
        supervisor._stop_managed_process()
        server.server_close()


if __name__ == '__main__':
    main()
