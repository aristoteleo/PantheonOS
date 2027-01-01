"""Fleet model connector. Stdlib only; engines and credentials stay on the node.

Attached engines remain externally owned. Explicit managed deployments also
offer separate authenticated preparation/model jobs. Inference grants cannot
configure services or manage engines, downloads or model memory.
"""
import argparse
import hashlib
import json
import os
import secrets
import re
import select
from pathlib import Path, PureWindowsPath
import socket
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from http.client import HTTPException, HTTPConnection, HTTPSConnection
from urllib.error import HTTPError
from urllib.parse import urlsplit
from urllib.request import Request, build_opener, HTTPRedirectHandler



CONTEXT_FIELDS = ('context_length', 'max_model_len', 'context_window', 'max_context_length',
                  'max_input_tokens', 'input_token_limit', 'max_seq_len')


# Words of a service's answer once the budget of its account or key is spent.
BUDGET_MARKS = ('budget has been exceeded', 'exceeded budget', 'budget_exceeded', 'budget exceeded',
                'exceededbudget', 'max budget', 'insufficient_quota', 'insufficient credits')
BUDGET_SPENT = 'The budget of this model service is used up'


def refusal(status, body=b''):
    """What a consumer is told when the service refuses a call.

    The service's own answer is not passed on (it may name accounts or keys):
    only that it refused, and that the budget is spent when it says so, which
    the person can act on."""
    text = bytes(body[:4096]).decode('utf-8', 'replace').lower()
    if any(mark in text for mark in BUDGET_MARKS):
        return {'error': BUDGET_SPENT, 'code': 'budget_spent'}
    return {'error': f'Model endpoint rejected the request (HTTP {status})'}


def reported_capabilities(row):
    """Context and capabilities a service states about a model (never guessed)."""
    out = {}
    for key in CONTEXT_FIELDS:
        value = row.get(key)
        if type(value) is int and 256 <= value <= 1 << 24:
            out['context'] = value
            break
    else:
        nested = (row.get('top_provider') or {}).get('context_length') if isinstance(row.get('top_provider'), dict) else None
        if type(nested) is int and 256 <= nested <= 1 << 24:
            out['context'] = nested
    params = row.get('supported_parameters')
    if isinstance(params, list):
        out['tools'] = 'tools' in params
        out['reasoning'] = 'reasoning' in params or 'include_reasoning' in params
    capabilities = row.get('capabilities')
    if isinstance(capabilities, list):
        out['tools'] = 'tools' in capabilities
        out['reasoning'] = 'thinking' in capabilities
        out['vision'] = 'vision' in capabilities
        # Ollama lists 'completion' for chat models and 'embedding' for embedders.
        if 'embedding' in capabilities and 'completion' not in capabilities:
            out['operations'] = ['embedding']
        elif 'completion' in capabilities:
            out['operations'] = ['text']
    elif isinstance(capabilities, dict):
        for key, name in (('tools', 'tools'), ('reasoning', 'reasoning'), ('vision', 'vision')):
            if isinstance(capabilities.get(name), bool):
                out[key] = capabilities[name]
    modalities = (row.get('architecture') or {}).get('input_modalities') if isinstance(row.get('architecture'), dict) else None
    if isinstance(modalities, list):
        out['vision'] = 'image' in modalities
    return out

class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


def validate_config(value):
    if set(value) - {'engine', 'endpoint', 'credential_file', 'secret_ref'}:
        raise ValueError('Unsupported connector configuration')
    engine = value.get('engine')
    if engine not in {'ollama', 'lmstudio', 'sglang', 'speaches', 'api'}:
        raise ValueError('Choose Ollama, LM Studio, SGLang, Speaches or an API endpoint')
    endpoint = str(value.get('endpoint', '')).rstrip('/')
    p = urlsplit(endpoint)
    if (p.scheme not in {'http', 'https'} or not p.hostname or p.username or p.password
            or p.query or p.fragment):
        raise ValueError('Use an HTTP(S) endpoint without credentials, query or fragment')
    local = p.hostname in {'localhost', '127.0.0.1', '::1'}
    if engine != 'api' and not local:
        raise ValueError('An attached local engine must use a loopback endpoint on the selected node')
    if p.scheme != 'https' and not local:
        raise ValueError('Remote API endpoints require HTTPS')
    secret_ref = value.get('secret_ref', '')
    if secret_ref and (not isinstance(secret_ref, str) or not re.fullmatch(r'node-secret://[a-z][a-z0-9_-]{0,63}', secret_ref)):
        raise ValueError('Use a node credential reference such as node-secret://openrouter')
    credential = value.get('credential_file', '')
    if secret_ref and credential:
        raise ValueError('Choose a named credential or a legacy credential file, not both')
    if credential and (not isinstance(credential, str) or not
                       (Path(credential).is_absolute() or PureWindowsPath(credential).is_absolute())):
        raise ValueError('Credential file must be an absolute path on the selected node')
    # The API prefix is part of the endpoint, e.g. localhost:1234/v1.
    if not p.path.rstrip('/'):
        endpoint += '/v1'
    config = {'engine': engine, 'endpoint': endpoint, 'credential_file': credential}
    if secret_ref:
        config['secret_ref'] = secret_ref
    return config


def configuration_revision(config):
    return hashlib.sha256(json.dumps(config, sort_keys=True).encode()).hexdigest()


class Connector:
    def __init__(self, data):
        self.data = Path(data)
        self.data.mkdir(parents=True, exist_ok=True)
        self.path = self.data / 'connector.json'
        self.lock = threading.RLock()
        self.changed = threading.Condition(self.lock)
        self.calls = {}
        self.queue = []
        self.queue_capacity = 32
        self.queue_timeout = 30
        self.maintenance = False
        self.lifetime_error = ''
        self.accepting = True
        self.drain_epoch = 0
        self.control = secrets.token_urlsafe(32)
        # A model inference grant is not permission to configure an endpoint,
        # download weights or load/unload models. Only Fleet owner RPC carries
        # this generation-bound node-local credential; it is never proxied on.
        self.rpc_token = os.environ.get('PANTHEON_APP_RPC_TOKEN') or secrets.token_urlsafe(32)
        self.run_id = secrets.token_hex(16)
        self.slots = threading.BoundedSemaphore(48)
        self.config = json.loads(self.path.read_text()) if self.path.exists() else None
        # A saved endpoint is not proof that its engine still belongs to us.
        # Owner recovery verifies the Fleet binding before configure/resume;
        # until then a restarted owned connector must neither preload nor run.
        self.lifetime_pending = bool((self.config or {}).get('managed'))
        # Models this connector has served, so stopping can release them from an
        # attached engine (the owner's Ollama app keeps a used model loaded).
        self.served_models = set()
        self._downloads = None
        self._engine_downloads = None
        self._model_control = None
        self._snapshots = None
        self._speech_models = None
        self._diffusion_models = None
        self._llm_models = None
        self._media_store = None
        self._inference_jobs = None
        self.media_transfers = 0
        self._modules = {}
        self._probe_lock = threading.Lock()
        self._probe = None
        self.activity = self.module('activity').Activity(self.data, self.lock)
        self.idle = self.module('idle').IdleGuard(self)
        if (self.data / 'media/media.sqlite3').exists():
            # Recover acknowledged video work and its capacity reservation before
            # serving health/admission, not on the first optional history read.
            self.inference_jobs()

    @property
    def capacity(self):
        return (self.config or {}).get('managed', {}).get('parallel', 4)

    def running_calls(self):
        return [c for c in self.calls.values() if c.get('state') == 'running']

    def activity_status(self):
        with self.lock:
            return {'protocol': 1, 'requests': self.activity.list(), 'active_calls': len(self.running_calls()),
                    'queued_calls': len(self.queue), 'capacity': self.capacity,
                    'queue_capacity': self.queue_capacity, 'queue_timeout_seconds': self.queue_timeout,
                    'lifetime_error': self.lifetime_error,
                    'lifetime_pending': self.lifetime_pending, 'maintenance': self.maintenance,
                    'accepting': self.accepting and not self.maintenance and not self.lifetime_pending,
                    'engine_idle': self.idle.status(),
                    'history_limit': self.activity.HISTORY}

    def admit(self, request_id, call, disconnected):
        """FIFO admission; cancellation/drain/disconnect never reach the engine."""
        deadline = call['started'] + self.queue_timeout
        with self.changed:
            while True:
                gone = disconnected()
                if call['cancelled'] or not self.accepting or gone:
                    call.setdefault('reason', 'client_disconnected' if gone else
                                    'service_draining' if not self.accepting else 'cancelled')
                    call['cancelled'] = True
                    return 409, 'Request cancelled before submission'
                if rejected := self.admission_error(call):
                    return rejected
                if time.monotonic() >= deadline:
                    call['reason'] = 'queue_timeout'
                    return 429, 'Model request queue wait expired; no inference was submitted'
                running = self.running_calls()
                same_model = not (self.config or {}).get('managed') or all(c['model'] == call['model'] for c in running)
                if self.queue[0] == request_id and len(running) < self.capacity and same_model:
                    self.queue.pop(0)
                    call['state'] = 'running'
                    call['queue_ms'] = round((time.monotonic() - call['started']) * 1000)
                    self.activity.update(request_id, state='running', started_at=time.time(), queue_ms=call['queue_ms'])
                    self.changed.notify_all()
                    return None
                self.changed.wait(.1)

    def admission_error(self, call):
        """Deployment-specific live checks, repeated while a request queues."""
        return None

    def module(self, name):
        with self.lock:
            if name not in self._modules:
                from importlib.util import spec_from_file_location, module_from_spec
                spec = spec_from_file_location('fleet_model_' + name, Path(__file__).with_name(name + '.py'))
                module = module_from_spec(spec)
                spec.loader.exec_module(module)
                self._modules[name] = module
            return self._modules[name]

    def media_store(self):
        with self.lock:
            if self._media_store is None:
                self._media_store = self.module('media_artifacts').MediaArtifacts(self.data / 'media')
            return self._media_store

    def inference_jobs(self):
        with self.lock:
            if self._inference_jobs is None:
                self._inference_jobs = self.module('inference_jobs').Jobs(self)
                self._inference_jobs.videos.restore()
            return self._inference_jobs

    def engine_downloads(self):
        with self.lock:
            if self._engine_downloads is None:
                downloads = self.downloads()
                artifacts, engines = self.module('artifacts'), self.module('engines')
                root = downloads.cache.root.parent
                scope = os.environ.get('PANTHEON_APP_SCOPE', '')
                engine_scope = 'engine-' + scope.removeprefix('model-')
                self._engine_downloads = artifacts.DownloadJobs(downloads.directory / 'engines',
                    engines.EngineCache(root, downloads.cache, artifacts.file_lock, artifacts.atomic_json, engine_scope))
            return self._engine_downloads

    def engine_catalog(self):
        engines = self.module('engines')
        root = Path(os.environ.get('PANTHEON_APP_CACHE') or self.data / 'cache')
        scope = 'engine-' + os.environ.get('PANTHEON_APP_SCOPE', '').removeprefix('model-')
        return {'recipes': [{**r, 'prepared': bool(engines.prepared(root, r, scope, verify_files=False)),
                             'unavailable_reason': engines.requirement(r)} for r in engines.catalog()
                            if engines.native_platform() in r['platforms']]}

    def prepare_engine(self, recipe_id, resume=False):
        engines = self.module('engines')
        selected = engines.recipe(recipe_id)
        if selected.get('runtime') == 'container':
            raise ValueError('Fleet prepares the pinned container when the service starts')
        if selected.get('runtime') == 'preinstalled':
            raise ValueError('This engine is provided by the node image; nothing to download')
        if error := engines.requirement(selected):
            raise ValueError(error)
        return {'job_id': self.engine_downloads().submit(recipe_id, selected['source'], resume=resume)}

    def snapshot_jobs(self):
        with self.lock:
            if self._snapshots is None:
                downloads, artifacts = self.downloads(), self.module('artifacts')
                self._snapshots = artifacts.DownloadJobs(downloads.directory / 'snapshots',
                    self.module('snapshots').SnapshotCache(downloads.cache.root.parent, artifacts))
            return self._snapshots

    def prepare_snapshot(self, artifact_job_id, resume=False):
        downloads = self.downloads()
        with downloads.mutex:
            row = downloads.db.execute('SELECT source,state FROM jobs WHERE id=?', (artifact_job_id,)).fetchone()
        if not row or row[1] != 'ready':
            raise ValueError('Choose a verified model download')
        source = json.loads(row[0])
        if source['format'] != 'safetensors.tar.gz':
            raise ValueError('SGLang requires a safetensors.tar.gz model bundle')
        return {'job_id': self.snapshot_jobs().submit(source['sha256'], source, resume=resume)}

    def speech_models(self, action='catalog', model_id='', resume=False):
        return self.pinned_models('speech', action, model_id, resume)

    def diffusion_models(self, action='catalog', model_id='', resume=False):
        return self.pinned_models('diffusion', action, model_id, resume)

    def llm_models(self, action='catalog', model_id='', resume=False, manifest=None):
        if manifest is not None:
            # A custom model pinned by the Agent; stored on the node under its id.
            if not isinstance(manifest, dict) or manifest.get('id') != model_id:
                raise ValueError('Custom model manifest must match its id')
            self.module('llm_models').register(manifest)
        return self.pinned_models('llm', action, model_id, resume)

    def pinned_models(self, family, action, model_id, resume):
        if family not in {'speech', 'diffusion', 'llm'}:
            raise ValueError('Unsupported pinned model family')
        if action not in {'catalog', 'status', 'prepare', 'jobs', 'cancel', 'forget'}:
            raise ValueError('Unsupported pinned model preparation action')
        module = self.module(family + '_models')
        root = Path(os.environ.get('PANTHEON_APP_CACHE') or self.data / 'cache')
        if action == 'catalog':
            return {'models': [{k: item[k] for k in ('id', 'model', 'revision', 'operation', 'minimum_memory_bytes')}
                               | {'size': module.source(item)['size']} for item in module.catalog()]}
        selected = module.model(model_id) if action != 'jobs' else None
        if action == 'status':
            record = module.prepared(root, model_id)
            return {'ready': bool(record), 'model': selected['model'], 'revision': selected['revision'],
                    'sha256': module.source(selected)['sha256'],
                    'minimum_memory_bytes': selected['minimum_memory_bytes']}
        with self.lock:
            attribute = '_' + family + '_models'
            jobs = getattr(self, attribute)
            if jobs is None:
                downloads, artifacts = self.downloads(), self.module('artifacts')
                cache = getattr(module, {'speech': 'SpeechModelCache', 'diffusion': 'DiffusionModelCache',
                                         'llm': 'LanguageModelCache'}[family])
                jobs = artifacts.DownloadJobs(downloads.directory / (family + '-models'),
                    cache(root, artifacts, blob_cache=downloads.cache))
                setattr(self, attribute, jobs)
        if action == 'jobs':
            return {'jobs': jobs.list()}
        if action == 'prepare':
            source = module.source(selected)
            # A finished job under this id for an older snapshot identity (e.g. after
            # the identity scheme changed) is replaced; a running one is left alone.
            old = next((j for j in jobs.list() if j['job_id'] == model_id), None)
            if (old and old['artifact'].get('sha256') != source['sha256']
                    and old['state'] in {'ready', 'failed', 'cancelled'}):
                jobs.forget(model_id)
            return {'job_id': jobs.submit(model_id, source, resume=resume)}
        if action == 'cancel':
            return {'cancelled': jobs.cancel(model_id)}
        jobs.forget(model_id)
        return {'ok': True}

    def downloads(self):
        with self.lock:
            if self._downloads is None:
                # Load by package path for both immutable Fleet artifacts and
                # embedded test/import contexts; no third-party dependency.
                module = self.module('artifacts')
                root = Path(os.environ.get('PANTHEON_APP_CACHE') or self.data / 'cache')
                scope = os.environ.get('PANTHEON_APP_SCOPE', 'app')
                import re
                if not re.fullmatch('[a-z0-9][a-z0-9_-]{0,79}', scope):
                    raise ValueError('Invalid deployment scope')
                self._downloads = module.DownloadJobs(root / 'tasks' / scope, module.ArtifactCache(root / 'blobs'))
            return self._downloads

    @property
    def revision(self):
        return configuration_revision(self.config)

    def model_control(self):
        with self.lock:
            if not (self.config or {}).get('managed'):
                raise ValueError('Model management is only enabled for an owned engine')
            if self._model_control is None:
                self._model_control = self.module('model_control').ModelControl(self)
            return self._model_control

    def configuration(self, config, managed=None):
        config = validate_config(config)
        if managed is not None:
            if config.get('secret_ref'):
                raise ValueError('Named credentials are for attached services; owned engines use their managed endpoint')
            config['managed'] = self.module('model_control').management_config(managed,
                config['engine'], os.environ.get('PANTHEON_APP_SCOPE', ''), self.module('engines'))
        return config

    def preview_configuration(self, config, managed=None):
        value = self.configuration(config, managed)
        return {'config_revision': configuration_revision(value)}

    def resume(self, config_revision):
        with self.lock:
            if self.idle.blocked:
                raise ValueError('Resolve the engine idle operation before normal recovery')
            if not self.config or config_revision != self.revision:
                raise ValueError('Configuration changed; recovery must verify it before resuming')
            if self.calls or self.maintenance:
                raise ValueError('Wait for active requests before resuming the service')
            epoch = self.drain_epoch
            self.accepting = False
            self.maintenance = True
        if not self.finish_idle(restore_preload=True):
            raise ValueError(self.lifetime_error)
        with self.lock:
            if epoch != self.drain_epoch or config_revision != self.revision:
                raise ValueError('Service changed or was drained during recovery; inspect it before resuming')
            self.idle.recovered()
            self.accepting = True
            self.idle.used()
            self.changed.notify_all()
            return {'config_revision': self.revision, 'accepting': True}

    def configure(self, config, managed=None, expected_revision=None):
        config = self.configuration(config, managed)
        with self.lock:
            if self.idle.blocked:
                raise ValueError('Resolve the engine idle operation before reconfiguring')
            if expected_revision is not None and expected_revision != self.revision:
                raise ValueError('Configuration changed; refresh before configuring the service')
            if self.calls or self.maintenance or self.media_transfers:
                raise ValueError('Wait for active requests before changing the service')
            if ((self.config or {}).get('managed') and self.model_control().preload.snapshot()['model_id']
                    and (config.get('managed', {}).get('load_policy') != 'resident'
                         or config['engine'] != self.config['engine'])):
                raise ValueError('Disable preloading before changing the resident policy or engine family')
            self.store_configuration(config)
            cleanup = self.lifetime_pending
            self.maintenance = cleanup
            revision = self.revision
        if cleanup and not self.finish_idle(restore_preload=True):
            raise ValueError(self.lifetime_error)
        return {'config_revision': revision}

    def store_configuration(self, config):
        """Internal only: caller holds admission lock and owns the transition."""
        self.module('idle').atomic_json(self.path, config)
        self.config = config
        self.lifetime_pending = bool(config.get('managed'))
        self._probe = None
        self.idle.used()

    def finish_idle(self, *, restore_preload=False):
        """Release an idle owned batch, with maintenance already fenced by caller."""
        error = ''
        failure = 'Idle model unload was not confirmed. Inspect the owned engine state and resume recovery.'
        try:
            if (self.config or {}).get('managed', {}).get('load_policy') == 'on_demand':
                self.model_control().release_idle()
            if restore_preload and (self.config or {}).get('managed'):
                failure = 'Model preload recovery was not confirmed. Inspect model operations and the owned engine, then resume recovery.'
                self.model_control().preload.restore()
        except Exception:
            error = failure
        finally:
            with self.lock:
                self.lifetime_error = error
                self.lifetime_pending = bool(error)
                self.maintenance = False
                self._probe = None
                self.idle.used()
                self.changed.notify_all()
        return not error

    def request_spec(self, path, payload=None, *, config=None):
        config = self.config if config is None else config
        if not config:
            raise ValueError('Configure the connector first')
        headers = {'Content-Type': 'application/json', 'Accept-Encoding': 'identity'}
        file = config.get('credential_file')
        if config.get('secret_ref'):
            headers['Authorization'] = 'Bearer ' + self.module('credentials').read(config['secret_ref'], config['endpoint'])
        elif file:
            # A reference, never a key copied into the App artifact or registry.
            with open(file, 'r') as stream:
                key = stream.read(8193).strip()
            if not key or len(key) > 8192 or '\n' in key or '\r' in key:
                raise ValueError('Invalid node credential file')
            headers['Authorization'] = 'Bearer ' + key
        return Request(config['endpoint'] + path, headers=headers,
                       data=json.dumps(payload).encode() if payload is not None else None)

    def request(self, path, payload=None, *, config=None, timeout=120):
        req = self.request_spec(path, payload, config=config)
        return build_opener(NoRedirect).open(req, timeout=timeout)

    def inference_request(self, path, payload, call, *, body=None, content_type=None, content_length=None, method='POST'):
        if method not in {'POST', 'GET'}:
            raise ValueError('Unsupported inference method')
        req = self.request_spec(path, payload)
        url = urlsplit(req.full_url)
        connection = (HTTPSConnection if url.scheme == 'https' else HTTPConnection)(url.hostname, url.port, timeout=20)
        with self.lock:
            call['connection'] = connection
        if call['cancelled']:
            raise ConnectionAbortedError('Request cancelled')
        connection.connect()
        connection.sock.settimeout(120)
        if call['cancelled']:
            raise ConnectionAbortedError('Request cancelled')
        if body is not None:
            req.headers['Content-type'] = content_type
            req.headers['Content-length'] = str(content_length)
        connection.request(method, url.path, body=req.data if body is None else body, headers=req.headers)
        return connection.getresponse()

    def discover(self):
        with self.lock:
            if self.idle.blocked:
                raise ValueError('Wake the owned engine before model discovery')
            revision = self.revision
            config = dict(self.config or {})
        if config.get('managed'):
            state = self.model_control().status()
            if state.get('observation_error'):
                raise ValueError('Owned engine model discovery is temporarily unavailable')
            models = []
            for m in state['models']:
                entry = {'id': m['id']}
                # The owned engine enforces its configured context: that is the real limit.
                reported = reported_capabilities(m)
                context = m.get('context_length') or (config['managed'] or {}).get('context_length')
                if type(context) is int and context > 0:
                    reported['context'] = context
                if reported:
                    entry['reported'] = dict(reported, source='engine')
                models.append(entry)
            return {'models': models, 'config_revision': revision}
        # A slow metadata endpoint must not hold the cancellation/admission lock.
        with self.request('/models', config=config, timeout=10) as response:
            body = response.read(2 * 1024 * 1024 + 1)
        if len(body) > 2 * 1024 * 1024:
            raise ValueError('Model catalog is too large')
        rows = json.loads(body).get('data', [])
        # Never guess capabilities from model names: report only what the
        # service itself states (context fields, capability lists).
        models = []
        for row in rows:
            if not (isinstance(row, dict) and isinstance(row.get('id'), str) and 0 < len(row['id']) <= 200):
                continue
            entry = {'id': row['id']}
            if reported := reported_capabilities(row):
                entry['reported'] = dict(reported, source='service')
            models.append(entry)
        models = models[:1000]
        try:
            self.native_reports(config, models)
        except Exception:
            pass  # Native metadata is optional; the OpenAI-compatible listing stands.
        return {'models': models, 'config_revision': revision}

    def native_reports(self, config, models):
        """Ollama and LM Studio state context/capabilities on their native APIs."""
        engine = config.get('engine')
        if engine not in {'ollama', 'lmstudio'} or not str(config.get('endpoint', '')).endswith('/v1'):
            return
        root = dict(config, endpoint=config['endpoint'][:-3])
        missing = [m for m in models if 'context' not in m.get('reported', {})][:50]
        if engine == 'lmstudio':
            with self.request('/api/v0/models', config=root, timeout=5) as response:
                rows = {r.get('id'): r for r in json.loads(response.read(2 * 1024 * 1024)).get('data', [])}
            for m in missing:
                row = rows.get(m['id']) or {}
                reported = reported_capabilities(row)
                if row.get('type') == 'vlm':
                    reported['vision'] = True
                if row.get('type') in {'llm', 'vlm', 'embeddings'}:
                    reported['operations'] = ['embedding'] if row['type'] == 'embeddings' else ['text']
                if reported:
                    m['reported'] = dict(m.get('reported', {}), **reported, source='service')
            return
        for m in missing:
            with self.request('/api/show', {'model': m['id']}, config=root, timeout=5) as response:
                show = json.loads(response.read(4 * 1024 * 1024))
            info = show.get('model_info') or {}
            context = next((v for k, v in info.items() if k.endswith('.context_length') and type(v) is int), None)
            reported = reported_capabilities({'capabilities': show.get('capabilities')})
            if context:
                reported['context'] = context
            if reported:
                m['reported'] = dict(m.get('reported', {}), **reported, source='service')

    def cancel(self, request_id, *, reason='cancelled'):
        if not isinstance(request_id, str) or not re.fullmatch(r'[A-Za-z0-9_-]{1,100}', request_id):
            raise ValueError('Invalid request identity')
        with self.lock:
            call = self.calls.get(request_id)
            if call:
                if call.get('video'):
                    return self.inference_jobs().videos.cancel(request_id, reason)
                call['cancelled'] = True
                call['reason'] = reason
                connection = call.get('connection')
                if connection and connection.sock:
                    try:
                        connection.sock.shutdown(socket.SHUT_RDWR)
                    except OSError:
                        pass
                upstream = call.get('upstream')
                if upstream:
                    # Unblock a read immediately, including quiet generations.
                    try:
                        upstream.fp.raw._sock.shutdown(socket.SHUT_RDWR)
                    except (AttributeError, OSError):
                        pass
                self.changed.notify_all()
            elif self.activity.create(request_id, '', '', self.revision):
                # Cancellation can beat admission over separate HTTP streams.
                self.activity.update(request_id, state='cancelled', reason='cancelled_before_admission', ended_at=time.time())
                return {'cancelled': True}
            return {'cancelled': bool(call)}

    def route_state(self):
        """Read-only bounded preflight; no model loads and no inference requests.

        A two-second cache avoids repeated engine metadata scans for concurrent
        callers. Actual admission still rechecks drain, capacity and config.
        """
        with self.lock:
            if self.idle.blocked:
                return {'protocol': 1, 'config_revision': self.revision, 'models': [],
                        'ready': False, 'active_calls': len(self.running_calls()), 'queued_calls': len(self.queue),
                        'queue_capacity': self.queue_capacity, 'capacity': self.capacity,
                        'engine_idle': self.idle.status()}
        with self._probe_lock:
            revision = self.revision
            if not self._probe or self._probe[0] != revision or self._probe[1] < time.monotonic():
                if (self.config or {}).get('managed'):
                    models = [{k: m.get(k) for k in ('id', 'loaded', 'inference_ready', 'cold_load_ms', 'load_samples', 'load_measured_at')}
                              for m in self.model_control().status()['models']]
                else:
                    models = [{**m, 'loaded': None} for m in self.discover()['models']]
                self._probe = (revision, time.monotonic() + 2, models)
            models = self._probe[2]
        with self.lock:
            return {'protocol': 1, 'config_revision': revision, 'models': models,
                    'ready': bool(self.config) and self.accepting and not self.maintenance and not self.lifetime_pending,
                    'active_calls': len(self.running_calls()), 'queued_calls': len(self.queue),
                    'queue_capacity': self.queue_capacity, 'capacity': self.capacity}

    def drain(self):
        with self.lock:
            self.accepting = False
            self.drain_epoch += 1
            self.idle.stopped()
            self.changed.notify_all()
            if self.calls or self.maintenance or self.media_transfers:
                return {'status': 'waiting', 'safe_to_stop': False,
                        'message': 'Model calls, model operations or media transfers are still active'}
        self.release_attached_models()
        return {'status': 'succeeded', 'safe_to_stop': True}

    def release_attached_models(self):
        """Stopping an attached Ollama service unloads the models it served from the owner's
        Ollama app; otherwise Ollama keeps them in memory for its keep-alive (5 minutes by
        default, or indefinitely if the owner set it). Models the owner loaded themselves
        stay loaded. Managed engines are stopped as processes instead."""
        config = self.config or {}
        if (not self.served_models or config.get('managed') or config.get('engine') != 'ollama'
                or not str(config.get('endpoint', '')).endswith('/v1')):
            return
        root = dict(config, endpoint=config['endpoint'][:-3])
        try:
            with self.request('/api/ps', config=root, timeout=5) as response:
                loaded = {m.get('name') for m in json.loads(response.read(1024 * 1024)).get('models', [])}
        except Exception:
            return  # The engine is gone or unreachable; nothing to release.
        for model in sorted(self.served_models & loaded):
            try:
                with self.request('/api/generate', {'model': model, 'keep_alive': 0}, config=root, timeout=10) as response:
                    response.read(64 * 1024)
            except Exception:
                pass  # Best effort: stopping the service must not fail on the engine.


def handler(connector):
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass  # No prompts, credentials or upstream errors in process logs.

        def reply(self, status, body):
            data = json.dumps(body).encode()
            self.send_response(status)
            self.send_header('Content-Type', 'application/json')
            self.send_header('Content-Length', str(len(data)))
            self.send_header('Cache-Control', 'no-store')
            self.end_headers()
            self.wfile.write(data)

        def do_GET(self):
            if connector.module('media_http').handle(self, connector):
                return
            if connector.module('jobs_http').handle(self, connector):
                return
            if self.path == '/route-state':
                if self.headers.get('X-Model-Config') != connector.revision:
                    return self.reply(409, {'error': 'Service configuration changed'})
                try:
                    return self.reply(200, connector.route_state())
                except (ValueError, OSError, HTTPException):
                    return self.reply(503, {'error': 'The selected engine is unavailable'})
            if self.path == '/health':
                with connector.lock:
                    return self.reply(200, {'ready': True, 'active_calls': len(connector.calls),
                                            'configured': bool(connector.config), 'run_id': connector.run_id})
            self.reply(404, {'error': 'Unknown endpoint'})

        def do_POST(self):
            if connector.module('media_http').handle(self, connector):
                return
            if connector.module('jobs_http').handle(self, connector):
                return
            try:
                size = int(self.headers.get('Content-Length', '0'))
                if not 0 < size <= 2 * 1024 * 1024:
                    return self.reply(413, {'error': 'Request must be at most 2 MiB'})
                body = json.loads(self.rfile.read(size))
                if not isinstance(body, dict):
                    raise ValueError('Expected a JSON object')
                if self.path == '/rpc':
                    if not secrets.compare_digest(self.headers.get('X-Fleet-RPC-Token', ''), connector.rpc_token):
                        return self.reply(403, {'error': 'Fleet management RPC credential required; update Fleet if this is a management call'})
                    method, args = body.get('method'), body.get('args', {})
                    if method == 'configure':
                        result = connector.configure(**args)
                    elif method == 'preview_configuration':
                        result = connector.preview_configuration(**args)
                    elif method == 'resume':
                        result = connector.resume(**args)
                    elif method == 'idle_drain':
                        result = connector.idle.drain(**args)
                    elif method == 'idle_resume':
                        result = connector.idle.resume(**args)
                    elif method == 'idle_reset':
                        result = connector.idle.reset(**args)
                    elif method == 'discover':
                        result = connector.discover()
                    elif method == 'status':
                        result = {'active_calls': len(connector.calls), 'active_model_operations': int(connector.maintenance),
                                  'config_revision': connector.revision, 'recovery_protocol': 1,
                                  'accepting': connector.accepting, 'engine_idle': connector.idle.status()}
                    elif method == 'activity':
                        result = connector.activity_status()
                    elif method == 'cancel_request':
                        result = connector.cancel(args.get('request_id'))
                    elif method == 'video_recovery':
                        result = connector.module('video_recovery').recover(connector, **args)
                    elif method == 'drain':
                        result = connector.drain()
                    elif method == 'models_status':
                        result = connector.model_control().status()
                    elif method == 'models_submit':
                        result = connector.model_control().submit(**args)
                    elif method == 'models_forget':
                        connector.model_control().forget(**args)
                        result = {'ok': True}
                    elif method == 'artifacts_list':
                        result = {'jobs': connector.downloads().list()}
                    elif method == 'snapshots_prepare':
                        result = connector.prepare_snapshot(**args)
                    elif method == 'speech_models':
                        result = connector.speech_models(**args)
                    elif method == 'diffusion_models':
                        result = connector.diffusion_models(**args)
                    elif method == 'llm_models':
                        result = connector.llm_models(**args)
                    elif method == 'snapshots_jobs':
                        result = {'jobs': connector.snapshot_jobs().list()}
                    elif method == 'snapshots_cancel':
                        result = {'cancelled': connector.snapshot_jobs().cancel(**args)}
                    elif method == 'group_snapshot':
                        record = connector.module('snapshots').prepared_parallel_snapshot(
                            connector.downloads().cache.root.parent, args['sha256'], connector.module('artifacts'))
                        result = connector.module('group_model').descriptor(record)
                    elif method == 'snapshots_status':
                        record = connector.module('snapshots').snapshot(connector.downloads().cache.root.parent, args['sha256'])
                        if args.get('tensor_parallel_size', 1) != 1 and record:
                            record = connector.module('snapshots').prepared_parallel_snapshot(
                                connector.downloads().cache.root.parent, args['sha256'], connector.module('artifacts'))
                        result = {'ready': bool(record), 'estimate': connector.module('snapshots').memory_estimate(record,
                                  args['context_length'], args['parallel'], args.get('tensor_parallel_size', 1)) if record else None}
                    elif method == 'artifacts_submit':
                        result = {'job_id': connector.downloads().submit(**args)}
                    elif method == 'artifacts_cancel':
                        result = {'cancelled': connector.downloads().cancel(**args)}
                    elif method == 'artifacts_forget':
                        connector.downloads().forget(**args)
                        result = {'ok': True}
                    elif method == 'engines_catalog':
                        result = connector.engine_catalog()
                    elif method == 'engines_prepare':
                        result = connector.prepare_engine(**args)
                    elif method == 'engines_jobs':
                        result = {'jobs': connector.engine_downloads().list()}
                    elif method == 'engines_cancel':
                        result = {'cancelled': connector.engine_downloads().cancel(**args)}
                    else:
                        raise ValueError('Unknown method')
                    return self.reply(200, result)
                if self.path == '/cancel':
                    with connector.lock:
                        if self.headers.get('X-Model-Config') != connector.revision:
                            return self.reply(409, {'error': 'Service configuration changed'})
                        result = connector.cancel(body.get('request_id'))
                    return self.reply(200, result)
                if self.path == '/drain':
                    if not secrets.compare_digest(self.headers.get('X-Control-Key', ''), connector.control):
                        return self.reply(403, {'error': 'Lifecycle control credential required'})
                    return self.reply(200, connector.drain())
                if self.path not in {'/v1/chat/completions', '/v1/embeddings'}:
                    return self.reply(404, {'error': 'Unsupported model operation'})
                self.proxy(body)
            except (ValueError, TypeError):
                self.reply(400, {'error': 'Invalid connector request or configuration'})
            except (HTTPError, HTTPException, OSError):
                self.reply(502, {'error': 'Cannot reach the configured model endpoint or credential file on this node'})

        def do_PUT(self):
            if not connector.module('media_http').handle(self, connector):
                self.reply(404, {'error': 'Unknown endpoint'})

        def do_DELETE(self):
            if not (connector.module('media_http').handle(self, connector)
                    or connector.module('jobs_http').handle(self, connector)):
                self.reply(404, {'error': 'Unknown endpoint'})

        def proxy(self, body):
            request_id = self.headers.get('X-Model-Request', '')
            if not re.fullmatch(r'[A-Za-z0-9_-]{1,100}', request_id):
                return self.reply(400, {'error': 'A request id is required'})
            if not connector.slots.acquire(blocking=False):
                return self.reply(429, {'error': 'The model request queue is full'})
            call = {'cancelled': False, 'model': body.get('model'), 'state': 'queued', 'started': time.monotonic()}
            if isinstance(call['model'], str) and len(connector.served_models) < 64:
                connector.served_models.add(call['model'])
            begun, registered, submitted, complete = False, False, False, False
            deferred = None  # a length-framed reply, sent only after bookkeeping below
            first_token, first_byte, total = None, None, 0
            stop_watch = threading.Event()
            watcher = None
            outcome, reason = 'failed', 'not_submitted'
            metrics = connector.module('activity').StreamMetrics()
            def disconnected():
                try:
                    ready, _, _ = select.select([self.connection], [], [], 0)
                    return bool(ready) and not self.connection.recv(1, socket.MSG_PEEK)
                except OSError:
                    return True
            def watch_disconnect():
                while not stop_watch.wait(.1):
                    if disconnected():
                        connector.cancel(request_id, reason='client_disconnected')
                        return
            try:
                with connector.lock:
                    if not connector.accepting:
                        return self.reply(503, {'error': 'Model connector is stopping'})
                    if connector.maintenance:
                        return self.reply(503, {'error': 'An owned model operation is in progress'})
                    if connector.lifetime_pending:
                        return self.reply(503, {'error': 'Owned model memory needs recovery before new inference'})
                    if self.headers.get('X-Model-Config') != connector.revision:
                        return self.reply(409, {'error': 'Service configuration changed; refresh the model catalog'})
                    if not isinstance(call['model'], str) or not 0 < len(call['model']) <= 200:
                        return self.reply(400, {'error': 'A model identity is required'})
                    managed = (connector.config or {}).get('managed')
                    if len(connector.queue) >= connector.queue_capacity:
                        return self.reply(429, {'error': 'The model request queue is full'})
                    if not connector.activity.create(request_id, call['model'], self.path.removeprefix('/v1/'), connector.revision):
                        return self.reply(409, {'error': 'Request identity already recorded; it was not submitted again'})
                    connector.calls[request_id] = call
                    connector.queue.append(request_id)
                    connector.idle.used()
                    registered = True
                if rejected := connector.admit(request_id, call, disconnected):
                    return self.reply(rejected[0], {'error': rejected[1]})
                watcher = threading.Thread(target=watch_disconnect, daemon=True)
                watcher.start()
                if managed:
                    # Admission above fences load/unload/configure while we
                    # validate identity. Never hold the cancellation lock while
                    # waiting on an engine metadata request.
                    connector.model_control().inference_model(body, prepare=True, cancelled=lambda: call['cancelled'])
                if call['cancelled'] or disconnected():
                    call['cancelled'] = True
                    return
                try:
                    submitted = True
                    upstream = connector.inference_request(self.path.removeprefix('/v1'), body, call)
                except HTTPError as error:
                    reason = 'upstream_http_' + str(error.code)
                    return self.reply(error.code, refusal(error.code))
                with upstream:
                    if upstream.status != 200:
                        reason = 'upstream_http_' + str(upstream.status)
                        try:
                            said = upstream.read(4096)
                        except (HTTPException, OSError):
                            said = b''
                        return self.reply(upstream.status, refusal(upstream.status, said))
                    with connector.lock:
                        call['upstream'] = upstream
                    if call['cancelled']:
                        return
                    is_sse = 'text/event-stream' in upstream.headers.get('Content-Type', '')

                    def start_response(length=None):
                        self.send_response(200)
                        self.send_header('Content-Type', upstream.headers.get('Content-Type', 'application/json'))
                        self.send_header('Cache-Control', 'no-store')
                        self.send_header('X-Accel-Buffering', 'no')
                        self.send_header('X-Model-Queue-Ms', str(call['queue_ms']))
                        if length is not None:
                            self.send_header('Content-Length', str(length))
                        self.end_headers()
                    # A non-streaming body (embeddings, rerank, stream=false) is
                    # framed with Content-Length: close-delimited HTTP/1.0 bodies
                    # were truncated by the Fleet relay tunnel, which reports
                    # the node's close as an error rather than EOF.
                    # Streaming requests pass through even when an engine labels
                    # its SSE body application/json.
                    streaming = is_sse or body.get('stream') is True
                    buffered = None if streaming else []
                    if streaming:
                        start_response()
                        begun = True
                    deadline = time.monotonic() + 600
                    outcome, reason = 'unknown', 'stream_incomplete'
                    while not call['cancelled'] and time.monotonic() < deadline:
                        block = upstream.read1(16384)
                        if not block:
                            # cancel() shuts down the upstream socket to unblock
                            # read1. That EOF is not a completed JSON/embedding
                            # response, even when no socket exception is raised.
                            complete = not call['cancelled'] and ((metrics.done and not metrics.failed) if is_sse else True)
                            break
                        now = round((time.monotonic() - call['started']) * 1000)
                        if first_byte is None:
                            first_byte = now
                        total += len(block)
                        if total > 64 * 1024 * 1024:
                            reason = 'response_size_limit'
                            break
                        if is_sse:
                            metrics.feed(block)
                            if first_token is None and metrics.first_token:
                                first_token = now
                                connector.activity.update(request_id, first_token_ms=first_token, first_byte_ms=first_byte)
                        if buffered is not None:
                            buffered.append(block)
                            continue
                        self.wfile.write(block)
                        self.wfile.flush()
                        if is_sse and metrics.done:
                            complete = not metrics.failed
                            break
                    if buffered is not None:
                        begun = True
                        if complete:
                            payload = b''.join(buffered)

                            def deferred():
                                start_response(len(payload))
                                self.wfile.write(payload)
                                self.wfile.flush()
                        elif not call['cancelled']:
                            def deferred():
                                self.reply(502, {'error': 'Model endpoint response was incomplete'})
                    if complete:
                        outcome, reason = 'completed', ''
                    elif metrics.failed:
                        outcome, reason = 'failed', 'upstream_stream_error'
                    elif time.monotonic() >= deadline:
                        reason = 'stream_timeout'
            except (OSError, HTTPException):
                outcome, reason = ('unknown' if submitted else 'failed'), 'connection_lost'
                if not begun:
                    self.reply(502, {'error': 'Model endpoint unavailable on the selected node'})
            finally:
                release_idle = False
                stop_watch.set()
                if watcher:
                    watcher.join(.5)
                if connection := call.get('connection'):
                    connection.close()
                try:
                    with connector.lock:
                        if registered:
                            try:
                                connector.activity.update(request_id,
                                    state='completed' if complete else 'cancelled' if call['cancelled'] else outcome,
                                    reason='' if complete else call.get('reason', 'cancelled' if call['cancelled'] else reason),
                                    ended_at=time.time(), elapsed_ms=round((time.monotonic()-call['started'])*1000),
                                    queue_ms=call.get('queue_ms', round((time.monotonic()-call['started'])*1000)),
                                    first_byte_ms=first_byte, first_token_ms=first_token, bytes_received=total, usage=metrics.usage)
                            finally:
                                connector.calls.pop(request_id, None)
                                connector.idle.used()
                                if request_id in connector.queue:
                                    connector.queue.remove(request_id)
                                if (not connector.calls and not connector.maintenance and
                                        (connector.config or {}).get('managed', {}).get('load_policy') == 'on_demand'):
                                    connector.maintenance = True
                                    release_idle = True
                                connector.changed.notify_all()
                finally:
                    connector.slots.release()
                    if release_idle:
                        connector.finish_idle()
                    # As with the former close-delimited body, the client sees
                    # completion only after activity, admission and on-demand
                    # release are recorded.
                    if deferred is not None:
                        deferred()
    return Handler


def main(prepare=None):
    parser = argparse.ArgumentParser()
    parser.add_argument('command', choices=['start', 'ready', 'drain'])
    parser.add_argument('--data', default='.')
    args = parser.parse_args()
    endpoint_file = Path(args.data) / 'endpoint.json'
    if args.command != 'start':
        endpoint = json.loads(endpoint_file.read_text())
        port = endpoint['port']
    if args.command == 'ready':
        with build_opener().open(f'http://127.0.0.1:{port}/health', timeout=3) as response:
            assert response.status == 200 and json.load(response)['run_id'] == endpoint['run_id']
    elif args.command == 'drain':
        req = Request(f'http://127.0.0.1:{port}/drain', data=b'{}', headers={
            'Content-Type': 'application/json', 'X-Control-Key': endpoint['control']})
        with build_opener().open(req, timeout=3) as response:
            print(response.read().decode())
    else:
        connector = Connector(args.data)
        if prepare is not None:
            prepare(connector)
        server = ThreadingHTTPServer(('127.0.0.1', int(os.environ['PANTHEON_PORT_HTTP'])), handler(connector))
        fd = os.open(endpoint_file, os.O_CREAT | os.O_TRUNC | os.O_WRONLY, 0o600)
        with os.fdopen(fd, 'w') as stream:
            json.dump({'port': server.server_port, 'run_id': connector.run_id, 'control': connector.control}, stream)
        server.serve_forever()


if __name__ == '__main__':
    main()
