"""Manage one local recording session; database writes stay in the API process."""

import atexit
import json
import multiprocessing
import os
import re
import signal
import socket
import subprocess
import tempfile
import threading
import time
from pathlib import Path
from uuid import uuid4
from urllib.parse import urlsplit, urlunsplit

from django.db import transaction

from .access import require_write
from .entities import save_revision
from .models import Entity, Project, Resource
from .recording_browser import run_browser_session
from .security import allowed_url, audit, redact

_lock = threading.RLock()
_session = None
_SNAPSHOT_ASSIGNMENT = re.compile(
    r"""(?i)(["']?(?:password|passwd|secret|token|authorization|cookie|api.?key|access.?key|credential|验证码|密码|密钥|令牌|手机号|phone|email|邮箱)["']?\s*[:=]\s*["']?)[^"'\s,;}]+"""
)
_SNAPSHOT_PHONE = re.compile(r'(?<!\d)(?:\+?86[- ]?)?1[3-9]\d{9}(?!\d)')
_SNAPSHOT_EMAIL = re.compile(r'(?i)\b[A-Z0-9._%+-]+@[A-Z0-9.-]+\.[A-Z]{2,}\b')


def _receive(session, timeout=45):
    """Bound IPC waits and expose only safe error messages from the recorder."""
    channel = session['channel']
    try:
        if not channel.poll(timeout):
            raise ValueError('录制浏览器响应超时，请重新开始录制')
        result = channel.recv()
    except (EOFError, BrokenPipeError, OSError) as exc:
        raise ValueError('录制浏览器已断开，请重新开始录制') from exc
    if result.get('status') == 'error':
        raise ValueError(result['error'])
    return result


def _sanitize_snapshot_text(value):
    """Keep useful page labels while removing common credentials and personal identifiers."""
    value = redact(value)
    value = _SNAPSHOT_ASSIGNMENT.sub(r'\1[REDACTED]', value)
    value = _SNAPSHOT_PHONE.sub('[PHONE REDACTED]', value)
    return _SNAPSHOT_EMAIL.sub('[EMAIL REDACTED]', value)


def _close_session(session):
    """Gracefully close Google Chrome first, then reclaim the process and temporary Trace."""
    process, channel = session['process'], session['channel']
    try:
        proxy = session.get('display_proxy')
        if proxy:
            # Closing the websocket server disconnects every viewer before another owner can record.
            try:
                os.killpg(proxy.pid, signal.SIGTERM)
                proxy.wait(timeout=3)
            except ProcessLookupError:
                pass
            except subprocess.TimeoutExpired:
                os.killpg(proxy.pid, signal.SIGKILL)
                proxy.wait(timeout=2)
        if process.is_alive():
            try:
                channel.send('cancel')
            except (BrokenPipeError, EOFError, OSError):
                pass
            process.join(timeout=5)
        if process.is_alive():
            process.terminate()
            process.join(timeout=3)
        if process.is_alive():
            process.kill()
            process.join(timeout=2)
    finally:
        channel.close()
        session['directory'].cleanup()


def _start_display_proxy(session):
    """Expose the recording desktop only behind the authenticated frontend proxy."""
    proxy = subprocess.Popen(
        ['/opt/bin/noVNC/utils/novnc_proxy', '--listen', '7900', '--vnc', 'localhost:5900'],
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True,
    )
    session['display_proxy'] = proxy
    deadline = time.monotonic() + 8
    while time.monotonic() < deadline and proxy.poll() is None:
        try:
            with socket.create_connection(('127.0.0.1', 7900), timeout=0.5):
                return
        except OSError:
            time.sleep(0.1)
    raise ValueError('录制画面服务启动失败，请检查 Docker 浏览器服务')


def _discard_session():
    global _session
    session, _session = _session, None
    if session:
        _close_session(session)


atexit.register(_discard_session)


def start_recording(user, project: Project, target_url: str) -> dict:
    """Launch an isolated owner-only session after permission and target checks."""
    global _session
    require_write(user, project)
    target_url = allowed_url(target_url)
    with _lock:
        if _session and not _session['process'].is_alive():
            _discard_session()
        if _session:
            raise ValueError('已有录制会话正在运行，请先结束或取消当前录制')
        # Spawn avoids inheriting Gunicorn sockets, database connections and Playwright greenlets.
        context = multiprocessing.get_context('spawn')
        parent_channel, child_channel = context.Pipe()
        directory = tempfile.TemporaryDirectory(prefix='testpilot-recording-')
        process = context.Process(target=run_browser_session, args=(child_channel, target_url, directory.name), daemon=True)
        session = {
            'id': uuid4().hex, 'user_id': user.pk, 'project_id': project.pk,
            'process': process, 'channel': parent_channel, 'directory': directory, 'target_url': target_url,
            'test_points': [], 'snapshots': [],
        }
        try:
            process.start()
            child_channel.close()
            if _receive(session).get('status') != 'ready':
                raise ValueError('录制浏览器启动失败')
            _start_display_proxy(session)
            audit(user, project, 'ui.recording_start', session['id'])
            _session = session
            return {'session_id': session['id'], 'target_url': target_url, 'status': 'recording'}
        except Exception:
            child_channel.close()
            _close_session(session)
            raise


def _get_session(user, session_id):
    if not _session or _session['id'] != session_id:
        raise ValueError('录制会话不存在或已结束，请重新开始')
    if _session['user_id'] != user.pk:
        raise PermissionError('无权操作此录制会话')
    require_write(user, Project.objects.get(pk=_session['project_id']))
    return _session


def recording_status(user):
    """Restore only the owner's authorized session and report capture errors honestly."""
    with _lock:
        if not _session:
            return {'active': False}
        if not _session['process'].is_alive():
            _discard_session()
            return {'active': False, 'error': '录制会话已结束，请重新开始'}
        if _session['user_id'] != user.pk:
            return {'active': True, 'session_id': None}
        session = _get_session(user, _session['id'])
        try:
            session['channel'].send('status')
            status = _receive(session, timeout=5)
        except (ValueError, OSError):
            _discard_session()
            return {'active': False, 'error': '录制浏览器已断开，请重新开始'}
        return {**status, 'active': True, 'session_id': session['id'], 'target_url': session['target_url'],
                'project_id': session['project_id'], 'test_points': session['test_points'],
                'snapshots': session['snapshots']}


def authorize_recording_screen(user):
    """Nginx checks this for both desktop assets and the websocket upgrade."""
    from rest_framework.exceptions import PermissionDenied
    with _lock:
        if not _session or _session['user_id'] != user.pk or not _session['process'].is_alive():
            raise PermissionDenied('无权访问此录制画面')
        require_write(user, Project.objects.get(pk=_session['project_id']))


def _create_case(project, user, directory, name, test_points):
    """Persist captured manual actions, rather than treating Trace API calls as user gestures."""
    from .executors import validate_config
    capture = json.loads(Path(directory, 'actions.json').read_text(encoding='utf-8'))
    if capture.get('error'):
        raise ValueError(capture['error'])
    steps = capture['steps']
    if len(steps) < 2:
        raise ValueError('未录制到页面交互，请至少完成一次点击或输入后再生成用例')
    base_url = allowed_url(steps[0]['value'])
    warnings = capture.get('warnings', [])
    config = {
        'platform': 'web', 'base_url': base_url, 'priority': 'P1', 'test_type': 'functional',
        'preconditions': '由平台 Playwright 录制生成；请复核步骤与断言。', 'steps': steps,
        'automation_status': 'ready', 'verification_status': 'unverified',
        'recording_source': 'platform-playwright-recorder', 'recording_actions': len(steps),
        'recording_browser': 'chrome',
        'recording_warnings': warnings,
        # Review state is only needed during the recording session. The persisted
        # case schema intentionally stores the reviewed checkpoint content only.
        'test_points': [
            {'name': point['name'], 'expected': point.get('expected', '')}
            for point in test_points
        ],
        'notes': '\n'.join(['录制不代表测试通过；请补充预期结果与断言，复核步骤后执行。', *warnings]),
    }
    validate_config('ui_case', config)
    with transaction.atomic():
        item = Entity.objects.create(project=project, kind='ui_case', name=name[:150], config=config, created_by=user)
        save_revision(item, user)
        audit(user, project, 'ui.recording_finish', item.pk)
    return item


def finish_recording(user, session_id, case_name=''):
    """Finalize the capture, create its first version and always discard raw recording files."""
    with _lock:
        session = _get_session(user, session_id)
        if any(point.get('review_status') != 'approved' for point in session.get('test_points', [])):
            raise ValueError('请先审核通过所有测试功能点，再生成用例')
        if any(snapshot.get('saved_to_module') is False for snapshot in session.get('snapshots', [])):
            raise ValueError('请先保存本次采集的功能点，再生成用例')
        try:
            session['channel'].send('stop')
            if _receive(session).get('status') != 'stopped':
                raise ValueError('录制尚未结束，请重试')
            return _create_case(Project.objects.get(pk=session['project_id']), user, session['directory'].name,
                                case_name.strip() or f'Web 录制用例 {session_id[:8]}',
                                session.get('test_points', []))
        finally:
            _discard_session()


def cancel_recording(user, session_id):
    """Stop only the caller's own session without saving a case."""
    with _lock:
        session = _get_session(user, session_id)
        project = Project.objects.get(pk=session['project_id'])
        _discard_session()
        audit(user, project, 'ui.recording_cancel', session_id)


def add_recording_test_point(user, session_id, name, expected=''):
    """Attach a manual checkpoint to the active browser recording."""
    if not isinstance(name, str) or not isinstance(expected, str):
        raise ValueError('功能点名称和预期结果必须是文本')
    name = name.strip()
    expected = expected.strip()
    if not name or len(name) > 200 or len(expected) > 500:
        raise ValueError('功能点名称必填且不超过 200 个字符，预期结果不超过 500 个字符')
    with _lock:
        session = _get_session(user, session_id)
        if not session['process'].is_alive():
            raise ValueError('录制会话已结束，请重新开始')
        points = session['test_points']
        if len(points) >= 100:
            raise ValueError('最多添加 100 个测试功能点')
        points.append({'name': name, 'expected': expected, 'review_status': 'pending'})
        audit(user, Project.objects.get(pk=session['project_id']), 'ui.recording_test_point', session_id)
        return points


def perform_recording_ai_action(user, session_id, action, description, value='', model_id=None, skill_source_id=None):
    from .web_ai_recording import recording_model, recording_skill, validate_ai_action
    command = validate_ai_action(action, description, value)
    with _lock:
        session = _get_session(user, session_id)
        if not session['process'].is_alive():
            raise ValueError('录制会话已结束，请重新开始')
        recording_model(session['project_id'], model_id)
        recording_skill(session['project_id'], skill_source_id)
        session['channel'].send({'type': 'ai_action', **command, 'model_id': model_id, 'project_id': session['project_id'], 'skill_source_id': skill_source_id})
        if not session['channel'].poll(45):
            _discard_session()
            raise ValueError('AI 操作超时，录制会话已关闭，请重新开始')
        result = _receive(session, timeout=0)
        if result.get('status') != 'ai_complete':
            raise ValueError('AI 操作响应无效，请重新开始录制')
        audit(user, Project.objects.get(pk=session['project_id']), 'ui.recording_ai_' + action, session_id)
        return {'result': _sanitize_snapshot_text(json.dumps(result.get('result', {}), ensure_ascii=False))[:12000]}


def approve_recording_test_point(user, session_id, index):
    """Mark one browser recording feature point as reviewed and approved."""
    if type(index) is not int or index < 0:
        raise ValueError('功能点序号无效')
    with _lock:
        session = _get_session(user, session_id)
        if not session['process'].is_alive():
            raise ValueError('录制会话已结束，请重新开始')
        points = session['test_points']
        if index >= len(points):
            raise ValueError('功能点不存在，请刷新录制页后重试')
        points[index]['review_status'] = 'approved'
        from .snapshot_points import indexed_snapshot_points, save_snapshot_module_points
        for snapshot in session['snapshots']:
            try:
                selected_snapshot, indexed_points = indexed_snapshot_points(
                    points, session['snapshots'], snapshot.get('snapshot_index'))
            except ValueError:
                continue
            if (snapshot.get('saved_to_module', True)
                    and any(point_index == index for point_index, _point in indexed_points)):
                save_snapshot_module_points(Project.objects.get(pk=session['project_id']), user,
                                            selected_snapshot, indexed_points, 'web', session_id)
                break
        audit(user, Project.objects.get(pk=session['project_id']), 'ui.recording_test_point_approved', session_id)
        return points


def generate_recording_snapshot_cases(user, session_id, snapshot_index, model_id, skill_source_id=None, count=10,
                                      case_skill_resource_id=None):
    from .snapshot_cases import draft_snapshot_cases, save_snapshot_cases
    with _lock:
        session = _get_session(user, session_id)
        project = Project.objects.get(pk=session['project_id'])
        draft = draft_snapshot_cases(project, session.get('test_points', []), session.get('snapshots', []),
                                     snapshot_index, model_id, skill_source_id, count, 'web', case_skill_resource_id)
        require_write(user, project)
        return save_snapshot_cases(project, user, *draft, 'web', execution_context={'base_url': session['target_url']})


def capture_recording_snapshot(user, session_id, module, func='', desc='', model_id=None, skill_source_id=None,
                               skill_resource_id=None):
    """Turn a temporary Web SNAP capture into a feature point for the eventual case."""
    if not all(isinstance(value, str) for value in (module, func, desc)):
        raise ValueError('模块、功能点和页面描述必须为文本')
    module, func, desc = (value.strip() for value in (module, func, desc))
    if not module or len(module) > 150 or len(func) > 200 or len(desc) > 500:
        raise ValueError('请填写模块名称；功能点最多 200 字，页面描述最多 500 字')
    with _lock:
        session = _get_session(user, session_id)
        if not session['process'].is_alive():
            raise ValueError('录制会话已结束，请重新开始')
        if len(session['test_points']) >= 100:
            raise ValueError('最多添加 100 个测试功能点')
        from .snapshot_points import snapshot_resources, generate_snapshot_points
        if skill_resource_id is None:
            model, skill = snapshot_resources(session['project_id'], model_id, skill_source_id, 'web')
        else:
            model, skill = snapshot_resources(session['project_id'], model_id, skill_source_id, 'web',
                                              skill_resource_id=skill_resource_id)
        session['channel'].send({'type': 'snapshot', 'module': module, 'func': func, 'desc': desc})
        result = _receive(session, timeout=60)
        if result.get('status') != 'snapshot':
            raise ValueError('页面快照采集失败，请刷新页面后重试')
        snapshot_dir = Path(session['directory'].name) / 'snapshots'
        screenshot_path = snapshot_dir / result['screenshot']
        dom_path = snapshot_dir / result['dom']
        if not screenshot_path.is_file() or not dom_path.is_file() or screenshot_path.stat().st_size > 20 * 1024 * 1024:
            raise ValueError('页面快照文件无效或超过 20 MB')

        parsed_url = urlsplit(result.get('url', ''))
        safe_url = _sanitize_snapshot_text(urlunsplit((parsed_url.scheme, parsed_url.netloc, parsed_url.path, '', '')))
        safe_title = _sanitize_snapshot_text(result.get('title', ''))
        safe_module = _sanitize_snapshot_text(module)[:150]
        safe_func = _sanitize_snapshot_text(func)[:200]
        screenshot_bytes = screenshot_path.read_bytes()
        points = generate_snapshot_points(model, skill, screenshot_bytes, 'image/png',
                                          safe_module, safe_func, _sanitize_snapshot_text(desc),
                                          _sanitize_snapshot_text(result.get('content', '')),
                                          100 - len(session['test_points']))
        points = [{**point, 'name': _sanitize_snapshot_text(point['name']),
                   'expected': _sanitize_snapshot_text(point['expected'])} for point in points]
        original_point_count = len(session['test_points'])
        snapshot = {'module': safe_module, 'func': safe_func, 'title': safe_title,
                    'desc': _sanitize_snapshot_text(desc), 'url': safe_url,
                    'screenshot': screenshot_path.name, 'snapshot_index': result['snapshot_index'],
                    'point_name': '；'.join(point['name'] for point in points), 'point_count': len(points),
                    'model_id': model.pk, 'saved_to_module': False}
        if isinstance(skill, Resource):
            snapshot.update(skill_resource_id=skill.pk)
        else:
            snapshot.update(skill_source_id=skill.pk)
        project = Project.objects.get(pk=session['project_id'])
        session['test_points'].extend(points)
        session['snapshots'].append(snapshot)
        if points:
            try:
                saved = save_recording_snapshot_points(user, session_id, snapshot['snapshot_index'])
                snapshot = saved['snapshot']
            except Exception:
                del session['test_points'][original_point_count:]
                session['snapshots'].pop()
                raise
        audit(user, project, 'ui.recording_snapshot', session_id)
        return {'snapshot': snapshot, 'snapshots': session['snapshots'],
                'test_points': session['test_points']}


def save_recording_snapshot_points(user, session_id, snapshot_index):
    """Save one captured Web snapshot's generated feature points to its module."""
    if type(snapshot_index) is not int or snapshot_index < 1:
        raise ValueError('页面快照序号无效')
    with _lock:
        session = _get_session(user, session_id)
        if not session['process'].is_alive():
            raise ValueError('录制会话已结束，请重新开始')
        from .snapshot_points import indexed_snapshot_points, save_snapshot_module_points
        snapshot, indexed_points = indexed_snapshot_points(session['test_points'], session['snapshots'], snapshot_index)
        if snapshot.get('saved_to_module', True):
            return {'snapshot': snapshot, 'snapshots': session['snapshots'], 'test_points': session['test_points']}
        screenshot_name = snapshot.get('screenshot')
        if not isinstance(screenshot_name, str) or Path(screenshot_name).name != screenshot_name:
            raise ValueError('页面快照截图暂存信息无效，请重新采集')
        screenshot_path = Path(session['directory'].name) / 'snapshots' / screenshot_name
        if not screenshot_path.is_file() or screenshot_path.stat().st_size > 20 * 1024 * 1024:
            raise ValueError('页面快照截图不存在或超过 20 MB，请重新采集')
        project = Project.objects.get(pk=session['project_id'])
        module = save_snapshot_module_points(
            project, user, snapshot, indexed_points, 'web', session_id,
            screenshot_path.read_bytes(), 'image/png',
        )
        screenshot_artifact_id = next((point.get('snapshot_artifact_id') for point in module.config.get('snapshot_points', [])
                                       if point.get('recording_id') == str(session_id)
                                       and point.get('snapshot_index') == snapshot_index
                                       and point.get('platform') == 'web'), None)
        snapshot.update({'saved_to_module': True, 'module_id': module.pk})
        if screenshot_artifact_id:
            snapshot['screenshot_artifact_id'] = screenshot_artifact_id
        audit(user, project, 'ui.snapshot_points_saved', module.pk)
        return {'snapshot': snapshot, 'snapshots': session['snapshots'], 'test_points': session['test_points']}
