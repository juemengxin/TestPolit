"""Authenticated client for host-side Huace Android CLI test execution."""

import httpx
from django.conf import settings


class HuaceAndroidControllerUnavailable(Exception):
    """Raised when the host runner is offline or rejects a test job."""


def huace_android_request(action, *, task_id=None, payload=None):
    if action not in {'submit', 'status', 'cancel', 'cleanup'}:
        raise ValueError('不支持的 Huace CLI 控制操作')
    token_path = settings.DATA_DIR / '.mobile-mcp-control-auth'
    try:
        token = token_path.read_text().strip()
        if not token:
            raise OSError('empty control token')
        headers = {'Authorization': f'Bearer {token}'}
        with httpx.Client(base_url='http://host.docker.internal:8934', timeout=15, trust_env=False) as client:
            if action == 'submit':
                response = client.post('/huace-ui-tests', json=payload, headers=headers)
            elif action == 'status':
                response = client.get(f'/huace-ui-tests/{task_id}', headers=headers)
            elif action == 'cancel':
                response = client.post(f'/huace-ui-tests/{task_id}/cancel', headers=headers)
            else:
                response = client.post(f'/huace-ui-tests/{task_id}/cleanup', headers=headers)
        if response.status_code >= 400:
            try:
                detail = response.json().get('detail', '宿主机 Huace CLI 执行器拒绝了请求')
            except ValueError:
                detail = '宿主机 Huace CLI 执行器返回无效响应'
            raise HuaceAndroidControllerUnavailable(detail)
        if response.status_code == 204:
            return {}
        result = response.json()
        if not isinstance(result, dict):
            raise HuaceAndroidControllerUnavailable('宿主机 Huace CLI 执行器返回无效响应')
        return result
    except HuaceAndroidControllerUnavailable:
        raise
    except (OSError, httpx.HTTPError, ValueError) as error:
        raise HuaceAndroidControllerUnavailable(
            '宿主机控制器未启动。请运行 python3 scripts/start_mobile_mcp.py 并保持运行。'
        ) from error
