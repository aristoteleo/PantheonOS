"""A Fleet-deployed Connector registers itself in the owner's Hub model directory."""
import importlib.util
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

ROOT = Path(__file__).parents[1] / 'apps/model-service'


@pytest.fixture
def directory(monkeypatch):
    monkeypatch.syspath_prepend(str(ROOT))
    spec = importlib.util.spec_from_file_location('connector_directory', ROOT / 'directory.py')
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    yield module
    sys.modules.pop('server', None)


class FakeHub:
    def __init__(self):
        self.rows, self.routes, self.writes = {}, {}, []

    def request(self, method, path, body=None):
        self.writes.append((method, path)) if method == 'PUT' else None
        if path == '':
            return {'deployments': list(self.rows.values())}
        if path == '/routes':
            return {'routes': list(self.routes.values())}
        if path.startswith('/routes/'):
            assert body['revision'] == self.routes.get(body['route_id'], {}).get('revision', 0)
            self.routes[body['route_id']] = {**body, 'revision': body['revision'] + 1}
            return self.routes[body['route_id']]
        current = self.rows.get(path[1:])
        assert body['revision'] == (current or {}).get('revision', 0)
        self.rows[path[1:]] = {**body, 'revision': body['revision'] + 1}
        return self.rows[path[1:]]


def connector(tmp_path, offered):
    return SimpleNamespace(data=tmp_path, revision='r' * 64, config={'engine': 'api'},
                           activity_status=lambda: {'accepting': True},
                           discover=lambda: {'models': [{'id': m, 'reported': r} for m, r in offered.items()]})


def configuration(generation=2, node='brain'):
    return SimpleNamespace(node_id=node, instance_id='i-conn', revision='a' * 64, generation=generation)


VALUE = {'deployment_id': 'platform', 'name': 'Platform models',
         'models': [{'id': 'claude', 'required': True},
                    {'id': 'glm', 'suggested': {'context': 128000, 'tools': True}},
                    {'id': 'no-tools', 'suggested': {'context': 8000, 'tools': False}}],
         'routes': {'tier-high': ['claude', 'glm'], 'tier-low': ['missing']}}
OFFERED = {'claude': {'context': 200000, 'tools': True}, 'glm': {}, 'no-tools': {}}


def registration(directory, tmp_path, hub, **kw):
    r = directory.Registration(connector(tmp_path, OFFERED), configuration(**kw), VALUE,
                               SimpleNamespace(endpoint='https://hub.test/api/model-services', key='k'), log=lambda _: None)
    r.hub = hub
    return r


def test_registers_running_instance_catalog_and_tier_routes(directory, tmp_path):
    hub = FakeHub()
    registration(directory, tmp_path, hub).sync()
    row = hub.rows['platform']
    assert row['binding'] == {'node_id': 'brain', 'instance_id': 'i-conn', 'revision': 'a' * 64, 'generation': 2,
                              'component': 'backend', 'port': 'http'}
    assert row['state'] == 'ready' and row['config_revision'] == 'r' * 64
    assert [m['id'] for m in row['models']] == ['claude', 'glm']  # no-tools is not an Agent model
    route = hub.routes['tier-high']
    assert route['name'] == 'High' and [c['model_id'] for c in route['candidates']] == ['claude', 'glm']
    assert route['allowed_nodes'] == ['brain'] and 'tier-low' not in hub.routes


def test_restart_keeps_owner_choices_and_follows_the_new_node(directory, tmp_path):
    hub = FakeHub()
    registration(directory, tmp_path, hub).sync()
    # The owner withdraws glm, renames the service and edits the route.
    row = hub.rows['platform']
    hub.rows['platform'] = {**row, 'name': 'Mine', 'models': [m for m in row['models'] if m['id'] != 'glm']}
    hub.routes['tier-high']['candidates'] = hub.routes['tier-high']['candidates'][:1]
    registration(directory, tmp_path, hub, generation=4, node='sandbox').sync()
    row = hub.rows['platform']
    assert [m['id'] for m in row['models']] == ['claude'] and row['name'] == 'Mine'
    assert row['binding']['generation'] == 4 and row['node_id'] == 'sandbox'
    route = hub.routes['tier-high']
    assert len(route['candidates']) == 1 and route['allowed_nodes'] == ['sandbox']


def test_unchanged_registration_writes_nothing(directory, tmp_path):
    hub = FakeHub()
    registration(directory, tmp_path, hub).sync()
    hub.writes.clear()
    registration(directory, tmp_path, hub).sync()
    assert hub.writes == []


def test_missing_required_model_is_retried_not_published(directory, tmp_path):
    hub = FakeHub()
    r = directory.Registration(connector(tmp_path, {'glm': {}}), configuration(), VALUE,
                               SimpleNamespace(endpoint='https://hub.test/api/model-services', key='k'), log=lambda _: None)
    r.hub = hub
    with pytest.raises(RuntimeError, match='required model claude'):
        r.sync()
    assert hub.rows == {}


def test_credential_must_be_bound_to_the_directory_api(directory, tmp_path):
    with pytest.raises(ValueError, match='api/model-services'):
        directory.Registration(connector(tmp_path, OFFERED), configuration(), VALUE,
                               SimpleNamespace(endpoint='https://hub.test/v1', key='k'))


def test_explicit_image_model_is_published_with_its_operation(directory, tmp_path):
    hub = FakeHub()
    value = {'deployment_id': 'local', 'name': 'Selected model service',
             'models': [{'id': 'claude', 'required': True}, {'id': 'pics', 'required': True, 'operations': ['image']}]}
    r = directory.Registration(connector(tmp_path, {'claude': {'context': 200000, 'tools': True}, 'pics': {}}),
                               configuration(), value,
                               SimpleNamespace(endpoint='http://127.0.0.1:9/api/model-services', key='k'), log=lambda _: None)
    r.hub = hub
    r.sync()
    models = {m['id']: m for m in hub.rows['local']['models']}
    assert models['pics']['operations'] == ['image'] and 'context' not in models['pics']
    assert models['claude']['operations'] == ['text']
    with pytest.raises(ValueError):
        directory.validate({**value, 'models': [{'id': 'x', 'operations': ['video']}]})


def test_unlisted_models_still_bind_the_running_instance(directory, tmp_path):
    """A service that refuses its model list (spent budget) must not leave the row on an instance that is gone."""
    hub = FakeHub()
    registration(directory, tmp_path, hub).sync()
    hub.rows['platform'] = {**hub.rows['platform'], 'name': 'Mine'}
    published = hub.rows['platform']['models']
    r = registration(directory, tmp_path, hub, generation=5, node='sandbox')

    def refused():
        raise OSError('HTTP Error 422: Unprocessable Entity')
    r.connector.discover = refused
    hub.writes.clear()
    with pytest.raises(directory.Unread, match='did not list its models .*422'):
        r.sync()  # still an error: the caller keeps retrying until the list is read
    row = hub.rows['platform']
    assert row['binding']['generation'] == 5 and row['node_id'] == 'sandbox' and row['state'] == 'ready'
    assert row['models'] == published and row['name'] == 'Mine'
    assert hub.routes['tier-high']['allowed_nodes'] == ['sandbox']
    # The retry writes nothing more while the list stays unread, and the owner's record of offers is untouched.
    hub.writes.clear()
    with pytest.raises(directory.Unread):
        r.sync()
    assert hub.writes == [] and r.offered() == {'claude', 'glm'}
    # Once the service answers, the full registration runs.
    r.connector.discover = lambda: {'models': [{'id': m, 'reported': v} for m, v in OFFERED.items()]}
    r.sync()
    assert [m['id'] for m in hub.rows['platform']['models']] == ['claude', 'glm']


def test_unlisted_models_publish_nothing_for_a_first_registration(directory, tmp_path):
    hub = FakeHub()
    r = registration(directory, tmp_path, hub)

    def refused():
        raise OSError('HTTP Error 422: Unprocessable Entity')
    r.connector.discover = refused
    with pytest.raises(OSError):
        r.sync()
    assert hub.rows == {} and hub.routes == {}
