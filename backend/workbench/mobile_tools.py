"""Narrow Mobile MCP adapter shared by recording and remote screenshot capture."""
import base64
import json
import re



class MobileRecordingError(ValueError):
    """An actionable message safe to display without remote response contents."""


def call_mobile(resource, name, arguments, *, images=False):
    """Some MCP versions report actionable failures as text without isError."""
    from .executors import mcp_request
    response = mcp_request(resource, 'tools/call', {'name': name, 'arguments': arguments}, include_images=images)
    text = '\n'.join(part.get('text', '') for part in response.get('content', []) if part.get('type') == 'text')
    if response.get('isError') or 'Please fix the issue and try again' in text or text.startswith('Error:'):
        raise MobileRecordingError('设备操作失败，请检查手机是否解锁、USB 授权和 Mobile MCP 服务；刷新画面确认实际状态')
    return response


def response_text(response):
    return '\n'.join(part.get('text', '') for part in response.get('content', []) if part.get('type') == 'text')


def screen_structure_error(response):
    """Translate MCP screen-read failures without exposing arbitrary remote output."""
    message = response_text(response).casefold()
    if re.search(r'device\s+["\']?[^"\']+["\']?\s+not found', message):
        return MobileRecordingError('Android 测试设备已从 Mobile MCP 断开，请检查设备在线状态和 USB 调试授权后重试')
    if 'unauthorized' in message or 'not authorized' in message:
        return MobileRecordingError('Android 测试设备尚未授权 USB 调试，请在设备上确认授权后重试')
    return MobileRecordingError('Mobile MCP 当前无法读取页面元素，请检查服务连接、设备解锁和 USB 调试授权')


def parse_screen_elements(source):
    """Parse Mobile MCP text or JSON elements into safe locators and hit-test bounds."""
    raw = source.strip()
    marker = 'Found these elements on screen:'
    if marker in raw:
        raw = raw.split(marker, 1)[1].strip()

    records = None
    try:
        records = json.loads(raw)
    except (json.JSONDecodeError, TypeError):
        start = min((index for index in (raw.find('['), raw.find('{')) if index >= 0), default=-1)
        if start >= 0:
            try:
                records, _ = json.JSONDecoder().raw_decode(raw[start:])
            except json.JSONDecodeError:
                records = None
    if isinstance(records, dict):
        records = records.get('elements', records.get('items', []))

    parsed = []
    if isinstance(records, list):
        for record in records:
            if not isinstance(record, dict):
                continue
            coords = record.get('coordinates', record.get('rect', {}))
            if not isinstance(coords, dict):
                coords = {}
            item = {
                'ref': record.get('ref', ''),
                'text': record.get('text') or record.get('value') or '',
                'resource_id': record.get('identifier') or record.get('id') or '',
                'content_desc': record.get('label') or record.get('name') or record.get('content_desc') or '',
                'class_name': record.get('type') or record.get('class') or '',
                'checked': record.get('checked'),
                'x': coords.get('x'), 'y': coords.get('y'),
                'width': coords.get('width'), 'height': coords.get('height'),
            }
            parsed.append(item)
    else:
        for line in source.splitlines():
            ref = re.search(r'(?<![A-Za-z0-9_])(@e[0-9]+)(?=\s|$)', line)
            if not ref:
                continue
            fields = {key.lower().replace('_', '-'): value for key, value in
                      re.findall(r'([A-Za-z][A-Za-z0-9_-]*)="((?:\\.|[^"])*)"', line)}
            positional_type = re.match(r'\s*@e\d+\s+([A-Za-z_$][\w.$]*)\s+(?=[A-Za-z][A-Za-z0-9_-]*=)', line)
            position = re.search(r'\bat=(-?\d+),(-?\d+)\b', line)
            size = re.search(r'\bsize=(\d+)x(\d+)\b', line)
            parsed.append({
                'ref': ref.group(1), 'text': fields.get('text', fields.get('value', '')),
                'resource_id': fields.get('id', fields.get('resource-id', '')),
                'content_desc': fields.get('label', fields.get('content-desc', fields.get('name', ''))),
                'class_name': fields.get('class', positional_type.group(1) if positional_type else ''),
                'checked': (fields.get('checked', '').lower() == 'true' or
                            bool(re.search(r'\s(?:\[checked\]|checked)(?:\s|$)', line))),
                'x': int(position.group(1)) if position else None,
                'y': int(position.group(2)) if position else None,
                'width': int(size.group(1)) if size else None,
                'height': int(size.group(2)) if size else None,
            })

    elements = []
    for item in parsed:
        if not isinstance(item['ref'], str) or not re.fullmatch(r'@e\d+', item['ref']):
            continue
        if 'password' in (str(item['class_name']) + ' ' + str(item['resource_id'])).lower():
            item['text'] = ''
        item['locator'] = {key: item[key] for key in ('resource_id', 'content_desc', 'text')
                           if isinstance(item[key], str) and item[key].strip()}
        if item['locator']:
            elements.append(item)
    return elements


def resolve_screen_point(source, x, y):
    """Resolve a screen tap to the smallest labeled accessibility element at that point."""
    matches = []
    for item in parse_screen_elements(source):
        bounds = (item.get('x'), item.get('y'), item.get('width'), item.get('height'))
        if any(type(value) not in (int, float) for value in bounds):
            continue
        left, top, width, height = bounds
        if width <= 0 or height <= 0 or not (left <= x <= left + width and top <= y <= top + height):
            continue
        matches.append((width * height, item))
    if not matches:
        raise MobileRecordingError('点击位置未匹配到可识别的页面文字或元素，请点击控件文字区域后重试')
    matches.sort(key=lambda match: match[0])
    return matches[0][1]


def resolve_screen_element(source, locator):
    """Resolve a recorded accessibility locator against the latest UI tree, rejecting ambiguity."""
    locator = {key: value for key, value in locator.items() if isinstance(value, str) and value.strip()}
    if not locator:
        raise MobileRecordingError('页面元素定位字段为空，请填写资源 ID、无障碍描述或文本')
    def matches(item, key, value):
        actual = item.get(key, '')
        if key == 'text':
            return value.casefold() in actual.casefold()
        if key == 'resource_id' and not (':' in value or '/' in value):
            return value.casefold() in actual.casefold()
        return actual == value

    elements = parse_screen_elements(source)
    candidates = [item for item in elements
                  if all(matches(item, key, value) for key, value in locator.items())]
    input_kind = None
    if set(locator) == {'text'}:
        input_kind = _semantic_input_kind(locator['text'])
    elif set(locator) == {'resource_id'} and not any(token in locator['resource_id'] for token in (':', '/')):
        input_kind = _semantic_input_kind(locator['resource_id'])
    if input_kind:
        input_candidates = [item for item in elements
                            if _is_editable_input(item) and _input_resource_matches(item, input_kind)]
        if input_candidates:
            candidates = input_candidates
    if not candidates:
        raise MobileRecordingError('当前页面未找到目标元素；请确认前一步已完成页面跳转，或刷新元素列表后更新定位字段')
    if len(candidates) > 1:
        raise MobileRecordingError('当前页面无法唯一匹配所选元素字段，请刷新元素列表并选择唯一的资源 ID、无障碍描述或文本')
    return candidates[0]['ref']


def _semantic_input_kind(label):
    """Infer common input types when Android omits EditText placeholder text."""
    if re.search(r'手机号|手机号码|电话|phone|mobile|telephone|tel', label, re.I):
        return 'phone'
    if re.search(r'密码|password|passwd|pwd', label, re.I):
        return 'password'
    if re.search(r'验证码|短信码|verification.?code|sms.?code', label, re.I):
        return 'code'
    return ''


def _is_editable_input(item):
    """Recognize text inputs from accessibility class names or conventional resource IDs."""
    class_name = str(item.get('class_name') or '')
    resource_id = str(item.get('resource_id') or '')
    return bool(
        re.search(r'edittext|textinput|textfield', class_name, re.I)
        or re.search(r'(?:^|[/_:])(?:et|edittext|text.?input|textfield|input)(?:[_:/]|$)', resource_id, re.I)
    )


def _input_resource_matches(item, input_kind):
    """Match a semantic input type against its Android resource ID."""
    resource_id = str(item.get('resource_id') or '')
    patterns = {
        'phone': r'phone|mobile|telephone|tel|手机号|手机号码',
        'password': r'password|passwd|pwd|密码',
        'code': r'verification.?code|sms.?code|captcha|验证码|短信码',
    }
    return bool(re.search(patterns[input_kind], resource_id, re.I))


def connected_devices(resource):
    """Only advertise the Android devices supported by the current case executor."""
    response = call_mobile(resource, 'mobile_list_available_devices', {})
    try:
        value = json.loads(response_text(response))
        devices = value['devices'] if isinstance(value, dict) else value
        return [{'id': str(d['id']), 'name': str(d.get('name', d['id']))[:150], 'platform': 'android'}
                for d in devices if d.get('platform') == 'android' and d.get('state', 'online') == 'online']
    except (ValueError, KeyError, TypeError) as exc:
        raise MobileRecordingError('Mobile MCP 未返回可识别的设备列表，请检查服务版本') from exc


def capture_screen(resource, device):
    """Transport the screenshot bytes; host-side paths are inaccessible in Docker."""
    response = call_mobile(resource, 'mobile_take_screenshot', {'device': device, 'maxSize': 1200}, images=True)
    for part in response.get('content', []):
        if part.get('type') != 'image' or part.get('mimeType') not in ('image/png', 'image/jpeg'):
            continue
        try:
            data = base64.b64decode(part['data'], validate=True)
        except (ValueError, KeyError) as exc:
            raise MobileRecordingError('设备截图数据不完整，请刷新画面') from exc
        if part['mimeType'] == 'image/png' and data.startswith(b'\x89PNG\r\n\x1a\n'):
            return data, 'png'
        if part['mimeType'] == 'image/jpeg' and data.startswith(b'\xff\xd8') and data.endswith(b'\xff\xd9'):
            return data, 'jpg'
    raise MobileRecordingError('Mobile MCP 未返回有效截图，请检查设备连接')


def capture_android_snapshot(resource, device):
    """Capture Android accessibility content and its screenshot for one SNAP request."""
    structure = response_text(call_mobile(
        resource, 'mobile_list_elements_on_screen', {'device': device, 'format': 'text'}))
    image, extension = capture_screen(resource, device)
    return {
        'content': structure,
        'image': image,
        'mime': 'image/png' if extension == 'png' else 'image/jpeg',
    }


def screen_size(resource, device):
    text = response_text(call_mobile(resource, 'mobile_get_screen_size', {'device': device}))
    match = re.search(r'(\d+)\s*x\s*(\d+)', text)
    if not match or not all(0 < int(v) <= 20000 for v in match.groups()):
        raise MobileRecordingError('无法获取设备屏幕尺寸，请刷新画面')
    return tuple(map(int, match.groups()))


def assert_app_text(observed, package, expected):
    """Match app content or an exact transient prompt exposed as an overlay."""
    lines = observed.splitlines()
    marker = f'id="{package}:id/action_bar_root"'
    app_start = next((index for index, line in enumerate(lines) if marker in line), None)
    app_match = app_start is not None and any(
        f'text="{expected}"' in line for line in lines[app_start + 1:])
    # Mobile MCP can expose Android toast/dialog text outside the app content root.
    # Require an exact text node match so unrelated system text cannot satisfy it.
    overlay_match = any(f'text="{expected}"' in line for line in lines)
    if not app_match and not overlay_match:
        raise MobileRecordingError('未在被测 App 页面找到预期文案')


def assert_screen_checked(observed, locator, expected):
    """Assert the checked state of one uniquely located Android control."""
    element_ref = resolve_screen_element(observed, locator)
    element = next(item for item in parse_screen_elements(observed) if item['ref'] == element_ref)
    if element.get('checked') is not expected:
        state = '已勾选' if expected else '未勾选'
        raise MobileRecordingError(f'控件未处于预期状态：{state}')


def assert_foreground_app(observed, expected):
    """Assert the Android package currently in the foreground."""
    match = re.search(r'^Foreground app:\s*([^\s(]+)', observed.strip())
    if not match or match.group(1) != expected:
        raise MobileRecordingError('设备前台应用与预期不符')
