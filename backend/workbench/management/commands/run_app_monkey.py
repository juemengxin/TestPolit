"""Run native Android Monkey on the host and publish a durable platform report."""
import queue
import re
import shutil
import subprocess
import tempfile
import threading
import time
import uuid
from pathlib import Path

from django.contrib.auth import get_user_model
from django.core.management.base import BaseCommand, CommandError
from django.db import transaction
from django.utils import timezone

from workbench.access import projects_for, require_write
from workbench.entities import EntitySerializer
from workbench.executors import save_artifact
from workbench.job_worker import create_execution_report
from workbench.models import Entity, Job, Resource
from workbench.security import audit, redact


def evaluate_monkey(output, returncode, requested):
    """Require completion evidence; zero exit status alone cannot establish a pass."""
    counts = re.findall(r'Events injected:\s*(\d+)', output)
    injected = int(counts[-1]) if counts else 0
    crashes = len(re.findall(r'^\s*//\s*CRASH:', output, re.MULTILINE))
    anrs = len(re.findall(r'^\s*(?://|\*\*)\s*(?:NOT RESPONDING|ANR)', output, re.MULTILINE))
    aborted = bool(re.search(r'Monkey aborted|No activities found|Error:|SecurityException', output, re.I))
    passed = returncode == 0 and injected == requested and 'Monkey finished' in output and not (crashes or anrs or aborted)
    return {'requested_events': requested, 'injected_events': injected, 'crashes': crashes,
            'anrs': anrs, 'exit_code': returncode, 'completed': 'Monkey finished' in output,
            'status': 'passed' if passed else 'failed'}


def diagnostic_text(text):
    """Drop credential-bearing lines before publishing device diagnostics."""
    return '\n'.join('[REDACTED credential-bearing line]' if re.search(
        r'(?:password|authorization|access_token|refresh_token|api[_-]?key)\s*[=:]', line, re.I
    ) else redact(line) for line in text.splitlines())


class Command(BaseCommand):
    help = 'Host-side ADB Monkey runner with permission checks, task history, evidence and report'

    def add_arguments(self, parser):
        parser.add_argument('--project', type=int, required=True)
        parser.add_argument('--username', required=True)
        parser.add_argument('--package', required=True)
        parser.add_argument('--device', required=True)
        parser.add_argument('--app-name', required=True)
        parser.add_argument('--events', type=int, default=1000)
        parser.add_argument('--throttle', type=int, default=100)
        parser.add_argument('--seed', type=int, default=20261027)

    def handle(self, *args, **options):
        package, device = options['package'], options['device']
        if not re.fullmatch(r'[A-Za-z][A-Za-z0-9_]*(?:\.[A-Za-z][A-Za-z0-9_]*)+', package):
            raise CommandError('Android 包名无效')
        if not re.fullmatch(r'[A-Za-z0-9_.:-]{1,100}', device):
            raise CommandError('设备 ID 无效')
        events, throttle, seed = options['events'], options['throttle'], options['seed']
        if not 1 <= events <= 10000 or not 50 <= throttle <= 1000 or not 0 <= seed <= 2147483647:
            raise CommandError('事件数 1–10000，间隔 50–1000 ms，种子 0–2147483647')
        adb = shutil.which('adb')
        if not adb:
            raise CommandError('宿主机未安装 ADB')
        user = get_user_model().objects.filter(username=options['username'], is_active=True).first()
        if not user:
            raise CommandError('执行用户不存在或已停用')
        project = projects_for(user).filter(pk=options['project']).first()
        if not project:
            raise CommandError('项目不存在或无权限')
        require_write(user, project)

        def adb_read(*arguments, timeout=15):
            return subprocess.run([adb, '-s', device, *arguments], capture_output=True, timeout=timeout, check=False)

        if adb_read('get-state').stdout.strip() != b'device':
            raise CommandError('设备不在线或未授权 USB 调试')
        installed = adb_read('shell', 'pm', 'path', package)
        if installed.returncode or not installed.stdout.startswith(b'package:'):
            raise CommandError('指定应用未安装')
        if adb_read('shell', 'pidof', 'com.android.commands.monkey').stdout.strip():
            raise CommandError('设备已有 Monkey 运行，请等待现有测试结束')
        package_info = adb_read('shell', 'dumpsys', 'package', package).stdout.decode('utf-8', 'replace')
        version = re.search(r'versionName=([^\s]+)', package_info)
        resolved = adb_read('shell', 'cmd', 'package', 'resolve-activity', '--brief', '-a',
            'android.intent.action.MAIN', '-c', 'android.intent.category.LAUNCHER', package)
        component = next((line.strip() for line in resolved.stdout.decode('utf-8', 'replace').splitlines()
                          if re.fullmatch(re.escape(package) + r'/[A-Za-z0-9_.$]+', line.strip())), None)
        if not component:
            raise CommandError('无法解析被测应用的启动 Activity')
        device_profile = Entity.objects.filter(project=project, kind='ui_data',
            config__data_type='app_profile', config__app_profile__device_id=device).first()
        mcp_id = device_profile.config.get('app_profile', {}).get('mcp_resource_id') if device_profile else None
        if not Resource.objects.filter(project=project, pk=mcp_id, kind='mcp', enabled=True).exists():
            mcp_id = None
        config = {'data_type': 'app_profile', 'app_profile': {
            'app_name': options['app_name'], 'package_name': package, 'device_id': device, 'launch_activity': component,
            'mcp_resource_id': mcp_id}, 'variables': {}, 'monkey': {
            'executor': 'host-android-monkey', 'events': events, 'throttle_ms': throttle, 'seed': seed}}
        existing = Entity.objects.filter(project=project, kind='ui_data', config__data_type='app_profile',
                                         config__app_profile__package_name=package).first()
        if existing:
            profile = existing
            updated_config = {**profile.config, 'app_profile': {
                **profile.config.get('app_profile', {}), 'launch_activity': component}, 'monkey': config['monkey']}
            if updated_config != profile.config:
                request = type('CommandRequest', (), {'user': user})()
                serializer = EntitySerializer(profile, data={'config': updated_config, 'version': profile.version},
                    partial=True, context={'request': request})
                serializer.is_valid(raise_exception=True)
                profile = serializer.save()
                audit(user, project, 'app_profile.update', profile.pk)
        else:
            request = type('CommandRequest', (), {'user': user})()
            serializer = EntitySerializer(data={'project': project.pk, 'kind': 'ui_data',
                'name': options['app_name'] + ' App 执行配置', 'config': config}, context={'request': request})
            serializer.is_valid(raise_exception=True)
            with transaction.atomic():
                profile = serializer.save(created_by=user)
                audit(user, project, 'app_profile.create', profile.pk)

        now = timezone.now()
        job = Job.objects.create(project=project, kind='ui', mode='live', status='running', created_by=user,
            name=f'{options["app_name"]} · Monkey {events}事件', worker_id=uuid.uuid4().hex,
            heartbeat_at=now, history=[{'status': 'running', 'at': now.isoformat(), 'message': '宿主机 ADB 执行器已领取'}],
            payload={'executor': 'host-android-monkey', 'profile_id': profile.pk,
                'package_name': package, 'device_id': device, 'events': events, 'throttle_ms': throttle, 'seed': seed,
                'app_version': version.group(1) if version else '',
                'snapshots': [{'id': profile.pk, 'kind': 'ui_data', 'name': options['app_name'] + ' Monkey 稳定性测试',
                    'config': config, 'version': profile.version}]})
        self.stdout.write(f'PROFILE_ID={profile.pk} JOB_ID={job.pk}', ending='\n')
        self.stdout.flush()
        started = time.monotonic()
        steps, lines, process, remote_pid, reader = [], [], None, None, None
        cancelled, timed_out, infrastructure_error = False, False, ''
        since = adb_read('shell', 'date', '+%m-%d %H:%M:%S.000').stdout.decode().strip()

        def record(message, progress):
            job.logs.append({'stage': 'monkey', 'message': message, 'at': timezone.now().isoformat()})
            Job.objects.filter(pk=job.pk, status='running', worker_id=job.worker_id).update(
                logs=job.logs, progress=progress, heartbeat_at=timezone.now())

        def screenshot(directory, label):
            captured = adb_read('exec-out', 'screencap', '-p')
            if captured.returncode == 0 and captured.stdout.startswith(b'\x89PNG\r\n\x1a\n'):
                path = directory / (label + '.png')
                path.write_bytes(captured.stdout)
                artifact_id = save_artifact(job, path, 'screenshot')
                steps.append({'index': len(steps), 'action': label, 'status': 'passed', 'screenshot': artifact_id})

        def stop_remote():
            # The PID is emitted by our shell wrapper, then checked before stopping that process only.
            if remote_pid:
                try:
                    cmdline = adb_read('shell', 'cat', f'/proc/{remote_pid}/cmdline').stdout
                    if b'com.android.commands.monkey' in cmdline or b'/system/bin/monkey' in cmdline:
                        adb_read('shell', 'kill', '-TERM', remote_pid)
                except (OSError, subprocess.SubprocessError):
                    record('远程进程停止未确认，请检查测试设备上的 Monkey 进程', 95)
            if process and process.poll() is None:
                process.terminate()
                try:
                    process.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    process.kill()
                    process.wait(timeout=5)

        with tempfile.TemporaryDirectory(prefix='testpilot-monkey-') as temporary:
            directory = Path(temporary)
            try:
                launched = adb_read('shell', 'am', 'start', '-W', '-n', component)
                if launched.returncode or b'Error:' in launched.stdout or b'Error:' in launched.stderr:
                    raise OSError('测试 App 无法启动')
                screenshot(directory, 'monkey-before')
                command = ['monkey', '-p', package, '-s', str(seed), '--throttle', str(throttle),
                    '--pct-touch', '50', '--pct-motion', '30', '--pct-trackball', '0', '--pct-nav', '10',
                    '--pct-majornav', '5', '--pct-syskeys', '0', '--pct-appswitch', '5', '--pct-anyevent', '0',
                    '-v', str(events)]
                # Package and all numeric arguments were validated above; no arbitrary shell input is accepted.
                remote = ' '.join(command) + ' & monkey_pid=$!; echo TESTPILOT_MONKEY_PID=$monkey_pid; wait $monkey_pid'
                process = subprocess.Popen([adb, '-s', device, 'shell', remote], stdout=subprocess.PIPE,
                    stderr=subprocess.STDOUT, text=True, encoding='utf-8', errors='replace')
                output_queue = queue.Queue()

                def read_output():
                    for line in process.stdout:
                        output_queue.put(line)
                    output_queue.put(None)

                reader = threading.Thread(target=read_output, daemon=True)
                reader.start()
                record(f'真实 Monkey 开始：仅限 {package}，{events} 事件，间隔 {throttle} ms，种子 {seed}', 5)
                deadline = started + min(1800, events * throttle / 1000 + 120)
                last_update = 0
                while True:
                    if not Job.objects.filter(pk=job.pk, status='running', worker_id=job.worker_id).exists():
                        cancelled = True
                        break
                    if time.monotonic() > deadline:
                        timed_out = True
                        break
                    try:
                        line = output_queue.get(timeout=1)
                    except queue.Empty:
                        line = ''
                    if line is None:
                        break
                    match = re.search(r'TESTPILOT_MONKEY_PID=(\d+)', line)
                    if match:
                        remote_pid = match.group(1)
                    else:
                        lines.append(line)
                    if time.monotonic() - last_update >= 10:
                        elapsed = round(time.monotonic() - started)
                        record(f'Monkey 运行中 · {elapsed} 秒', min(90, 5 + int(elapsed / max(1, events * throttle / 1000) * 80)))
                        last_update = time.monotonic()
                if cancelled or timed_out:
                    stop_remote()
                else:
                    process.wait(timeout=10)
            except (OSError, subprocess.SubprocessError) as exc:
                infrastructure_error = type(exc).__name__ + '：ADB 执行异常'
                stop_remote()
            finally:
                if reader:
                    reader.join(timeout=5)
                if process and process.stdout:
                    process.stdout.close()

            output = ''.join(lines)
            outcome = evaluate_monkey(output, process.returncode if process else -1, events)
            if cancelled or timed_out or infrastructure_error:
                outcome['status'] = 'failed'
            outcome.update({'timed_out': timed_out, 'cancelled': cancelled})
            duration = round((time.monotonic() - started) * 1000)
            detail = infrastructure_error or ('用户取消测试' if cancelled else '运行超时' if timed_out else
                f'实际注入 {outcome["injected_events"]}/{events} 事件；崩溃 {outcome["crashes"]}；ANR {outcome["anrs"]}')
            execution_step = {'index': len(steps), 'action': 'Android Monkey 随机事件', 'status': outcome['status'],
                'expected': f'完成 {events} 事件，无崩溃或 ANR', 'actual': detail, 'duration_ms': duration}
            steps.append(execution_step)
            try:
                screenshot(directory, 'monkey-after')
            except (OSError, subprocess.SubprocessError):
                record('测试后截图采集失败，请检查设备连接', 95)
            diagnostic = directory / 'monkey.log'
            diagnostic.write_text(diagnostic_text(output), encoding='utf-8')
            save_artifact(job, diagnostic, 'log')
            if re.fullmatch(r'\d{2}-\d{2} \d{2}:\d{2}:\d{2}\.000', since):
                try:
                    crash_log = adb_read('logcat', '-b', 'crash', '-d', '-v', 'threadtime', '-T', since)
                    blocks = re.split(r'(?=--------- beginning of|\d{2}-\d{2} .*FATAL EXCEPTION)', crash_log.stdout.decode('utf-8', 'replace'))
                    scoped = '\n'.join(block for block in blocks if package in block)
                    if scoped:
                        diagnostic = directory / 'app-crash.log'
                        diagnostic.write_text(diagnostic_text(scoped), encoding='utf-8')
                        save_artifact(job, diagnostic, 'log')
                        outcome['status'] = 'failed'
                        detail += '；发现本次测试期间的应用崩溃日志'
                        execution_step.update(status='failed', actual=detail)
                except (OSError, subprocess.SubprocessError):
                    record('崩溃缓冲区未能采集，请结合 Monkey 日志判断', 95)
            job.result = {'executor': 'host-android-monkey', 'mode': 'live', 'monkey': outcome,
                'cases': [{'id': profile.pk, 'name': options['app_name'] + ' Monkey 稳定性测试',
                    'status': outcome['status'], 'package_name': package, 'device_id': device,
                    'detail': detail, 'duration_ms': duration, 'steps': steps}],
                'summary': {'total': 1, 'passed': int(outcome['status'] == 'passed'),
                            'failed': int(outcome['status'] == 'failed'), 'skipped': 0}}
            finished = timezone.now()
            if cancelled:
                Job.objects.filter(pk=job.pk).update(result=job.result, logs=job.logs, finished_at=finished)
            else:
                record(detail, 100)
                job.history.append({'status': 'completed', 'at': finished.isoformat(), 'message': detail})
                with transaction.atomic():
                    current = Job.objects.select_for_update().get(pk=job.pk)
                    if current.status != 'running' or current.worker_id != job.worker_id:
                        self.stdout.write(f'JOB_ID={job.pk} STATUS={current.status}')
                        return
                    report = create_execution_report(job, finished)
                    job.result['run_report_id'] = report.pk
                    Job.objects.filter(pk=job.pk, worker_id=job.worker_id).update(status='completed', progress=100,
                        result=job.result, logs=job.logs, history=job.history, finished_at=finished, heartbeat_at=finished)
                    audit(user, project, 'monkey.completed', job.pk)
                self.stdout.write(f'REPORT_ID={report.pk} STATUS={outcome["status"]} {detail}')
