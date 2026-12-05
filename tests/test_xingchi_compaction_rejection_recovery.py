"""Pure offline rejection recovery; original events/media/receipts stay intact."""
from __future__ import annotations

import ast
import importlib.util
import json
import logging
from pathlib import Path
import random

import pytest

SOURCE = Path(__file__).parents[1] / 'admin/platform/xingchi/compaction.py'
spec = importlib.util.spec_from_file_location('rejection_recovery_pure', SOURCE)
c = importlib.util.module_from_spec(spec)
spec.loader.exec_module(c)


@pytest.fixture(autouse=True)
def isolated_policy(monkeypatch):
    for key in list(__import__('os').environ):
        if key.startswith('XINGCHI_COMPACT_'):
            monkeypatch.delenv(key, raising=False)


def message(role, text, **extra):
    return {'type': 'message', 'role': role, 'content': [
        {'type': 'output_text' if role == 'assistant' else 'input_text', 'text': text}], **extra}


def agent(i, text=None):
    return {'type': 'agent_message', 'id': f'a{i}', 'content': [
        {'type': 'input_text', 'text': text if text is not None else f'agent-{i}'}]}


def pair(i, rich=False):
    return [{'type': 'function_call', 'call_id': f'c{i}', 'name': 'synthetic', 'arguments': '{}'},
            {'type': 'function_call_output', 'call_id': f'c{i}', 'output':
             [{'type': 'input_image', 'image_url': 'data:image/png;base64,U1lOVEg='}]
             if rich else f'receipt-{i}'}]


def assert_exact(source, output, tail=65):
    originals, reconstructed = {id(item) for item in source}, []
    for item in output:
        if id(item) in originals:
            reconstructed.append(item)
        elif item == c._note_item():
            continue
        else:
            assert c.is_gateway_transcript(item)
            for row in item['content'][0]['text'].split('\n')[1:]:
                record = json.loads(row)
                assert record['index'] == len(reconstructed)
                reconstructed.append(record['item'])
    assert reconstructed == source
    calls = [item for item in source if item.get('type') == 'function_call']
    recent_ids = {item['call_id'] for item in calls[-tail:]} if tail else set()
    for item in source:
        if (item.get('call_id') in recent_ids or item.get('type') == 'item_reference'
                or any(x.get('type') == 'item_reference' and x.get('id') == item.get('id') for x in source)
                or isinstance(item.get('output'), list)):
            assert any(x is item for x in output), item
    assert source[0] in output
    assert c.validate(output) == []


def archive_sizes(output):
    texts = [item['content'][0]['text'] for item in output if c.is_gateway_transcript(item)]
    return sum(map(len, texts)), max((len(row) for text in texts for row in text.split('\n')[1:]), default=0)


def referenced_history(rich_old=0):
    source = [message('user', 'first')]
    for i in range(101):
        source.extend([message('assistant', f'comment-{i}', id=f'm{i}'), *pair(i, i < rich_old)])
    source.extend({'type': 'item_reference', 'id': f'm{i}'} for i in range(101))
    return source


@pytest.mark.parametrize('step', [0, 25])
def test_referenced_comment_does_not_protect_an_unreferenced_neighboring_pair(step):
    source = referenced_history(rich_old=5)
    unchanged, rejected = c.fold_items(source, max_calls=90, tail_calls=65, step_turns=step,
                                       _recover_rejections=False)
    assert unchanged is source and rejected.get('blocked_reason')
    output, stats = c.fold_items(source, max_calls=90, tail_calls=65, step_turns=step)
    assert not stats.get('blocked_reason') and stats['rejection_recovery']
    assert stats['after'] <= 100 and stats['effective_tail_calls'] == 65
    assert_exact(source, output)


@pytest.mark.parametrize('caps', [{'line_chars': 1000}, {'digest_chars': 3757},
                                 {'line_chars': 1000, 'digest_chars': 3757}])
def test_archive_cap_search_skips_optional_oversized_record(caps):
    source = [message('user', 'first')] + [agent(i, 'X' * 9000 if i == 0 else None) for i in range(100)]
    _, old = c.fold_items(source, max_calls=90, tail_calls=65, _recover_rejections=False, **caps)
    assert old.get('blocked_reason') in {'line_budget_exceeded', 'digest_budget_exceeded'}
    output, stats = c.fold_items(source, max_calls=90, tail_calls=65, **caps)
    assert not stats.get('blocked_reason') and stats['after'] == 76
    assert stats['step_quota'] == stats['folded_budget'] == 25
    assert any(item is source[1] for item in output)
    digest, line = archive_sizes(output)
    assert not caps.get('digest_chars') or digest <= caps['digest_chars']
    assert not caps.get('line_chars') or line <= caps['line_chars']
    assert_exact(source, output)


def test_exact_step_can_fall_back_to_hard_limit_without_clearing_explicit_caps():
    source = [message('user', 'first')] + [agent(i) for i in range(100)]
    output, stats = c.fold_items(source, max_calls=90, tail_calls=65, digest_chars=180, line_chars=146)
    assert not stats.get('blocked_reason') and stats['after'] == 100
    assert stats['step_fallback'] and stats['target_unmet']
    assert stats['fallback_target'] == 100
    assert archive_sizes(output) == (180, 146)
    assert_exact(source, output)


def test_long_linear_history_can_recover_without_exhausting_combinatorial_search():
    source = [message('user', 'first')] + [agent(i, 'X' * 9000 if i == 0 else None) for i in range(1000)]
    output, stats = c.fold_items(source, max_calls=90, tail_calls=65, line_chars=1000)
    assert not stats.get('blocked_reason') and stats['after'] == 76
    assert stats['rejection_recovery'] and stats['folded_budget'] == 925
    assert any(item is source[1] for item in output)
    assert archive_sizes(output)[1] <= 1000
    assert_exact(source, output)


@pytest.mark.parametrize('caps', [{'line_chars': 1}, {'digest_chars': 1},
                                 {'line_chars': 146, 'digest_chars': 179}])
def test_impossible_archive_caps_are_never_disabled(caps):
    source = [message('user', 'first')] + [agent(i) for i in range(100)]
    output, stats = c.fold_items(source, max_calls=90, tail_calls=65, **caps)
    assert output is source and stats.get('blocked_reason')
    assert stats['dropped'] == stats['dropped_calls'] == 0


def test_native_rich_lower_bound_and_malformed_source_still_fail_closed():
    source = [message('user', 'first')]
    for i in range(100):
        source += pair(i, rich=True)
    output, stats = c.fold_items(source, max_calls=90, tail_calls=65)
    assert output is source and stats['blocked_reason'] == 'step_quota_unavailable'
    assert not stats.get('rejection_recovery')
    malformed = referenced_history()
    malformed.insert(1, {'type': 'function_call_output', 'call_id': 'missing', 'output': [
        {'type': 'input_image', 'image_url': 'data:image/png;base64,U1lOVEg='}]})
    output, stats = c.fold_items(malformed, max_calls=90, tail_calls=65)
    assert output is malformed and stats['blocked_reason'] == 'protected_incomplete_history'


@pytest.mark.parametrize('cap_name', ['line_chars', 'digest_chars'])
def test_gateway_forwards_valid_raw_request_within_hard_limit_when_optional_archive_cannot_fit(monkeypatch, cap_name):
    gateway_path = SOURCE.with_name('gateway.py')
    tree = ast.parse(gateway_path.read_text(encoding='utf-8'))
    subset = ast.Module(body=[node for node in tree.body if isinstance(node, ast.FunctionDef)
        and node.name in {'_count_model_turns', '_model_runs_of', '_fold_body'}], type_ignores=[])
    namespace = {'compaction': c, 'logger': logging.getLogger('synthetic-test')}
    exec(compile(subset, str(gateway_path), 'exec'), namespace)
    monkeypatch.setenv('XINGCHI_COMPACT_STEP_TURNS', '0')
    monkeypatch.setenv('XINGCHI_COMPACT_' + ('LINE_CHARS' if cap_name == 'line_chars' else 'DIGEST_CHARS'), '1')
    source = [message('user', 'first')] + [agent(i) for i in range(94)]
    body = {'input': source, 'metadata': {'synthetic': True}}
    output, stats = namespace['_fold_body'](body, 90)
    assert output is body and not stats.get('blocked_reason')
    assert stats['forwarded_unfolded'] and stats['folded'] == 0


def test_former_success_outputs_and_statistics_remain_byte_for_byte_unchanged():
    rng = random.Random(20261204)
    checked = 0
    for total in (89, 90, 91, 99, 100, 101, 124, 125, 126, 155):
        for _ in range(8):
            source = [message('user', 'first')]
            calls = min(total - 1, rng.randrange(40, 100))
            for i in range(calls):
                source += pair(i, rich=rng.random() < .05)
            source += [agent(i) for i in range(total - calls - 1)]
            for step in (0, 25):
                kwargs = {'max_calls': 90, 'tail_calls': 65, 'step_turns': step}
                original, original_stats = c.fold_items(source, _recover_rejections=False, **kwargs)
                if original_stats.get('blocked_reason'):
                    continue
                output, stats = c.fold_items(source, **kwargs)
                assert json.dumps(output, ensure_ascii=False, separators=(',', ':')) == json.dumps(
                    original, ensure_ascii=False, separators=(',', ':'))
                assert stats == original_stats
                checked += 1
    assert checked >= 140


def soft_hold_history(reason):
    policy = {'max_calls': 90, 'tail_calls': 65, 'step_turns': 25}
    if reason == 'step_quota_unavailable':
        source = [message('user', 'first')]
        for i in range(99):
            source.extend([message('assistant', f'comment-{i}', id=f'm{i}'), *pair(i)])
        source.extend({'type': 'item_reference', 'id': f'm{i}'} for i in range(99))
    elif reason == 'native_validation_failed':
        source = [message('user', 'first')]
        for i in range(64):
            source.extend(pair(i))
        source.extend(agent(i) for i in range(34))
        source.append({'type': 'function_call', 'call_id': 'pending-tail', 'name': 'synthetic', 'arguments': '{}'})
    else:
        source = [message('user', 'first')] + [agent(i, 'X' * 9000 if i == 0 else None) for i in range(99)]
        if reason == 'unresolved_item_reference':
            source.append({'type': 'item_reference', 'id': 'missing-referent'})
        elif reason == 'protected_incomplete_history':
            source.insert(1, {'type': 'function_call_output', 'call_id': 'missing-call', 'output': [
                {'type': 'input_image', 'image_url': 'data:image/png;base64,U1lOVEg='}]})
        elif reason == 'line_budget_exceeded':
            policy['line_chars'] = 1000
        elif reason == 'digest_budget_exceeded':
            policy['digest_chars'] = 5000
    return source, policy


@pytest.mark.parametrize('reason', ['step_quota_unavailable', 'unresolved_item_reference',
    'protected_incomplete_history', 'line_budget_exceeded', 'digest_budget_exceeded',
    'native_validation_failed', 'step_quota_mismatch'])
def test_every_soft_hold_reason_keeps_original_object_bytes_and_stats(monkeypatch, reason):
    source, policy = soft_hold_history(reason)
    if reason == 'step_quota_mismatch':
        # Exercise only this defensive gate with an explicit accounting fault;
        # this is not presented as a naturally occurring source shape.
        actual_count = c.count_model_turns
        def mismatched_render_count(items, **kwargs):
            values = list(items or [])
            return actual_count(values, **kwargs) + int(any(c.is_gateway_transcript(item) for item in values))
        monkeypatch.setattr(c, 'count_model_turns', mismatched_render_count)
    def forbidden_solver(*_args, **_kwargs):
        raise AssertionError('successful soft hold must never enter rejection recovery')
    monkeypatch.setattr(c, '_bounded_archive_selection', forbidden_solver)
    original, old_stats = c.fold_items(source, _recover_rejections=False, **policy)
    output, stats = c.fold_items(source, **policy)
    assert old_stats['quota_unavailable_reason'] == reason
    assert old_stats['before'] == old_stats['after'] == 100
    assert old_stats['step_window_hold'] and not old_stats.get('blocked_reason')
    assert original is source and output is source
    assert json.dumps(output, ensure_ascii=False) == json.dumps(original, ensure_ascii=False)
    assert stats == old_stats


def test_generated_soft_holds_preserve_all_normal_success_prefixes(monkeypatch):
    rng = random.Random(2026120402)
    checked = 0
    def forbidden_solver(*_args, **_kwargs):
        raise AssertionError('successful hold may not invoke the recovery solver')
    monkeypatch.setattr(c, '_bounded_archive_selection', forbidden_solver)
    for reason in ('step_quota_unavailable', 'unresolved_item_reference',
                   'protected_incomplete_history', 'line_budget_exceeded',
                   'digest_budget_exceeded', 'native_validation_failed'):
        for _ in range(20):
            source, policy = soft_hold_history(reason)
            for i in range(rng.randrange(9)):
                source.insert(rng.randrange(len(source) + 1), {
                    'type': 'reasoning', 'id': f'opaque-{i}', 'summary': [],
                    'encrypted_content': 'synthetic-native-opaque'})
            policy.update(max_calls=rng.choice((40, 50, 75, 90, 100)),
                          step_turns=rng.choice((5, 10, 25)), tail_calls=rng.choice((65, 66, 70)))
            original, old_stats = c.fold_items(source, _recover_rejections=False, **policy)
            if old_stats.get('step_window_hold'):
                output, stats = c.fold_items(source, **policy)
                assert original is source and output is source
                assert stats == old_stats
                checked += 1
    assert checked >= 100


@pytest.mark.parametrize('before', [75, 76, 89, 90, 91, 99])
def test_zero_quota_holds_with_referenced_comments_remain_unchanged(before):
    source = [message('user', 'first')]
    for i in range(before - 1):
        source.extend([message('assistant', f'comment-{i}', id=f'm{i}'), *pair(i)])
    source.extend({'type': 'item_reference', 'id': f'm{i}'} for i in range(before - 1))
    original, old_stats = c.fold_items(source, max_calls=90, tail_calls=65, step_turns=25,
                                       _recover_rejections=False)
    output, stats = c.fold_items(source, max_calls=90, tail_calls=65, step_turns=25)
    assert stats['step_quota'] == 0 and stats['step_window_hold']
    assert original is source and output is source and stats == old_stats


def test_legacy_soft_target_referenced_comments_remain_raw_at_gateway(monkeypatch):
    gateway_path = SOURCE.with_name('gateway.py')
    tree = ast.parse(gateway_path.read_text(encoding='utf-8'))
    subset = ast.Module(body=[node for node in tree.body if isinstance(node, ast.FunctionDef)
        and node.name in {'_count_model_turns', '_model_runs_of', '_fold_body'}], type_ignores=[])
    namespace = {'compaction': c, 'logger': logging.getLogger('synthetic-test')}
    exec(compile(subset, str(gateway_path), 'exec'), namespace)
    monkeypatch.setenv('XINGCHI_COMPACT_STEP_TURNS', '0')
    source, _ = soft_hold_history('step_quota_unavailable')
    body = {'input': source, 'metadata': {'synthetic': True}}
    output, stats = namespace['_fold_body'](body, 90)
    assert output is body and not stats.get('blocked_reason')
    assert stats['forwarded_unfolded'] and stats['folded'] == 0
    assert stats['before'] == stats['after'] == 100
    assert not stats.get('rejection_recovery')
