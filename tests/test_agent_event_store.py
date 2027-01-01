import asyncio
import json
import threading

import pytest

from pantheon.chatroom.event_store import AgentEventStore
from pantheon.chatroom.stream import NATSStreamAdapter


def messages(pages):
    assembled, result = {}, []
    for page in pages:
        for fragment in page['events']:
            parts = assembled.setdefault(fragment['event_id'], [])
            assert fragment['part'] == len(parts)
            parts.append(fragment['json_fragment'])
            if len(parts) == fragment['total']:
                result.append(json.loads(''.join(parts)))
    return result


@pytest.mark.asyncio
async def test_restart_fragment_replay_chat_isolation_and_gateway_size(tmp_path):
    root = tmp_path/'events'
    store = AgentEventStore(root)
    huge = '🧬 中文 " \\ ' * 80000
    await store.publish('a', 'step', {'type': 'step_message', 'content': huge})
    await store.publish('b', 'chunk', {'content': 'private other chat'})
    pages, cursor = [], None
    while True:
        page = await store.read('a', cursor, limit=3)
        assert not page['reset_required']
        assert len(json.dumps({'success': True, 'result': page}).encode()) < 512*1024
        pages.append(page)
        cursor = page['cursor']
        await store.close()
        store = AgentEventStore(root)  # Also resume in the middle of a large event.
        if not page['has_more']:
            break
    assert messages(pages)[0]['data']['content'] == huge
    assert all('private other chat' not in json.dumps(p) for p in pages)
    assert (await store.read('a', cursor))['events'] == []
    await store.publish_chat_finished('a')
    assert messages([await store.read('a', cursor)])[0]['type'] == 'chat_finished'
    await store.close()


@pytest.mark.asyncio
async def test_retention_never_returns_partial_old_event_and_reports_gap(tmp_path):
    store = AgentEventStore(tmp_path/'events', retain_rows=3, retain_bytes=20000)
    await store.publish('a', 'step', {'content': 'x'*45000})
    first = await store.read('a', limit=1)
    assert first['has_more']
    await store.publish_chat_finished('a')
    reset = await store.read('a', first['cursor'])
    assert reset['reset_required'] and not reset['events']
    assert not (await store.read('a', reset['cursor']))['reset_required']
    wrong_epoch = {**reset['cursor'], 'epoch': 'different-store'}
    assert (await store.read('a', wrong_epoch))['reset_required']
    ahead = {**reset['cursor'], 'sequence': reset['cursor']['sequence']+1}
    assert (await store.read('a', ahead))['reset_required']
    assert store.rows == 1
    await store.close()


@pytest.mark.asyncio
async def test_close_waits_for_cancelled_accepted_disk_work(tmp_path):
    store = AgentEventStore(tmp_path/'events')
    started, release = threading.Event(), threading.Event()
    def work():
        started.set()
        assert release.wait(5)
        (tmp_path/'completed').write_text('done')
    operation = asyncio.create_task(store._call(work))
    await asyncio.to_thread(started.wait, 5)
    operation.cancel()
    closing = asyncio.create_task(store.close())
    await asyncio.sleep(.02)
    assert not closing.done()
    release.set()
    with pytest.raises(asyncio.CancelledError):
        await operation
    await closing
    assert (tmp_path/'completed').read_text() == 'done'
    with pytest.raises(RuntimeError, match='closed'):
        await store.publish_chat_finished('a')


@pytest.mark.asyncio
async def test_same_chunk_and_tool_event_shapes_as_legacy_stream(tmp_path, monkeypatch):
    store = AgentEventStore(tmp_path/'events')
    legacy = NATSStreamAdapter()
    seen = []
    async def capture(chat, kind, data):
        seen.append((kind, data))
    monkeypatch.setattr(legacy, 'publish', capture)
    for adapter in (legacy, store):
        chunk, step = adapter.create_hooks('a')
        await chunk({'begin': True})
        await chunk({'tool_calls': [{'function': {'name': 'shell_run', 'arguments': '{'}}]})
        await chunk({'content': 'reply'})
        await step({'role': 'assistant', 'content': 'reply'})
        await adapter.publish_chat_finished('a')
    result = messages([await store.read('a')])
    assert [(item['type'], {k: v for k, v in item['data'].items() if k != 'chat_id'})
            for item in result] == seen
    await store.close()


@pytest.mark.parametrize('cursor', [{'epoch':'a','sequence':True}, {'sequence':1}, {'epoch':'a','sequence':-1}])
@pytest.mark.asyncio
async def test_bad_cursors_are_rejected(tmp_path, cursor):
    store = AgentEventStore(tmp_path/'events')
    try:
        with pytest.raises(ValueError, match='cursor'):
            await store.read('a', cursor)
    finally:
        await store.close()


def test_event_journal_rejects_symlink(tmp_path):
    root = tmp_path/'events'
    root.mkdir(mode=0o700)
    (root/'events.sqlite3').symlink_to(tmp_path/'foreign')
    with pytest.raises(ValueError, match='private'):
        AgentEventStore(root)


@pytest.mark.asyncio
async def test_a_page_opened_mid_run_gets_the_runs_latest_status(tmp_path):
    # Fast Agent check 1: a reload while a tool waited for the Workspace said
    # "Waiting for model".
    store = AgentEventStore(tmp_path/'events')
    chunk = lambda c: store.publish('a', 'chunk', {'type': 'chunk', 'chunk': c})
    await chunk({'begin': True, 'message_id': 'm1'})
    await chunk({'activity': 'waiting_for_workspace', 'execution_context_id': None})
    await chunk({'activity': 'running_tools', 'execution_context_id': None})
    await chunk({'activity': 'waiting_for_workspace', 'execution_context_id': 'sub-agent'})
    await chunk({'activity': 'waiting_for_workspace', 'execution_context_id': None})
    _, inflight = await store.history_checkpoint('a')
    statuses = [e['data']['chunk'].get('activity') for e in inflight]
    assert statuses == [None, 'waiting_for_workspace']
    assert (await store.history_checkpoint('b'))[1] == []
    await store.publish_chat_finished('a')
    assert (await store.history_checkpoint('a'))[1] == []
    await store.close()


@pytest.mark.asyncio
async def test_a_failed_runs_reason_is_kept_until_the_chats_next_run(tmp_path):
    # A run that failed (the model service refused the call) left the question
    # with nothing under it on every page opened or reloaded afterwards.
    store = AgentEventStore(tmp_path/'events')
    failed = lambda chat, why: store.publish(chat, 'chat_finished', {
        'type': 'chat_finished', 'status': 'error', 'metadata': {'message': why}})
    await store.publish('a', 'chunk', {'type': 'chunk', 'chunk': {'begin': True, 'message_id': 'm1'}})
    await failed('a', 'The budget of Platform models is used up')
    kept = (await store.history_checkpoint('a'))[1]
    assert [(e['type'], e['data']['status'], e['data']['metadata']['message']) for e in kept] == [
        ('chat_finished', 'error', 'The budget of Platform models is used up')]
    assert (await store.history_checkpoint('b'))[1] == []
    # It survives a restart of the Agent, which does not report it as an interrupted stream.
    await store.close()
    store = AgentEventStore(tmp_path/'events')
    position = await store.position()
    await store.recover_interrupted_streams()
    assert await store.position() == position
    assert len((await store.history_checkpoint('a'))[1]) == 1
    # A rename is not a run; the next run's first event clears it.
    await store.publish('a', 'chat_renamed', {'type': 'chat_renamed', 'name': 'x'})
    assert len((await store.history_checkpoint('a'))[1]) == 1
    await store.publish('a', 'step', {'type': 'step_message', 'step_message': {'id': 'u2', 'role': 'user'}})
    assert (await store.history_checkpoint('a'))[1] == []
    # A run that ends well, or fails without a reason, keeps nothing.
    await failed('a', 'again')
    await store.publish_chat_finished('a')
    assert (await store.history_checkpoint('a'))[1] == []
    await store.publish('a', 'chat_finished', {'type': 'chat_finished', 'status': 'error', 'metadata': {}})
    assert (await store.history_checkpoint('a'))[1] == []
    await store.close()
