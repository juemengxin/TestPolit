"""Authenticated client for the host Mobile MCP supervisor."""
import httpx
from django.conf import settings


class MobileMcpControllerUnavailable(Exception):
    """Raised when the host control service is not running or cannot be reached."""


def request_mobile_mcp_controller(action):
    """Send only fixed status/start operations through the Docker host gateway."""
    if action not in {'status', 'start'}:
        raise ValueError('不支持的 Mobile MCP 控制操作')
    data_dir = settings.DATA_DIR
    token_path = data_dir / '.mobile-mcp-control-auth'
    try:
        token = token_path.read_text().strip()
        if not token:
            raise OSError('empty control token')
        with httpx.Client(base_url='http://host.docker.internal:8934', timeout=3, trust_env=False) as client:
            response = client.get('/status', headers={'Authorization': f'Bearer {token}'}) if action == 'status' else client.post('/start', headers={'Authorization': f'Bearer {token}'})
        if response.status_code >= 400:
            try:
                detail = response.json().get('detail', '宿主机 Mobile MCP 控制器拒绝了请求')
            except ValueError:
                detail = '宿主机 Mobile MCP 控制器返回无效响应'
            raise MobileMcpControllerUnavailable(detail)
        result = response.json()
        if not isinstance(result, dict) or not isinstance(result.get('running'), bool):
            raise MobileMcpControllerUnavailable('宿主机 Mobile MCP 控制器返回无效状态')
        return result
    except MobileMcpControllerUnavailable:
        raise
    except (OSError, httpx.HTTPError, ValueError) as error:
        raise MobileMcpControllerUnavailable(
            '宿主机控制器未启动。请在项目目录运行 python3 scripts/start_mobile_mcp.py，并保持终端进程运行'
        ) from error
