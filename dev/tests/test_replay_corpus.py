"""Offline replay corpus (S38, S39).

Canonical synthetic model responses are replayed through the public
Controller/run_quality path with a scripted in-process model. No network,
Ollama or llama-server is involved. Real check commands are only tiny local
Python check scripts declared by the fixture itself; the C#-shaped fixtures
simulate compiler-style diagnostics with a Python script and do not compile C#.
"""

from __future__ import annotations

import copy
import json
import re
import socket
import sys
from collections import Counter
from pathlib import Path

import pytest

from local_coding_agent.controller import Controller
from local_coding_agent.quality import run_quality
from local_coding_agent.task import TaskEnvelope

REPLAY_SCENARIOS = [{'name': 'invented_api_repair',
  'description': 'A synthetic Python check script emits a compiler-style CS0117 diagnostic for an invented '
                 'property on Item; the repaired candidate uses only the declared property and passes. The '
                 'script does not compile C#.',
  'source': 'synthetic fixture',
  'tags': ['invented_api', 'csharp', 'repair', 'scratch'],
  'task': {'id': 'replay-invented-api',
           'goal': 'Configure the item in src/widget.cs.',
           'files': ['src/widget.cs'],
           'checks': ['{python} check_widget.py']},
  'controller': {'max_turns': 4, 'max_retries': 1, 'max_repair_rounds': 2},
  'workspace': {'src/widget.cs': ['public class Widget',
                                  '{',
                                  '    public void Configure()',
                                  '    {',
                                  '        var item = new Item();',
                                  '    }',
                                  '}'],
                'check_widget.py': ['from pathlib import Path',
                                    'import sys',
                                    '',
                                    'text = Path("src/widget.cs").read_text(encoding="utf-8")',
                                    'if "Color" in text:',
                                    '    print("src/widget.cs(5,9): error CS0117: \'Item\' does not contain '
                                    'a definition for \'Color\'")',
                                    '    sys.exit(1)',
                                    'if text.count("{") != text.count("}") or text.count("(") != '
                                    'text.count(")"):',
                                    '    print("src/widget.cs(5,9): error CS1026: ) expected")',
                                    '    sys.exit(1)',
                                    'if "new Item" not in text:',
                                    '    print("src/widget.cs(5,9): error CS1003: Syntax error, \'new Item\' '
                                    'expected")',
                                    '    sys.exit(1)',
                                    'sys.exit(0)']},
  'responses': [{'message': {'role': 'assistant',
                             'content_json': {'status': 'candidate',
                                              'summary': 'Set the color on the new item.',
                                              'edits': [{'file': 'src/widget.cs',
                                                         'search': '        var item = new Item();',
                                                         'replace': '        var item = new Item\n'
                                                                    '        {\n'
                                                                    '            Color = "red",\n'
                                                                    '            Size = 3\n'
                                                                    '        };'}],
                                              'checks': [],
                                              'risks': []}}},
                {'message': {'role': 'assistant',
                             'content_json': {'status': 'candidate',
                                              'summary': 'Use only the declared property.',
                                              'edits': [{'file': 'src/widget.cs',
                                                         'search': '        var item = new Item();',
                                                         'replace': '        var item = new Item\n'
                                                                    '        {\n'
                                                                    '            Name = "sample"\n'
                                                                    '        };'}],
                                              'checks': [],
                                              'risks': []}}}],
  'expected': {'status': 'accepted',
               'model_calls': 2,
               'patch_equals': 'diff --git a/src/widget.cs b/src/widget.cs\n'
                               '--- a/src/widget.cs\n'
                               '+++ b/src/widget.cs\n'
                               '@@ -5,1 +5,4 @@\n'
                               '-        var item = new Item();\n'
                               '+        var item = new Item\n'
                               '+        {\n'
                               '+            Name = "sample"\n'
                               '+        };\n',
               'patch_absent': 'Color',
               'changed_files': ['src/widget.cs'],
               'validation_valid': True,
               'checks_passed': True,
               'audit_events_include': ['post_apply_check', 'repair_feedback'],
               'audit_counts': {'post_apply_check': 2, 'repair_feedback': 1},
               'scratch_runs': 2,
               'executor_calls': {},
               'turn_messages': [{'turn': 2,
                                  'role': 'user',
                                  'contains': ['TEST_CHECK_FAILED', 'CS0117', 'Color']}]}},
 {'name': 'lost_closing_paren_csharp',
  'description': 'A synthetic Python check script reports CS1026 for candidates that lose a closing '
                 'parenthesis; repair feedback is returned and the repair budget is exhausted without a '
                 'cached verdict because the second candidate differs. The script does not compile C#.',
  'source': 'synthetic fixture',
  'tags': ['lost_closing_paren', 'csharp', 'repair', 'scratch'],
  'task': {'id': 'replay-lost-paren',
           'goal': 'Configure the item runner in src/widget.cs.',
           'files': ['src/widget.cs'],
           'checks': ['{python} check_widget.py']},
  'controller': {'max_turns': 4, 'max_retries': 1, 'max_repair_rounds': 1},
  'workspace': {'src/widget.cs': ['public class Widget',
                                  '{',
                                  '    public void Configure()',
                                  '    {',
                                  '        var item = new Item();',
                                  '    }',
                                  '}'],
                'check_widget.py': ['from pathlib import Path',
                                    'import sys',
                                    '',
                                    'text = Path("src/widget.cs").read_text(encoding="utf-8")',
                                    'if text.count("(") != text.count(")"):',
                                    '    print("src/widget.cs(7,13): error CS1026: ) expected")',
                                    '    sys.exit(1)',
                                    'if "new Item" not in text:',
                                    '    print("src/widget.cs(5,9): error CS1003: Syntax error, \'new Item\' '
                                    'expected")',
                                    '    sys.exit(1)',
                                    'sys.exit(0)']},
  'responses': [{'message': {'role': 'assistant',
                             'content_json': {'status': 'candidate',
                                              'summary': 'Add the item runner.',
                                              'edits': [{'file': 'src/widget.cs',
                                                         'search': '        var item = new Item();',
                                                         'replace': '        var item = new Item\n'
                                                                    '        {\n'
                                                                    '            Run = new Builder((a, b) '
                                                                    '=>\n'
                                                                    '            {\n'
                                                                    '                Work();\n'
                                                                    '            }\n'
                                                                    '        };'}],
                                              'checks': [],
                                              'risks': []}}},
                {'message': {'role': 'assistant',
                             'content_json': {'status': 'candidate',
                                              'summary': 'Try another item runner.',
                                              'edits': [{'file': 'src/widget.cs',
                                                         'search': '        var item = new Item();',
                                                         'replace': '        var item = new Item\n'
                                                                    '        {\n'
                                                                    '            Run = new Builder((a, b) '
                                                                    '=>\n'
                                                                    '            {\n'
                                                                    '                Step();\n'
                                                                    '            }\n'
                                                                    '        };'}],
                                              'checks': [],
                                              'risks': []}}}],
  'expected': {'status': 'rejected',
               'error_kind': 'repair_budget_exhausted',
               'model_calls': 2,
               'patch_equals': 'diff --git a/src/widget.cs b/src/widget.cs\n'
                               '--- a/src/widget.cs\n'
                               '+++ b/src/widget.cs\n'
                               '@@ -5,1 +5,7 @@\n'
                               '-        var item = new Item();\n'
                               '+        var item = new Item\n'
                               '+        {\n'
                               '+            Run = new Builder((a, b) =>\n'
                               '+            {\n'
                               '+                Work();\n'
                               '+            }\n'
                               '+        };\n',
               'changed_files': ['src/widget.cs'],
               'validation_valid': True,
               'checks_passed': False,
               'audit_events_include': ['post_apply_check', 'repair_feedback'],
               'audit_events_absent': ['scratch_duplicate_skipped'],
               'audit_counts': {'post_apply_check': 2, 'repair_feedback': 1},
               'scratch_runs': 2,
               'executor_calls': {},
               'turn_messages': [{'turn': 2,
                                  'role': 'user',
                                  'contains': ['TEST_CHECK_FAILED', 'CS1026', '(7,13)']}]}},
 {'name': 'malformed_tool_json_recovery',
  'description': 'A truncated tool-call JSON argument string is fed back as invalid_json; the malformed call '
                 'is never executed and the model recovers with a valid final JSON.',
  'source': 'synthetic fixture',
  'tags': ['malformed_json', 'truncated_json', 'tool_error'],
  'task': {'id': 'replay-malformed-tool-json',
           'goal': 'Inspect src/value.py and report whether a change is needed.',
           'files': ['src/value.py'],
           'checks': []},
  'controller': {'max_turns': 4, 'max_retries': 0, 'max_repair_rounds': 0},
  'workspace': {'src/value.py': 'VALUE = 1\n'},
  'responses': [{'message': {'role': 'assistant',
                             'tool_calls': [{'id': 'call-1',
                                             'function': {'name': 'read_file',
                                                          'arguments': '{"path": "src/value.py"'}}]}},
                {'message': {'role': 'assistant',
                             'content': '{"status":"candidate","summary":"No change '
                                        'needed.","patch":"","checks":[],"risks":[]}'}}],
  'expected': {'status': 'accepted',
               'model_calls': 2,
               'patch_equals': '',
               'changed_files': [],
               'validation_valid': True,
               'audit_events_include': ['tool_json_error', 'tool_result'],
               'audit_events_absent': ['tool_call'],
               'audit_counts': {'tool_json_error': 1, 'tool_result': 1},
               'scratch_runs': 0,
               'executor_calls': {},
               'turn_messages': [{'turn': 2,
                                  'role': 'tool',
                                  'tool_name': 'unknown',
                                  'contains': ['invalid_json', 'error_code']}]}},
 {'name': 'missing_arguments_tool_error',
  'description': 'Missing required tool arguments return two structured policy errors on separate turns; the '
                 'model continues to a valid final answer.',
  'source': 'synthetic fixture',
  'tags': ['missing_arguments', 'tool_policy_error'],
  'task': {'id': 'replay-missing-args',
           'goal': 'Inspect src/value.py.',
           'files': ['src/value.py'],
           'checks': []},
  'controller': {'max_turns': 5, 'max_retries': 1, 'max_repair_rounds': 0},
  'workspace': {'src/value.py': 'VALUE = 1\n'},
  'responses': [{'message': {'role': 'assistant',
                             'tool_calls': [{'function': {'name': 'read_file', 'arguments': {}}}]}},
                {'message': {'role': 'assistant',
                             'tool_calls': [{'function': {'name': 'propose_patch', 'arguments': {}}}]}},
                {'message': {'role': 'assistant',
                             'content': '{"status":"candidate","summary":"No change '
                                        'needed.","patch":"","checks":[],"risks":[]}'}}],
  'expected': {'status': 'accepted',
               'model_calls': 3,
               'patch_equals': '',
               'changed_files': [],
               'validation_valid': True,
               'audit_events_include': ['tool_policy_error'],
               'audit_counts': {'tool_policy_error': 2, 'tool_call': 2},
               'scratch_runs': 0,
               'executor_calls': {'read_file': 1, 'propose_patch': 1},
               'turn_messages': [{'turn': 2,
                                  'role': 'tool',
                                  'tool_name': 'read_file',
                                  'contains': ['path must be a non-empty string']},
                                 {'turn': 3,
                                  'role': 'tool',
                                  'tool_name': 'propose_patch',
                                  'contains': ['ERR_MISSING_CHANGES', 'patch or edits must be provided']}]}},
 {'name': 'patch_and_edits_tool_error',
  'description': 'propose_patch with both patch and edits is rejected with a structured ERR_DUAL_FORMAT '
                 'prescription; the model can continue and the accepted answer carries no patch.',
  'source': 'synthetic fixture',
  'tags': ['dual_patch_edits', 'tool_policy_error'],
  'task': {'id': 'replay-dual-patch-edits',
           'goal': 'Change VALUE in src/value.py.',
           'files': ['src/value.py'],
           'checks': []},
  'controller': {'max_turns': 4, 'max_retries': 1, 'max_repair_rounds': 0},
  'workspace': {'src/value.py': 'VALUE = 1\n'},
  'responses': [{'message': {'role': 'assistant',
                             'tool_calls': [{'function': {'name': 'propose_patch',
                                                          'arguments': {'patch': 'diff --git a/src/value.py '
                                                                                 'b/src/value.py\n',
                                                                        'edits': [{'file': 'src/value.py',
                                                                                   'search': 'VALUE = 1\n',
                                                                                   'replace': 'VALUE = '
                                                                                              '2\n'}]}}}]}},
                {'message': {'role': 'assistant',
                             'content': '{"status":"candidate","summary":"No change '
                                        'needed.","patch":"","checks":[],"risks":[]}'}}],
  'expected': {'status': 'accepted',
               'model_calls': 2,
               'patch_equals': '',
               'changed_files': [],
               'validation_valid': True,
               'audit_events_include': ['tool_policy_error'],
               'audit_counts': {'tool_policy_error': 1},
               'scratch_runs': 0,
               'executor_calls': {'propose_patch': 1},
               'turn_messages': [{'turn': 2,
                                  'role': 'tool',
                                  'tool_name': 'propose_patch',
                                  'contains': ['ERR_DUAL_FORMAT', 'not both']}]}},
 {'name': 'repeated_propose_patch_rejected',
  'description': 'Three identical rejected propose_patch calls: the first returns the rejection, the second '
                 'returns a repeat hint while preserving the earlier rejection in history, and the third '
                 'aborts with duplicate_tool_call.',
  'source': 'synthetic fixture',
  'tags': ['repeated_propose_patch', 'duplicate_tool_call'],
  'task': {'id': 'replay-repeated-patch-rejected',
           'goal': 'Change VALUE in src/value.py.',
           'files': ['src/value.py'],
           'checks': []},
  'controller': {'max_turns': 5, 'max_retries': 1, 'max_repair_rounds': 0},
  'workspace': {'src/value.py': 'VALUE = 1\n'},
  'responses': [{'message': {'role': 'assistant',
                             'tool_calls': [{'function': {'name': 'propose_patch',
                                                          'arguments': {'edits': [{'file': 'src/value.py',
                                                                                   'search': 'MISSING = 1\n',
                                                                                   'replace': 'MISSING = '
                                                                                              '2\n'}]}}}]}},
                {'message': {'role': 'assistant',
                             'tool_calls': [{'function': {'name': 'propose_patch',
                                                          'arguments': {'edits': [{'file': 'src/value.py',
                                                                                   'search': 'MISSING = 1\n',
                                                                                   'replace': 'MISSING = '
                                                                                              '2\n'}]}}}]}},
                {'message': {'role': 'assistant',
                             'tool_calls': [{'function': {'name': 'propose_patch',
                                                          'arguments': {'edits': [{'file': 'src/value.py',
                                                                                   'search': 'MISSING = 1\n',
                                                                                   'replace': 'MISSING = '
                                                                                              '2\n'}]}}}]}}],
  'expected': {'status': 'failed',
               'error_kind': 'duplicate_tool_call',
               'error_message_contains': 'repeated tool call: propose_patch',
               'model_calls': 3,
               'patch_equals': '',
               'audit_events_include': ['tool_call_repeat_instruction'],
               'audit_events_absent': ['tool_call_skipped_duplicate'],
               'audit_counts': {'tool_call': 1, 'tool_call_repeat_instruction': 1, 'tool_result': 2},
               'scratch_runs': 0,
               'executor_calls': {'propose_patch': 1},
               'turn_messages': [{'turn': 2,
                                  'role': 'tool',
                                  'tool_name': 'propose_patch',
                                  'contains': ['propose_patch rejected', 'edit search block not found']},
                                 {'turn': 3,
                                  'role': 'tool',
                                  'tool_name': 'propose_patch',
                                  'contains': ['propose_patch rejected', 'edit search block not found']},
                                 {'turn': 3,
                                  'role': 'tool',
                                  'tool_name': 'propose_patch',
                                  'contains': ['repeat gives no new information']}]}},
 {'name': 'repeated_propose_patch_valid_cached',
  'description': 'A repeated propose_patch after a valid patch returns the cached full patch without '
                 'executing the tool twice; final JSON reuses the patch.',
  'source': 'synthetic fixture',
  'tags': ['repeated_propose_patch', 'cached_result'],
  'task': {'id': 'replay-repeated-patch-valid',
           'goal': 'Change VALUE to 2 in src/value.py.',
           'files': ['src/value.py'],
           'checks': []},
  'controller': {'max_turns': 5, 'max_retries': 1, 'max_repair_rounds': 0},
  'workspace': {'src/value.py': 'VALUE = 1\n'},
  'responses': [{'message': {'role': 'assistant',
                             'tool_calls': [{'function': {'name': 'propose_patch',
                                                          'arguments': {'edits': [{'file': 'src/value.py',
                                                                                   'search': 'VALUE = 1\n',
                                                                                   'replace': 'VALUE = '
                                                                                              '2\n'}]}}}]}},
                {'message': {'role': 'assistant',
                             'tool_calls': [{'function': {'name': 'propose_patch',
                                                          'arguments': {'edits': [{'file': 'src/value.py',
                                                                                   'search': 'VALUE = 1\n',
                                                                                   'replace': 'VALUE = '
                                                                                              '2\n'}]}}}]}},
                {'message': {'role': 'assistant',
                             'content': '{"status":"candidate","summary":"Updated '
                                        'VALUE.","patch":"","checks":[],"risks":[]}'}}],
  'expected': {'status': 'accepted',
               'model_calls': 3,
               'patch_equals': 'diff --git a/src/value.py b/src/value.py\n'
                               '--- a/src/value.py\n'
                               '+++ b/src/value.py\n'
                               '@@ -1,1 +1,1 @@\n'
                               '-VALUE = 1\n'
                               '+VALUE = 2\n',
               'changed_files': ['src/value.py'],
               'validation_valid': True,
               'audit_events_include': ['tool_call_skipped_duplicate', 'patch_reused_from_tool_proposal'],
               'audit_events_absent': ['tool_call_repeat_instruction'],
               'audit_counts': {'tool_call': 1, 'tool_call_skipped_duplicate': 1, 'tool_result': 2},
               'scratch_runs': 0,
               'executor_calls': {'propose_patch': 1},
               'propose_patch_payloads_match_patch': True,
               'turn_messages': [{'turn': 3,
                                  'role': 'tool',
                                  'tool_name': 'propose_patch',
                                  'contains': ['already executed with valid patch']}]}},
 {'name': 'repeated_search_text',
  'description': 'Three identical search_text calls: the first executes, the second gets a repeat hint, and '
                 'the third trips the duplicate guard with duplicate_tool_call.',
  'source': 'synthetic fixture',
  'tags': ['repeated_search_text', 'duplicate_tool_call'],
  'task': {'id': 'replay-repeated-search',
           'goal': 'Find VALUE in src/value.py.',
           'files': ['src/value.py'],
           'checks': []},
  'controller': {'max_turns': 5, 'max_retries': 1, 'max_repair_rounds': 0},
  'workspace': {'src/value.py': 'VALUE = 1\nOTHER = 2\n'},
  'responses': [{'message': {'role': 'assistant',
                             'tool_calls': [{'function': {'name': 'search_text',
                                                          'arguments': {'query': 'VALUE',
                                                                        'paths': ['src/value.py']}}}]}},
                {'message': {'role': 'assistant',
                             'tool_calls': [{'function': {'name': 'search_text',
                                                          'arguments': {'query': 'VALUE',
                                                                        'paths': ['src/value.py']}}}]}},
                {'message': {'role': 'assistant',
                             'tool_calls': [{'function': {'name': 'search_text',
                                                          'arguments': {'query': 'VALUE',
                                                                        'paths': ['src/value.py']}}}]}}],
  'expected': {'status': 'failed',
               'error_kind': 'duplicate_tool_call',
               'error_message_contains': 'repeated tool call: search_text',
               'model_calls': 3,
               'patch_equals': '',
               'audit_events_include': ['tool_call_repeat_instruction'],
               'audit_counts': {'tool_call': 1, 'tool_call_repeat_instruction': 1, 'tool_result': 2},
               'scratch_runs': 0,
               'executor_calls': {'search_text': 1},
               'turn_messages': [{'turn': 2,
                                  'role': 'tool',
                                  'tool_name': 'search_text',
                                  'contains': ['VALUE = 1']},
                                 {'turn': 3,
                                  'role': 'tool',
                                  'tool_name': 'search_text',
                                  'contains': ['repeat gives no new information']}]}},
 {'name': 'retry_budget_exhausted_invalid_json',
  'description': 'Two malformed final answers exhaust the retry budget and return the structured escalation '
                 'without writing files.',
  'source': 'synthetic fixture',
  'tags': ['malformed_json', 'retry_budget', 'final_json'],
  'task': {'id': 'replay-retry-exhausted',
           'goal': 'Return a candidate result for src/value.py.',
           'files': ['src/value.py'],
           'checks': []},
  'controller': {'max_turns': 4, 'max_retries': 1, 'max_repair_rounds': 0},
  'workspace': {'src/value.py': 'VALUE = 1\n'},
  'responses': [{'message': {'role': 'assistant', 'content': '{"status":"candidate","summary":"cut off'}},
                {'message': {'role': 'assistant',
                             'content': '{"status":"candidate","summary":"still broken'}}],
  'expected': {'status': 'failed',
               'error_kind': 'retry_budget_exhausted',
               'error_message_contains': 'invalid_json',
               'model_calls': 2,
               'patch_equals': '',
               'audit_events_include': ['retry', 'escalation'],
               'audit_events_absent': ['candidate_validated'],
               'audit_counts': {'retry': 1, 'escalation': 1},
               'escalation_reason': 'invalid_json',
               'escalation_attempts': 2,
               'scratch_runs': 0,
               'executor_calls': {},
               'turn_messages': [{'turn': 2, 'role': 'user', 'contains': ['ОШИБКА JSON']}]}},
 {'name': 'search_helper_outside_allowlist',
  'description': 'Two searches outside the task allowlist return tool policy prescriptions without exposing '
                 'the forbidden file content; the model then concludes.',
  'source': 'synthetic fixture',
  'tags': ['helper_outside_allowlist', 'tool_policy_error'],
  'task': {'id': 'replay-helper-outside-allowlist',
           'goal': 'Implement the helper in src/app.py.',
           'files': ['src/app.py'],
           'checks': []},
  'controller': {'max_turns': 5, 'max_retries': 1, 'max_repair_rounds': 0},
  'workspace': {'src/app.py': ['def run():', '    return 1'],
                'src/private_helper.py': 'HELPER_MARKER = "hidden-helper-body"\n'},
  'responses': [{'message': {'role': 'assistant',
                             'tool_calls': [{'function': {'name': 'search_text',
                                                          'arguments': {'query': 'helper',
                                                                        'paths': ['src']}}}]}},
                {'message': {'role': 'assistant',
                             'tool_calls': [{'function': {'name': 'search_text',
                                                          'arguments': {'query': 'helper',
                                                                        'paths': ['src/private_helper.py']}}}]}},
                {'message': {'role': 'assistant',
                             'content': '{"status":"candidate","summary":"Helper is outside the '
                                        'allowlist.","patch":"","checks":[],"risks":[]}'}}],
  'expected': {'status': 'accepted',
               'model_calls': 3,
               'patch_equals': '',
               'changed_files': [],
               'validation_valid': True,
               'audit_events_include': ['tool_policy_error'],
               'audit_counts': {'tool_policy_error': 2, 'tool_call': 2},
               'scratch_runs': 0,
               'executor_calls': {'search_text': 2},
               'forbidden_in_history': ['HELPER_MARKER', 'hidden-helper-body'],
               'turn_messages': [{'turn': 2,
                                  'role': 'tool',
                                  'tool_name': 'search_text',
                                  'contains': ['ERR_FILE_FORBIDDEN', 'path is outside task allowlist: src']},
                                 {'turn': 3,
                                  'role': 'tool',
                                  'tool_name': 'search_text',
                                  'contains': ['ERR_FILE_FORBIDDEN', 'src/private_helper.py']}]}},
 {'name': 'truncated_final_json_retry',
  'description': 'A truncated final JSON answer without finish_reason metadata gets a JSON syntax retry; the '
                 'second answer is valid.',
  'source': 'synthetic fixture',
  'tags': ['malformed_json', 'truncated_json', 'final_json'],
  'task': {'id': 'replay-truncated-final',
           'goal': 'Return a candidate result for src/value.py.',
           'files': ['src/value.py'],
           'checks': []},
  'controller': {'max_turns': 4, 'max_retries': 1, 'max_repair_rounds': 0},
  'workspace': {'src/value.py': 'VALUE = 1\n'},
  'responses': [{'message': {'role': 'assistant', 'content': '{"status":"candidate","summary":"cut off'}},
                {'message': {'role': 'assistant',
                             'content': '{"status":"candidate","summary":"No change '
                                        'needed.","patch":"","checks":[],"risks":[]}'}}],
  'expected': {'status': 'accepted',
               'model_calls': 2,
               'patch_equals': '',
               'changed_files': [],
               'validation_valid': True,
               'audit_events_include': ['retry', 'candidate_validated'],
               'audit_counts': {'retry': 1, 'candidate_validated': 1},
               'scratch_runs': 0,
               'executor_calls': {},
               'turn_messages': [{'turn': 2, 'role': 'user', 'contains': ['ОШИБКА JSON', 'JSON-объект']}]}}]


@pytest.fixture(autouse=True)
def _block_network_socket(monkeypatch):
    def forbidden_socket(*args, **kwargs):
        raise AssertionError("offline replay must not open a network socket")

    monkeypatch.setattr(socket, "socket", forbidden_socket)


class ReplayModel:
    def __init__(self, responses: list[dict]):
        self._responses = list(responses)
        self.requests: list[list[dict]] = []

    @property
    def remaining(self) -> int:
        return len(self._responses)

    def chat(self, messages, *, tools=None):
        # Record a snapshot; Controller mutates its own message list afterwards.
        self.requests.append(json.loads(json.dumps(messages, ensure_ascii=False)))
        if not self._responses:
            raise AssertionError("replay ran out of recorded model responses")
        response = copy.deepcopy(self._responses.pop(0))
        message = response.get("message")
        if isinstance(message, dict) and "content_json" in message:
            message["content"] = json.dumps(
                message.pop("content_json"), ensure_ascii=False, separators=(",", ":")
            )
        return response


class MutatingReplayModel(ReplayModel):
    """Replay model that mutates the workspace before returning a chosen call."""

    def __init__(self, responses: list[dict], on_call):
        super().__init__(responses)
        self._on_call = on_call

    def chat(self, messages, *, tools=None):
        self._on_call(len(self.requests))
        return super().chat(messages, tools=tools)


def _instrument_replay(monkeypatch) -> dict:
    from local_coding_agent.controller import _controller as controller_module
    from local_coding_agent.controller import _scratch as scratch_module
    from local_coding_agent.repository_tools import BoundedRepositoryTools

    counts = {"executor": Counter(), "scratch_runs": 0}

    class CountingTools(BoundedRepositoryTools):
        def execute(self, name, arguments):
            counts["executor"][name] += 1
            return super().execute(name, arguments)

    real_verify = scratch_module.verify_in_scratch

    def counting_verify(*args, **kwargs):
        counts["scratch_runs"] += 1
        return real_verify(*args, **kwargs)

    monkeypatch.setattr(controller_module, "BoundedRepositoryTools", CountingTools)
    monkeypatch.setattr(controller_module, "verify_in_scratch", counting_verify)
    return counts


def _write_workspace(root: Path, workspace: dict) -> None:
    for relative, content in workspace.items():
        target = root / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        if isinstance(content, list):
            text = "\n".join(content) + "\n"
        else:
            text = content
        target.write_text(text, encoding="utf-8")


def _workspace_bytes(root: Path) -> dict[str, bytes]:
    return {
        path.relative_to(root).as_posix(): path.read_bytes()
        for path in sorted(root.rglob("*"))
        if path.is_file()
    }


def _task_for(spec: dict) -> TaskEnvelope:
    mapping = dict(spec)
    checks = []
    for command in mapping.get("checks", []):
        checks.append(command.replace("{python}", f'"{sys.executable}"'))
    mapping["checks"] = checks
    return TaskEnvelope.from_mapping(mapping)


def _run_fixture(fixture: dict, workspace_dir: Path, model: ReplayModel,
                 *, expect_workspace_change: bool = False) -> tuple[dict, ReplayModel]:
    _write_workspace(workspace_dir, fixture["workspace"])
    before = _workspace_bytes(workspace_dir)
    task = _task_for(fixture["task"])
    options = dict(fixture.get("controller", {}))
    result = run_quality(
        task,
        lambda _index: Controller(model, str(workspace_dir), **options),
        max_model_calls=fixture.get("max_model_calls", 30),
    )
    if not expect_workspace_change:
        assert _workspace_bytes(workspace_dir) == before, fixture["name"]
    return result, model


def replay_fixture(fixture: dict, tmp_path: Path) -> tuple[dict, ReplayModel]:
    return _run_fixture(fixture, tmp_path, ReplayModel(fixture["responses"]))


def _recorded_message_text(model: ReplayModel) -> str:
    parts: list[str] = []
    for request in model.requests:
        for message in request:
            if not isinstance(message, dict):
                continue
            content = message.get("content")
            if isinstance(content, str):
                parts.append(content)
    return "\n".join(parts)


def _request_message_contents(model: ReplayModel, turn: int, role: str,
                              tool_name: str | None = None) -> list[str]:
    if not 1 <= turn <= len(model.requests):
        return []
    contents: list[str] = []
    for message in model.requests[turn - 1]:
        if not isinstance(message, dict) or message.get("role") != role:
            continue
        if tool_name is not None and message.get("tool_name") != tool_name:
            continue
        content = message.get("content")
        if isinstance(content, str):
            contents.append(content)
    return contents


def _tool_payloads(model: ReplayModel, tool_name: str | None = None) -> list[dict]:
    payloads: list[dict] = []
    for request in model.requests:
        for message in request:
            if not isinstance(message, dict) or message.get("role") != "tool":
                continue
            if tool_name is not None and message.get("tool_name") != tool_name:
                continue
            content = message.get("content")
            if not isinstance(content, str):
                continue
            try:
                value = json.loads(content)
            except ValueError:
                continue
            if isinstance(value, dict):
                payloads.append(value)
    return payloads


def _assert_expected(fixture: dict, result: dict, model: ReplayModel, counts: dict) -> None:
    expected = fixture.get("expected", {})
    assert result.get("status") == expected.get("status"), (
        fixture["name"], result.get("status"), result.get("error")
    )
    if "error_kind" in expected:
        actual_kind = (result.get("error") or {}).get("kind")
        assert actual_kind == expected["error_kind"], (fixture["name"], actual_kind)
    if "error_message_contains" in expected:
        message = str((result.get("error") or {}).get("message", ""))
        assert expected["error_message_contains"] in message, (fixture["name"], message)
    if "model_calls" in expected:
        assert result.get("model_calls") == expected["model_calls"], (
            fixture["name"], result.get("model_calls"), expected["model_calls"]
        )
        assert len(model.requests) == expected["model_calls"], (
            fixture["name"], len(model.requests), expected["model_calls"]
        )
    audit = result.get("audit") or []
    events = [entry.get("event") for entry in audit if isinstance(entry, dict)]
    counters = Counter(events)
    for event in expected.get("audit_events_include", []):
        assert event in counters, (fixture["name"], event, counters)
    for event in expected.get("audit_events_absent", []):
        assert event not in counters, (fixture["name"], event)
    for event, count in expected.get("audit_counts", {}).items():
        assert counters[event] == count, (fixture["name"], event, counters[event], count)
    if "validation_valid" in expected:
        validation = result.get("validation") or {}
        assert validation.get("valid") is expected["validation_valid"], (
            fixture["name"], validation
        )
    if "changed_files" in expected:
        validation = result.get("validation") or {}
        assert validation.get("changed_files") == expected["changed_files"], (
            fixture["name"], validation.get("changed_files"), expected["changed_files"]
        )
    if "patch_equals" in expected:
        assert (result.get("patch") or "") == expected["patch_equals"], (
            fixture["name"], result.get("patch"), expected["patch_equals"]
        )
    if "patch_contains" in expected:
        assert expected["patch_contains"] in (result.get("patch") or ""), fixture["name"]
    if "patch_absent" in expected:
        assert expected["patch_absent"] not in (result.get("patch") or ""), fixture["name"]
    if "checks_passed" in expected:
        checks = result.get("checks") or []
        assert checks and all(
            check.get("passed") is expected["checks_passed"] for check in checks
        ), (fixture["name"], checks)
    if "propose_patch_payloads_match_patch" in expected:
        payloads = _tool_payloads(model, "propose_patch")
        assert len(payloads) >= 2, (fixture["name"], payloads)
        for payload in payloads:
            if payload.get("ok", True) is False:
                continue
            assert payload.get("patch") == expected["patch_equals"], (
                fixture["name"], payload.get("patch"), expected["patch_equals"]
            )
    if "scratch_runs" in expected:
        assert counts["scratch_runs"] == expected["scratch_runs"], (
            fixture["name"], counts["scratch_runs"], expected["scratch_runs"]
        )
    if "executor_calls" in expected:
        actual_calls = dict(counts["executor"])
        assert actual_calls == expected["executor_calls"], (
            fixture["name"], actual_calls, expected["executor_calls"]
        )
    if "escalation_reason" in expected:
        escalation = result.get("escalation") or {}
        assert escalation.get("reason") == expected["escalation_reason"], (
            fixture["name"], escalation
        )
    if "escalation_attempts" in expected:
        escalation = result.get("escalation") or {}
        assert isinstance(escalation.get("attempts"), list) and len(
            escalation["attempts"]
        ) == expected["escalation_attempts"], (fixture["name"], escalation)
    for check in expected.get("turn_messages", []):
        turn = check["turn"]
        role = check["role"]
        tool_name = check.get("tool_name")
        assert 1 <= turn <= len(model.requests), (fixture["name"], check, len(model.requests))
        candidates = _request_message_contents(model, turn, role, tool_name)
        needles = check.get("contains", [])
        if isinstance(needles, str):
            needles = [needles]
        assert any(
            all(needle in candidate for needle in needles) for candidate in candidates
        ), (fixture["name"], check, candidates)
    recorded = _recorded_message_text(model)
    for needle in expected.get("forbidden_in_history", []):
        assert needle not in recorded, (fixture["name"], needle)
    assert model.remaining == 0, (fixture["name"], "unused recorded responses")


@pytest.mark.parametrize(
    "fixture", REPLAY_SCENARIOS, ids=[item["name"] for item in REPLAY_SCENARIOS]
)
def test_offline_replay_fixture(fixture, tmp_path, monkeypatch):
    counts = _instrument_replay(monkeypatch)
    result, model = replay_fixture(copy.deepcopy(fixture), tmp_path)
    _assert_expected(fixture, result, model, counts)


def test_lost_closing_paren_cache_reuses_failed_verdict_only_for_unchanged_inputs(
    tmp_path, monkeypatch
):
    fixture = next(item for item in REPLAY_SCENARIOS if item["name"] == "lost_closing_paren_csharp")
    broken = copy.deepcopy(fixture["responses"][0])
    repeated_responses = [copy.deepcopy(broken), copy.deepcopy(broken)]
    expected_patch = fixture["expected"]["patch_equals"]

    same_counts = _instrument_replay(monkeypatch)
    same_result, same_model = _run_fixture(
        fixture, tmp_path / "same", ReplayModel(repeated_responses)
    )
    assert same_result["status"] == "rejected"
    assert same_result["error"]["kind"] == "repair_budget_exhausted"
    assert same_result["patch"] == expected_patch
    assert same_counts["scratch_runs"] == 1
    assert same_counts["executor"] == Counter()
    same_events = [entry.get("event") for entry in same_result.get("audit", [])]
    assert same_events.count("post_apply_check") == 1
    assert same_events.count("repair_feedback") == 1
    assert same_events.count("scratch_duplicate_skipped") == 1
    assert len(same_model.requests) == 2
    assert any(
        "CS1026" in content for content in _request_message_contents(same_model, 2, "user")
    )

    changed_root = tmp_path / "changed"

    def mutate_before_second_call(index: int) -> None:
        if index == 1:
            (changed_root / "changed.txt").write_text("fresh input\n", encoding="utf-8")

    changed_counts = _instrument_replay(monkeypatch)
    changed_model = MutatingReplayModel(repeated_responses, mutate_before_second_call)
    changed_result, changed_model = _run_fixture(
        fixture, changed_root, changed_model, expect_workspace_change=True
    )
    assert changed_result["status"] == "rejected"
    assert changed_result["error"]["kind"] == "repair_budget_exhausted"
    assert changed_result["patch"] == expected_patch
    assert changed_counts["scratch_runs"] == 2
    changed_events = [entry.get("event") for entry in changed_result.get("audit", [])]
    assert changed_events.count("post_apply_check") == 2
    assert changed_events.count("repair_feedback") == 1
    assert "scratch_duplicate_skipped" not in changed_events
    assert len(changed_model.requests) == 2
    assert any(
        "CS1026" in content
        for content in _request_message_contents(changed_model, 2, "user")
    )
    assert (changed_root / "changed.txt").read_text(encoding="utf-8") == "fresh input\n"


def test_replay_socket_is_blocked_by_autouse_fixture():
    with pytest.raises(AssertionError, match="offline replay"):
        socket.socket()


REQUIRED_REPLAY_SCENARIOS = {
    "invented_api_repair": ("accepted", "invented_api"),
    "lost_closing_paren_csharp": ("rejected", "lost_closing_paren"),
    "malformed_tool_json_recovery": ("accepted", "malformed_json"),
    "missing_arguments_tool_error": ("accepted", "missing_arguments"),
    "patch_and_edits_tool_error": ("accepted", "dual_patch_edits"),
    "repeated_propose_patch_rejected": ("failed", "repeated_propose_patch"),
    "repeated_propose_patch_valid_cached": ("accepted", "repeated_propose_patch"),
    "repeated_search_text": ("failed", "repeated_search_text"),
    "retry_budget_exhausted_invalid_json": ("failed", "retry_budget"),
    "search_helper_outside_allowlist": ("accepted", "helper_outside_allowlist"),
    "truncated_final_json_retry": ("accepted", "malformed_json"),
}


def test_replay_corpus_covers_required_synthetic_scenarios():
    names = {item["name"] for item in REPLAY_SCENARIOS}
    assert names == set(REQUIRED_REPLAY_SCENARIOS)
    assert len(REPLAY_SCENARIOS) == len(REQUIRED_REPLAY_SCENARIOS)
    for scenario in REPLAY_SCENARIOS:
        assert scenario.get("source"), scenario["name"]
        status, required_tag = REQUIRED_REPLAY_SCENARIOS[scenario["name"]]
        assert scenario["expected"]["status"] == status, scenario["name"]
        assert required_tag in scenario.get("tags", []), scenario["name"]
    tags = {tag for item in REPLAY_SCENARIOS for tag in item.get("tags", [])}
    required_tags = {
        "lost_closing_paren",
        "repeated_propose_patch",
        "repeated_search_text",
        "helper_outside_allowlist",
        "invented_api",
        "malformed_json",
    }
    assert required_tags <= tags, sorted(required_tags - tags)


def test_replay_inputs_are_synthetic_and_path_free():
    private_patterns = [
        re.compile(r"(?<![A-Za-z])[A-Za-z]:[\\/]"),
        re.compile(r"/Users/"),
        re.compile(r"/home/"),
        re.compile(r"(?m)^\s*/"),
        re.compile(r"\\\\"),
        re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}"),
        re.compile(r"AppData", re.I),
        re.compile(r"llama-server\.exe", re.I),
        re.compile(r"Bearer\s+\S+", re.I),
        re.compile(r"(?:api[_-]?key|secret|password)\s*[:=]", re.I),
    ]
    text = json.dumps(REPLAY_SCENARIOS, ensure_ascii=False)
    assert text
    for pattern in private_patterns:
        assert not pattern.search(text), pattern.pattern
