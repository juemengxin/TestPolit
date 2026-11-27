import unittest

from huace_android_ui_runner import HuaceAndroidUiRunner, _command_for_step


class HuaceAndroidUiRunnerTests(unittest.TestCase):
    def test_step_mapping_uses_supported_cli_commands(self):
        command, last_input, _ = _command_for_step(
            'device-1', 'com.example.app', {'action': 'tap_field', 'locator': {'text': '账号'}}, None
        )
        self.assertEqual(command, ['--serial', 'device-1', 'click', '页面中的「账号」输入框'])
        self.assertEqual(last_input, '页面中的「账号」输入框')
        command, _, _ = _command_for_step(
            'device-1', 'com.example.app', {'action': 'type_text', 'value': 'tester'}, last_input
        )
        self.assertEqual(command, ['--serial', 'device-1', 'input', '页面中的「账号」输入框', 'tester'])

    def test_runner_rejects_invalid_android_package_and_missing_model_key(self):
        case = {'id': 1, 'config': {
            'package_name': 'com.example.app', 'device_id': 'device-1',
            'steps': [{'action': 'launch_app'}],
        }}
        with self.assertRaisesRegex(ValueError, '模型配置'):
            HuaceAndroidUiRunner._validate({'cases': [case], 'model': {'base_url': 'https://model.test', 'model_name': 'vision'}})
        with self.assertRaisesRegex(ValueError, '包名'):
            HuaceAndroidUiRunner._validate({'cases': [{**case, 'config': {**case['config'], 'package_name': 'not a package'}}],
                                             'model': {'api_key': 'model-key', 'base_url': 'https://model.test', 'model_name': 'vision'}})


if __name__ == '__main__':
    unittest.main()
