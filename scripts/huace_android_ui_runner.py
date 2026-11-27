"""Run validated Android UI steps with the host-installed Huace Android CLI."""

import os
import re
import shutil
import signal
import subprocess
import threading
import time
import uuid
from pathlib import Path


PACKAGE_PATTERN = re.compile(r'[A-Za-z][A-Za-z0-9_]*(?:\.[A-Za-z][A-Za-z0-9_]*)+')
DEVICE_PATTERN = re.compile(r'[A-Za-z0-9_.:-]{1,100}')
SUPPORTED_ACTIONS = {
    'launch_app', 'tap', 'tap_field', 'tap_text', 'type_text', 'press_button',
    'swipe', 'wait_seconds', 'assert_text', 'screenshot',
}


def _cli_path():
    configured = os.getenv('HUACE_ANDROID_CLI_PATH')
    if configured and os.path.isabs(configured):
        return configured if os.path.isfile(configured) and os.access(configured, os.X_OK) else None
    if configured:
        return shutil.which(configured)
    project_cli = Path(__file__).resolve().parents[1] / '.venv' / 'bin' / 'huace-android-cli'
    if project_cli.is_file() and os.access(project_cli, os.X_OK):
        return str(project_cli)
    return shutil.which('huace-android-cli')


def _field_description(locator):
    if not isinstance(locator, dict):
        raise ValueError('页面字段定位信息缺失')
    value = locator.get('text') or locator.get('content_desc') or locator.get('resource_id')
    if not isinstance(value, str) or not value.strip():
        raise ValueError('页面字段定位信息缺失')
    return f'页面中的「{value.strip()}」输入框'


def _command_for_step(serial, package, step, last_input):
    prefix = ['--serial', serial]
    action = step.get('action')
    if action == 'launch_app':
        return prefix + ['launch', package], last_input, None
    if action == 'tap':
        if step.get('ref'):
            locator = step.get('locator')
            if locator:
                return prefix + ['click', _field_description(locator)], _field_description(locator), None
            raise ValueError('Huace CLI 无法执行旧版临时 ref 点击；请改用字段定位或可见文案步骤')
        return prefix + ['click-at', str(step['x']), str(step['y'])], last_input, None
    if action == 'tap_field':
        description = _field_description(step.get('locator'))
        return prefix + ['click', description], description, None
    if action == 'tap_text':
        value = step.get('value', '').strip()
        if not value:
            raise ValueError('按文案点击步骤缺少目标文字')
        return prefix + ['click', f'页面上显示「{value}」的按钮'], last_input, None
    if action == 'type_text':
        if not last_input:
            raise ValueError('文本输入步骤前需要配置字段定位步骤')
        value = step.get('value')
        if not isinstance(value, str) or not value:
            raise ValueError('文本输入步骤内容无效')
        return prefix + ['input', last_input, value], last_input, None
    if action == 'press_button':
        keys = {'BACK': 'back', 'HOME': 'home', 'ENTER': 'enter',
                'VOLUME_UP': 'volume_up', 'VOLUME_DOWN': 'volume_down'}
        key = keys.get(step.get('value'))
        if not key:
            raise ValueError('Huace CLI 不支持此设备按键')
        return prefix + ['keyevent', key], last_input, None
    if action == 'swipe':
        direction = step.get('value')
        if direction not in {'up', 'down', 'left', 'right'}:
            raise ValueError('滑动方向无效')
        return prefix + ['swipe', direction], last_input, None
    if action == 'assert_text':
        expected = step.get('value')
        if not isinstance(expected, str) or not expected.strip():
            raise ValueError('文本断言缺少预期文案')
        return prefix + ['get', '当前页面的文本和内容'], last_input, expected.strip()
    if action == 'screenshot':
        return None, last_input, None
    if action == 'wait_seconds':
        seconds = step.get('value')
        if type(seconds) is not int or not 0 <= seconds <= 600:
            raise ValueError('等待时长须为 0–600 秒')
        return None, last_input, None
    raise ValueError('Huace CLI 不支持此步骤类型')


class HuaceAndroidUiRunner:
    """Authenticated host-side executor; only fixed CLI subcommands are allowed."""

    def __init__(self, data_dir):
        self.artifact_root = Path(data_dir) / '.huace-ui-tests'
        self.artifact_root.mkdir(mode=0o700, parents=True, exist_ok=True)
        self._jobs = {}
        self._jobs_lock = threading.RLock()
        self._device_locks = {}

    @staticmethod
    def _validate(payload):
        if not isinstance(payload, dict):
            raise ValueError('Huace UI 测试请求格式无效')
        cases = payload.get('cases')
        model = payload.get('model')
        if not isinstance(cases, list) or not 1 <= len(cases) <= 30:
            raise ValueError('Huace CLI 单次最多执行 30 条 App 用例')
        if not isinstance(model, dict) or any(
                not isinstance(model.get(field), str) or not model[field].strip()
                for field in ('base_url', 'model_name')) or not isinstance(model.get('api_key'), str) or not model['api_key'].strip():
            raise ValueError('请在平台模型配置中选择已验证的视觉模型')
        if len(model['api_key']) > 8192 or len(model['base_url']) > 2000 or len(model['model_name']) > 200:
            raise ValueError('Huace CLI 模型配置长度无效')
        for case in cases:
            if not isinstance(case, dict) or type(case.get('id')) is not int:
                raise ValueError('Huace CLI 用例 ID 无效')
            config = case.get('config')
            if not isinstance(config, dict):
                raise ValueError('Huace CLI 用例配置无效')
            if not isinstance(config.get('package_name'), str) or not PACKAGE_PATTERN.fullmatch(config['package_name']):
                raise ValueError('Android 包名无效')
            if not isinstance(config.get('device_id'), str) or not DEVICE_PATTERN.fullmatch(config['device_id']):
                raise ValueError('Android 设备 ID 无效')
            steps = config.get('steps')
            if not isinstance(steps, list) or not 1 <= len(steps) <= 100:
                raise ValueError('Huace CLI 用例需包含 1–100 个步骤')
            if any(not isinstance(step, dict) or step.get('action') not in SUPPORTED_ACTIONS for step in steps):
                raise ValueError('用例包含 Huace CLI 不支持的步骤')
        return cases, model

    def start(self, payload):
        cases, model = self._validate(payload)
        executable = _cli_path()
        if not executable:
            raise RuntimeError('宿主机未安装 Huace Android CLI；请按 huace-android-cli 技能说明安装并配置 PATH')
        task_id = uuid.uuid4().hex
        state = {'id': task_id, 'status': 'queued', 'progress': 0, 'message': '等待 Huace CLI 执行',
                 'cases': [], 'error': ''}
        with self._jobs_lock:
            self._jobs[task_id] = state
        try:
            worker = threading.Thread(target=self._run, args=(task_id, cases, model, executable), daemon=True)
            worker.start()
        except RuntimeError:
            with self._jobs_lock:
                self._jobs.pop(task_id, None)
            raise RuntimeError('无法启动 Huace CLI 后台执行线程')
        return {'id': task_id, 'status': state['status']}

    def status(self, task_id):
        with self._jobs_lock:
            state = self._jobs.get(task_id)
            if not state:
                return None
            return {key: value for key, value in state.items() if key not in {'process', 'cancelled'}}

    def cancel(self, task_id):
        with self._jobs_lock:
            state = self._jobs.get(task_id)
            if not state:
                return False
            state['cancelled'] = True
            process = state.get('process')
        if process and process.poll() is None:
            try:
                os.killpg(process.pid, signal.SIGTERM)
            except OSError:
                process.terminate()
        return True

    def cleanup(self, task_id):
        if re.fullmatch(r'[a-f0-9]{32}', task_id):
            shutil.rmtree(self.artifact_root / task_id, ignore_errors=True)
        with self._jobs_lock:
            self._jobs.pop(task_id, None)

    def _update(self, task_id, **values):
        with self._jobs_lock:
            state = self._jobs.get(task_id)
            if state:
                state.update(values)

    def _cancelled(self, task_id):
        with self._jobs_lock:
            return bool(self._jobs.get(task_id, {}).get('cancelled'))

    def _run_command(self, task_id, executable, serial, command, environment):
        if self._cancelled(task_id):
            raise InterruptedError('用户取消测试')
        process = subprocess.Popen(
            [executable, *command], cwd=Path(__file__).resolve().parents[1], env=environment,
            stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
            text=True, encoding='utf-8', errors='replace', start_new_session=True,
        )
        with self._jobs_lock:
            state = self._jobs.get(task_id)
            if state:
                state['process'] = process
        try:
            output, _ = process.communicate(timeout=180)
        except subprocess.TimeoutExpired:
            try:
                os.killpg(process.pid, signal.SIGTERM)
            except OSError:
                process.terminate()
            try:
                process.communicate(timeout=3)
            except subprocess.TimeoutExpired:
                process.kill()
                process.communicate()
            raise TimeoutError('Huace CLI 单步执行超过 180 秒')
        finally:
            with self._jobs_lock:
                state = self._jobs.get(task_id)
                if state:
                    state['process'] = None
        if self._cancelled(task_id):
            raise InterruptedError('用户取消测试')
        if process.returncode:
            raise RuntimeError(f'Huace CLI 执行失败（退出码 {process.returncode}）')
        return output

    def _run(self, task_id, cases, model, executable):
        serials = {case['config']['device_id'] for case in cases}
        if len(serials) != 1:
            self._update(task_id, status='failed', error='Huace CLI 单次任务只能使用同一台设备')
            return
        serial = next(iter(serials))
        with self._jobs_lock:
            device_lock = self._device_locks.setdefault(serial, threading.Lock())
        if not device_lock.acquire(blocking=False):
            self._update(task_id, status='failed', error='该设备已有 Huace CLI 任务正在运行')
            return
        directory = self.artifact_root / task_id
        environment = {
            key: value for key, value in os.environ.items()
            if key in {'PATH', 'HOME', 'TMPDIR', 'ANDROID_ADB_PATH', 'ANDROID_DEFAULT_DEVICE'}
        }
        environment.update({
            'ANDROID_AI_API_KEY': model['api_key'],
            'ANDROID_AI_BASE_URL': model['base_url'],
            'ANDROID_AI_MODEL': model['model_name'],
        })
        total_steps = sum(len(case['config']['steps']) for case in cases)
        completed_steps = 0
        results = []
        try:
            directory.mkdir(mode=0o700, parents=True, exist_ok=True)
            self._update(task_id, status='running', message='Huace Android CLI 已开始执行')
            for case_index, case in enumerate(cases):
                config = case['config']
                steps = []
                last_input = None
                started_case = time.monotonic()
                for index, step in enumerate(config['steps']):
                    started = time.monotonic()
                    action = step['action']
                    output = ''
                    step_result = {'index': index, 'action': action, 'status': 'passed'}
                    try:
                        command, last_input, expected = _command_for_step(serial, config['package_name'], step, last_input)
                        if action == 'wait_seconds':
                            deadline = time.monotonic() + step['value']
                            while time.monotonic() < deadline:
                                if self._cancelled(task_id):
                                    raise InterruptedError('用户取消测试')
                                time.sleep(min(0.25, deadline - time.monotonic()))
                        elif action != 'screenshot' and command:
                            output = self._run_command(task_id, executable, serial, command, environment)
                        if expected and expected.casefold() not in output.casefold():
                            raise AssertionError('页面内容未包含预期文案')
                        screenshot_name = f'case-{case_index}-step-{index}.png'
                        self._run_command(task_id, executable, serial,
                                          ['--serial', serial, 'screenshot', str(directory / screenshot_name)], environment)
                        if expected:
                            step_result.update({'expected': expected, 'actual': '页面内容包含预期文案'})
                        step_result['screenshot'] = screenshot_name
                    except InterruptedError:
                        raise
                    except Exception as error:
                        step_result.update({'status': 'failed', 'error': str(error)[:250]})
                        screenshot_name = f'case-{case_index}-step-{index}-failed.png'
                        try:
                            self._run_command(task_id, executable, serial,
                                              ['--serial', serial, 'screenshot', str(directory / screenshot_name)], environment)
                            step_result['screenshot'] = screenshot_name
                        except Exception:
                            pass
                    step_result['duration_ms'] = round((time.monotonic() - started) * 1000)
                    steps.append(step_result)
                    completed_steps += 1
                    results.append({'id': case['id'], 'name': case.get('name', f'用例 #{case["id"]}'),
                                    'status': 'failed' if step_result['status'] == 'failed' else 'running',
                                    'steps': list(steps), 'duration_ms': round((time.monotonic() - started_case) * 1000)})
                    self._update(task_id, cases=list(results), progress=round(completed_steps / total_steps * 95),
                                 message=f'用例 {case_index + 1}/{len(cases)} · 步骤 {index + 1}/{len(config["steps"])}')
                    if step_result['status'] == 'failed':
                        break
                results[-1]['status'] = 'failed' if any(item['status'] == 'failed' for item in steps) else 'passed'
                results[-1]['duration_ms'] = round((time.monotonic() - started_case) * 1000)
                results[-1].update({'device_id': serial, 'package_name': config['package_name'],
                                   'verification_status': config.get('verification_status', 'unverified')})
                self._update(task_id, cases=list(results))
            summary = {'total': len(results), 'passed': sum(case['status'] == 'passed' for case in results),
                       'failed': sum(case['status'] == 'failed' for case in results), 'skipped': 0}
            self._update(task_id, status='completed', progress=100, cases=results, summary=summary,
                         message='Huace Android CLI 执行完成')
        except InterruptedError:
            self._update(task_id, status='cancelled', message='用户取消测试')
        except Exception:
            self._update(task_id, status='failed', error='Huace Android CLI 执行异常，请检查宿主机设备、ADB 和模型配置')
        finally:
            environment.pop('ANDROID_AI_API_KEY', None)
            device_lock.release()
