"""Owner-scoped Mobile MCP screen recordings in a shared host directory."""
import re
import time
from pathlib import Path
from urllib.parse import urlsplit
from uuid import uuid4

from django.conf import settings
from django.core.files import File
from django.db import IntegrityError, transaction
from django.shortcuts import get_object_or_404
from rest_framework import viewsets
from rest_framework.decorators import action
from rest_framework.exceptions import ValidationError
from rest_framework.response import Response

from .access import projects_for, require_write
from .mobile_mcp_control import request_mobile_mcp_controller, MobileMcpControllerUnavailable
from .mobile_recording import device_key, start_session, queue_action
from .mobile_tools import call_mobile, connected_devices, MobileRecordingError
from .models import AppRecording, AppVideoCapture, Artifact, Job, Resource
from .security import audit
from .web_ai_recording import recording_model


def wait_for_recording_file(path, timeout=8):
    """Wait for Mobile MCP's stopped recording to become visible and finish writing."""
    deadline = time.monotonic() + timeout
    previous_size = None
    stable_checks = 0
    while True:
        try:
            size = path.stat().st_size if path.is_file() else 0
        except OSError:
            size = 0
        if size > 0:
            stable_checks = stable_checks + 1 if size == previous_size else 0
            if stable_checks >= 1:
                return
        else:
            stable_checks = 0
        previous_size = size
        if time.monotonic() >= deadline:
            raise ValueError('录屏文件尚未写入共享目录或仍为空；请稍候再次点击停止保存')
        time.sleep(0.25)


def data(capture):
    return {'id':capture.pk, 'project':capture.project_id, 'resource_id':capture.resource_id,
            'device_id':capture.device_id, 'package_name':capture.package_name,
            'status':capture.status, 'active':bool(capture.device_lock), 'error':capture.error, 'created_at':capture.created_at,
            'artifact_url':f'/api/artifacts/{capture.artifact_id}/download/' if capture.artifact_id else '',
            'task_id':capture.job_id,'recording_id':capture.recording_id}


class AppVideoCaptureViewSet(viewsets.ViewSet):
    def owned(self, request, pk):
        capture = get_object_or_404(AppVideoCapture.objects.select_related('project','resource'),
                                   pk=pk, project__in=projects_for(request.user), created_by=request.user)
        require_write(request.user, capture.project)
        return capture

    def list(self, request):
        captures = AppVideoCapture.objects.filter(project__in=projects_for(request.user), created_by=request.user)
        project = request.query_params.get('project')
        if project:
            captures = captures.filter(project_id=project)
        return Response([data(item) for item in captures.order_by('-pk')[:20]])

    def create(self, request):
        project = get_object_or_404(projects_for(request.user),pk=request.data.get('project'))
        require_write(request.user,project)
        resource = get_object_or_404(Resource,pk=request.data.get('resource_id'),project=project,kind='mcp',enabled=True,mode='live')
        host = urlsplit(resource.endpoint)
        if host.hostname not in ('host.docker.internal','localhost','127.0.0.1') or host.port != 8933:
            raise ValidationError('直接录屏目前需使用本机 Mobile MCP 服务（8933 端口）')
        device, package = request.data.get('device_id'), request.data.get('package_name')
        if not isinstance(device,str) or not re.fullmatch(r'[A-Za-z0-9_.:-]{1,100}',device):
            raise ValidationError('请选择有效测试设备')
        if not isinstance(package,str) or not re.fullmatch(r'[A-Za-z][A-Za-z0-9_]*(?:\.[A-Za-z][A-Za-z0-9_]*)+',package):
            raise ValidationError('请填写有效 Android 应用包名')
        try:
            controller = request_mobile_mcp_controller('status')
            directory = controller.get('recording_directory')
            if not isinstance(directory,str) or not Path(directory).is_absolute():
                raise ValidationError('录屏控制器版本过旧，请重启宿主机 Mobile MCP 控制器')
            devices = connected_devices(resource)
            if not any(item.get('id') == device for item in devices):
                raise ValidationError('设备不在线，请重新检测设备')
        except (MobileRecordingError, MobileMcpControllerUnavailable) as exc:
            raise ValidationError(str(exc)) from exc
        key = uuid4().hex
        try:
            with transaction.atomic():
                capture = AppVideoCapture.objects.create(project=project,resource=resource,created_by=request.user,
                    device_id=device,package_name=package,recording_key=key,device_lock=device_key(resource,device))
        except IntegrityError as exc:
            raise ValidationError('此设备已有录屏，请先停止原录屏') from exc
        recording_started=False
        try:
            recording=AppRecording.objects.filter(device_lock=device_key(resource,device)).first()
            if recording:
                if (recording.project_id != project.pk or recording.created_by_id != request.user.pk
                        or recording.package_name != package):
                    raise ValueError('此设备已有其他录制会话，请先结束原会话')
                if recording.status in ('ready','error'):
                    queue_action(recording,{'action':'refresh'})
            else:
                recording=start_session(request.user,project,resource,device,package)
            capture.recording=recording
            capture.save(update_fields=['recording','updated_at'])
            recording_started=True
            call_mobile(resource,'mobile_start_screen_recording',{'device':device,'output':str(Path(directory)/f'{key}.mp4'),'timeLimit':180})
        except Exception as exc:
            updates={'status':'error','error':'启动录屏失败，请检查 Mobile MCP 和设备连接'}
            if not recording_started:
                updates['device_lock']=None
            AppVideoCapture.objects.filter(pk=capture.pk).update(**updates)
            # Retain the device lease: a transport timeout may occur after the device starts recording.
            message='启动录屏失败，请在列表中停止该录屏后重试' if recording_started else '设备操作会话未能启动，请先结束其他设备会话并检查连接后重试'
            raise ValidationError(message) from exc
        capture.status='recording';capture.save(update_fields=['status','updated_at'])
        audit(request.user,project,'app.video_capture_start',capture.pk)
        return Response(data(capture),status=201)

    @action(detail=True,methods=['post'])
    def stop(self,request,pk=None):
        capture=self.owned(request,pk)
        if capture.status in ('recorded','submitted'):
            return Response(data(capture))
        if not AppVideoCapture.objects.filter(pk=capture.pk,status__in=['recording','error']).update(status='stopping'):
            raise ValidationError('录屏正在启动或停止，请稍后重试')
        path=Path(settings.DATA_DIR)/'.mobile-recordings'/f'{capture.recording_key}.mp4'
        artifact=None
        stopped=not bool(capture.device_lock)
        try:
            if not stopped:
                from .executors import mcp_request
                from .mobile_tools import response_text
                response=mcp_request(capture.resource,'tools/call',{'name':'mobile_stop_screen_recording','arguments':{'device':capture.device_id}})
                text=response_text(response)
                no_active='no active recording found' in text.lower()
                if (response.get('isError') or text.startswith('Error:')) and not no_active:
                    raise MobileRecordingError('停止录屏失败，请检查 Mobile MCP')
                stopped=True
            wait_for_recording_file(path)
            if path.stat().st_size > 100*1024*1024:
                raise ValueError('录屏文件超过 100 MB，请检查宿主机共享目录')
            with path.open('rb') as file:
                if b'ftyp' not in file.read(16):
                    raise ValueError('录屏文件未完成或不是有效 MP4，请重试停止录屏')
                file.seek(0)
                artifact=Artifact(project=capture.project,name=f'App录屏_{capture.recording_key}.mp4',category='video')
                artifact.file.save(artifact.name,File(file),save=False)
            with transaction.atomic():
                artifact.save()
                capture.status='recorded';capture.device_lock=None;capture.error='';capture.artifact=artifact
                capture.save(update_fields=['status','device_lock','error','artifact','updated_at'])
            try:
                path.unlink(missing_ok=True)
            except OSError:
                pass
        except Exception as exc:
            if artifact and artifact.file:
                artifact.file.delete(save=False)
            detail = str(exc) if isinstance(exc, ValueError) and str(exc).startswith('录屏文件') else '停止或保存录屏失败，请检查 Mobile MCP 和共享目录后重试'
            updates={'status':'error','error':detail}
            if stopped:
                updates['device_lock']=None
            AppVideoCapture.objects.filter(pk=capture.pk).update(**updates)
            raise ValidationError(detail) from exc
        audit(request.user,capture.project,'app.video_capture_stop',capture.pk)
        return Response(data(capture))

    @action(detail=True,methods=['post'])
    def generate(self,request,pk=None):
        capture=self.owned(request,pk)
        if capture.job_id:
            return Response(data(capture))
        if capture.status!='recorded' or not capture.artifact_id:
            raise ValidationError('请先停止录屏并确认视频已保存')
        try:
            model=recording_model(capture.project_id,request.data.get('model_id'))
        except ValueError as exc:
            raise ValidationError(str(exc)) from exc
        with transaction.atomic():
            if not AppVideoCapture.objects.filter(pk=capture.pk,status='recorded',job__isnull=True).update(status='submitting'):
                raise ValidationError('此录屏已在提交，请刷新后查看任务')
            job=Job.objects.create(project=capture.project,kind='app_video',name='App 录屏识别',mode='live',created_by=request.user,
                payload={'model_id':model.pk,'resource_id':capture.resource_id,'device_id':capture.device_id,
                         'package_name':capture.package_name,'artifact_id':capture.artifact_id})
            Artifact.objects.filter(pk=capture.artifact_id).update(job=job)
            capture.status='submitted';capture.job=job;capture.save(update_fields=['status','job','updated_at'])
        audit(request.user,capture.project,'app.video_capture_generate',job.pk)
        return Response(data(capture),status=202)
