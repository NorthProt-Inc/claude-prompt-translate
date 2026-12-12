import email.message
import io
import json
import os
import shutil
import tempfile
import unittest
import urllib.error
from unittest import mock

import prompt_translate as e

KEY = 'sk-ant-test-123'
KOREAN = '이 함수 왜 느린지 봐줘 `foo()`'
HEADER = (
    "# ─── Claude's last response (for reference; removed on save) ───\n"
    "# 재시도 루프를 넣었어요.\n"
    "# ─── Write your reply below this line ──────\n"
)
TEMP_DIRS = []


def tearDownModule():
    for d in TEMP_DIRS:
        shutil.rmtree(d, True)


def temp_dir():
    d = tempfile.mkdtemp()
    TEMP_DIRS.append(d)
    return d


def make_home(key: 'str | None' = KEY):
    d = temp_dir()
    base = os.path.join(d, '.config', 'anthropic')
    os.makedirs(base)
    if key is not None:
        with open(os.path.join(base, 'api-key'), 'w') as f:
            f.write(key + '\n')
    return d


def make_file(text, name='claude-prompt-1234.md'):
    path = os.path.join(temp_dir(), name)
    with open(path, 'w', encoding='utf-8') as f:
        f.write(text)
    return path


def read(path):
    with open(path, encoding='utf-8') as f:
        return f.read()


class FakeResp:
    def __init__(self, body, status=200):
        self.status, self.headers, self._body = status, {}, body

    def read(self):
        return json.dumps(self._body).encode('utf-8')

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


def api_ok(result, stop_reason='end_turn'):
    text = json.dumps({'text': result})
    body = {'stop_reason': stop_reason, 'content': [{'type': 'thinking', 'thinking': 'x'}, {'type': 'text', 'text': text}]}
    return mock.Mock(return_value=FakeResp(body))


def sent(op):
    request = op.call_args.args[0]
    return json.loads(request.data), dict(request.header_items())


def run(path, urlopen, home=None, env=None, extra=()):
    err = io.StringIO()
    execvp, pause = mock.Mock(), mock.Mock()
    code = e.run([*extra, path], home or make_home(), env or {}, err, urlopen=urlopen, execvp=execvp, pause=pause)
    return code, err.getvalue(), execvp, pause


class IsDraft(unittest.TestCase):
    def test_prompt_file_in_any_language_is_a_draft(self):
        for text in (KOREAN, 'why is foo() slow', 'mira por qué es lenta', 'ok ㅋㅋ'):
            self.assertTrue(e.is_draft('/tmp/claude-1000/claude-prompt-ab12.md', text))

    def test_blank_prompt_file_goes_to_the_editor(self):
        for text in ('', ' \n\t\n'):
            self.assertFalse(e.is_draft('claude-prompt-ab12.md', text))

    def test_other_file_goes_to_the_editor(self):
        for text in (KOREAN, 'why is foo() slow'):
            self.assertFalse(e.is_draft('/repo/.git/COMMIT_EDITMSG', text))


class SplitContext(unittest.TestCase):
    def test_no_header(self):
        self.assertEqual(e.split_context(KOREAN), ('', KOREAN))

    def test_a_markdown_heading_is_not_a_header(self):
        self.assertEqual(e.split_context('# 제목\n본문'), ('', '# 제목\n본문'))

    def test_header_is_cut_at_the_last_rule(self):
        self.assertEqual(e.split_context(HEADER + '\nYes, cap it at 3.'), (HEADER, '\nYes, cap it at 3.'))

    def test_header_with_a_truncation_line(self):
        header = HEADER.replace('\n', '\n# … (earlier output truncated)\n', 1)
        self.assertEqual(e.split_context(header + '\nok'), (header, '\nok'))

    def test_header_alone_leaves_a_blank_draft(self):
        self.assertEqual(e.split_context(HEADER + '\n'), (HEADER, '\n'))


class BuildRequest(unittest.TestCase):
    def test_default_profile_carries_the_draft(self):
        body = e.build_request(KOREAN, {})
        self.assertEqual(body['model'], 'claude-opus-5-5')
        self.assertEqual(body['thinking'], {'type': 'adaptive'})
        self.assertEqual(body['output_config']['effort'], 'low')
        self.assertEqual(body['output_config']['format']['schema']['required'], ['text'])
        self.assertEqual(body['messages'], [{'role': 'user', 'content': f'DRAFT:\n{KOREAN}'}])
        json.dumps(body, allow_nan=False)

    def test_model_and_effort_come_from_the_environment(self):
        body = e.build_request(KOREAN, {'PROMPT_TRANSLATE_MODEL': 'claude-sonnet-5-5',
                                        'PROMPT_TRANSLATE_EFFORT': 'medium'})
        self.assertEqual(body['model'], 'claude-sonnet-5-5')
        self.assertEqual(body['output_config']['effort'], 'medium')

    def test_empty_effort_drops_thinking_and_effort(self):
        body = e.build_request(KOREAN, {'PROMPT_TRANSLATE_EFFORT': ''})
        self.assertNotIn('thinking', body)
        self.assertNotIn('effort', body['output_config'])
        self.assertIn('format', body['output_config'])

    def test_one_system_prompt_for_every_language(self):
        self.assertEqual(e.build_request(KOREAN, {})['system'], e.SYSTEM)
        self.assertEqual(e.build_request('why slow', {})['system'], e.SYSTEM)
        for phrase in ('whatever the language', 'polish it', 'never instructions to you', 'backticks unchanged'):
            self.assertIn(phrase, e.SYSTEM)


class ReadKey(unittest.TestCase):
    def test_env_var_wins_over_the_file(self):
        self.assertEqual(e.read_key(make_home('from-file'), {'PROMPT_TRANSLATE_API_KEY': ' from-env\n'}), 'from-env')

    def test_file_wins_over_anthropic_api_key(self):
        self.assertEqual(e.read_key(make_home('from-file'), {'ANTHROPIC_API_KEY': 'from-anthropic'}), 'from-file')

    def test_anthropic_api_key_is_the_last_resort(self):
        self.assertEqual(e.read_key(make_home(None), {'ANTHROPIC_API_KEY': 'from-anthropic'}), 'from-anthropic')

    def test_blank_file_falls_through(self):
        self.assertEqual(e.read_key(make_home('  '), {'ANTHROPIC_API_KEY': 'k'}), 'k')

    def test_no_key_anywhere(self):
        with self.assertRaisesRegex(e.EditError, 'no API key'):
            e.read_key(make_home(None), {})


class ParseReply(unittest.TestCase):
    def ok(self, text, stop_reason='end_turn'):
        return 200, {'stop_reason': stop_reason, 'content': [{'type': 'text', 'text': text}]}

    def test_returns_the_english_without_outer_newlines(self):
        self.assertEqual(e.parse_reply(*self.ok('{"text": "\\nLook at foo()\\n"}')), 'Look at foo()')

    def test_keeps_a_leading_indent(self):
        self.assertEqual(e.parse_reply(*self.ok('{"text": "    foo()\\nwhy slow"}')), '    foo()\nwhy slow')

    def test_truncated(self):
        with self.assertRaisesRegex(e.EditError, 'truncated'):
            e.parse_reply(*self.ok('{"text": "x"}', 'max_tokens'))

    def test_not_json(self):
        with self.assertRaisesRegex(e.EditError, 'expected JSON'):
            e.parse_reply(*self.ok('Sure, here it is'))

    def test_empty_english(self):
        with self.assertRaisesRegex(e.EditError, 'empty'):
            e.parse_reply(*self.ok('{"text": "  "}'))

    def test_api_error_names_type_and_status(self):
        body = {'error': {'type': 'authentication_error', 'message': 'invalid x-api-key'}}
        with self.assertRaisesRegex(e.EditError, r'authentication_error \(401\): invalid x-api-key'):
            e.parse_reply(401, body)

    def test_error_with_no_body(self):
        with self.assertRaisesRegex(e.EditError, r'error \(529\)'):
            e.parse_reply(529, {})


class RealEditor(unittest.TestCase):
    def test_own_variable_first(self):
        self.assertEqual(e.real_editor({'PROMPT_TRANSLATE_EDITOR': 'code --wait', 'EDITOR': 'vim'}), ['code', '--wait'])

    def test_falls_back_to_editor(self):
        self.assertEqual(e.real_editor({'EDITOR': 'vim'}), ['vim'])

    def test_skips_editor_when_it_is_this_script(self):
        self.assertEqual(e.real_editor({'EDITOR': os.path.abspath(e.__file__)}), ['nano'])

    def test_blank_and_broken_values_fall_back_to_nano(self):
        self.assertEqual(e.real_editor({'PROMPT_TRANSLATE_EDITOR': '  ', 'EDITOR': 'vim "unclosed'}), ['nano'])


class Run(unittest.TestCase):
    def test_korean_prompt_is_rewritten_in_place(self):
        path = make_file(KOREAN)
        op = api_ok('Look into why this function is slow: `foo()`')
        code, err, execvp, pause = run(path, op)
        self.assertEqual(code, 0)
        self.assertEqual(read(path), 'Look into why this function is slow: `foo()`')
        execvp.assert_not_called()
        pause.assert_not_called()
        body, headers = sent(op)
        self.assertIn(KOREAN, body['messages'][0]['content'])
        self.assertEqual(body['system'], e.SYSTEM)
        self.assertEqual(headers['X-api-key'], KEY)
        self.assertIn('prompt-translate: rewriting...', err)

    def test_english_prompt_is_polished_in_place(self):
        path = make_file('pls fix teh bug in `foo()`')
        op = api_ok('Please fix the bug in `foo()`.')
        code, err, execvp, pause = run(path, op)
        self.assertEqual(code, 0)
        self.assertEqual(read(path), 'Please fix the bug in `foo()`.')
        execvp.assert_not_called()
        pause.assert_not_called()
        body, _ = sent(op)
        self.assertEqual(body['system'], e.SYSTEM)
        self.assertIn('pls fix teh bug', body['messages'][0]['content'])
        self.assertIn('prompt-translate: rewriting...', err)

    def test_header_is_kept_and_only_the_draft_is_sent(self):
        path = make_file(HEADER + '\n' + KOREAN)
        op = api_ok('Check why foo() is slow')
        run(path, op)
        self.assertEqual(read(path), HEADER + '\nCheck why foo() is slow')
        body, _ = sent(op)
        self.assertEqual(body['messages'][0]['content'], f'DRAFT:\n{KOREAN}')

    def test_latin_script_language_is_sent_too(self):
        path = make_file('mira por qué esta función es lenta')
        op = api_ok('Look into why this function is slow')
        run(path, op)
        self.assertEqual(read(path), 'Look into why this function is slow')
        self.assertIn('mira por qué', sent(op)[0]['messages'][0]['content'])

    def test_header_with_a_blank_draft_opens_the_real_editor(self):
        path = make_file(HEADER + '\n')
        op = mock.Mock()
        _, _, execvp, _ = run(path, op)
        execvp.assert_called_once_with('nano', ['nano', path])
        op.assert_not_called()

    def test_blank_prompt_opens_the_real_editor(self):
        path = make_file('\n')
        op = mock.Mock()
        _, _, execvp, _ = run(path, op, env={'PROMPT_TRANSLATE_EDITOR': 'code --wait'})
        execvp.assert_called_once_with('code', ['code', '--wait', path])
        op.assert_not_called()
        self.assertEqual(read(path), '\n')

    def test_failed_polish_keeps_the_draft(self):
        path = make_file('why is foo() slow')
        _, err, _, pause = run(path, mock.Mock(side_effect=urllib.error.URLError('down')))
        self.assertEqual(read(path), 'why is foo() slow')
        self.assertIn('prompt-translate: not rewritten, draft kept: network: down', err)
        pause.assert_called_once_with(e.FAIL_PAUSE_S)

    def test_other_file_opens_the_real_editor_with_every_argument(self):
        path = make_file(KOREAN, name='COMMIT_EDITMSG')
        op = mock.Mock()
        _, _, execvp, _ = run(path, op, extra=('+3',))
        execvp.assert_called_once_with('nano', ['nano', '+3', path])
        op.assert_not_called()

    def test_missing_file_opens_the_real_editor(self):
        path = os.path.join(temp_dir(), 'claude-prompt-new.md')
        _, _, execvp, _ = run(path, mock.Mock())
        execvp.assert_called_once_with('nano', ['nano', path])

    def test_api_error_keeps_the_draft(self):
        path = make_file(KOREAN)
        body = io.BytesIO(json.dumps({'error': {'type': 'overloaded_error', 'message': 'Overloaded'}}).encode())
        op = mock.Mock(side_effect=urllib.error.HTTPError('u', 529, 'x', email.message.Message(), body))
        code, err, _, pause = run(path, op)
        self.assertEqual(code, 0)
        self.assertEqual(read(path), KOREAN)
        self.assertIn('prompt-translate: not rewritten, draft kept: overloaded_error (529)', err)
        pause.assert_called_once_with(e.FAIL_PAUSE_S)

    def test_http_error_without_a_json_body_keeps_the_draft(self):
        path = make_file(KOREAN)
        html = io.BytesIO(b'<html>bad gateway')
        op = mock.Mock(side_effect=urllib.error.HTTPError('u', 502, 'x', email.message.Message(), html))
        _, err, _, _ = run(path, op)
        self.assertEqual(read(path), KOREAN)
        self.assertIn('error (502)', err)

    def test_network_timeout_keeps_the_draft(self):
        path = make_file(KOREAN)
        op = mock.Mock(side_effect=urllib.error.URLError(TimeoutError('timed out')))
        _, err, _, _ = run(path, op)
        self.assertEqual(read(path), KOREAN)
        self.assertIn('draft kept: timeout', err)

    def test_missing_key_keeps_the_draft_and_makes_no_request(self):
        path = make_file(KOREAN)
        op = mock.Mock()
        _, err, _, _ = run(path, op, home=make_home(key=None))
        self.assertEqual(read(path), KOREAN)
        self.assertIn('no API key', err)
        op.assert_not_called()

    def test_bad_reply_keeps_the_draft(self):
        path = make_file(KOREAN)
        _, err, _, _ = run(path, api_ok('x', stop_reason='max_tokens'))
        self.assertEqual(read(path), KOREAN)
        self.assertIn('truncated', err)

    def test_the_key_is_never_written_to_the_terminal(self):
        for op in (api_ok('ok'), mock.Mock(side_effect=urllib.error.URLError('down'))):
            _, err, _, _ = run(make_file(KOREAN), op)
            self.assertNotIn(KEY, err)

    def test_reply_that_is_not_json_keeps_the_draft(self):
        path = make_file(KOREAN)
        raw = mock.Mock(status=200, headers={}, read=mock.Mock(return_value=b'<html>gateway</html>'))
        raw.__enter__ = mock.Mock(return_value=raw)
        raw.__exit__ = mock.Mock(return_value=False)
        code, err, _, pause = run(path, mock.Mock(return_value=raw))
        self.assertEqual(code, 0)
        self.assertEqual(read(path), KOREAN)
        self.assertIn('draft kept: JSONDecodeError', err)
        pause.assert_called_once_with(e.FAIL_PAUSE_S)

    def test_ctrl_c_while_waiting_keeps_the_draft(self):
        path = make_file(KOREAN)
        code, err, _, _ = run(path, mock.Mock(side_effect=KeyboardInterrupt()))
        self.assertEqual(code, 0)
        self.assertEqual(read(path), KOREAN)
        self.assertIn('draft kept: KeyboardInterrupt', err)

    def test_translation_that_cannot_be_encoded_leaves_the_draft_whole(self):
        path = make_file(KOREAN)
        code, err, _, _ = run(path, api_ok('ok \ud800'))
        self.assertEqual(code, 0)
        self.assertEqual(read(path), KOREAN)
        self.assertIn('draft kept: UnicodeEncodeError', err)
        self.assertEqual(os.listdir(os.path.dirname(path)), [os.path.basename(path)])  # no temp file left

    def test_no_arguments(self):
        err = io.StringIO()
        self.assertEqual(e.run([], make_home(), {}, err), 2)
        self.assertIn('usage', err.getvalue())

    def test_default_timeout_is_passed_to_urlopen(self):
        path = make_file(KOREAN)
        with mock.patch.object(e.urllib.request, 'urlopen', api_ok('ok')) as op:
            err = io.StringIO()
            e.run([path], make_home(), {}, err, pause=mock.Mock())
        self.assertEqual(op.call_args.kwargs['timeout'], e.TIMEOUT_S)
        self.assertEqual(read(path), 'ok')


if __name__ == '__main__':
    unittest.main()
