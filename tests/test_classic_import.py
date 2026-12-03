"""A user moved to the Agent App finds their classic-sandbox chats there."""
import io
import json
import tarfile
from types import SimpleNamespace

import pytest

from pantheon.chatroom import classic_import
from pantheon.chatroom.classic_import import ClassicChats, stage
from pantheon.chatroom.native import NativeAgentApplication
from pantheon.internal.memory.memory import MemoryManager


def classic_chat(store, name, text):
    """A chat as the classic sandbox wrote it (its own team and agent)."""
    manager = MemoryManager(store)
    memory = manager.new_memory(name)
    memory.add_messages([{'role': 'user', 'content': text}, {'role': 'assistant', 'content': 'PONG'}])
    memory.set_metadata('team_template', {'id': 'default', 'name': 'Classic General Team', 'agents': []})
    memory.set_metadata('active_agent', 'omicverse_expert')
    memory.set_metadata('chat_config', {'model': 'classic-only-model'})
    memory.set_metadata('running', True)
    memory.set_metadata('last_activity_date', '2026-12-01T10:00:00')
    manager.save()
    return memory.id


def tarball(files):
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode='w:gz') as tar:
        for name, data in files.items():
            info = tarfile.TarInfo(name)
            info.size = len(data)
            tar.addfile(info, io.BytesIO(data))
    return buf.getvalue()


def test_classic_chats_are_staged_imported_once_and_continue_on_the_default_team(tmp_path, monkeypatch):
    home = tmp_path / 'workspace'
    local = classic_chat(home / 'default_workspace/.pantheon/memory', 'Local K8s chat', 'hello from k8s')
    project = home / 'analysis'
    (home / 'default_workspace/.pantheon/projects.json').write_text(json.dumps(
        {'projects': [{'path': '/workspace/analysis'}, {'path': '/workspace/../etc'}]}))
    in_project = classic_chat(project / '.pantheon/memory', 'Project chat', 'hello from a project')
    # The Hub's copy of the classic Modal volume: one more chat, a stray file
    # and an attempt to write outside the stage.
    remote_store = tmp_path / 'remote'
    remote = classic_chat(remote_store, 'Modal chat', 'hello from modal')
    served = {f'memory/{remote}{s}': (remote_store / f'{remote}{s}').read_bytes() for s in ('.meta.json', '.jsonl')}
    served['memory/../../escape.jsonl'] = b'x'
    served['settings.json'] = b'{}'
    asked = []

    def fetch(url, token):
        asked.append((url, token))
        return tarball(served)
    monkeypatch.setattr(classic_import, '_fetch', fetch)

    assert stage(home, url='http://hub/api/user-state', token='u:mac')
    assert asked == [('http://hub/api/user-state', 'u:mac')]
    staged = home / '.classic-state'
    assert sorted(p.name for p in (staged / 'memory').iterdir()) == sorted(
        f'{i}{s}' for i in (local, in_project, remote) for s in ('.meta.json', '.jsonl'))
    assert not (tmp_path / 'escape.jsonl').exists() and not list(home.glob('.classic-state.*'))

    store, ledger = tmp_path / 'app/conversations/projects/default', tmp_path / 'app/classic-import.json'
    importer = ClassicChats(staged, store, ledger)
    assert importer.import_new() == 3
    assert importer.import_new() == 0  # same stage: nothing to do

    manager = MemoryManager(store)
    listed = {item['id']: item for item in manager.list_memory_metadata()}
    assert {listed[i]['name'] for i in (local, in_project, remote)} == {'Local K8s chat', 'Project chat', 'Modal chat'}
    extra = listed[remote]['extra_data']
    assert extra['last_activity_date'] == '2026-12-01T10:00:00' and extra['project'] == {'workspace_mode': 'project'}
    assert not {'team_template', 'active_agent', 'chat_config', 'running'} & extra.keys()
    messages = manager.get_memory(remote).get_messages(for_llm=False)
    assert [m['content'] for m in messages] == ['hello from modal', 'PONG']
    # Only read: the classic stores are unchanged.
    assert json.loads((home / f'default_workspace/.pantheon/memory/{local}.meta.json').read_text())[
        'extra_data']['active_agent'] == 'omicverse_expert'

    # The user deletes an imported chat; the next boot stages again (one more
    # classic chat meanwhile). The deleted one stays deleted.
    for suffix in ('.meta.json', '.jsonl'):
        (store / f'{remote}{suffix}').unlink()
    later = classic_chat(home / 'default_workspace/.pantheon/memory', 'Later chat', 'back on classic')
    assert stage(home, url='http://hub/api/user-state', token='u:mac')
    assert importer.import_new(skip={in_project}) == 1
    assert sorted(MemoryManager(store).list_memories()) == sorted([local, in_project, later])


def test_a_failed_hub_read_keeps_the_previous_stage(tmp_path, monkeypatch):
    home = tmp_path / 'workspace'
    first = classic_chat(home / '.pantheon/memory', 'Root layout chat', 'hi')
    monkeypatch.setattr(classic_import, '_fetch', lambda url, token: None)
    assert stage(home, url='http://hub', token='t')
    manifest = (home / '.classic-state/manifest.json').read_text()

    def down(url, token):
        raise OSError('hub unreachable')
    monkeypatch.setattr(classic_import, '_fetch', down)
    assert not stage(home, url='http://hub', token='t')
    assert (home / '.classic-state/manifest.json').read_text() == manifest
    assert (home / f'.classic-state/memory/{first}.jsonl').is_file()
    assert not list(home.glob('.classic-state.*'))


@pytest.mark.asyncio
async def test_the_agent_app_imports_before_it_lists_and_only_on_the_brain(tmp_path):
    home = tmp_path / 'workspace'
    chat = classic_chat(home / 'default_workspace/.pantheon/memory', 'Old', 'hi')
    store = tmp_path / 'data/conversations/projects/default'
    default = SimpleNamespace(path='/workspace/default')
    app_data = SimpleNamespace(root=tmp_path / 'data', project_memory_dir=lambda path: str(store),
                               projects=SimpleNamespace(default_project=default, active_project=default))
    owner = SimpleNamespace(app_data=app_data, _retiring_chats=set(), classic_stage=home / '.classic-state')
    owner._classic_chats = lambda: NativeAgentApplication._classic_chats(owner)
    # No stage on this node (a desktop, or the brain before staging finished).
    assert await NativeAgentApplication.import_classic_chats(owner) == 0
    assert stage(home, url='', token='')
    assert await NativeAgentApplication.import_classic_chats(owner) == 1
    assert (store / f'{chat}.jsonl').is_file()
