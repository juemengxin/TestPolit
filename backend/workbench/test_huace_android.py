import tempfile
from pathlib import Path
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.test import TestCase, override_settings
from rest_framework.test import APIClient

from .job_worker import claim_job, execute_job
from .models import Artifact, Attachment, Entity, Job, Project, Resource, Run


@override_settings(PASSWORD_HASHERS=['django.contrib.auth.hashers.MD5PasswordHasher'])
class HuaceAndroidExecutionTests(TestCase):
    def setUp(self):
        self.user = get_user_model().objects.create_user('owner', password='test-password')
        self.project = Project.objects.create(name='项目', key='HUACE', owner=self.user)
        self.client = APIClient()
        self.client.force_authenticate(self.user)

    def make_app_case(self):
        return Entity.objects.create(
            project=self.project, kind='ui_case', name='登录页检查', created_by=self.user,
            config={
                'platform': 'app', 'automation_status': 'ready', 'executor': 'mobile-mcp',
                'package_name': 'com.example.app', 'device_id': 'device-1',
                'steps': [{'action': 'launch_app', 'expected': '应用首页'}],
            },
        )

    def test_huace_submission_requires_app_case_and_live_platform_model(self):
        case = self.make_app_case()
        response = self.client.post('/api/jobs/', {
            'project': self.project.pk, 'kind': 'ui', 'mode': 'live',
            'payload': {'entity_ids': [case.pk], 'ui_executor': 'huace-android-cli'},
        }, format='json')
        self.assertEqual(response.status_code, 400, response.data)
        self.assertIn('平台模型', str(response.data))

        model = Resource.objects.create(
            project=self.project, kind='model', name='视觉模型', endpoint='https://model.example/v1',
            mode='live', settings={'model_name': 'qwen-vl'},
        )
        response = self.client.post('/api/jobs/', {
            'project': self.project.pk, 'kind': 'ui', 'mode': 'live',
            'payload': {'entity_ids': [case.pk], 'ui_executor': 'huace-android-cli', 'model_id': model.pk},
        }, format='json')
        self.assertEqual(response.status_code, 400, response.data)
        self.assertIn('API Key', str(response.data))

        response = self.client.post('/api/jobs/', {
            'project': self.project.pk, 'kind': 'ui', 'mode': 'simulation',
            'payload': {'entity_ids': [case.pk], 'ui_executor': 'huace-android-cli', 'model_id': model.pk},
        }, format='json')
        self.assertEqual(response.status_code, 400, response.data)
        self.assertIn('真实设备', str(response.data))

    def test_huace_execution_saves_screenshots_in_test_report(self):
        case = self.make_app_case()
        model = Resource.objects.create(
            project=self.project, kind='model', name='视觉模型', endpoint='https://model.example/v1',
            mode='live', settings={'model_name': 'qwen-vl'}, secret_encrypted='encrypted-key',
        )
        response = self.client.post('/api/jobs/', {
            'project': self.project.pk, 'kind': 'ui', 'mode': 'live',
            'name': 'Huace Android 用例执行',
            'payload': {'entity_ids': [case.pk], 'ui_executor': 'huace-android-cli', 'model_id': model.pk},
        }, format='json')
        self.assertEqual(response.status_code, 202, response.data)
        job = Job.objects.get(pk=response.data['id'])
        task_id = 'a' * 32
        screenshot_name = 'case-0-step-0.png'
        with tempfile.TemporaryDirectory() as directory:
            data_dir = Path(directory)
            screenshot_dir = data_dir / '.huace-ui-tests' / task_id
            screenshot_dir.mkdir(parents=True)
            (screenshot_dir / screenshot_name).write_bytes(b'png fixture')

            def host_request(action, *, task_id=None, payload=None):
                if action == 'submit':
                    self.assertEqual(payload['model']['api_key'], 'platform-model-key')
                    self.assertEqual(payload['cases'][0]['config']['device_id'], 'device-1')
                    return {'id': task_id_for_host, 'status': 'queued'}
                if action == 'status':
                    return {
                        'id': task_id_for_host, 'status': 'completed', 'progress': 100,
                        'cases': [{'id': case.pk, 'name': case.name, 'status': 'passed', 'duration_ms': 12,
                                   'steps': [{'index': 0, 'action': 'launch_app', 'status': 'passed',
                                              'duration_ms': 12, 'screenshot': screenshot_name}]}],
                        'summary': {'total': 1, 'passed': 1, 'failed': 0, 'skipped': 0},
                    }
                return {'status': 'cleaned'}

            task_id_for_host = task_id
            with override_settings(DATA_DIR=data_dir, MEDIA_ROOT=data_dir / 'media'), \
                    patch('workbench.huace_android_control.huace_android_request', side_effect=host_request), \
                    patch('workbench.executors.decrypt', return_value='platform-model-key'), \
                    patch('workbench.executors.allowed_url', return_value='https://model.example/v1'):
                claimed = claim_job()
                self.assertEqual(claimed.pk, job.pk)
                execute_job(claimed)

        job.refresh_from_db()
        self.assertEqual(job.status, 'completed', job.result)
        self.assertEqual(job.result['executor'], 'huace-android-cli')
        self.assertEqual(job.result['summary']['passed'], 1)
        self.assertNotIn('platform-model-key', str(job.result))
        artifact = Artifact.objects.get(job=job, category='screenshot')
        report = Run.objects.get(pk=job.result['run_report_id'])
        self.assertEqual(report.execution_context['executor'], 'huace-android-cli')
        self.assertEqual(report.metrics['passed'], 1)
        self.assertEqual(Attachment.objects.filter(run=report, case_id=case.pk).count(), 1)
        self.assertEqual(report.results[0]['steps'][0]['status'], 'passed')
        self.assertTrue(artifact.file.name)

    def test_huace_unavailable_still_creates_failed_test_report(self):
        from .huace_android_control import HuaceAndroidControllerUnavailable

        case = self.make_app_case()
        model = Resource.objects.create(
            project=self.project, kind='model', name='视觉模型', endpoint='https://model.example/v1',
            mode='live', settings={'model_name': 'qwen-vl'}, secret_encrypted='encrypted-key',
        )
        response = self.client.post('/api/jobs/', {
            'project': self.project.pk, 'kind': 'ui', 'mode': 'live',
            'payload': {'entity_ids': [case.pk], 'ui_executor': 'huace-android-cli', 'model_id': model.pk},
        }, format='json')
        self.assertEqual(response.status_code, 202, response.data)
        job = Job.objects.get(pk=response.data['id'])

        with patch('workbench.huace_android_control.huace_android_request',
                   side_effect=HuaceAndroidControllerUnavailable('宿主机未安装 Huace Android CLI')), \
                patch('workbench.executors.decrypt', return_value='platform-model-key'), \
                patch('workbench.executors.allowed_url', return_value='https://model.example/v1'):
            claimed = claim_job()
            self.assertEqual(claimed.pk, job.pk)
            execute_job(claimed)

        job.refresh_from_db()
        self.assertEqual(job.status, 'completed', job.result)
        self.assertEqual(job.result['summary']['failed'], 1)
        report = Run.objects.get(pk=job.result['run_report_id'])
        self.assertEqual(report.metrics['failed'], 1)
        self.assertEqual(report.results[0]['steps'][0]['status'], 'failed')
