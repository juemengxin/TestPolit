"""Persistent, serialized App recording actions executed by the background worker."""
import hashlib
import json
import os
import re
import time

from cryptography.fernet import Fernet
from django.core.files.base import ContentFile
from django.db import IntegrityError, transaction
from django.utils import timezone
from math import isfinite
from rest_framework.exceptions import ValidationError

from .access import require_write
from .entities import save_revision
from .executors import validate_config
from .mobile_tools import (MobileRecordingError, call_mobile, capture_screen, connected_devices, response_text,
                           screen_size, assert_app_text, resolve_screen_element, resolve_screen_point,
                           capture_android_snapshot)
from .models import AppRecording, Artifact, Entity, Job, Resource
from .security import audit

_SNAPSHOT_SECRET_FIELD = re.compile(
    r'password|passwd|secret|token|authorization|cookie|api.?key|access.?key|credential|'
    r'验证码|密码|密钥|令牌|手机号|phone|email|邮箱', re.I,
)
_SNAPSHOT_SECRET_ASSIGNMENT = re.compile(
    r"""(?i)(["']?(?:password|passwd|secret|token|authorization|cookie|api.?key|access.?key|credential|验证码|密码|密钥|令牌|手机号|phone|email|邮箱)["']?\s*[:=]\s*["']?)[^"'\s,;}]+""",
)
_SNAPSHOT_PHONE = re.compile(r'(?<!\d)(?:\+?86[- ]?)?1[3-9]\d{9}(?!\d)')
_SNAPSHOT_EMAIL = re.compile(r'(?i)\b[A-Z0-9._%+-]+@[A-Z0-9.-]+\.[A-Z]{2,}\b')


def _sanitize_snapshot_value(value):
    """Remove common credentials and personal identifiers from SNAP text."""
    if isinstance(value, dict):
        return {key: '[REDACTED]' if _SNAPSHOT_SECRET_FIELD.search(str(key))
                else _sanitize_snapshot_value(item) for key, item in value.items()}
    if isinstance(value, list):
        return [_sanitize_snapshot_value(item) for item in value]
    if isinstance(value, str):
        value = _SNAPSHOT_SECRET_ASSIGNMENT.sub(r'\1[REDACTED]', value)
        value = _SNAPSHOT_PHONE.sub('[PHONE REDACTED]', value)
        return _SNAPSHOT_EMAIL.sub('[EMAIL REDACTED]', value)[:100000]
    return value


def cipher():
    return Fernet(os.environ['CREDENTIAL_KEY'].encode())


def device_key(resource, device):
    return hashlib.sha256(f'{resource.endpoint.rstrip("/")}:{device}'.encode()).hexdigest()


def config_for(session, steps):
    return {'platform': 'app', 'executor': 'mobile-mcp', 'device_id': session.device_id,
            'package_name': session.package_name, 'mcp_resource_id': session.resource_id, 'steps': steps}


def recover_session(session):
    """A dead worker must never cause a device gesture to be replayed automatically."""
    if session.status == 'busy' and session.last_job and session.last_job.status in ('failed', 'cancelled'):
        AppRecording.objects.filter(pk=session.pk, status='busy').update(
            status='error', pending_encrypted='', error='后台任务中断；操作可能已执行，请刷新画面后继续')
        session.refresh_from_db()
    return session


def discard_draft_snapshot_artifacts(snapshots):
    """Remove staged screenshots when a recording is cancelled before saving its points."""
    artifact_ids = [snapshot.get('draft_screenshot_artifact_id') for snapshot in snapshots
                    if isinstance(snapshot, dict) and snapshot.get('saved_to_module') is False]
    artifacts = Artifact.objects.filter(pk__in=[value for value in artifact_ids if type(value) is int],
                                        entity__isnull=True, category='snapshot_draft')
    for artifact in artifacts:
        if artifact.file:
            artifact.file.delete(save=False)
        artifact.delete()


def queue_action(session, command):
    """Compare-and-swap, not select_for_update, also serializes SQLite requests."""
    recover_session(session)
    action = command.get('action')
    if action not in ('start', 'refresh'):
        if session.status != 'ready':
            raise ValidationError('请等待当前操作完成；失败后先刷新画面')
        if len(session.steps) >= 100:
            raise ValidationError('已达到执行器 100 步上限，请保存当前录制并新建用例')
        if not session.steps or session.steps[0]['action'] != 'launch_app':
            raise ValidationError('应用尚未成功启动，请重新启动应用')
    if action == 'tap_field':
        locator = command.get('locator')
        allowed = ('resource_id', 'content_desc', 'text')
        if not isinstance(locator, dict) or set(locator) - set(allowed) or any(not isinstance(value, str) or len(value) > 500 for value in locator.values()):
            raise ValidationError('请选择包含资源 ID、无障碍描述或文本的页面元素')
        command['locator'] = {key: value.strip() for key, value in locator.items() if value.strip()}
        if not command['locator']:
            raise ValidationError('请选择包含资源 ID、无障碍描述或文本的页面元素')
    if action in ('tap_screen', 'inspect_tap'):
        x, y, version = command.get('x'), command.get('y'), command.get('screen_version')
        if (type(x) not in (int, float) or type(y) not in (int, float) or not isfinite(x) or not isfinite(y)
                or not (0 <= x < session.screen_width and 0 <= y < session.screen_height)):
            raise ValidationError('点击位置超出设备画面，请刷新后重试')
        if type(version) is not int or version != session.screen_version:
            raise ValidationError('设备画面已更新，请在当前画面重新点击')
    if action in ('type_text', 'assert_text', 'swipe', 'press_button', 'wait_seconds', 'tap_field'):
        try:
            validate_config('ui_case', config_for(session, [command]))
        except ValueError as exc:
            raise ValidationError(str(exc)) from exc
        if action == 'wait_seconds' and command['value'] > 30:
            raise ValidationError('录制等待时间最多 30 秒')
    elif action not in ('start', 'refresh', 'tap_field', 'tap_screen', 'inspect_tap'):
        raise ValidationError('不支持此录制操作')
    if action == 'type_text' and command.get('sensitive', True):
        if not re.fullmatch(r'[A-Za-z][A-Za-z0-9_]{0,49}', command.get('variable', 'recorded_secret')):
            raise ValidationError('敏感输入变量名须为字母开头，最多 50 个字母、数字或下划线')
    encrypted = cipher().encrypt(json.dumps(command, ensure_ascii=False).encode()).decode()
    with transaction.atomic():
        changed = AppRecording.objects.filter(pk=session.pk, status__in=['ready', 'error'], last_job_id=session.last_job_id).update(
            status='busy', pending_encrypted=encrypted, error='', updated_at=timezone.now())
        if not changed:
            raise ValidationError('当前会话正在操作或已结束，请刷新后重试')
        job = Job.objects.create(project=session.project, kind='app_record', name='App 录制 · '+action,
                                 mode='live', payload={'recording_id': session.pk}, created_by=session.created_by)
        AppRecording.objects.filter(pk=session.pk).update(last_job=job)
    session.refresh_from_db()
    return session


def start_session(user, project, resource, device, package):
    """Reserve a device before enqueuing the first real operation."""
    if not isinstance(device, str) or not re.fullmatch(r'[A-Za-z0-9_.:-]{1,100}', device):
        raise ValidationError('设备 ID 无效')
    if not isinstance(package, str) or len(package) > 200 or not re.fullmatch(r'[A-Za-z][A-Za-z0-9_]*(?:\.[A-Za-z][A-Za-z0-9_]*)+', package):
        raise ValidationError('请输入有效 Android 应用包名，例如 com.example.app')
    try:
        with transaction.atomic():
            session = AppRecording.objects.create(project=project, resource=resource, device_id=device,
                package_name=package, created_by=user, device_lock=device_key(resource, device))
            queue_action(session, {'action': 'start'})
    except IntegrityError as exc:
        raise ValidationError('此设备已有录制会话，请先结束或取消原会话') from exc
    audit(user, project, 'app.recording_start', session.pk)
    return session


def recorded_step(command):
    """Persist only executable fields; private text is replaced by a runtime variable."""
    step = {key: command[key] for key in ('action', 'value', 'locator', 'submit') if key in command}
    if step['action'] == 'type_text' and command.get('sensitive', True):
        step['value'] = '{{' + command.get('variable', 'recorded_secret') + '}}'
    return step


def add_test_point(session, user, name, expected=''):
    """Save a manual checkpoint without turning it into a device gesture."""
    if not isinstance(name, str) or not isinstance(expected, str):
        raise ValidationError('功能点名称和预期结果必须是文本')
    name = name.strip()
    expected = expected.strip()
    if not name or len(name) > 200 or len(expected) > 500:
        raise ValidationError('功能点名称必填且不超过 200 个字符，预期结果不超过 500 个字符')
    recover_session(session)
    if session.status not in ('ready', 'error'):
        raise ValidationError('请等待当前设备操作完成后再添加功能点')
    points = [*session.test_points, {'name': name, 'expected': expected, 'review_status': 'pending'}]
    if len(points) > 100:
        raise ValidationError('最多添加 100 个测试功能点')
    changed = AppRecording.objects.filter(
        pk=session.pk, status__in=['ready', 'error'], last_job_id=session.last_job_id,
    ).update(test_points=points, updated_at=timezone.now())
    if not changed:
        raise ValidationError('录制状态已变化，请刷新后重试')
    session.refresh_from_db()
    audit(user, session.project, 'app.recording_test_point', session.pk)
    return session


@transaction.atomic
def approve_test_point(session, user, index):
    """Approve a single App recording feature point before case generation."""
    if type(index) is not int or index < 0:
        raise ValidationError('功能点序号无效')
    recover_session(session)
    if session.status not in ('ready', 'error'):
        raise ValidationError('请等待当前设备操作完成后再审核功能点')
    points = [dict(point) for point in session.test_points]
    if index >= len(points):
        raise ValidationError('功能点不存在，请刷新录制页后重试')
    points[index]['review_status'] = 'approved'
    changed = AppRecording.objects.filter(
        pk=session.pk, status__in=['ready', 'error'], last_job_id=session.last_job_id,
    ).update(test_points=points, updated_at=timezone.now())
    if not changed:
        raise ValidationError('录制状态已变化，请刷新后重试')
    session.refresh_from_db()
    from .snapshot_points import indexed_snapshot_points, save_snapshot_module_points
    for snapshot in session.snapshots:
        try:
            selected_snapshot, indexed_points = indexed_snapshot_points(
                session.test_points, session.snapshots, snapshot.get('snapshot_index'))
        except ValueError:
            continue
        if (snapshot.get('saved_to_module', True)
                and any(point_index == index for point_index, _point in indexed_points)):
            save_snapshot_module_points(session.project, user, selected_snapshot, indexed_points,
                                        'app', session.pk)
            break
    audit(user, session.project, 'app.recording_test_point_approved', session.pk)
    return session


def capture_device_snapshot(session, user, module, func='', desc='', model_id=None, skill_source_id=None,
                            skill_resource_id=None):
    """Convert an App SNAP capture into pending review feature points."""
    if not all(isinstance(value, str) for value in (module, func, desc)):
        raise ValidationError('模块、功能点和页面描述必须为文本')
    module, func, desc = (value.strip() for value in (module, func, desc))
    if not module or len(module) > 150 or len(func) > 200 or len(desc) > 500:
        raise ValidationError('请填写模块名称；功能点最多 200 字，页面描述最多 500 字')
    recover_session(session)
    if session.status != 'ready' or not session.screenshot:
        raise ValidationError('请等待设备空闲并确保当前截图已加载')
    if len(session.test_points) >= 100:
        raise ValidationError('最多添加 100 个测试功能点')
    from .snapshot_points import snapshot_resources, generate_snapshot_points
    try:
        if skill_resource_id is None:
            model, skill = snapshot_resources(session.project_id, model_id, skill_source_id, 'app')
        else:
            model, skill = snapshot_resources(session.project_id, model_id, skill_source_id, 'app',
                                              skill_resource_id=skill_resource_id)
        page_snapshot = capture_android_snapshot(session.resource, session.device_id)
        safe_module = _sanitize_snapshot_value(module)[:150]
        safe_func = _sanitize_snapshot_value(func)[:200]
        points, page_analysis = generate_snapshot_points(
            model, skill, page_snapshot['image'], page_snapshot['mime'], safe_module, safe_func,
            _sanitize_snapshot_value(desc), _sanitize_snapshot_value(page_snapshot['content']),
            100 - len(session.test_points), platform='app', include_analysis=True)
        points = _sanitize_snapshot_value(points)
        page_analysis = _sanitize_snapshot_value(page_analysis)
    except (MobileRecordingError, ValueError) as exc:
        raise ValidationError(str(exc)) from exc
    with transaction.atomic():
        current_session = AppRecording.objects.select_for_update().get(pk=session.pk)
        if (current_session.status != 'ready' or current_session.screen_version != session.screen_version
                or current_session.last_job_id != session.last_job_id):
            raise ValidationError('设备状态已变化，请刷新后重新采集页面')
        if len(current_session.test_points) + len(points) > 100:
            raise ValidationError('最多添加 100 个测试功能点')
        snapshot_index = len(current_session.snapshots) + 1
        snapshot = {'module': safe_module, 'func': safe_func, 'desc': _sanitize_snapshot_value(desc),
                    'page_analysis': page_analysis, 'snapshot_index': snapshot_index,
                    'point_name': '；'.join(point['name'] for point in points), 'point_count': len(points),
                    'model_id': model.pk, 'saved_to_module': False}
        if isinstance(skill, Resource):
            snapshot.update(skill_resource_id=skill.pk)
        else:
            snapshot.update(skill_source_id=skill.pk)
        current_session.test_points = [*current_session.test_points, *points]
        extension = {'image/png': 'png', 'image/jpeg': 'jpg'}.get(page_snapshot['mime'])
        if not extension:
            raise ValidationError('设备截图格式不受支持，无法暂存')
        draft_artifact = Artifact(project=current_session.project, name=f'app-snap-{current_session.pk}-{snapshot_index}.{extension}',
                                  category='snapshot_draft')
        draft_artifact.file.save(draft_artifact.name, ContentFile(page_snapshot['image']), save=False)
        draft_artifact.save()
        snapshot['draft_screenshot_artifact_id'] = draft_artifact.pk
        current_session.snapshots = [*current_session.snapshots, snapshot]
        current_session.save(update_fields=['test_points', 'snapshots', 'updated_at'])
        if points:
            try:
                current_session = save_device_snapshot_points(current_session, user, snapshot_index)
            except Exception:
                if draft_artifact.file:
                    draft_artifact.file.delete(save=False)
                raise
            snapshot = next(item for item in current_session.snapshots
                            if item.get('snapshot_index') == snapshot_index)
    audit(user, session.project, 'app.recording_snapshot', session.pk)
    return {'snapshot': snapshot, 'test_points': current_session.test_points,
            'snapshots': current_session.snapshots}


@transaction.atomic
def save_device_snapshot_points(session, user, snapshot_index):
    """Save one captured App snapshot's generated feature points to its module."""
    from .snapshot_points import indexed_snapshot_points, save_snapshot_module_points

    if type(snapshot_index) is not int or snapshot_index < 1:
        raise ValidationError('页面快照序号无效')
    current = AppRecording.objects.select_for_update().select_related('project').get(pk=session.pk)
    recover_session(current)
    if current.status not in ('ready', 'error', 'saved'):
        raise ValidationError('请等待当前设备操作完成后再保存功能点')
    try:
        snapshot, indexed_points = indexed_snapshot_points(current.test_points, current.snapshots, snapshot_index)
    except ValueError as exc:
        raise ValidationError(str(exc)) from exc
    if snapshot.get('saved_to_module', True):
        return current
    if not indexed_points:
        raise ValidationError('此快照没有可保存的功能点')
    artifact_id = snapshot.get('draft_screenshot_artifact_id')
    if type(artifact_id) is not int:
        raise ValidationError('快照截图暂存信息缺失，请重新采集')
    module = save_snapshot_module_points(
        current.project, user, snapshot, indexed_points, 'app', current.pk,
        screenshot_artifact_id=artifact_id,
    )
    artifact = next((point.get('snapshot_artifact_id') for point in module.config.get('snapshot_points', [])
                     if point.get('recording_id') == str(current.pk)
                     and point.get('snapshot_index') == snapshot_index
                     and point.get('platform') == 'app'), None)
    snapshot.update({'saved_to_module': True, 'module_id': module.pk})
    snapshot.pop('draft_screenshot_artifact_id', None)
    if artifact:
        snapshot['screenshot_artifact_id'] = artifact
    snapshots = [dict(item) if item.get('snapshot_index') == snapshot_index else item
                 for item in current.snapshots]
    for item in snapshots:
        if item.get('snapshot_index') == snapshot_index:
            item.update(snapshot)
    current.snapshots = snapshots
    current.save(update_fields=['snapshots', 'updated_at'])
    audit(user, current.project, 'app.snapshot_points_saved', module.pk)
    return current


def execute_recording(job, record):
    session = AppRecording.objects.select_related('resource', 'project', 'created_by').get(pk=job.payload['recording_id'])
    if session.last_job_id != job.pk or session.status != 'busy':
        raise MobileRecordingError('录制任务已失效，未操作设备')
    try:
        require_write(session.created_by, session.project)
        if not session.created_by.is_active or not session.resource.enabled or session.resource.mode != 'live' or session.resource.project_id != session.project_id:
            raise MobileRecordingError('录制权限或真实 Mobile MCP 配置已失效')
        command = json.loads(cipher().decrypt(session.pending_encrypted.encode()))
        action = command['action']
        record('app_record', '正在操作真实 Android 设备：'+action, 20)
        resource, device = session.resource, session.device_id
        step = None
        if action == 'start':
            devices = connected_devices(resource)
            found = next((d for d in devices if d['id'] == device), None)
            if not found:
                raise MobileRecordingError('所选 Android 设备已断开，请检查 USB 调试授权')
            session.device_name = found['name']
            call_mobile(resource, 'mobile_launch_app', {'device': device, 'packageName': session.package_name})
            if not session.steps:
                step = {'action': 'launch_app'}
        elif action == 'tap_field':
            current = response_text(call_mobile(resource, 'mobile_list_elements_on_screen', {'device': device, 'format': 'text'}))
            ref = resolve_screen_element(current, command['locator'])
            call_mobile(resource, 'mobile_click_on_screen_at_coordinates', {'device': device, 'ref': ref})
            step = recorded_step(command)
        elif action == 'tap_screen':
            current = response_text(call_mobile(resource, 'mobile_list_elements_on_screen', {'device': device, 'format': 'json'}))
            try:
                element = resolve_screen_point(current, command['x'], command['y'])
            except MobileRecordingError as exc:
                if '点击位置未匹配到可识别的页面文字或元素' not in str(exc):
                    raise
                # Some native popup controls (for example picker wheels) expose no
                # accessibility bounds. Honor the user's tap so recording can continue,
                # but keep it explicitly non-executable instead of inventing a locator.
                call_mobile(resource, 'mobile_click_on_screen_at_coordinates',
                            {'device': device, 'x': command['x'], 'y': command['y']})
                step = {'action': 'inspect_tap', 'x': command['x'], 'y': command['y']}
            else:
                call_mobile(resource, 'mobile_click_on_screen_at_coordinates', {'device': device, 'ref': element['ref']})
                step = {'action': 'tap_field', 'locator': element['locator']}
        elif action == 'inspect_tap':
            # Manual inspection must hit the displayed point, including WebView links
            # and blank modal backdrops. It is never an executable case locator.
            call_mobile(resource, 'mobile_click_on_screen_at_coordinates',
                        {'device': device, 'x': command['x'], 'y': command['y']})
            step = {'action': 'inspect_tap', 'x': command['x'], 'y': command['y']}
        elif action == 'type_text':
            call_mobile(resource, 'mobile_type_keys', {'device': device, 'text': command['value'], 'submit': bool(command.get('submit', False))})
            step = recorded_step(command)
        elif action in ('swipe', 'press_button'):
            tool, key = ('mobile_swipe_on_screen', 'direction') if action == 'swipe' else ('mobile_press_button', 'button')
            call_mobile(resource, tool, {'device': device, key: command['value']})
            step = recorded_step(command)
        elif action == 'wait_seconds':
            time.sleep(command['value'])
            step = recorded_step(command)
        elif action == 'assert_text':
            observed = response_text(call_mobile(resource, 'mobile_list_elements_on_screen', {'device': device, 'format': 'text'}))
            assert_app_text(observed, session.package_name, command['value'])
            step = recorded_step(command)
        # Commit successful gestures BEFORE taking a screenshot: a failed capture must not lose them.
        if step:
            session.steps = [*session.steps, step]
        session.pending_encrypted = ''
        session.save(update_fields=['steps', 'device_name', 'pending_encrypted', 'updated_at'])
        # ADB acknowledges input before Android finishes its transition animation.
        # Capturing immediately leaves stale geometry under the next screenshot tap.
        if action in {'start', 'tap_field', 'tap_screen', 'inspect_tap', 'type_text', 'swipe', 'press_button'}:
            time.sleep(1.0 if action == 'start' else 0.75)
        image, extension = capture_screen(resource, device)
        width, height = screen_size(resource, device)
        previous = session.screenshot.name
        session.screenshot.save('app-screen.'+extension, ContentFile(image), save=False)
        session.screen_width, session.screen_height = width, height
        session.screen_version += 1
        session.status, session.error = 'ready', ''
        session.save()
        if previous:
            session.screenshot.storage.delete(previous)
        return {'recording_id': session.pk, 'count': len(session.steps), 'screen_version': session.screen_version}
    except Exception as exc:
        message = str(exc) if isinstance(exc, MobileRecordingError) else '设备连接或操作失败；操作可能已生效，请检查 Mobile MCP、白名单及 USB 授权，刷新画面确认后继续'
        AppRecording.objects.filter(pk=session.pk, last_job=job).update(status='error', error=message[:300], pending_encrypted='', updated_at=timezone.now())
        raise MobileRecordingError(message) from exc


def finish_session(session, user, name):
    """Save once, retaining the recording origin and marking execution unverified."""
    recover_session(session)
    if session.status == 'saved' and session.case_id:
        return session.case
    if not isinstance(name, str) or not name.strip() or len(name.strip()) > 150:
        raise ValidationError('请填写 1–150 个字符的用例名称')
    if not session.steps:
        raise ValidationError('尚未录制成功的步骤')
    if any(snapshot.get('saved_to_module') is False for snapshot in session.snapshots):
        raise ValidationError('请先保存本次采集的功能点，再生成用例')
    if any(point.get('review_status') != 'approved' for point in session.test_points):
        raise ValidationError('请先审核通过所有测试功能点，再生成用例')
    if any(step.get('action') == 'inspect_tap' for step in session.steps):
        raise ValidationError('此会话包含仅用于巡检的精确点击，不能生成字段定位用例；请另开录制会话')
    with transaction.atomic():
        if not AppRecording.objects.filter(pk=session.pk, status__in=['ready', 'error']).update(status='saved', device_lock=None):
            raise ValidationError('请等待当前操作完成，或会话已结束')
        recorded_steps = list(session.steps)
        config = {**config_for(session, recorded_steps), 'automation_status': 'ready', 'verification_status': 'unverified',
                  'recording_source': 'mobile-mcp', 'recording_id': session.pk,
                  'test_points': session.test_points,
                  'notes': '通过 Android 页面元素字段录制；执行时按资源 ID、无障碍描述或文本重新定位。请补充断言、等待与敏感输入变量后执行。'}
        if len(config['steps']) != len(recorded_steps):
            raise ValidationError('录制步骤数量校验失败，未保存用例；请刷新录制会话后重试')
        validate_config('ui_case', config)
        case = Entity.objects.create(project=session.project, kind='ui_case', name=name.strip(), config=config, created_by=user)
        save_revision(case, user)
        AppRecording.objects.filter(pk=session.pk).update(case=case, pending_encrypted='')
        audit(user, session.project, 'app.recording_saved', case.pk)
    return case
