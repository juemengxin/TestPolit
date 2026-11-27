import json
import tempfile
from unittest.mock import Mock, patch

from django.contrib.auth import get_user_model
from django.test import TestCase, override_settings
from rest_framework.test import APIClient

from .models import AppRecording, Artifact, Entity, Project, Resource
from .snapshot_cases import draft_snapshot_cases, save_snapshot_cases, snapshot_point_indices


class SnapshotCaseTests(TestCase):
    def setUp(self):
        self.owner = get_user_model().objects.create_user(username='case-owner')
        self.other = get_user_model().objects.create_user(username='case-other')
        self.project = Project.objects.create(key='SNAPCASE', name='Snapshot cases', owner=self.owner)
        self.skill = Entity.objects.create(project=self.project, kind='skill_source', name='Generator', created_by=self.owner,
                                          config={'manifest': {'name': 'huace-app-case-generator', 'instructions': '技能和模板测试规则'}})
        self.points = [{'name': '登录入口', 'expected': '登录按钮可见', 'review_status': 'approved'},
                       {'name': '忘记密码', 'expected': '链接可见', 'review_status': 'pending'}]
        self.snapshots = [{'snapshot_index': 1, 'module': '登录', 'func': '入口', 'desc': '登录表单区域', 'point_count': 1,
                           'page_analysis': {'interface_desc': '登录页', 'layout_desc': '表单区',
                                             'elements_desc': [{'name': '登录', 'description': '按钮'}]}},
                          {'snapshot_index': 2, 'module': '登录', 'func': '找回密码', 'point_count': 1}]
        self.case = {'point_index': 0, 'name': '登录按钮显示', 'priority': 'P1', 'preconditions': '打开登录页',
                     'steps': [{'action': '"登录"按钮 查看 无', 'expected': '按钮显示登录文案'}]}
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        media = override_settings(MEDIA_ROOT=directory.name)
        media.enable(); self.addCleanup(media.disable)

    def test_legacy_snapshot_names_and_cumulative_point_counts(self):
        _, indices = snapshot_point_indices(self.points, self.snapshots, 2)
        self.assertEqual(indices, [1])
        _, indices = snapshot_point_indices(self.points, [{'snapshot_index': 3, 'point_name': '忘记密码'}], 3)
        self.assertEqual(indices, [1])

    @patch('workbench.snapshot_cases.complete_json')
    def test_pending_points_block_model_before_generation(self, complete):
        with self.assertRaisesRegex(ValueError, '审核通过'):
            draft_snapshot_cases(self.project, self.points, self.snapshots, 2, 1, self.skill.pk, 1, 'app')
        complete.assert_not_called()

    @patch('workbench.snapshot_cases.complete_json')
    @patch('workbench.snapshot_cases.recording_model')
    def test_generation_count_has_no_thirty_case_cap(self, model, complete):
        complete.return_value = ({'cases': [{**self.case, 'name': f'登录用例 {index + 1}'}
                                            for index in range(31)]}, {})
        draft = draft_snapshot_cases(self.project, self.points, self.snapshots, 1, 1,
                                     self.skill.pk, 31, 'app')
        self.assertEqual(len(draft[3]), 31)

    @patch('workbench.snapshot_cases.complete_json')
    @patch('workbench.snapshot_cases.recording_model')
    def test_app_skill_selects_case_count_and_receives_page_analysis(self, model, complete):
        complete.return_value = ({'cases': [self.case, {**self.case, 'name': '登录按钮不可用'}]}, {})
        draft = draft_snapshot_cases(self.project, self.points, self.snapshots, 1, 1,
                                     self.skill.pk, None, 'app')
        self.assertEqual(len(draft[3]), 2)
        self.assertIn('不设置固定数量上限', complete.call_args.args[1])
        self.assertIn('平台可转换的语义格式', complete.call_args.args[1])
        self.assertIn('登录页', complete.call_args.args[2])

    @patch('workbench.snapshot_cases.complete_json')
    @patch('workbench.snapshot_cases.recording_model')
    def test_model_receives_local_point_indexes_not_source_indexes(self, model, complete):
        points = [
            {**self.points[0], 'point_index': 12},
            {**self.points[1], 'point_index': 28, 'review_status': 'approved'},
        ]
        snapshot = {**self.snapshots[0], 'point_count': 2}
        complete.return_value = ({'cases': [
            {**self.case, 'point_index': 0},
            {**self.case, 'point_index': 1, 'name': '忘记密码链接显示'},
        ]}, {})

        draft_snapshot_cases(self.project, points, [snapshot], 1, 1, self.skill.pk, None, 'app')

        context = json.loads(complete.call_args.args[2])
        self.assertEqual([point['point_index'] for point in context['test_points']], [0, 1])
        self.assertEqual([point['name'] for point in context['test_points']], ['登录入口', '忘记密码'])

    @patch('workbench.snapshot_cases.complete_json')
    @patch('workbench.snapshot_cases.recording_model')
    def test_single_point_case_without_model_association_is_safely_bound(self, model, complete):
        case = {key: value for key, value in self.case.items() if key != 'point_index'}
        complete.return_value = ({'cases': [case]}, {})

        draft = draft_snapshot_cases(self.project, self.points, self.snapshots, 1, 1,
                                     self.skill.pk, None, 'app')

        self.assertEqual(draft[3][0]['point_index'], 0)

    @patch('workbench.snapshot_cases.complete_json')
    @patch('workbench.snapshot_cases.recording_model')
    def test_model_case_metadata_is_normalized_to_platform_fields(self, model, complete):
        cases = [
            ({'case_name': '  登录流程\n 正常路径 ', 'priority': '高',
              'precondition': ['应用已安装', '当前位于登录页']},
             '登录流程 正常路径', 'P1', '应用已安装；当前位于登录页'),
            ({'title': '密码登录', 'priority': 'P2（中）', 'preconditions': None},
             '密码登录', 'P2', '无'),
            ({}, '登录入口', 'P1', '无'),
        ]

        for fields, expected_name, expected_priority, expected_preconditions in cases:
            with self.subTest(fields=fields):
                complete.return_value = ({'cases': [{**self.case, 'name': '', 'preconditions': '', **fields}]}, {})
                draft = draft_snapshot_cases(self.project, self.points, self.snapshots, 1, 1,
                                             self.skill.pk, None, 'app')
                generated = draft[3][0]
                self.assertEqual(generated['name'], expected_name)
                self.assertEqual(generated['priority'], expected_priority)
                self.assertEqual(generated['preconditions'], expected_preconditions)

    @patch('workbench.snapshot_cases.complete_json')
    @patch('workbench.snapshot_cases.recording_model')
    def test_app_snapshot_skill_automatically_combines_case_generator_skill(self, model, complete):
        point_skill = Entity.objects.create(
            project=self.project, kind='skill_source', name='Android 快照技能', created_by=self.owner,
            config={'manifest': {'name': 'huace-android-testpoint',
                                 'instructions': '## 分析原则\n仅分析当前页面，不臆造业务。\n'
                                                '## TestPilot 输出约定\n点技能只返回功能点。'}})
        snapshot = {**self.snapshots[0], 'skill_source_id': point_skill.pk}
        complete.return_value = ({'cases': [self.case]}, {})
        draft = draft_snapshot_cases(self.project, self.points, [snapshot], 1, 1,
                                     point_skill.pk, None, 'app')
        self.assertEqual(draft[2].pk, self.skill.pk)
        prompt = complete.call_args.args[1]
        self.assertIn('技能和模板测试规则', prompt)
        self.assertIn('仅分析当前页面，不臆造业务。', prompt)

    @patch('workbench.snapshot_cases.complete_json')
    @patch('workbench.snapshot_cases.recording_model')
    def test_app_skill_manager_resource_generates_points_and_uses_managed_case_skill(self, model, complete):
        point_skill = Resource.objects.create(
            project=self.project, kind='skill', name='huace-android-testpoint',
            settings={'instructions': '## 分析原则\n只使用当前页面证据。\n## TestPilot 输出约定\n返回结构化功能点。'})
        case_skill = Resource.objects.create(
            project=self.project, kind='skill', name='huace-app-case-generator',
            settings={'instructions': 'Skill 管理中的 App 用例模板规则'})
        snapshot = {**self.snapshots[0], 'skill_resource_id': point_skill.pk}
        complete.return_value = ({'cases': [self.case]}, {})
        draft = draft_snapshot_cases(self.project, self.points, [snapshot], 1, 1, None, None, 'app')
        self.assertEqual(draft[2], case_skill)
        prompt = complete.call_args.args[1]
        self.assertIn('Skill 管理中的 App 用例模板规则', prompt)
        self.assertIn('只使用当前页面证据。', prompt)
        result = save_snapshot_cases(self.project, self.owner, *draft, 'app')
        generated = Entity.objects.get(pk=result['case_ids'][0])
        self.assertEqual(generated.config['skill_resource_id'], case_skill.pk)
        self.assertNotIn('skill_source_id', generated.config)

    @patch('workbench.snapshot_cases.complete_json')
    @patch('workbench.snapshot_cases.recording_model')
    def test_app_snapshot_uses_android_case_generator_skill_alias(self, model, complete):
        point_skill = Resource.objects.create(
            project=self.project, kind='skill', name='huace-android-testpoint',
            settings={'instructions': '## 分析原则\n只使用当前页面证据。\n## TestPilot 输出约定\n返回结构化功能点。'})
        case_skill = Resource.objects.create(
            project=self.project, kind='skill', name='huace-android-case-generator',
            settings={'instructions': '安卓用例生成规则'})
        snapshot = {**self.snapshots[0], 'skill_resource_id': point_skill.pk}
        complete.return_value = ({'cases': [self.case]}, {})
        draft = draft_snapshot_cases(self.project, self.points, [snapshot], 1, 1, None, None, 'app')
        self.assertEqual(draft[2], case_skill)
        self.assertIn('安卓用例生成规则', complete.call_args.args[1])

    @patch('workbench.snapshot_cases.complete_json')
    @patch('workbench.snapshot_cases.recording_model')
    def test_selected_skill_manager_resource_is_used_for_current_platform(self, model, complete):
        managed_skill = Resource.objects.create(
            project=self.project, kind='skill', name='项目 App 用例设计',
            settings={'instructions': '按项目约定拆解 App 功能用例'})
        complete.return_value = ({'cases': [self.case]}, {})
        draft = draft_snapshot_cases(self.project, self.points, self.snapshots, 1, 1,
                                     None, None, 'app', managed_skill.pk)
        self.assertEqual(draft[2], managed_skill)
        self.assertIn('按项目约定拆解 App 功能用例', complete.call_args.args[1])

        web_skill = Resource.objects.create(
            project=self.project, kind='skill', name='huace-web-case-generator',
            settings={'instructions': 'Web 用例规范'})
        with self.assertRaisesRegex(ValueError, 'App/Web 平台不匹配'):
            draft_snapshot_cases(self.project, self.points, self.snapshots, 1, 1,
                                 None, None, 'app', web_skill.pk)

    @patch('workbench.snapshot_cases.complete_json')
    @patch('workbench.snapshot_cases.recording_model')
    def test_app_generation_rejects_steps_that_cannot_be_converted(self, model, complete):
        unsupported = {**self.case, 'steps': [{'action': '打开系统字体设置', 'expected': '字体设置打开'}]}
        complete.return_value = ({'cases': [unsupported]}, {})
        with self.assertRaisesRegex(ValueError, '暂不支持'):
            draft_snapshot_cases(self.project, self.points, self.snapshots, 1, 1,
                                 self.skill.pk, None, 'app')

    @patch('workbench.snapshot_cases.complete_json')
    @patch('workbench.snapshot_cases.recording_model')
    def test_generation_uses_library_and_saves_mapping_drafts_and_markdown(self, model, complete):
        complete.return_value = ({'cases': [self.case]}, {})
        draft = draft_snapshot_cases(self.project, self.points, self.snapshots, 1, 1, self.skill.pk, 1, 'app')
        self.assertIn('技能和模板测试规则', complete.call_args.args[1])
        source_module = Entity.objects.create(project=self.project, kind='test_case_module', name='登录',
                                              created_by=self.owner, config={'platform': 'app'})
        draft[0]['module_id'] = source_module.pk
        draft[1][0].update({'recording_id':'recording-1','snapshot_index':1,'point_index':0,'platform':'app'})
        result = save_snapshot_cases(self.project, self.owner, *draft, 'app')
        self.assertEqual(result['count'], 1)
        case = Entity.objects.get(pk=result['case_ids'][0])
        self.assertEqual(case.config['automation_status'], 'needs_mapping')
        self.assertEqual(case.config['platform'], 'app')
        self.assertEqual(case.config['snapshot_module_id'], source_module.pk)
        self.assertEqual(case.config['snapshot_module_name'], '登录')
        self.assertEqual(case.config['snapshot_point_key'], '["app","recording-1",1,0]')
        self.assertEqual(case.config['snapshot_description'], '登录表单区域')
        self.assertNotIn('review_status', case.config['test_points'][0])
        self.assertEqual(case.config['steps'], [])
        self.assertRegex(case.config['case_id'], r'^[0-9a-f]{32}$')
        with Artifact.objects.get(entity=case).file.open('rb') as file:
            markdown = file.read().decode('utf-8')
        self.assertIn('convert: uitest', markdown)
        self.assertIn('### 测试步骤', markdown)
        self.assertIn('### 预期结果', markdown)
        self.assertIn('| 平台 | 安卓 |', markdown)

    @patch('workbench.snapshot_cases.complete_json')
    @patch('workbench.snapshot_cases.recording_model')
    def test_invalid_generation_and_foreign_skill_do_not_save_cases(self, model, complete):
        complete.return_value = ({'cases': [{**self.case, 'point_index': 9}]}, {})
        with self.assertRaises(ValueError):
            draft_snapshot_cases(self.project, self.points, self.snapshots, 1, 1, self.skill.pk, 1, 'app')
        with self.assertRaises(ValueError):
            draft_snapshot_cases(self.project, self.points, self.snapshots, 1, 1, 99999, 1, 'app')
        self.assertFalse(Entity.objects.filter(kind='ui_case').exists())

    @patch('workbench.snapshot_cases.complete_json')
    @patch('workbench.snapshot_cases.recording_model')
    def test_app_endpoint_rechecks_ownership_and_generates_only_selected_snapshot(self, model, complete):
        resource = Resource.objects.create(project=self.project,kind='mcp',name='Mobile')
        session = AppRecording.objects.create(project=self.project,resource=resource,created_by=self.owner,
                                               device_id='test',package_name='com.example.test',status='ready',test_points=self.points,snapshots=self.snapshots)
        client = APIClient(); client.force_authenticate(self.other)
        payload = {'snapshot_index': 1, 'model_id': 1, 'skill_source_id': self.skill.pk, 'count': 1}
        response = client.post(f'/api/app-recordings/{session.pk}/snapshot-cases/',payload,format='json')
        self.assertIn(response.status_code, (403, 404))
        complete.assert_not_called()
        complete.return_value = ({'cases': [self.case]}, {})
        client.force_authenticate(self.owner)
        response = client.post(f'/api/app-recordings/{session.pk}/snapshot-cases/',payload,format='json')
        self.assertEqual(response.status_code, 201, response.data)
        self.assertEqual(response.data['count'], 1)
        session.refresh_from_db()
        self.assertEqual(session.test_points[1]['review_status'], 'pending')
        generated = Entity.objects.get(pk=response.data['case_ids'][0])
        self.assertEqual(generated.config['recording_id'], session.pk)
        converted = client.post(f'/api/entities/{generated.pk}/make_ui_executable/', {}, format='json')
        self.assertEqual(converted.status_code, 200, converted.data)

    @patch('workbench.snapshot_cases.complete_json')
    @patch('workbench.snapshot_cases.recording_model')
    def test_missing_point_coverage_is_rejected(self, model, complete):
        points = [self.points[0], {**self.points[1], 'review_status': 'approved'}]
        complete.return_value = ({'cases': [self.case, {**self.case, 'name': '重复覆盖'}]}, {})
        with self.assertRaisesRegex(ValueError, '未覆盖全部'):
            draft_snapshot_cases(self.project, points, [{'snapshot_index': 1, 'point_count': 2}], 1, 1, self.skill.pk, 2, 'app')

    def test_legacy_generated_case_converts_using_its_unique_recording(self):
        resource = Resource.objects.create(project=self.project,kind='mcp',name='Mobile',mode='live')
        session = AppRecording.objects.create(project=self.project,resource=resource,created_by=self.owner,
                                               device_id='test-phone',package_name='com.example.test',status='ready',
                                               test_points=self.points,snapshots=self.snapshots)
        case = Entity.objects.create(project=self.project,kind='ui_case',name='Legacy generated',created_by=self.owner,
            config={'platform':'app','recording_source':'snapshot-test-points','automation_status':'needs_mapping',
                    'snapshot_index':1,'test_points':[self.points[0]],'steps':[],
                    'design_steps':[{'action':'"登录"按钮 点击 无','expected':'显示登录页'}]})
        client = APIClient(); client.force_authenticate(self.owner)
        response = client.post(f'/api/entities/{case.pk}/make_ui_executable/',{},format='json')
        self.assertEqual(response.status_code, 200, response.data)
        case.refresh_from_db()
        self.assertEqual(case.config['recording_id'], session.pk)
        self.assertEqual(case.config['device_id'], 'test-phone')
        self.assertNotIn('review_status', case.config['test_points'][0])
        self.assertEqual(case.config['steps'][1], {'action':'wait_seconds','value':2})
        self.assertEqual(case.config['steps'][2], {'action':'tap_text','value':'登录'})
        self.assertEqual(case.config['steps'][3], {'action':'wait_seconds','value':2})

    def test_ambiguous_recording_is_not_guessed(self):
        from .snapshot_cases import prepare_snapshot_case_config
        resource = Resource.objects.create(project=self.project,kind='mcp',name='Mobile')
        for device in ('phone1','phone2'):
            AppRecording.objects.create(project=self.project,resource=resource,created_by=self.owner,device_id=device,
                                         package_name='com.example.test',test_points=self.points,snapshots=self.snapshots)
        case = Entity(project=self.project,created_by=self.owner,config={'platform':'app','recording_source':'snapshot-test-points',
                                                                      'snapshot_index':1,'test_points':[self.points[0]]})
        with self.assertRaisesRegex(ValueError, '唯一确定'):
            prepare_snapshot_case_config(case)

    def test_skill_checkbox_step_compiles_to_label_tap(self):
        from .ui_steps import compile_app_design_steps
        steps, notes = compile_app_design_steps([{'action':'"阅读并同意"复选框 勾选 {{ 用户协议文本 }}','expected':'协议已勾选'}])
        self.assertEqual(steps[1], {'action':'tap_text','value':'阅读并同意'})
        self.assertEqual(notes, [])

    @patch('workbench.snapshot_cases.recording_model')
    def test_app_skill_is_not_accepted_for_web_generation(self, model):
        with self.assertRaisesRegex(ValueError, '平台不匹配'):
            draft_snapshot_cases(self.project, self.points, self.snapshots, 1, 1, self.skill.pk, 1, 'web')

    @patch('workbench.snapshot_cases.complete_json')
    @patch('workbench.snapshot_cases.recording_model')
    def test_web_generation_uses_web_skill(self, model, complete):
        source = Entity.objects.create(project=self.project,kind='skill_source',name='Web generator',created_by=self.owner,
                                       config={'manifest': {'name':'huace-web-case-generator','instructions':'Web 规则'}})
        complete.return_value = ({'cases':[self.case]}, {})
        draft = draft_snapshot_cases(self.project, self.points, self.snapshots, 1, 1, source.pk, 1, 'web')
        self.assertEqual(draft[2].pk, source.pk)

    @patch('workbench.snapshot_cases.complete_json')
    @patch('workbench.snapshot_cases.recording_model')
    def test_web_generation_accepts_skill_manager_case_resource(self, model, complete):
        source = Resource.objects.create(project=self.project, kind='skill', name='huace-web-case-generator',
                                         settings={'instructions': 'Skill 管理中的 Web 用例规则'})
        complete.return_value = ({'cases': [self.case]}, {})
        draft = draft_snapshot_cases(self.project, self.points, self.snapshots, 1, 1, None, 1, 'web', source.pk)
        self.assertEqual(draft[2], source)
