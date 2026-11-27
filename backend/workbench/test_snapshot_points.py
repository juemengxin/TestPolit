from importlib import import_module
from types import SimpleNamespace
from unittest.mock import Mock, patch

from django.apps import apps
from django.db import connection
from django.test import SimpleTestCase, TestCase, override_settings
from django.contrib.auth import get_user_model
import tempfile

from .snapshot_points import generate_snapshot_points, save_snapshot_module_points, snapshot_resources
from .models import Artifact, Asset, Entity, Project, Resource


class SnapshotPointTests(SimpleTestCase):
    @patch('workbench.snapshot_points.complete_json')
    def test_uses_skill_manager_resource_instructions(self, complete):
        complete.return_value = ({'test_points': [{'name': '页面入口', 'operation': '查看入口', 'data': '无特殊数据',
                                                  'expected': '入口展示', 'covered_elements': ['标题']}],
                                  'page_analysis': {'interface_desc': '入口页', 'layout_desc': '入口布局',
                                                    'elements_desc': [{'name': '标题', 'description': '页头文本'}]}}, {})
        skill = Resource(name='自定义 App 技能', settings={'instructions': 'Skill 管理中的测试点规则'})
        generate_snapshot_points(Mock(), skill, b'image', 'image/png', '模块', '', '', '', 10,
                                 platform='app', include_analysis=True)
        self.assertIn('Skill 管理中的测试点规则', complete.call_args.args[1])

    @patch('workbench.snapshot_points.complete_json')
    def test_uses_skill_page_evidence_and_marks_every_point_pending(self, complete):
        complete.return_value = ({'test_points': [
            {'name': '登录按钮状态', 'operation': '点击登录按钮', 'data': '无特殊数据',
             'expected': '页面显示可观察的登录结果', 'covered_elements': ['登录按钮']},
            {'name': '账号输入', 'operation': '输入账号', 'data': '格式错误的账号',
             'expected': '页面显示输入校验提示', 'covered_elements': ['账号输入框']},
        ], 'page_analysis': {'interface_desc': '登录页面', 'layout_desc': '表单布局',
                             'elements_desc': [{'name': '登录按钮', 'description': '页面底部按钮'}]}}, {})
        skill = Mock(config={'manifest': {'instructions': '按截图识别功能'}})
        result, analysis = generate_snapshot_points(Mock(), skill, b'image', 'image/png', '登录', '', '',
                                                    '不应被发送的原始结构', 100, platform='app',
                                                    include_analysis=True)
        self.assertEqual(len(result), 2)
        self.assertTrue(all(point['review_status'] == 'pending' for point in result))
        self.assertEqual(result[0]['operation'], '点击登录按钮')
        self.assertEqual(result[1]['data'], '格式错误的账号')
        self.assertEqual(result[0]['covered_elements'], ['登录按钮'])
        self.assertEqual(analysis['interface_desc'], '登录页面')
        self.assertIn('按截图识别功能', complete.call_args.args[1])
        self.assertIn('页面覆盖元素', complete.call_args.args[1])
        self.assertIn('"operation"', complete.call_args.args[1])
        self.assertNotIn('不应被发送的原始结构', complete.call_args.args[2][0]['text'])
        self.assertNotIn('page_structure', complete.call_args.args[2][0]['text'])
        self.assertTrue(complete.call_args.args[2][1]['image_url']['url'].startswith('data:image/png;base64,'))

    @patch('workbench.snapshot_points.complete_json')
    def test_web_keeps_existing_two_field_output(self, complete):
        complete.return_value = ({'test_points': [{'name': '登录按钮', 'expected': '按钮可见'}]}, {})
        skill = Mock(config={'manifest': {'instructions': '分析当前网页'}})
        result = generate_snapshot_points(Mock(), skill, b'image', 'image/png', '登录', '', '', '页面结构', 10,
                                          platform='web')
        self.assertEqual(result[0], {'name': '登录按钮', 'expected': '按钮可见', 'review_status': 'pending'})
        self.assertNotIn('"operation"', complete.call_args.args[1])

    @patch('workbench.snapshot_points.complete_json')
    def test_app_rejects_incomplete_testpoint_template(self, complete):
        complete.return_value = ({'page_analysis': {'interface_desc': '页面', 'layout_desc': '布局',
                                                     'elements_desc': []},
                                  'test_points': [{'name': '点击按钮', 'expected': '页面变化'}]}, {})
        with self.assertRaisesRegex(ValueError, '操作、数据或覆盖元素'):
            generate_snapshot_points(Mock(), Mock(config={'manifest': {'instructions': '安卓规则'}}),
                                     b'image', 'image/png', '模块', '功能', '', '按钮', 10,
                                     platform='app')

    @patch('workbench.snapshot_points.complete_json')
    def test_app_requires_visual_analysis_and_ignores_raw_structure(self, complete):
        complete.return_value = ({'test_points': [{'name': '打开设置', 'operation': '点击设置',
                                                   'data': '无特殊数据', 'expected': '设置页面打开',
                                                   'covered_elements': ['设置']} ]}, {})
        with self.assertRaisesRegex(ValueError, 'Android 页面视觉分析'):
            generate_snapshot_points(Mock(), Mock(config={'manifest': {'instructions': '安卓技能'}}),
                                     b'image', 'image/png', '模块', '功能', '', '原始无障碍文本', 10,
                                     platform='app')

    @patch('workbench.snapshot_points.complete_json')
    def test_invalid_or_excessive_model_output_is_not_silently_saved(self, complete):
        skill = Mock(config={'manifest': {'instructions': '技能'}})
        for points in ([], [{'name': 'a', 'expected': ''}], [{'name': 'a', 'expected': 'b'}] * 2,
                       [{'name': 1, 'expected': 'b'}]):
            complete.return_value = ({'test_points': points}, {})
            with self.subTest(points=points), self.assertRaises(ValueError):
                generate_snapshot_points(Mock(), skill, b'image', 'image/png', '模块', '', '', '', 1)

    @patch('workbench.snapshot_points.complete_json', side_effect=RuntimeError('private-token'))
    def test_model_errors_do_not_expose_credentials(self, complete):
        with self.assertRaises(ValueError) as error:
            generate_snapshot_points(Mock(), Mock(config={'manifest': {'instructions': '技能'}}),
                                     b'image', 'image/png', '模块', '', '', '', 10)
        self.assertNotIn('private-token', str(error.exception))


class SnapshotSkillTests(TestCase):
    @patch('workbench.snapshot_points.recording_model')
    def test_skill_must_match_project_and_recording_platform(self, model):
        owner = get_user_model().objects.create_user(username='snapshot-owner')
        project = Project.objects.create(key='SNAP', name='Snapshot', owner=owner)
        skill = Entity.objects.create(project=project, kind='skill_source', name='App', created_by=owner,
                                      config={'manifest': {'name': 'huace-android-testpoint', 'instructions': '安卓测试点技能'}})
        self.assertEqual(snapshot_resources(project.pk, 1, skill.pk, 'app')[1], skill)
        managed_skill = Resource.objects.create(project=project, kind='skill', name='自定义 App 分析技能',
                                                 settings={'instructions': 'Skill 管理中的技能指令'})
        self.assertEqual(snapshot_resources(project.pk, 1, None, 'app', managed_skill.pk)[1], managed_skill)
        old_recorder = Entity.objects.create(project=project, kind='skill_source', name='Old App recorder',
                                             created_by=owner,
                                             config={'manifest': {'name': 'huace-device-record', 'instructions': '旧技能'}})
        for project_id, platform, source_id in (
            (project.pk, 'web', skill.pk), (project.pk + 1, 'app', skill.pk),
            (project.pk, 'app', old_recorder.pk),
        ):
            with self.assertRaises(ValueError):
                snapshot_resources(project_id, 1, source_id, platform)
        with self.assertRaises(ValueError):
            snapshot_resources(project.pk, 1, None, 'app', managed_skill.pk + 100)


class SnapshotModulePersistenceTests(TestCase):
    def setUp(self):
        self.owner = get_user_model().objects.create_user(username='snapshot-persistence-owner')
        self.project = Project.objects.create(key='SNAPSHOTPERSIST', name='Snapshot persistence', owner=self.owner)
        self.media = tempfile.TemporaryDirectory()
        self.override = override_settings(MEDIA_ROOT=self.media.name)
        self.override.enable()
        self.addCleanup(self.override.disable)
        self.addCleanup(self.media.cleanup)

    def test_screenshots_are_attached_and_same_named_app_web_modules_stay_separate(self):
        point = {'name': '登录按钮', 'expected': '进入首页', 'review_status': 'pending'}
        snapshot = {'module': '登录', 'func': 'App 登录', 'snapshot_index': 1,
                    'page_analysis': {'interface_desc': '登录表单页', 'layout_desc': '标题和表单纵向排列',
                                      'elements_desc': [{'name': '登录按钮', 'description': '页面底部主按钮'}]}}
        app_module = save_snapshot_module_points(
            self.project, self.owner, snapshot,
            [(0, point)], 'app', 101, b'png fixture', 'image/png')
        web_module = save_snapshot_module_points(
            self.project, self.owner, {'module': '登录', 'func': 'Web 登录', 'snapshot_index': 1},
            [(0, point)], 'web', 'web-session', b'webp fixture', 'image/webp')

        self.assertNotEqual(app_module.pk, web_module.pk)
        self.assertEqual(app_module.config['platform'], 'app')
        self.assertEqual(web_module.config['platform'], 'web')
        self.assertNotEqual(app_module.config['snapshot_points'][0]['snapshot_artifact_id'],
                            web_module.config['snapshot_points'][0]['snapshot_artifact_id'])
        self.assertEqual(Artifact.objects.filter(category='snapshot').count(), 2)
        self.assertEqual(app_module.config['snapshot_points'][0]['page_analysis']['interface_desc'], '登录表单页')
        self.assertIn('视觉摘要', app_module.content)

        point['review_status'] = 'approved'
        save_snapshot_module_points(
            self.project, self.owner, {'module': '登录', 'func': 'App 登录', 'snapshot_index': 1},
            [(0, point)], 'app', 101)
        app_module.refresh_from_db()
        self.assertEqual(app_module.config['snapshot_points'][0]['review_status'], 'approved')
        self.assertTrue(app_module.config['snapshot_points'][0]['snapshot_artifact_id'])

    def test_snapshot_module_platform_migration_splits_mixed_points(self):
        module = Entity.objects.create(project=self.project, kind='test_case_module', name='混合模块',
                                       created_by=self.owner, config={'snapshot_points': [
                                           {'platform': 'app', 'name': 'App 点'},
                                           {'platform': 'web', 'name': 'Web 点'},
                                       ]})
        migration = import_module('workbench.migrations.0021_test_case_module_platform')
        migration.split_snapshot_modules(apps, SimpleNamespace(connection=connection))

        module.refresh_from_db()
        web_module = Entity.objects.get(project=self.project, kind='test_case_module', name='混合模块',
                                        config__platform='web')
        self.assertEqual(module.config['platform'], 'app')
        self.assertEqual([point['name'] for point in module.config['snapshot_points']], ['App 点'])
        self.assertEqual([point['name'] for point in web_module.config['snapshot_points']], ['Web 点'])


class SnapshotModuleMigrationTests(TestCase):
    def test_existing_snapshot_modules_move_into_test_case_modules(self):
        owner = get_user_model().objects.create_user(username='snapshot-module-owner')
        project = Project.objects.create(key='SNAPMODULE', name='Snapshot modules', owner=owner)
        movable = Entity.objects.create(
            project=project, kind='module', name='快照模块', created_by=owner,
            content='页面快照采集功能点', config={'snapshot_points': [{'name': '登录按钮'}]},
        )
        linked = Entity.objects.create(
            project=project, kind='module', name='已关联模块', created_by=owner,
            content='已有测试用例', config={'snapshot_points': [{'name': '首页展示'}]},
        )
        Asset.objects.create(project=project, kind='case', name='旧模块用例', created_by=owner,
                             data={'module_id': linked.pk, 'steps': []})

        migration = import_module('workbench.migrations.0020_test_case_module')
        migration.copy_snapshot_modules(apps, SimpleNamespace(connection=connection))

        movable.refresh_from_db()
        linked.refresh_from_db()
        self.assertEqual(movable.kind, 'test_case_module')
        self.assertEqual(linked.kind, 'module')
        copied = Entity.objects.get(project=project, kind='test_case_module', name='已关联模块')
        self.assertEqual(copied.config['snapshot_points'], [{'name': '首页展示'}])
        self.assertEqual(copied.content, '已有测试用例')
