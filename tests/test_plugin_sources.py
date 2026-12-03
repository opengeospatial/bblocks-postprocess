"""Tests for the plugin source (pip/url) helpers shared by transform, validator and build plugins."""
import pytest

from ogc.bblocks.build_hooks import plugin as build_plugin_module
from ogc.bblocks.build_hooks.plugin import load_build_plugins
from ogc.bblocks.plugin_sources import normalize_pip, pip_to_url, plugin_source_fields

GIT_SPEC = 'rashid @ git+https://github.com/portolan-sdi/rashid@v0.4.0'
GIT_URL = 'https://github.com/portolan-sdi/rashid'


# --- pip_to_url -------------------------------------------------------------

@pytest.mark.parametrize('spec,expected', [
    ('my-package', 'https://pypi.org/project/my-package'),
    ('my-package==1.0', 'https://pypi.org/project/my-package'),
    ('my-package[extra]>=2', 'https://pypi.org/project/my-package'),
    (GIT_SPEC, GIT_URL),
    ('rashid@git+https://github.com/portolan-sdi/rashid@v0.4.0', GIT_URL),
    ('rashid[extra] @git+https://github.com/portolan-sdi/rashid', GIT_URL),
    ('my-package@1.0', 'https://pypi.org/project/my-package'),
    ('git+ssh://git@github.com/org/repo.git', 'ssh://git@github.com/org/repo'),
    ('git+ssh://git@github.com/org/repo.git@v1', 'ssh://git@github.com/org/repo'),
    ('git+https://github.com/x/y.git@main#egg=y', 'https://github.com/x/y'),
    ('git+https://github.com/x/y@feature/branch', 'https://github.com/x/y'),
    ('git+https://github.com/x/y.git@main', 'https://github.com/x/y'),
    ('https://example.com/pkg-1.0.whl', 'https://example.com/pkg-1.0.whl'),
    ('./plugins/my-plugin', None),
    ('../plugins/my-plugin', None),
    ('/abs/plugins/my-plugin', None),
    ('', None),
])
def test_pip_to_url(spec, expected):
    assert pip_to_url(spec) == expected


# --- normalize_pip ----------------------------------------------------------

@pytest.mark.parametrize('plugin,expected', [
    ({}, []),
    ({'pip': None}, []),
    ({'pip': 'a'}, ['a']),
    ({'pip': ['a', 'b']}, ['a', 'b']),
])
def test_normalize_pip(plugin, expected):
    assert normalize_pip(plugin) == expected


# --- plugin_source_fields ---------------------------------------------------

def test_no_pip_yields_no_fields():
    assert plugin_source_fields({'modules': ['m']}) == {}
    assert plugin_source_fields({'pip': []}) == {}


def test_every_pip_entry_is_an_object_with_spec_and_url():
    fields = plugin_source_fields({'pip': ['my-package==1.0', GIT_SPEC]})
    assert fields == {
        'pip': [
            {'spec': 'my-package==1.0', 'url': 'https://pypi.org/project/my-package'},
            {'spec': GIT_SPEC, 'url': GIT_URL},
        ],
    }


def test_string_pip_is_published_as_a_list():
    fields = plugin_source_fields({'pip': 'my-package'})
    assert fields == {'pip': [{'spec': 'my-package', 'url': 'https://pypi.org/project/my-package'}]}


@pytest.mark.parametrize('pip', [
    ['./plugins/my-plugin', GIT_SPEC],
    [GIT_SPEC, './plugins/my-plugin'],
    ['./plugins/a', '../plugins/b'],
])
def test_local_paths_keep_their_entry_and_never_shift_others(pip):
    fields = plugin_source_fields({'pip': pip})
    assert [e['spec'] for e in fields['pip']] == pip
    for entry in fields['pip']:
        if entry['spec'].startswith(('.', '/')):
            assert entry['url'] is None
        else:
            assert entry['url'] == GIT_URL


def test_explicit_url_is_plugin_level_and_leaves_entries_alone():
    fields = plugin_source_fields({'pip': ['./plugins/my-plugin', 'dep'],
                                   'url': 'https://example.com/my-plugin'})
    assert fields == {
        'url': 'https://example.com/my-plugin',
        'pip': [
            {'spec': './plugins/my-plugin', 'url': None},
            {'spec': 'dep', 'url': 'https://pypi.org/project/dep'},
        ],
    }


def test_explicit_url_without_pip_is_not_published():
    # Without a pip dependency there is nothing to attribute the plugin to (existing behavior).
    assert plugin_source_fields({'url': 'https://example.com/x'}) == {}


# --- all plugin kinds publish the same shape --------------------------------

PLUGIN = {'pip': ['./plugins/my-plugin', GIT_SPEC], 'url': 'https://example.com/my-plugin'}
EXPECTED = plugin_source_fields(PLUGIN)


def _source_fields(entry: dict) -> dict:
    return {k: entry[k] for k in ('pip', 'url') if k in entry}


def test_build_plugins_publish_shared_shape(tmp_path, monkeypatch):
    monkeypatch.setattr(build_plugin_module, 'read_plugin_entries',
                        lambda section: [{'classes': ['pkg.mod.ClassA'], **PLUGIN}])
    _, entries = load_build_plugins(tmp_path)
    assert 'urls' not in entries[0]
    assert _source_fields(entries[0]) == EXPECTED


def test_validator_plugins_publish_shared_shape(tmp_path, monkeypatch):
    from ogc.bblocks import transform, validate
    from ogc.bblocks.validation.plugin import PluginValidator

    monkeypatch.setattr(transform, 'read_plugin_entries',
                        lambda section: [{'modules': ['pkg.mod'], **PLUGIN}])
    monkeypatch.setattr(PluginValidator, 'ensure_venv_for', staticmethod(lambda pip_deps, sandbox_dir: tmp_path))
    monkeypatch.setattr(PluginValidator, 'discover',
                        staticmethod(lambda venv_dir, module_path: [
                            {'class': 'V', 'mime_types': ['text/plain'], 'file_extensions': []}]))
    _, entries = validate.load_validation_plugins(tmp_path)
    assert 'urls' not in entries[0]
    assert _source_fields(entries[0]) == EXPECTED


def test_transform_plugins_publish_shared_shape(tmp_path, monkeypatch):
    from ogc.bblocks import transform
    from ogc.bblocks.transformers.plugin import PluginTransformer

    monkeypatch.setattr(transform, 'read_plugin_entries',
                        lambda section: [{'modules': ['pkg.mod'], **PLUGIN}])
    monkeypatch.setattr(PluginTransformer, 'ensure_venv', lambda self, sandbox_dir: tmp_path)
    monkeypatch.setattr(PluginTransformer, 'discover',
                        staticmethod(lambda venv_dir, module_path: [{'class': 'T', 'types': ['t']}]))
    entries = transform.load_transform_plugins(tmp_path)
    assert 'urls' not in entries[0]
    assert _source_fields(entries[0]) == EXPECTED
