"""Completion evidence and redaction for native Android Monkey execution."""
from django.test import SimpleTestCase
from workbench.management.commands.run_app_monkey import diagnostic_text, evaluate_monkey


class MonkeyEvidenceTests(SimpleTestCase):
    def test_requires_full_count_finish_marker_and_success_exit(self):
        output = 'Events injected: 1000\n// Monkey finished\n'
        self.assertEqual(evaluate_monkey(output, 0, 1000)['status'], 'passed')
        for actual, exit_code in [('Events injected: 1000', 0), (output, 1),
                                   ('Events injected: 998\n// Monkey finished', 0)]:
            with self.subTest(actual=actual, exit_code=exit_code):
                self.assertEqual(evaluate_monkey(actual, exit_code, 1000)['status'], 'failed')

    def test_crash_anr_or_injection_denial_never_pass(self):
        for error in ['// CRASH: com.example.app', '// NOT RESPONDING: com.example.app',
                      'SecurityException: injecting events', '** Monkey aborted']:
            with self.subTest(error=error):
                result = evaluate_monkey(error + '\nEvents injected: 1000\n// Monkey finished', 0, 1000)
                self.assertEqual(result['status'], 'failed')
        self.assertEqual(evaluate_monkey('// CRASH: com.example.app', 1, 1000)['crashes'], 1)
        self.assertEqual(evaluate_monkey('// NOT RESPONDING: com.example.app', 1, 1000)['anrs'], 1)

    def test_diagnostics_remove_credentials_before_storage(self):
        result = diagnostic_text('Events injected: 5\npassword=private\nAuthorization: Bearer private\napi_key=private')
        self.assertNotIn('private', result)
        self.assertIn('Events injected: 5', result)
