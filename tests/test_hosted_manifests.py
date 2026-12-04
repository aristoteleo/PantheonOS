"""The controller hosts some Apps with manifests it embeds (os/internal/hosted).

An Agent App release set builds the same Apps and refuses to assemble when a
built manifest differs from the embedded one, so a change to one of these Apps
must update its embedded copy in the same commit. This catches it there.
"""
import json
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
HOSTED = ROOT / 'os/internal/hosted/manifests'


def _fleet(out):
    from pantheonos.appkit.builtin.fleet.build_managed import build
    build(out, 'linux-amd64')


def _allocator(out):
    from pantheonos.appkit.allocator_package import build_package
    build_package(out, 'linux-amd64')


def _access(out):
    from pantheonos.models.access_package import build_package
    build_package(out, 'linux-amd64')


@pytest.mark.parametrize('builder, service', [
    (_fleet, 'fleet'),
    (_allocator, 'dependency-binding'),
    (_access, 'model-services-control'),
])
def test_a_controller_hosted_app_matches_its_embedded_manifest(tmp_path, builder, service):
    builder(tmp_path / 'app')
    built = json.loads((tmp_path / 'app/app.json').read_text())
    assert built == json.loads((HOSTED / f'{service}.json').read_text()), (
        f'copy the built app.json to os/internal/hosted/manifests/{service}.json')
