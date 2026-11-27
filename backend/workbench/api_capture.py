"""Project-scoped lifecycle for the integrated, redacting HTTP(S) traffic recorder."""

import json
import importlib.util
import os
import shutil
import signal
import socket
import subprocess
import sys
import threading
import time
from pathlib import Path
from urllib.parse import urlsplit

from django.conf import settings
from django.core.files.base import ContentFile
from django.db import transaction
from django.utils import timezone
from rest_framework.exceptions import ValidationError

from .access import require_write
from .models import ApiCaptureSession, Artifact, Project
from .security import allowed_url, audit

_lock = threading.RLock()
_processes = {}
_capture_root = Path(settings.MEDIA_ROOT) / 'recording-proxy'
_max_hosts = 20


def _normalize_hosts(values):
    if isinstance(values, str):
        values = values.splitlines()
    if not isinstance(values, list) or not values or len(values) > _max_hosts:
        raise ValidationError('请填写 1–20 个已加入目标白名单的主机地址')
    authorities = []
    for raw in values:
        if not isinstance(raw, str) or not raw.strip():
            continue
        candidate = raw.strip()
        if '*' in candidate or any(char.isspace() for char in candidate):
            raise ValidationError('接口录制只接受精确主机名，不支持通配符')
        try:
            parsed = urlsplit(candidate if '://' in candidate else f'https://{candidate}')
            hostname = parsed.hostname
            port = parsed.port
            authority = parsed.netloc.lower()
        except ValueError as exc:
            raise ValidationError('主机地址或端口格式无效，请检查后重试') from exc
        if parsed.scheme not in ('http', 'https') or not hostname or parsed.username or parsed.password:
            raise ValidationError('主机地址格式无效；请填写 example.com 或 https://example.com')
        if parsed.path not in ('', '/') or parsed.query or parsed.fragment:
            raise ValidationError('请填写主机地址，不要包含 URL 路径、查询参数或片段')
        try:
            allowed_url(f'{parsed.scheme}://{authority}/')
        except ValueError as exc:
            raise ValidationError('主机地址或端口格式无效，请检查后重试') from exc
        # An explicitly typed default port and an implicit default port describe the same origin.
        default_port = 80 if parsed.scheme == 'http' else 443
        if port == default_port:
            authority = hostname.lower()
        if authority not in authorities:
            authorities.append(authority)
    if not authorities:
        raise ValidationError('至少填写一个目标白名单主机')
    return authorities


def _session_directory(session):
    path = (_capture_root / str(session.pk)).resolve()
    if path.parent != _capture_root.resolve():
        raise ValidationError('录制目录无效')
    return path


def _safe_pid_matches(pid, session_id):
    """Only stop our own proxy child, even when a server restart lost Popen handles."""
    if not pid or not sys.platform.startswith('linux'):
        return False
    try:
        command = Path(f'/proc/{pid}/cmdline').read_bytes().replace(b'\0', b' ').decode(errors='ignore')
        environment = Path(f'/proc/{pid}/environ').read_bytes().split(b'\0')
    except (FileNotFoundError, PermissionError, ProcessLookupError):
        return False
    expected = str((_capture_root / str(session_id)).resolve()).encode()
    return 'mitmproxy.tools.dump' in command and any(item == b'TESTPILOT_CAPTURE_DIR=' + expected for item in environment)


def _stop_process(session, timeout=8):
    process = _processes.pop(str(session.pk), None)
    if process is not None:
        if process.poll() is None:
            process.terminate()
            try:
                process.wait(timeout=timeout)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait(timeout=2)
        return
    if _safe_pid_matches(session.process_id, session.pk):
        try:
            os.kill(session.process_id, signal.SIGTERM)
        except ProcessLookupError:
            return
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline and _safe_pid_matches(session.process_id, session.pk):
            time.sleep(0.1)
        if _safe_pid_matches(session.process_id, session.pk):
            try:
                os.kill(session.process_id, signal.SIGKILL)
            except ProcessLookupError:
                pass


def _flow_count(directory):
    try:
        return max(0, int((directory / 'count.txt').read_text(encoding='ascii').strip()))
    except (OSError, ValueError):
        return 0


def session_payload(session, include_network_address=True):
    directory = _session_directory(session)
    process = _processes.get(str(session.pk))
    process_stopped = process.poll() is not None if process is not None else not _safe_pid_matches(session.process_id, session.pk)
    if session.status == 'recording' and process_stopped:
        ApiCaptureSession.objects.filter(pk=session.pk, status='recording').update(
            status='error', error='网络代理进程已结束，请重新开始录制', finished_at=timezone.now())
        session.refresh_from_db()
    count = session.capture_count if session.status in ('saved', 'cancelled') else _flow_count(directory)
    if count != session.capture_count:
        ApiCaptureSession.objects.filter(pk=session.pk).update(capture_count=count)
        session.capture_count = count
    result = {'id': str(session.pk), 'project': session.project_id, 'status': session.status,
              'allowed_hosts': session.allowed_hosts, 'resource_filter': session.resource_filter,
              'port': session.port, 'capture_count': count, 'error': session.error,
              'entity': session.entity_id, 'created_at': session.created_at,
              'started_at': session.started_at, 'finished_at': session.finished_at}
    artifact_id = session.artifacts.filter(category='api_recording').values_list('id', flat=True).first()
    # Legacy recordings attached the JSON file to an auto-generated knowledge document.
    if artifact_id is None and session.entity_id:
        artifact_id = Artifact.objects.filter(project_id=session.project_id, entity_id=session.entity_id,
                                              category='api_recording').values_list('id', flat=True).first()
    result['artifact_id'] = artifact_id
    if include_network_address:
        result['proxy_host'] = os.environ.get('TESTPILOT_RECORDING_PROXY_PUBLIC_HOST', '127.0.0.1')
    return result


def start_api_capture(user, project: Project, hosts, resource_filter='api-only'):
    require_write(user, project)
    if resource_filter not in ('off', 'static', 'api-only'):
        raise ValidationError('无效的接口过滤模式')
    authorities = _normalize_hosts(hosts)
    proxy_package_path = Path(os.environ.get('TESTPILOT_RECORDING_PROXY_PYTHONPATH', '/opt/testpilot-mitmproxy'))
    if not proxy_package_path.is_dir() and importlib.util.find_spec('mitmproxy') is None:
        raise ValidationError('网络录制依赖尚未安装；请重建 TestPilot 后端镜像')

    try:
        port = int(os.environ.get('TESTPILOT_RECORDING_PROXY_PORT', '18080'))
    except ValueError as exc:
        raise ValidationError('网络录制代理端口配置无效') from exc
    if not 1 <= port <= 65535:
        raise ValidationError('网络录制代理端口配置无效')
    with _lock:
        active = ApiCaptureSession.objects.filter(status__in=('starting', 'recording', 'error')).first()
        if active:
            raise ValidationError('已有网络录制会话正在运行，请先结束或取消')
        session = ApiCaptureSession.objects.create(project=project, created_by=user, status='starting',
                                                    allowed_hosts=authorities, resource_filter=resource_filter,
                                                    port=port)
        directory = _session_directory(session)
        conf_dir = directory / 'conf'
        try:
            directory.mkdir(parents=True, exist_ok=True, mode=0o700)
            conf_dir.mkdir(mode=0o700)
        except OSError as exc:
            ApiCaptureSession.objects.filter(pk=session.pk).update(
                status='error', error='无法建立网络录制临时目录', finished_at=timezone.now())
            raise ValidationError('无法建立网络录制临时目录，请检查后端媒体目录权限') from exc
        environment = os.environ.copy()
        environment['TESTPILOT_CAPTURE_DIR'] = str(directory)
        environment['TESTPILOT_CAPTURE_AUTHORITIES'] = json.dumps(authorities)
        environment['TESTPILOT_CAPTURE_FILTER'] = resource_filter
        backend_root = str(Path(__file__).resolve().parents[1])
        import_paths = [backend_root]
        if proxy_package_path.is_dir():
            import_paths.insert(0, str(proxy_package_path))
        if environment.get('PYTHONPATH'):
            import_paths.append(environment['PYTHONPATH'])
        environment['PYTHONPATH'] = os.pathsep.join(import_paths)
        # mitmproxy is installed into an isolated target directory, so its console
        # script is unavailable. Invoke the same entry point declared by the wheel.
        command = [sys.executable, '-c',
                   'from mitmproxy.tools.main import mitmdump; mitmdump()',
                   '-q', '--listen-host', '0.0.0.0', '--listen-port', str(port),
                   '--set', f'confdir={conf_dir}', '--set', 'body_size_limit=1m',
                   '-s', str(Path(__file__).with_name('recording_proxy_addon.py'))]
        try:
            process = subprocess.Popen(command, cwd=backend_root, env=environment,
                                       stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                                       stderr=subprocess.DEVNULL, close_fds=True, start_new_session=True)
            _processes[str(session.pk)] = process
            deadline = time.monotonic() + 8
            ready = False
            ca_certificate = conf_dir / 'mitmproxy-ca-cert.pem'
            while time.monotonic() < deadline:
                if process.poll() is not None:
                    break
                try:
                    with socket.create_connection(('127.0.0.1', port), timeout=0.2):
                        if ca_certificate.is_file():
                            ready = True
                            break
                except OSError:
                    pass
                time.sleep(0.1)
            if not ready:
                _stop_process(session)
                raise ValidationError('接口代理启动失败；请检查端口占用和后端运行环境')
            session.status = 'recording'
            session.process_id = process.pid
            session.started_at = timezone.now()
            session.save(update_fields=['status', 'process_id', 'started_at'])
            audit(user, project, 'api.recording_start', session.pk)
            return session_payload(session)
        except Exception:
            _stop_process(session)
            ApiCaptureSession.objects.filter(pk=session.pk).exclude(status='saved').update(
                status='error', error='网络录制代理启动失败', finished_at=timezone.now())
            shutil.rmtree(directory, ignore_errors=True)
            raise


def _read_records(directory):
    path = directory / 'flows.jsonl'
    if not path.exists():
        return []
    records = []
    with path.open(encoding='utf-8') as stream:
        for line in stream:
            if not line.strip():
                continue
            try:
                records.append(json.loads(line))
            except json.JSONDecodeError:
                continue
    return records


def finish_api_capture(session, user):
    require_write(user, session.project)
    with _lock, transaction.atomic():
        session.refresh_from_db()
        if session.status == 'saved':
            artifact = session.artifacts.filter(category='api_recording').first()
            return {'session': session_payload(session, include_network_address=False),
                    'artifact': {'id': artifact.pk, 'name': artifact.name} if artifact else None,
                    'entity': session.entity_id, 'request_count': session.capture_count}
        if session.status != 'recording':
            raise ValidationError('此接口录制会话已结束或失效')
        _stop_process(session)
        directory = _session_directory(session)
        records = _read_records(directory)
        artifact = Artifact.objects.create(
            project=session.project, capture_session=session, name='raw01.json', category='api_recording',
            file=ContentFile(json.dumps(records, ensure_ascii=False, indent=2).encode('utf-8'),
                             name='raw01.json'))
        session.status = 'saved'
        session.capture_count = len(records)
        session.entity = None
        session.finished_at = timezone.now()
        session.error = ''
        session.save(update_fields=['status', 'capture_count', 'entity', 'finished_at', 'error'])
        audit(user, session.project, 'api.recording_finish', session.pk)
        shutil.rmtree(directory, ignore_errors=True)
        return {'session': session_payload(session, include_network_address=False),
                'artifact': {'id': artifact.pk, 'name': artifact.name},
                'request_count': len(records)}


def cancel_api_capture(session, user):
    require_write(user, session.project)
    with _lock:
        if session.status in ('saved', 'cancelled'):
            return
        _stop_process(session)
        shutil.rmtree(_session_directory(session), ignore_errors=True)
        session.status = 'cancelled'
        session.finished_at = timezone.now()
        session.save(update_fields=['status', 'finished_at'])
        audit(user, session.project, 'api.recording_cancel', session.pk)


def certificate_path(session, user):
    require_write(user, session.project)
    if session.created_by_id != user.pk or session.status != 'recording':
        raise ValidationError('只有录制创建者可下载当前会话的 CA 公共证书')
    path = _session_directory(session) / 'conf' / 'mitmproxy-ca-cert.pem'
    if not path.is_file():
        raise ValidationError('证书尚未生成，请稍后重试')
    return path
