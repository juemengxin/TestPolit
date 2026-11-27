"""Reviewed snapshot points to functional UI case drafts and a Markdown document."""
import json
import re
from uuid import uuid4

from django.core.files.base import ContentFile
from django.db import transaction
from django.utils import timezone

from .entities import save_revision
from .models import Entity, Artifact, Resource
from .model_client import complete_json
from .security import audit
from .web_ai_recording import recording_model
from .snapshot_points import snapshot_point_key

UNASSOCIATED_CASE_ERROR = '模型返回了未关联审核功能点的用例'


def snapshot_point_indices(points, snapshots, snapshot_index):
    if type(snapshot_index) is not int or snapshot_index < 1:
        raise ValueError('页面快照序号无效')
    offset = 0
    for snapshot in snapshots:
        count = snapshot.get('point_count')
        if type(count) is not int or count < 1:
            names = str(snapshot.get('point_name', '')).split('；')
            indices = [i for i, point in enumerate(points) if point.get('name') in names]
        else:
            indices = list(range(offset, min(offset + count, len(points))))
        if snapshot.get('snapshot_index') == snapshot_index:
            if not indices:
                raise ValueError('快照未关联有效功能点，请重新采集')
            return snapshot, indices
        offset += count if type(count) is int and count > 0 else len(indices)
    raise ValueError('页面快照不存在')


def _android_point_design_guidance(instructions):
    """Reuse the analysis principles from the selected SNAP skill in case design."""
    start = instructions.find('## 分析原则')
    end = instructions.find('## TestPilot 输出约定', start + 1) if start >= 0 else -1
    if start < 0:
        return ''
    return instructions[start:end if end > start else len(instructions)].strip()


def _skill_details(skill):
    if isinstance(skill, Resource):
        return skill.name, skill.settings.get('instructions', '') if isinstance(skill.settings, dict) else ''
    manifest = skill.config.get('manifest', {}) if isinstance(skill.config, dict) else {}
    if not isinstance(manifest, dict):
        return '', ''
    return manifest.get('name', ''), manifest.get('instructions', '')


def _case_generator(project, expected_skill):
    aliases = {
        'huace-app-case-generator': ('huace-app-case-generator', 'huace-android-case-generator'),
        'huace-web-case-generator': ('huace-web-case-generator',),
    }.get(expected_skill, (expected_skill,))
    for name in aliases:
        source = Resource.objects.filter(project=project, kind='skill', name=name, enabled=True).first()
        if source:
            return source
    for name in aliases:
        source = Entity.objects.filter(project=project, kind='skill_source',
                                       config__manifest__name=name).order_by('pk').first()
        if source:
            return source
    return None


def _case_priority(value):
    """Normalize common skill/model priority formats to the platform enum."""
    if type(value) is int:
        if value == 0:
            return 'P0'
        if 1 <= value <= 10:
            return 'P0' if value <= 2 else 'P1' if value <= 5 else 'P2' if value <= 8 else 'P3'
    if isinstance(value, str):
        text = value.strip().upper()
        match = re.search(r'P\s*([0-3])', text)
        if match:
            return f'P{match.group(1)}'
        if text.isdigit():
            return _case_priority(int(text))
        if any(word in text for word in ('紧急', '阻塞', 'CRITICAL', 'BLOCKER')):
            return 'P0'
        if any(word in text for word in ('高', 'HIGH')):
            return 'P1'
        if any(word in text for word in ('中', 'MEDIUM', 'NORMAL')):
            return 'P2'
        if any(word in text for word in ('低', 'LOW')):
            return 'P3'
    # Priority is supplemental metadata; an unrecognized model label should
    # not discard otherwise usable cases.
    return 'P1'


def _case_preconditions(value):
    """Keep preconditions textual when skills return strings, lists, or maps."""
    if value is None:
        return '无'
    if isinstance(value, str):
        text = value.strip()
    elif isinstance(value, (list, tuple)):
        text = '；'.join(str(item).strip() for item in value if item is not None and str(item).strip())
    elif isinstance(value, dict):
        text = '；'.join(f'{key}：{item}'.strip() for key, item in value.items()
                         if str(key).strip() and item is not None and str(item).strip())
    else:
        text = str(value).strip()
    return text[:2000] if text else '无'


def _normalize_case_fields(case, point):
    """Accept common skill aliases and fill optional metadata conservatively."""
    name = next((case.get(key) for key in ('name', 'case_name', 'title', '用例名称')
                 if isinstance(case.get(key), str) and case[key].strip()), '')
    if not name:
        name = point.get('name') if isinstance(point.get('name'), str) else '功能点验证'
    name = ' '.join(name.split())[:150]
    priority_value = next((case.get(key) for key in ('priority', '优先级')
                           if case.get(key) is not None and str(case.get(key)).strip()), None)
    preconditions_value = next((case.get(key) for key in ('preconditions', 'precondition', '前置条件')
                                if case.get(key) is not None and case.get(key) not in ('', [], {})), None)
    priority = _case_priority(priority_value)
    preconditions = _case_preconditions(preconditions_value)
    return {**case, 'name': name, 'priority': priority, 'preconditions': preconditions}


def draft_snapshot_cases(project, points, snapshots, snapshot_index, model_id, skill_source_id, count=None,
                         platform='web', case_skill_resource_id=None):
    snapshot, indices = snapshot_point_indices(points, snapshots, snapshot_index)
    selected = [points[i] for i in indices]
    if any(point.get('review_status') != 'approved' for point in selected):
        raise ValueError('请先审核通过此快照的所有测试功能点')
    if count is not None and (type(count) is not int or count < len(selected)):
        raise ValueError(f'生成数量须为不小于 {len(selected)} 的整数，至少覆盖每个功能点')
    model = recording_model(project.pk, model_id)
    expected_skill = {'app': 'huace-app-case-generator', 'web': 'huace-web-case-generator'}.get(platform)
    if not expected_skill:
        raise ValueError('请选择与当前平台匹配的用例生成技能')
    source = None
    point_guidance = ''
    point_skill = None
    if platform == 'app' and type(snapshot.get('skill_resource_id')) is int:
        point_skill = Resource.objects.filter(project=project, pk=snapshot['skill_resource_id'],
                                              kind='skill').first()
    elif platform == 'app' and type(snapshot.get('skill_source_id')) is int:
        point_skill = Entity.objects.filter(project=project, pk=snapshot['skill_source_id'],
                                            kind='skill_source').first()
    if point_skill:
        point_name, point_instructions = _skill_details(point_skill)
        if type(snapshot.get('skill_source_id')) is int and skill_source_id not in (None, snapshot['skill_source_id']):
            raise ValueError('功能点快照技能与当前选择不匹配，请刷新后重新生成')
        if isinstance(point_instructions, str) and len(point_instructions) <= 50000:
            point_guidance = _android_point_design_guidance(point_instructions)
    if case_skill_resource_id is not None:
        if type(case_skill_resource_id) is not int:
            raise ValueError('请选择与当前平台匹配的用例生成技能')
        source = Resource.objects.filter(project=project, pk=case_skill_resource_id,
                                         kind='skill', enabled=True).first()
    elif skill_source_id is not None:
        if type(skill_source_id) is not int:
            raise ValueError('请选择与当前平台匹配的用例生成技能')
        legacy_source = Entity.objects.filter(project=project, pk=skill_source_id,
                                              kind='skill_source').first()
        legacy_name, _legacy_instructions = _skill_details(legacy_source) if legacy_source else ('', '')
        if platform == 'app' and legacy_name == 'huace-android-testpoint':
            if snapshot.get('skill_source_id') not in (None, legacy_source.pk):
                raise ValueError('功能点快照技能与当前选择不匹配，请刷新后重新生成')
            if not point_skill:
                point_guidance = _android_point_design_guidance(_legacy_instructions)
            source = _case_generator(project, expected_skill)
        else:
            source = legacy_source
    elif platform == 'app' and type(snapshot.get('skill_resource_id')) is int:
        source = _case_generator(project, expected_skill)
    source_name, instructions = _skill_details(source) if source else ('', '')
    if not source:
        raise ValueError('用例生成技能不存在、不属于当前项目或与 App/Web 平台不匹配')
    known_platform = {'huace-app-case-generator': 'app', 'huace-android-case-generator': 'app',
                      'huace-web-case-generator': 'web'}.get(source_name)
    if known_platform and known_platform != platform:
        raise ValueError('用例生成技能不存在、不属于当前项目或与 App/Web 平台不匹配')
    expected_skills = {'app': {'huace-app-case-generator', 'huace-android-case-generator'},
                       'web': {'huace-web-case-generator'}}[platform]
    if case_skill_resource_id is None and source_name not in expected_skills:
        raise ValueError('用例生成技能不存在、不属于当前项目或与 App/Web 平台不匹配')
    if not isinstance(instructions, str) or not instructions.strip() or len(instructions) > 50000:
        raise ValueError('用例技能指令为空或超过限制')
    if point_guidance:
        instructions += '\n\n以下页面快照测试点原则也适用于本次用例设计：\n' + point_guidance
    count_instruction = (f'严格生成 {count} 条用例。' if count is not None else
                         '按技能规范为每个已审核功能点生成合适数量的用例；核心正向流程至少一条，并只在页面证据支持时补充边界或异常用例，不设置固定数量上限。')
    system = ('你是功能测试用例设计工程师。只使用已审核功能点和页面视觉分析作为证据，不猜测未确认规则，不声称执行通过。'
              f'当前平台为 {platform}，App 不生成浏览器专用场景。使用以下技能的测试设计规范与模板字段。'
              '由平台保存用例并按模板渲染 Markdown，你只返回 JSON，不调用工具或命令。'
              '动态数据使用 {{变量}}，不得输出真实凭据、坐标或臆造自动化定位器。'
              'name 必须是 1–150 字的非空名称；priority 必须是 P0/P1/P2/P3，优先级缺失时使用 P1；'
              'preconditions 必须是文本，没有前置条件时写“无”。'
              '返回 {"cases":[{"point_index":0,"name":"名称","priority":"P1","preconditions":"前置条件",'
              '"steps":[{"action":"字段名、控件类型、操作、值","expected":"具体可观察结果"}]}]}。'
              f'{count_instruction}每个功能点至少一条，point_index 为输入列表中从 0 开始的序号。\n' + instructions)
    if platform == 'app':
        system += ('\nApp 步骤必须使用平台可转换的语义格式：点击 \"登录\"按钮；输入 \"手机号\"输入框 {{手机号}}；'
                   '滑动页面向上；按下返回键；等待 2 秒；观察 \"登录成功\"页面文案。'
                   '仅使用启动应用、可见文案点击、输入、系统返回/主页/回车、四向滑动、等待、文案断言等支持的操作；'
                   '不得输出坐标、shell 命令或未支持的手势。输入数据用占位符，不写真实凭据。'
                   '这是 TestPilot 平台实时快照模式：只返回 JSON，不扫描目录、不读本地文件、不调用 CLI、不写 Markdown。'
                   '未提供数量时由技能决定用例数，不设固定数量上限；仍须保证每个功能点至少一条用例。')
    # Source points can carry global indices from a full recording/module. The
    # model contract is local to this request, so give it an explicit 0-based
    # index and preserve the selected point objects separately for persistence.
    model_points = [
        {**{key: value for key, value in point.items() if key != 'point_index'},
         'point_index': index}
        for index, point in enumerate(selected)
    ]
    context = {'module': snapshot.get('module', ''), 'function': snapshot.get('func', ''),
               'platform': platform, 'page_analysis': snapshot.get('page_analysis', {}),
               'test_points': model_points}
    try:
        result, _ = complete_json(model, system, json.dumps(context, ensure_ascii=False), max_tokens=12000, timeout=75)
    except Exception as exc:
        raise ValueError(f'功能点用例生成失败：{type(exc).__name__}；请检查模型配置或重试生成批次') from exc
    cases = result.get('cases')
    if (not isinstance(cases, list) or not cases
            or (count is not None and len(cases) != count)):
        raise ValueError('模型未返回有效用例或与指定数量不一致，请重试')
    covered, validated = set(), []
    for case in cases:
        if not isinstance(case, dict):
            raise ValueError('模型返回的用例格式无效')
        index = case.get('point_index')
        if isinstance(index, str) and index.isdigit():
            index = int(index)
        # A single-point request has only one valid association. Some models
        # omit the index or return a one-based index; binding either to the
        # sole point is unambiguous and keeps the generated case traceable.
        if len(selected) == 1 and index is None:
            index = 0
        elif len(selected) == 1 and index == 1:
            # Accept the common one-based answer for the only point in a request.
            index = 0
        if type(index) is not int or not 0 <= index < len(selected):
            raise ValueError(UNASSOCIATED_CASE_ERROR)
        case = _normalize_case_fields(case, selected[index])
        if not 1 <= len(case['name']) <= 150:
            raise ValueError('模型用例名称无效')
        steps = case.get('steps')
        if not isinstance(steps, list) or not 1 <= len(steps) <= 100:
            raise ValueError('模型用例缺少有效测试步骤')
        for step in steps:
            if not isinstance(step, dict) or any(not isinstance(step.get(key), str) or not 1 <= len(step[key].strip()) <= 2000 for key in ('action', 'expected')):
                raise ValueError('模型用例步骤或预期结果无效')
        covered.add(index)
        validated.append({**case, 'point_index': index, 'case_id': uuid4().hex})
    if len(covered) != len(selected):
        raise ValueError('生成用例未覆盖全部审核功能点，请重试')
    if platform == 'app':
        from .ui_steps import compile_app_design_steps
        for case in validated:
            _steps, unmapped = compile_app_design_steps(case['steps'])
            if unmapped:
                raise ValueError('模型生成的 App 步骤包含平台暂不支持的操作：' + '；'.join(unmapped[:3]))
    return snapshot, selected, source, validated


def save_snapshot_cases(project, user, snapshot, selected, source, cases, platform, execution_context=None):
    from .recording import _sanitize_snapshot_text
    # Keep model output and reviewer evidence free of common credentials before persistence.
    def sanitize(value):
        if isinstance(value, str):
            return _sanitize_snapshot_text(value)
        if isinstance(value, list):
            return [sanitize(item) for item in value]
        if isinstance(value, dict):
            return {key: sanitize(item) for key, item in value.items()}
        return value
    cases = sanitize(cases)
    selected = sanitize(selected)
    title = str(snapshot.get('module') or 'SNAP') + '_' + str(snapshot.get('func') or '功能点')
    markdown = ['---', 'convert: uitest', '---', '', f'# {title} - {platform} AI-测试用例', '']
    for case in cases:
        cell = lambda value: str(value).replace('|', '\\|').replace('\n', '<br>')
        markdown.extend([f"## {case['name']}", '', '### 用例信息', '', '| 字段 | 内容 |', '| ---- | ---- |',
                         f"| 用例编号 | {case['case_id']} |", f"| 用例名称 | {cell(case['name'])} |",
                         f"| 优先级 | {case['priority']} |", f"| 前置条件 | {cell(case['preconditions'])} |"])
        if platform == 'app':
            markdown.append('| 平台 | 安卓 |')
        markdown.extend(['', '### 测试步骤', ''])
        markdown.extend(f"{i + 1}. {step['action']}" for i, step in enumerate(case['steps']))
        markdown.extend(['', '### 预期结果', ''])
        markdown.extend('- ' + step['expected'] for step in case['steps'])
        markdown.append('')
    artifact = None
    try:
        with transaction.atomic():
            items = []
            for case in cases:
                point = selected[case['point_index']]
                skill_reference = ({'skill_resource_id': source.pk, 'skill_name': source.name,
                                    'skill_version': source.updated_at.isoformat()}
                                   if isinstance(source, Resource) else
                                   {'skill_source_id': source.pk, 'skill_version': source.version})
                config = {'platform': platform, 'automation_status': 'needs_mapping', 'verification_status': 'unverified',
                          'steps': [], 'design_steps': case['steps'], 'preconditions': case['preconditions'],
                          'priority': case['priority'], 'case_id': case['case_id'], 'test_type': 'functional',
                          'test_points': [{'name': selected[case['point_index']]['name'],
                                           'expected': selected[case['point_index']].get('expected', '')}],
                          'snapshot_description': snapshot.get('desc', ''),
                          'recording_source': 'snapshot-test-points',
                          'snapshot_module_name': snapshot.get('module', ''),
                          'snapshot_module_id': snapshot.get('module_id'),
                          'snapshot_index': point.get('snapshot_index', snapshot['snapshot_index']),
                          'snapshot_point_key': snapshot_point_key(point),
                          **skill_reference, 'notes': '由审核功能点生成；请复核并配置定位字段后执行。'}
                if point.get('recording_id') is not None:
                    config['recording_id'] = point['recording_id']
                allowed_context = ('recording_id', 'executor', 'package_name', 'device_id', 'mcp_resource_id') if platform == 'app' else ('base_url',)
                config.update({key: value for key, value in (execution_context or {}).items() if key in allowed_context})
                item = Entity.objects.create(project=project, kind='ui_case', name=case['name'].strip(), config=config, created_by=user)
                save_revision(item, user)
                items.append(item)
            artifact = Artifact(project=project, entity=items[0], name=f'{title[:80]}_测试用例_{timezone.localtime():%Y%m%d%H%M%S}_{uuid4().hex[:8]}.md', category='report')
            artifact.file.save(artifact.name, ContentFile('\n'.join(markdown).encode('utf-8')), save=False)
            artifact.save()
            audit(user, project, 'ui.snapshot_cases_generated', source.pk)
            return {'case_ids': [item.pk for item in items], 'count': len(items),
                    'artifact_url': f'/api/artifacts/{artifact.pk}/download/'}
    except Exception:
        if artifact and artifact.file:
            artifact.file.delete(save=False)
        raise


def prepare_snapshot_case_config(case):
    """Repair the legacy SNAP draft schema and recover its unambiguous recording context."""
    from .models import AppRecording
    config = case.config.copy()
    if config.get('recording_source') != 'snapshot-test-points':
        return config
    points = config.get('test_points', [])
    config['test_points'] = [{key: value for key, value in point.items() if key != 'review_status'}
                             if isinstance(point, dict) else point for point in points]
    if config.get('platform') != 'app' or config.get('app_profile_id'):
        return config
    fields = ('package_name', 'device_id', 'mcp_resource_id')
    if all(config.get(field) for field in fields):
        return config
    sessions = AppRecording.objects.filter(project=case.project, created_by=case.created_by).select_related('resource')
    if config.get('recording_id'):
        sessions = sessions.filter(pk=config['recording_id'])
    matches = []
    for session in sessions:
        try:
            _, indices = snapshot_point_indices(session.test_points, session.snapshots, config.get('snapshot_index'))
        except ValueError:
            continue
        recorded = [{'name': session.test_points[i].get('name'), 'expected': session.test_points[i].get('expected', '')} for i in indices]
        if config['test_points'] and all(point in recorded for point in config['test_points']):
            matches.append(session)
    if len(matches) != 1:
        raise ValueError('无法唯一确定此用例的录制设备，请先应用 App 公共配置后再转换')
    session = matches[0]
    config.setdefault('recording_id', session.pk)
    for field, value in (('package_name', session.package_name), ('device_id', session.device_id), ('mcp_resource_id', session.resource_id)):
        if not config.get(field):
            config[field] = value
    return config
