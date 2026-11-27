import tempfile
from pathlib import Path
from unittest.mock import Mock, patch

from django.contrib.auth import get_user_model
from django.test import TestCase, override_settings
from rest_framework.test import APIClient

from .models import AppRecording, AppVideoCapture, Project, Resource, Job


class AppVideoCaptureTests(TestCase):
    def setUp(self):
        self.owner=get_user_model().objects.create_user(username='video-owner')
        self.other=get_user_model().objects.create_user(username='video-other')
        self.project=Project.objects.create(key='CAPVIDEO',name='Video',owner=self.owner)
        self.resource=Resource.objects.create(project=self.project,kind='mcp',name='Mobile',endpoint='http://host.docker.internal:8933/mcp',mode='live')
        self.client=APIClient();self.client.force_authenticate(self.owner)
        self.directory=tempfile.TemporaryDirectory();self.addCleanup(self.directory.cleanup)
        settings=override_settings(DATA_DIR=Path(self.directory.name),MEDIA_ROOT=Path(self.directory.name)/'media')
        settings.enable();self.addCleanup(settings.disable)
        self.payload={'project':self.project.pk,'resource_id':self.resource.pk,'device_id':'phone1','package_name':'com.example.app'}

    def capture(self):
        return AppVideoCapture.objects.create(project=self.project,resource=self.resource,created_by=self.owner,
            device_id='phone1',package_name='com.example.app',recording_key='a'*32,device_lock='device-lock',status='recording')

    @patch('workbench.app_video_capture.call_mobile')
    @patch('workbench.app_video_capture.connected_devices',return_value=[{'id':'phone1'}])
    @patch('workbench.app_video_capture.request_mobile_mcp_controller',return_value={'recording_directory':'/host/backend/.mobile-recordings'})
    def test_start_and_duplicate_device_lock(self, controller, devices, call):
        response=self.client.post('/api/app-video-captures/',self.payload,format='json')
        self.assertEqual(response.status_code,201,response.data)
        self.assertTrue(response.data['active'])
        self.assertIsNotNone(response.data['recording_id'])
        self.assertEqual(AppRecording.objects.get(pk=response.data['recording_id']).device_id,'phone1')
        args=call.call_args.args[2]
        self.assertEqual(args['timeLimit'],180)
        self.assertTrue(args['output'].endswith('.mp4'))
        duplicate=self.client.post('/api/app-video-captures/',self.payload,format='json')
        self.assertEqual(duplicate.status_code,400)
        self.assertEqual(call.call_count,1)

    @patch('workbench.executors.mcp_request',return_value={'content':[{'type':'text','text':'Recording stopped'}]})
    def test_stop_saves_video_and_is_idempotent(self, call):
        capture=self.capture()
        path=Path(self.directory.name)/'.mobile-recordings'/f'{capture.recording_key}.mp4'
        path.parent.mkdir()
        path.write_bytes(b'\x00\x00\x00\x18ftypmp42'+b'\x00'*32)
        response=self.client.post(f'/api/app-video-captures/{capture.pk}/stop/',{},format='json')
        self.assertEqual(response.status_code,200,response.data)
        capture.refresh_from_db()
        self.assertEqual(capture.status,'recorded')
        self.assertIsNone(capture.device_lock)
        self.assertTrue(capture.artifact.file.storage.exists(capture.artifact.file.name))
        self.assertFalse(path.exists())
        self.client.post(f'/api/app-video-captures/{capture.pk}/stop/',{},format='json')
        self.assertEqual(call.call_count,1)

    @patch('workbench.executors.mcp_request',return_value={'isError':True,'content':[{'type':'text','text':'No active recording found for device'}]})
    @patch('workbench.app_video_capture.wait_for_recording_file',side_effect=ValueError('录屏文件尚未写入共享目录或仍为空；请稍候再次点击停止保存'))
    def test_missing_file_after_stopped_recording_releases_lease(self, wait_file, call):
        capture=self.capture()
        response=self.client.post(f'/api/app-video-captures/{capture.pk}/stop/',{},format='json')
        self.assertEqual(response.status_code,400)
        self.assertIn('再次点击停止保存',str(response.data))
        capture.refresh_from_db()
        self.assertIsNone(capture.device_lock)
        self.assertFalse(capture.artifact_id)

    @patch('workbench.app_video_capture.time.sleep')
    def test_waits_for_recording_file_to_finish_writing(self, sleep):
        from .app_video_capture import wait_for_recording_file
        path=Path(self.directory.name)/'delayed.mp4'
        sleep.side_effect=lambda _seconds:path.write_bytes(b'partial')
        wait_for_recording_file(path,timeout=1)
        self.assertGreaterEqual(sleep.call_count,2)

    @patch('workbench.executors.mcp_request')
    def test_other_user_cannot_stop_or_list_capture(self, call):
        capture=self.capture()
        self.client.force_authenticate(self.other)
        response=self.client.post(f'/api/app-video-captures/{capture.pk}/stop/',{},format='json')
        self.assertEqual(response.status_code,404)
        self.assertEqual(self.client.get('/api/app-video-captures/').data,[])
        call.assert_not_called()

    @patch('workbench.app_video_capture.recording_model')
    def test_generate_queues_existing_video_analysis_once(self, model):
        from .models import Artifact
        capture=self.capture()
        artifact=Artifact.objects.create(project=self.project,name='video.mp4',file='fixture.mp4',category='video')
        capture.status='recorded';capture.device_lock=None;capture.artifact=artifact;capture.save()
        model.return_value=Mock(pk=123)
        response=self.client.post(f'/api/app-video-captures/{capture.pk}/generate/',{'model_id':123},format='json')
        self.assertEqual(response.status_code,202,response.data)
        self.assertEqual(Job.objects.get(pk=response.data['task_id']).payload['artifact_id'],artifact.pk)
        self.client.post(f'/api/app-video-captures/{capture.pk}/generate/',{'model_id':123},format='json')
        self.assertEqual(Job.objects.filter(kind='app_video').count(),1)

    @patch('workbench.app_video_capture.queue_action')
    @patch('workbench.app_video_capture.call_mobile')
    @patch('workbench.app_video_capture.connected_devices',return_value=[{'id':'phone1'}])
    @patch('workbench.app_video_capture.request_mobile_mcp_controller',return_value={'recording_directory':'/host/backend/.mobile-recordings'})
    def test_start_reuses_owned_controls_and_refreshes_screen(self, controller, devices, call, queue):
        from .mobile_recording import device_key
        recording=AppRecording.objects.create(project=self.project,resource=self.resource,created_by=self.owner,
            device_id='phone1',package_name='com.example.app',status='ready',device_lock=device_key(self.resource,'phone1'))
        response=self.client.post('/api/app-video-captures/',self.payload,format='json')
        self.assertEqual(response.status_code,201,response.data)
        self.assertEqual(response.data['recording_id'],recording.pk)
        self.assertEqual(AppRecording.objects.count(),1)
        self.assertEqual(queue.call_args.args[1],{'action':'refresh'})

    @patch('workbench.app_video_capture.call_mobile')
    @patch('workbench.app_video_capture.connected_devices',return_value=[{'id':'phone1'}])
    @patch('workbench.app_video_capture.request_mobile_mcp_controller',return_value={'recording_directory':'/host/backend/.mobile-recordings'})
    def test_start_does_not_take_over_another_users_control_session(self, controller, devices, call):
        from .mobile_recording import device_key
        AppRecording.objects.create(project=self.project,resource=self.resource,created_by=self.other,
            device_id='phone1',package_name='com.example.app',status='ready',device_lock=device_key(self.resource,'phone1'))
        response=self.client.post('/api/app-video-captures/',self.payload,format='json')
        self.assertEqual(response.status_code,400)
        call.assert_not_called()
        self.assertIsNone(AppVideoCapture.objects.get().device_lock)

    @patch('workbench.executors.mcp_request')
    def test_retry_save_of_stopped_error_does_not_stop_another_recording(self, call):
        capture=self.capture()
        capture.status='error';capture.device_lock=None;capture.save()
        path=Path(self.directory.name)/'.mobile-recordings'/f'{capture.recording_key}.mp4'
        path.parent.mkdir()
        path.write_bytes(b'\x00\x00\x00\x18ftypmp42'+b'\x00'*32)
        response=self.client.post(f'/api/app-video-captures/{capture.pk}/stop/',{},format='json')
        self.assertEqual(response.status_code,200,response.data)
        call.assert_not_called()
