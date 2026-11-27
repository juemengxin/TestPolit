from unittest.mock import Mock, patch

from django.test import SimpleTestCase, TestCase

from . import recording
from .web_ai_recording import execute_ai_action, validate_ai_action


class WebAiRecordingTests(SimpleTestCase):
    def test_rejects_unsupported_or_oversized_commands(self):
        for args in [('navigate', '按钮', ''), ('click', '', ''), ('input', '输入框', 'x' * 2001),
                     ('get', None, ''), ('get', '区域', None)]:
            with self.subTest(args=args), self.assertRaises(ValueError):
                validate_ai_action(*args)
        self.assertEqual(validate_ai_action('click', ' 登录按钮 ', '')['description'], '登录按钮')

    def test_missing_model_does_not_capture_page(self):
        page = Mock()
        with self.assertRaisesRegex(ValueError, '请选择平台'):
            execute_ai_action(page, {'action': 'get', 'description': '页面区域'})
        page.screenshot.assert_not_called()

    @patch('workbench.web_ai_recording.recording_skill')
    @patch('workbench.web_ai_recording.recording_model')
    @patch.object(recording, '_discard_session')
    @patch.object(recording, '_get_session')
    def test_timeout_discards_session_to_prevent_stale_responses(self, get_session, discard, model, skill):
        session = {'process': Mock(), 'channel': Mock(), 'project_id': 1}
        session['channel'].poll.return_value = False
        get_session.return_value = session
        with self.assertRaisesRegex(ValueError, '超时'):
            recording.perform_recording_ai_action(Mock(), 'session', 'get', '页面区域')
        discard.assert_called_once()

    @patch.object(recording, '_get_session', side_effect=PermissionError('无权操作'))
    def test_owner_check_precedes_browser_command(self, get_session):
        with self.assertRaises(PermissionError):
            recording.perform_recording_ai_action(Mock(), 'other-session', 'click', '登录按钮')

    def vision_fixture(self):
        import struct
        page = Mock()
        page.screenshot.return_value = b'\x89PNG\r\n\x1a\n' + b'\x00' * 8 + struct.pack('>II', 1360, 820)
        source = Mock(pk=10, name='Huace Web AI 辅助录制', config={'manifest': {'instructions': '项目技能指令'}})
        command = {'action': 'click', 'description': '登录按钮', 'project_id': 1, 'model_id': 2, 'skill_source_id': 10}
        return page, source, command

    @patch('workbench.model_client.complete_json')
    @patch('workbench.web_ai_recording.recording_skill')
    @patch('workbench.web_ai_recording.recording_model')
    def test_invalid_coordinates_do_not_click(self, model, skill, complete):
        page, source, command = self.vision_fixture()
        skill.return_value = source
        for bbox in ([float('nan'), 10, 20, 30], [0, 0, 1001, 20], [50, 0, 10, 20]):
            complete.return_value = ({'found': True, 'bbox': bbox}, {})
            with self.subTest(bbox=bbox), self.assertRaisesRegex(ValueError, '坐标无效'):
                execute_ai_action(page, command)
        page.mouse.click.assert_not_called()

    @patch('workbench.model_client.complete_json')
    @patch('workbench.web_ai_recording.recording_skill')
    @patch('workbench.web_ai_recording.recording_model')
    def test_library_instructions_are_loaded_and_coordinates_scaled(self, model, skill, complete):
        page, source, command = self.vision_fixture()
        skill.return_value = source
        complete.return_value = ({'found': True, 'bbox': [100, 100, 300, 300]}, {})
        result = execute_ai_action(page, command)
        page.mouse.click.assert_called_once_with(272, 164)
        self.assertIn('项目技能指令', complete.call_args.args[1])
        self.assertNotIn('value', complete.call_args.args[2][0]['text'])
        self.assertEqual(result['skill_source_id'], 10)

    @patch('workbench.model_client.complete_json')
    @patch('workbench.web_ai_recording.recording_skill')
    @patch('workbench.web_ai_recording.recording_model')
    def test_get_only_describes_and_does_not_click(self, model, skill, complete):
        page, source, command = self.vision_fixture()
        skill.return_value = source
        command['action'] = 'get'
        description = {'layout': '表单', 'icons': [], 'text': '登录', 'intro': '登录表单'}
        complete.return_value = ({'description': description}, {})
        self.assertEqual(execute_ai_action(page, command)['description'], description)
        page.mouse.click.assert_not_called()


class RecordingModelTests(TestCase):
    def test_only_enabled_verified_models_in_recording_project_are_allowed(self):
        from .models import Project, Resource
        from .web_ai_recording import recording_model
        from django.contrib.auth import get_user_model
        owner = get_user_model().objects.create_user(username='recorder')
        project = Project.objects.create(name='Recording', key='RECORD', owner=owner)
        other = Project.objects.create(name='Other', key='OTHER', owner=owner)
        model = Resource.objects.create(project=project, kind='model', name='Vision',
                                        endpoint='https://example.test/v1', mode='live',
                                        settings={'model_name': 'vision-model'})
        with patch('workbench.security.allowed_url'):
            self.assertEqual(recording_model(project.pk, model.pk), model)
            with self.assertRaisesRegex(ValueError, '不属于'):
                recording_model(other.pk, model.pk)
            model.enabled = False
            model.save()
            with self.assertRaisesRegex(ValueError, '禁用'):
                recording_model(project.pk, model.pk)
            model.enabled = True
            model.mode = 'mock'
            model.save()
            with self.assertRaisesRegex(ValueError, '真实连接测试'):
                recording_model(project.pk, model.pk)

    def test_skill_must_belong_to_project_and_have_recording_manifest(self):
        from django.contrib.auth import get_user_model
        from .models import Project, Entity
        from .web_ai_recording import recording_skill
        owner = get_user_model().objects.create_user(username='skill-owner')
        project = Project.objects.create(name='Recording', key='SKILL', owner=owner)
        source = Entity.objects.create(project=project, kind='skill_source', name='Web', created_by=owner,
                                       config={'manifest': {'name': 'huace-web-record', 'instructions': '测试录制'}})
        self.assertEqual(recording_skill(project.pk, source.pk), source)
        with self.assertRaisesRegex(ValueError, '不属于'):
            recording_skill(project.pk + 1, source.pk)
        source.config['manifest']['name'] = 'other-skill'
        source.save()
        with self.assertRaisesRegex(ValueError, '不是 Huace'):
            recording_skill(project.pk, source.pk)
