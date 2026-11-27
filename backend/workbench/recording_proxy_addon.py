"""Restricted, credential-redacting mitmproxy addon used by the TestPilot recorder."""

import json
import os
import re
import threading
import time
from pathlib import Path
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

from mitmproxy import http


SENSITIVE_KEY = re.compile(r'(^key$|password|passwd|secret|token|authorization|cookie|api.?key|access.?key|credential|验证码|密码|密钥|令牌|手机号|phone|email)', re.I)
SENSITIVE_TEXT = re.compile(
    r"""(?i)(bearer\s+)[A-Za-z0-9._~+/-]+=*|(["']?(?:api[_-]?key|access[_-]?key|key|token|password|secret|authorization|auth|cookie|phone|email|手机号|邮箱|密码|验证码|密钥|令牌)["']?\s*[:=]\s*["']?)[^&"'\s,;}]+"""
)
BODY_LIMIT = 256 * 1024
FLOW_LIMIT = 2000
PHONE_VALUE = re.compile(r'(?<!\d)(?:\+?86[- ]?)?1[3-9]\d{9}(?!\d)')
EMAIL_VALUE = re.compile(r'(?i)\b[A-Z0-9._%+-]+@[A-Z0-9.-]+\.[A-Z]{2,}\b')
XML_SECRET_TAG = re.compile(
    r'(?is)(<(?:password|passwd|secret|token|authorization|cookie|api[_-]?key|access[_-]?key|'
    r'credential|phone|email|手机号|邮箱|密码|验证码|密钥|令牌)(?:\s[^>]*)?>).*?(</(?:password|passwd|secret|'
    r'token|authorization|cookie|api[_-]?key|access[_-]?key|credential|phone|email|手机号|邮箱|密码|验证码|密钥|令牌)\s*>)'
)
STATIC_SUFFIXES = ('.css', '.js', '.mjs', '.map', '.png', '.jpg', '.jpeg', '.gif', '.webp', '.ico', '.svg',
                   '.woff', '.woff2', '.ttf', '.mp3', '.mp4', '.webm', '.pdf', '.zip', '.gz')
API_CONTENT_TYPES = ('application/json', 'application/xml', 'text/xml', 'application/x-www-form-urlencoded',
                     'text/plain', 'text/javascript')


def _redact_value(value):
    if isinstance(value, dict):
        return {key: ('[REDACTED]' if SENSITIVE_KEY.search(str(key)) else _redact_value(item))
                for key, item in value.items()}
    if isinstance(value, list):
        return [_redact_value(item) for item in value]
    if isinstance(value, str):
        value = SENSITIVE_TEXT.sub(lambda match: (match.group(1) or '') + '[REDACTED]', value)
        value = XML_SECRET_TAG.sub(r'\1[REDACTED]\2', value)
        value = PHONE_VALUE.sub('[PHONE REDACTED]', value)
        return EMAIL_VALUE.sub('[EMAIL REDACTED]', value)[:BODY_LIMIT]
    return value


def _safe_url(url):
    try:
        parsed = urlsplit(url)
        hostname = parsed.hostname
        port = parsed.port
    except ValueError:
        return '[INVALID URL OMITTED]'
    if not hostname:
        return '[INVALID URL OMITTED]'
    query = [(key, '[REDACTED]' if SENSITIVE_KEY.search(key) else _redact_value(value))
             for key, value in parse_qsl(parsed.query, keep_blank_values=True)]
    host = f'[{hostname}]' if ':' in hostname else hostname
    authority = f'{host}:{port}' if port is not None else host
    return _redact_value(urlunsplit((parsed.scheme, authority, parsed.path, urlencode(query), '')))


def _safe_headers(headers):
    safe = {}
    for key, value in headers.items():
        name = str(key).lower()
        if SENSITIVE_KEY.search(name):
            safe[name] = '[REDACTED]'
        elif name in ('location', 'referer', 'referrer'):
            safe[name] = _safe_url(str(value))[:2000]
        else:
            safe[name] = SENSITIVE_TEXT.sub(r'\1[REDACTED]', str(value)[:2000])
    return safe


def _safe_body(content, content_type):
    if not content:
        return ''
    if len(content) > BODY_LIMIT:
        return f'[BODY OMITTED: {len(content)} bytes exceeds capture limit]'
    content_type = content_type.lower()
    if any(content_type.startswith(kind) for kind in ('image/', 'video/', 'audio/', 'font/', 'application/octet-stream', 'application/pdf')):
        return '[BINARY BODY OMITTED]'
    try:
        text = content.decode('utf-8')
    except UnicodeDecodeError:
        return '[BINARY BODY OMITTED]'
    try:
        decoded = json.loads(text)
    except (ValueError, TypeError):
        decoded = None
    if decoded is not None:
        return json.dumps(_redact_value(decoded), ensure_ascii=False)
    if 'x-www-form-urlencoded' in content_type:
        return urlencode([(key, '[REDACTED]' if SENSITIVE_KEY.search(key) else _redact_value(value))
                          for key, value in parse_qsl(text, keep_blank_values=True)])
    return _redact_value(text)


class TestPilotCaptureAddon:
    """Allow only explicitly configured authorities and persist redacted HTTP flows."""

    def __init__(self):
        self.output = Path(os.environ['TESTPILOT_CAPTURE_DIR'])
        self.output.mkdir(parents=True, exist_ok=True)
        self.allowed = {item.lower() for item in json.loads(os.environ['TESTPILOT_CAPTURE_AUTHORITIES'])}
        self.resource_filter = os.environ.get('TESTPILOT_CAPTURE_FILTER', 'api-only')
        self.flow_path = self.output / 'flows.jsonl'
        self.count_path = self.output / 'count.txt'
        self.count = 0
        self.lock = threading.Lock()

    def _authority(self, host, port, scheme='https'):
        host = str(host).lower().strip('[]')
        default_port = 80 if scheme == 'http' else 443
        return f'{host}:{port}' if int(port or default_port) != default_port else host

    def _allowed(self, host, port, scheme='https'):
        return self._authority(host, port, scheme) in self.allowed

    def http_connect(self, flow: http.HTTPFlow):
        if not self._allowed(flow.request.host, flow.request.port, 'https'):
            flow.response = http.Response.make(403, b'TestPilot recording target is not allowlisted.')
            flow.metadata['testpilot_skip'] = True

    def request(self, flow: http.HTTPFlow):
        if not self._allowed(flow.request.host, flow.request.port, flow.request.scheme):
            flow.response = http.Response.make(403, b'TestPilot recording target is not allowlisted.')
            flow.metadata['testpilot_skip'] = True
            return
        if self.resource_filter in ('static', 'api-only') and urlsplit(flow.request.pretty_url).path.lower().endswith(STATIC_SUFFIXES):
            flow.metadata['testpilot_skip'] = True

    def response(self, flow: http.HTTPFlow):
        if flow.metadata.get('testpilot_skip') or not self._should_capture(flow):
            return
        self._save(flow)

    def error(self, flow: http.HTTPFlow):
        if flow.metadata.get('testpilot_skip'):
            return
        self._save(flow, failed=True)

    def _should_capture(self, flow):
        if self.resource_filter != 'api-only':
            return True
        content_type = str(flow.response.headers.get('content-type', '')).lower() if flow.response else ''
        return any(value in content_type for value in API_CONTENT_TYPES) or bool(flow.request.headers.get('x-requested-with'))

    def _save(self, flow, failed=False):
        with self.lock:
            if self.count >= FLOW_LIMIT:
                return
            request = flow.request
            response = flow.response
            request_type = str(request.headers.get('content-type', ''))
            response_type = str(response.headers.get('content-type', '')) if response else ''
            record = {
                'request': {
                    'id': str(flow.id), 'method': request.method, 'url': _safe_url(request.pretty_url),
                    'headers': _safe_headers(request.headers),
                    'body': _safe_body(request.raw_content or b'', request_type), 'timestamp': time.time(),
                },
                'response': {
                    'status': 0 if failed or not response else response.status_code,
                    'headers': _safe_headers(response.headers) if response else {},
                    'body': '[REQUEST FAILED]' if failed else _safe_body(response.raw_content or b'', response_type),
                    'timestamp': time.time(),
                },
            }
            with self.flow_path.open('a', encoding='utf-8') as stream:
                stream.write(json.dumps(record, ensure_ascii=False, separators=(',', ':')) + '\n')
                stream.flush()
            self.count += 1
            self.count_path.write_text(str(self.count), encoding='ascii')


addons = [TestPilotCaptureAddon()]
