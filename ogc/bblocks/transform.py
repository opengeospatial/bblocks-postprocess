#!/usr/bin/env python3
from __future__ import annotations

import json
import logging
import re
import shutil
import os.path
import subprocess
import sys
import traceback

logger = logging.getLogger(__name__)
from packaging.version import Version
from packaging.specifiers import SpecifierSet, InvalidSpecifier
from pathlib import Path
from urllib.parse import urljoin

import yaml

from ogc.bblocks.log import run_logged, log_indent
from ogc.bblocks.sandbox import ensure_venv, venv_needs_recreate, pip_slug, pip_install_cached

from ogc.bblocks import mimetypes
from ogc.bblocks.models import BuildingBlock, BuildingBlockRegister, ImportedBBlockProxy, TransformContext, TransformMetadata, TransformResult, BuildingBlockError
from ogc.bblocks.transformers import transformers
from ogc.bblocks.util import sanitize_filename
from ogc.na.util import is_url
from ogc.bblocks.validate import validate_transform_output, report_to_dict
from ogc.bblocks.validation import ValidationItemSeverity, ValidationItemSource, ValidationItemSourceType, \
    ValidationReportEntry, ValidationReportItem, ValidationReportSection

_SUBPROCESS_TRANSFORM_TYPES = ('python', 'node')
_PERMISSION_CHECKED_TYPES = frozenset({'python', 'node', 'xslt'})

# The plugin kinds declared under the `plugins.<section>` key in bblocks-config.yaml.
# Shared between cleanup_sandbox() and check_permissions() so that adding a new plugin
# kind can't be done in one and forgotten in the other.
_PLUGIN_SECTIONS = ('transforms', 'validators', 'build')


def _rel(path: Path | str | None, cwd: Path) -> str | None:
    if path is None:
        return None
    p = Path(path)
    try:
        return str(p.relative_to(cwd))
    except ValueError:
        return str(p)


def _pip_to_url(pip_spec: str) -> str | None:
    """Derive a human-facing URL from a pip install specifier, or None if not applicable."""
    if not pip_spec:
        return None
    # Local paths — no meaningful URL
    if pip_spec.startswith(('/', './', '../')):
        return None
    # Git URL: git+https://.../.git[@ref]
    if pip_spec.startswith('git+'):
        url = pip_spec[4:]                        # strip git+
        url = re.sub(r'@[^@]*$', '', url)         # strip @ref
        url = re.sub(r'\.git$', '', url.rstrip('/'))  # strip .git
        return url
    # Plain archive/wheel URL
    if pip_spec.startswith(('https://', 'http://')):
        return pip_spec
    # Standard package name, possibly with version specifier or extras
    name = re.split(r'[>=<!~\[@\s]', pip_spec)[0].strip()
    if name:
        return f'https://pypi.org/project/{name}'
    return None

_PLUGINS_FILE = 'transform-plugins.yml'
_BBLOCKS_CONFIG_NAMES = ('bblocks-config.yaml', 'bblocks-config.yml')


def read_plugin_entries(section: str) -> list[dict]:
    """Return plugin config entries for *section* ('transforms', 'validators' or 'build').

    Reads from the ``plugins.<section>`` key in bblocks-config.yaml first.
    For 'transforms', falls back to transform-plugins.yml with a deprecation warning.
    """
    for config_name in _BBLOCKS_CONFIG_NAMES:
        config_path = Path(config_name)
        if config_path.exists():
            try:
                config = yaml.safe_load(config_path.read_text()) or {}
                plugins = config.get('plugins') or {}
                if section in plugins:
                    return plugins[section] or []
            except Exception:
                pass

    if section == 'transforms':
        plugins_path = Path(_PLUGINS_FILE)
        if plugins_path.exists():
            logger.warning(
                "%s is deprecated; move plugin config to the 'plugins.transforms' key "
                "in bblocks-config.yaml",
                _PLUGINS_FILE,
            )
            try:
                with open(plugins_path) as f:
                    config = yaml.safe_load(f) or {}
                return config.get('plugins', []) or []
            except Exception:
                pass

    return []



def _normalize_media_type(mt: str | dict) -> dict:
    if isinstance(mt, str):
        entry = mimetypes.lookup(mt)
        if entry:
            result = {'mimeType': entry['mimeType']}
            if 'label' in entry:
                result['label'] = entry['label']
            if 'defaultExtension' in entry:
                result['defaultExtension'] = entry['defaultExtension']
            return result
        return {'mimeType': mimetypes.normalize(mt)}
    else:
        result = dict(mt)
        result['mimeType'] = mimetypes.normalize(mt.get('mimeType', ''))
        if 'label' not in result:
            entry = mimetypes.lookup(result['mimeType'])
            if entry and 'label' in entry:
                result['label'] = entry['label']
        return result

_PYTHON_VERSION = f"{sys.version_info.major}.{sys.version_info.minor}.{sys.version_info.micro}"
_node_version_cache: str | None = None


def _get_node_version() -> str | None:
    global _node_version_cache
    if _node_version_cache is None:
        try:
            result = subprocess.run(['node', '--version'], capture_output=True, text=True)
            _node_version_cache = result.stdout.strip().lstrip('v')
        except Exception:
            _node_version_cache = ''
    return _node_version_cache or None


def _satisfies(current_version: str, constraint: str) -> bool:
    try:
        return Version(current_version) in SpecifierSet(constraint)
    except (InvalidSpecifier, Exception):
        return True  # unparseable constraint: don't block


def _ensure_transform_sandboxes(sandbox_dir: Path, bblock: BuildingBlock,
                                allowed_transform_types: set[str] | None = None) -> dict[str, Path]:
    """Set up isolated per-transform sandboxes for python/node transforms.

    Returns a dict mapping transform id → per-transform sandbox directory.
    Always runs pip/npm install (idempotent); only recreates the venv when the
    Python version changes.
    """
    sandboxes: dict[str, Path] = {}

    for transform in bblock.transforms:
        t_type = transform.get('type')
        if t_type not in _SUBPROCESS_TRANSFORM_TYPES:
            continue
        if allowed_transform_types is not None and t_type not in allowed_transform_types:
            continue

        t_id = transform['id']
        transform_sandbox = sandbox_dir / 'transforms' / bblock.identifier / t_id
        sandboxes[t_id] = transform_sandbox

        deps = (transform.get('metadata') or {}).get('dependencies', {})

        if t_type == 'python':
            pip_deps = deps.get('pip', [])
            if isinstance(pip_deps, str):
                pip_deps = [pip_deps]
            if pip_deps:
                venv_dir = transform_sandbox / 'venv'
                with log_indent():
                    ensure_venv(venv_dir)
                    logger.info("Ensuring pip dependencies for transform '%s' in '%s': %s",
                                t_id, bblock.identifier, pip_deps)
                    pip_install_cached(venv_dir, pip_deps)

        elif t_type == 'node':
            npm_deps = deps.get('npm', [])
            if isinstance(npm_deps, str):
                npm_deps = [npm_deps]
            if npm_deps:
                node_dir = transform_sandbox / 'node'
                node_dir.mkdir(parents=True, exist_ok=True)
                logger.info("Ensuring npm dependencies for transform '%s' in '%s': %s",
                            t_id, bblock.identifier, npm_deps)
                with log_indent():
                    run_logged(['npm', 'install', '--prefix', str(node_dir), *npm_deps], label='npm')

    return sandboxes


def load_transform_plugins(sandbox_dir: Path,
                           allowed_modules: set[str] | None = None) -> list[dict]:
    """Read transform plugin config, create per-plugin venvs, and register PluginTransformers.

    Reads from ``plugins.transforms`` in bblocks-config.yaml, falling back to
    transform-plugins.yml (deprecated) when that key is absent.

    allowed_modules: if provided, only install/register modules in this set. Pass None to allow all.

    Returns the enriched plugin list for inclusion in register.json, or an empty list if no
    plugins are configured.
    """
    from ogc.bblocks.transformers.plugin import PluginTransformer

    plugin_entries = read_plugin_entries('transforms')
    if not plugin_entries:
        return []

    output_plugins = []

    for plugin in plugin_entries:
        pip_deps = plugin.get('pip', [])
        if isinstance(pip_deps, str):
            pip_deps = [pip_deps]

        modules = plugin.get('modules', [])
        if isinstance(modules, str):
            modules = [modules]

        output_modules = []

        for module_path in modules:
            if allowed_modules is not None and module_path not in allowed_modules:
                logger.info("Skipping plugin '%s': not permitted by user", module_path)
                continue
            # Create venv and run discovery via the harness
            venv_dir = PluginTransformer(module_path, pip_deps, []).ensure_venv(sandbox_dir)
            discovered = PluginTransformer.discover(venv_dir, module_path)

            if not discovered:
                logger.warning("No transform types found in plugin '%s'", module_path)
                continue

            output_transformers = []
            for entry in discovered:
                types = entry.get('types', [])
                if not types:
                    continue
                pt = PluginTransformer(module_path, pip_deps, types)
                pt.default_inputs = entry.get('default_inputs', [])
                pt.default_outputs = entry.get('default_outputs', [])
                logger.info("Registered plugin '%s' (%s) for types: %s",
                            module_path, entry.get('class', '?'), types)
                for tt in types:
                    transformers[tt] = pt
                output_transformers.append({
                    'class': entry.get('class'),
                    'types': types,
                    'defaultInputs': pt.default_inputs,
                    'defaultOutputs': pt.default_outputs,
                })

            if output_transformers:
                output_modules.append({'module': module_path, 'transformers': output_transformers})

        if output_modules:
            output_entry = {'modules': output_modules}
            original_pip = plugin.get('pip')
            if original_pip:
                output_entry['pip'] = original_pip
                if explicit_url := plugin.get('url'):
                    output_entry['urls'] = [explicit_url]
                else:
                    urls = [u for s in pip_deps for u in [_pip_to_url(s)] if u]
                    if urls:
                        output_entry['urls'] = urls
            output_plugins.append(output_entry)

    return output_plugins


def cleanup_sandbox(sandbox_dir: Path, bblocks: list[BuildingBlock]) -> None:
    """Remove stale plugin venvs and per-transform sandboxes.

    Should only be called after a full (unfiltered) postprocessing run so that
    the complete set of live bblocks and transforms is known.
    """
    if not sandbox_dir or not sandbox_dir.exists():
        return

    # Plugin cleanup: unified plugins/ dir keyed by pip_slug
    plugins_dir = sandbox_dir / 'plugins'
    if plugins_dir.exists():
        expected_slugs: set[str] = set()
        for section in _PLUGIN_SECTIONS:
            for plugin in read_plugin_entries(section):
                pip_deps = plugin.get('pip', [])
                if isinstance(pip_deps, str):
                    pip_deps = [pip_deps]
                expected_slugs.add(pip_slug(pip_deps))
        for child in plugins_dir.iterdir():
            if child.is_dir() and child.name not in expected_slugs:
                logger.info("Removing stale plugin sandbox: %s", child.name)
                shutil.rmtree(child)

    # Transform cleanup: remove sandboxes for deleted/changed bblocks or transforms
    transforms_dir = sandbox_dir / 'transforms'
    if transforms_dir.exists():
        known_ids: set[str] = {b.identifier for b in bblocks}
        expected: dict[str, set[str]] = {}
        for bblock in bblocks:
            for transform in (bblock.transforms or []):
                if transform.get('type') not in _SUBPROCESS_TRANSFORM_TYPES:
                    continue
                deps = (transform.get('metadata') or {}).get('dependencies', {})
                if deps.get('pip') or deps.get('npm'):
                    expected.setdefault(bblock.identifier, set()).add(transform['id'])

        for bblock_dir in transforms_dir.iterdir():
            if not bblock_dir.is_dir():
                continue
            if bblock_dir.name not in known_ids:
                # Bblock no longer exists — remove the whole sandbox
                logger.info("Removing stale transform sandbox for bblock '%s'", bblock_dir.name)
                shutil.rmtree(bblock_dir)
            elif bblock_dir.name in expected:
                # Bblock exists with transforms — remove only sandboxes for dropped transforms
                expected_transforms = expected[bblock_dir.name]
                for transform_dir in bblock_dir.iterdir():
                    if transform_dir.is_dir() and transform_dir.name not in expected_transforms:
                        logger.info("Removing stale transform sandbox '%s' for '%s'",
                                    transform_dir.name, bblock_dir.name)
                        shutil.rmtree(transform_dir)
                if not any(bblock_dir.iterdir()):
                    bblock_dir.rmdir()
            # else: bblock exists but currently has no subprocess transforms (e.g. transforms.yaml
            # temporarily renamed) — leave sandboxes intact to avoid a full rebuild on rename-back


_GET_TRANSFORMER_TYPES = frozenset({'python', 'node', 'jq', 'xslt', 'jsonld-frame'})


def _bblock_context_dict(bblock_id: str, bblock, cwd: Path) -> dict:
    """Return a JSON-serializable dict of the bblock-level TransformContext fields.

    Accepts either a local BuildingBlock or an imported bblock raw dict. The returned
    dict can be spread into TransformContext(...) alongside the run-specific fields
    (example_index, example, snippet_index, snippet, output_file, output_dir, working_dir,
    base_url, github_base_url, git_repository, id_prefix, imported_register_urls,
    transform_plugins).
    """
    if isinstance(bblock, BuildingBlock):
        bblock_metadata = json.loads(json.dumps(
            bblock.pre_baseurl_metadata if bblock.pre_baseurl_metadata is not None else bblock.metadata,
            default=str,
        ))
        source_schema_path = None
        if bblock.schema:
            source_schema_path = _rel(bblock.schema.path, cwd) if bblock.schema.is_path else bblock.schema.url
        return {
            'bblock_id': bblock_id,
            'bblock_name': bblock.name,
            'bblock_version': bblock.version,
            'bblock_tags': list(bblock.metadata.get('tags') or []),
            'bblock_files_path': _rel(bblock.files_path, cwd),
            'bblock_annotated_path': _rel(bblock.annotated_path, cwd),
            'bblock_metadata': bblock_metadata,
            'source_schema_path': source_schema_path,
            'annotated_schema_path': _rel(bblock.annotated_schema, cwd) if bblock.annotated_schema.is_file() else None,
            'jsonld_context_path': _rel(bblock.jsonld_context, cwd) if bblock.jsonld_context and bblock.jsonld_context.is_file() else None,
            'shacl_shapes_paths': [s if isinstance(s, str) else _rel(s, cwd) for s in (bblock.shacl_shapes or [])],
        }
    else:
        # Imported bblock raw dict
        raw_copy = {k: v for k, v in bblock.items() if k != 'register'}
        bblock_metadata = json.loads(json.dumps(raw_copy, default=str))
        schema = bblock.get('schema')
        schema_url = None
        if isinstance(schema, dict):
            schema_url = schema.get('application/json') or schema.get('application/yaml') or next(iter(schema.values()), None)
        elif isinstance(schema, str):
            schema_url = schema
        shacl_shapes = bblock.get('shaclShapes') or bblock.get('shaclRules') or []
        if isinstance(shacl_shapes, dict):
            shacl_shapes = [s for shapes in shacl_shapes.values()
                            for s in (shapes if isinstance(shapes, list) else [shapes])]
        return {
            'bblock_id': bblock_id,
            'bblock_name': bblock.get('name', bblock_id),
            'bblock_version': bblock.get('version'),
            'bblock_tags': list(bblock.get('tags') or []),
            'bblock_files_path': None,
            'bblock_annotated_path': None,
            'bblock_metadata': bblock_metadata,
            'source_schema_path': schema_url,
            'annotated_schema_path': schema_url,
            'jsonld_context_path': bblock.get('ldContext'),
            'shacl_shapes_paths': [s for s in shacl_shapes if isinstance(s, str)],
        }


def _build_transforms_registry(bblocks_register: BuildingBlockRegister, cwd: Path) -> dict:
    registry = {}

    for bblock_id, bblock in bblocks_register.bblocks.items():
        transforms = bblock.transforms
        if not transforms:
            continue
        supported_transforms = {
            t['id']: {'type': t['type'], 'code': t['code'], 'metadata': t.get('metadata') or {}}
            for t in transforms if t.get('type') in _GET_TRANSFORMER_TYPES and t.get('code')
        }
        if not supported_transforms:
            continue
        registry[bblock_id] = {
            'context': _bblock_context_dict(bblock_id, bblock, cwd),
            'transforms': supported_transforms,
        }

    for bblock_id, raw in bblocks_register.imported_bblocks.items():
        transforms = raw.get('transforms') or []
        supported_transforms = {
            t['id']: {'type': t['type'], 'code': t['code'], 'metadata': t.get('metadata') or {}}
            for t in transforms if t.get('type') in _GET_TRANSFORMER_TYPES and t.get('code')
        }
        if not supported_transforms:
            continue
        registry[bblock_id] = {
            'context': _bblock_context_dict(bblock_id, raw, cwd),
            'transforms': supported_transforms,
        }

    return registry


def _transform_report_item(transform_id: str,
                           message: str,
                           is_error: bool,
                           source_type: ValidationItemSourceType = ValidationItemSourceType.TRANSFORM,
                           example_index: int | None = None,
                           snippet_index: int | None = None,
                           profile_id: str | None = None,
                           filename: Path | None = None,
                           exception: str | None = None) -> ValidationReportItem:
    """Builds a report item with a single entry about a transform (run, skip or output validation).

    example_index/snippet_index are 1-based, like in the rest of the report items.
    """
    item = ValidationReportItem(ValidationItemSource(
        type=source_type,
        filename=filename,
        example_index=example_index,
        snippet_index=snippet_index,
        transform_id=transform_id,
        profile_id=profile_id,
    ))
    payload = {'transformId': transform_id}
    for key, value in (('profileId', profile_id), ('exampleIndex', example_index),
                       ('snippetIndex', snippet_index), ('exception', exception)):
        if value is not None:
            payload[key] = value
    item.add_entry(ValidationReportEntry(
        section=ValidationReportSection.TRANSFORM,
        message=message,
        is_error=is_error,
        severity=ValidationItemSeverity.ERROR if is_error else ValidationItemSeverity.INFO,
        payload=payload,
    ))
    return item


def apply_transforms(bblock: BuildingBlock,
                     outputs_path: str | Path,
                     output_subpath='transforms',
                     base_url: str | None = None,
                     sandbox_dir: Path | None = None,
                     bblocks_register: BuildingBlockRegister | None = None,
                     github_base_url: str | None = None,
                     git_repository: str | None = None,
                     id_prefix: str = '',
                     imported_register_urls: list[str] | None = None,
                     transform_plugins: list[dict] | None = None,
                     allowed_transform_types: set[str] | None = None,
                     plugin_validators=(),
                     shacl_allow_warnings=True) -> list[ValidationReportItem]:
    """Applies the bblock's transforms to its examples.

    Returns the validation report items about the transforms themselves (failed runs, skipped
    transforms, validation of the outputs against their declared profiles), so that the caller
    can include them in the bblock's own validation report.
    """

    report_items: list[ValidationReportItem] = []

    if not bblock.transforms:
        return report_items

    cwd = Path().resolve()
    output_dir = Path(outputs_path) / bblock.subdirs / output_subpath
    shutil.rmtree(output_dir, ignore_errors=True)
    output_dir.mkdir(parents=True, exist_ok=True)

    transforms_registry = _build_transforms_registry(bblocks_register, cwd) if bblocks_register else {}

    # Bblock-level context fields — constant for all examples/snippets of this bblock.
    # Prefer the registry entry (already computed) to avoid redundant Path → str conversions.
    bblock_ctx = (transforms_registry.get(bblock.identifier) or {}).get('context') \
        or _bblock_context_dict(bblock.identifier, bblock, cwd)

    # Collects ValidationReportItems per profile across all snippets/transforms,
    # so we can write one consolidated _report.json per profile at the end.
    # format: profile_id -> (profile_bblock, profile_subdir, [ValidationReportItem])
    profile_validation: dict[str, tuple] = {}

    def _report_skip(transform_id: str, reason: str):
        # A bblock without examples has nothing to transform, so there's nothing to report either
        if bblock.examples:
            report_items.append(_transform_report_item(transform_id, reason, is_error=False))

    # Set up isolated per-transform sandboxes before processing any snippets
    transform_sandboxes: dict[str, Path] = {}
    if sandbox_dir:
        transform_sandboxes = _ensure_transform_sandboxes(sandbox_dir, bblock, allowed_transform_types)

    for transform in bblock.transforms:

        t_type = transform.get('type')
        if (allowed_transform_types is not None
                and t_type in _PERMISSION_CHECKED_TYPES
                and t_type not in allowed_transform_types):
            logger.info("Skipping transform '%s' (type '%s'): not permitted by user",
                        transform['id'], t_type)
            _report_skip(transform['id'], f"Skipped: transform type '{t_type}' was not permitted by the user")
            continue

        deps = (transform.get('metadata') or {}).get('dependencies', {})
        if transform.get('type') == 'python':
            if (constraint := deps.get('python')) and not _satisfies(_PYTHON_VERSION, constraint):
                logger.info("Skipping transform '%s': requires Python %s (running %s)",
                            transform['id'], constraint, _PYTHON_VERSION)
                _report_skip(transform['id'], f"Skipped: requires Python {constraint} (running {_PYTHON_VERSION})")
                continue
        elif transform.get('type') == 'node':
            node_ver = _get_node_version()
            if (constraint := deps.get('node')) and (not node_ver or not _satisfies(node_ver, constraint)):
                logger.info("Skipping transform '%s': requires Node %s (running %s)",
                            transform['id'], constraint, node_ver or 'unknown')
                _report_skip(transform['id'], f"Skipped: requires Node {constraint} (running {node_ver or 'unknown'})")
                continue

        transformer = transformers.get(transform['type'])
        if not transformer:
            logger.info("Skipping transform '%s': no transformer registered for type '%s'"
                        " (plugin for this type may have been denied)",
                        transform['id'], transform['type'])
            _report_skip(transform['id'], f"Skipped: no transformer registered for type '{transform['type']}'")
        default_media_types = {
            'inputs': getattr(transformer, 'default_inputs', []),
            'outputs': getattr(transformer, 'default_outputs', []),
        } if transformer else None

        # Normalize types
        for io_type in 'inputs', 'outputs':
            io = transform.setdefault(io_type, {})
            media_types = io.get('mediaTypes')
            if not media_types:
                if default_media_types:
                    io['mediaTypes'] = [_normalize_media_type(mt) for mt in default_media_types[io_type]]
                else:
                    io['mediaTypes'] = []
            else:
                io['mediaTypes'] = [_normalize_media_type(mt) for mt in media_types]

        if not transformer or not bblock.examples:
            continue

        supported_input_media_types = {m['mimeType']: m
                                      for m in transform.get('inputs')['mediaTypes']}
        default_output_media_type: dict | str = next(iter(transform['outputs']['mediaTypes']), None)
        if not default_output_media_type:
            raise BuildingBlockError(f"Transform {transform['id']} for {bblock.identifier}"
                                     f" has no default output formats")
        if 'defaultExtension' in default_output_media_type:
            default_suffix = '.' + default_output_media_type['defaultExtension']
        else:
            default_suffix = ''
            logger.warning("Output media type '%s' for transform %s in %s has no known file extension;"
                           " output files will have no extension. Declare a 'defaultExtension' to avoid this.",
                           default_output_media_type['mimeType'], transform['id'], bblock.identifier)
        target_mime_type = default_output_media_type['mimeType']

        bblock_prefixes = bblock.example_prefixes or {}
        inherited_closure_sources = ([c if isinstance(c, str) else _rel(c, cwd)
                                    for c in bblocks_register.get_inherited_closure_sources(bblock.identifier)]
                                    if bblocks_register else list(bblock.shaclClosures or []))

        for example_id, example in enumerate(bblock.examples):
            snippets = example.get('snippets')
            if not snippets:
                continue

            example_prefixes = bblock_prefixes | example.get('prefixes', {})

            for snippet_id, snippet in enumerate(snippets):
                snippet_lang = snippet.get('language')
                if not snippet_lang:
                    continue
                snippet_mime_type = mimetypes.normalize(snippet_lang)

                if snippet_mime_type not in supported_input_media_types:
                    logger.debug("Transform '%s': skipping snippet %d/%d (lang '%s' not in %s)",
                                 transform['id'], example_id, snippet_id,
                                 snippet_mime_type, list(supported_input_media_types))
                    continue

                if base_output_filename := example.get('base-output-filename'):
                    output_fn = output_dir / sanitize_filename(base_output_filename)
                    output_fn = output_fn.with_name(f"{output_fn.stem}.{transform['id']}{default_suffix}")
                else:
                    output_fn = output_dir / (f"example_{example_id + 1}_{snippet_id + 1}"
                                              f".{transform['id']}{default_suffix}")

                metadata = transform.get('metadata', {})
                if example_prefixes:
                    metadata['_prefixes'] = example_prefixes

                ctx = TransformContext(
                    **bblock_ctx,
                    example_index=example_id,
                    example={k: v for k, v in example.items() if k != 'snippets'},
                    snippet_index=snippet_id,
                    snippet={
                        **{k: v for k, v in snippet.items() if k != 'code'},
                        **({'shacl-closure': list(dict.fromkeys(
                            (snippet.get('shacl-closure') or []) + inherited_closure_sources
                        ))} if (inherited_closure_sources or snippet.get('shacl-closure')) else {}),
                    },
                    output_file=_rel(output_fn, cwd),
                    output_dir=_rel(output_dir, cwd),
                    working_dir=str(cwd),
                    base_url=base_url,
                    github_base_url=github_base_url,
                    git_repository=git_repository,
                    id_prefix=id_prefix,
                    imported_register_urls=list(imported_register_urls or []),
                    transform_plugins=list(transform_plugins or []),
                )

                transform_metadata = TransformMetadata(type=transform['type'],
                                                       id=transform['id'],
                                                       source_mime_type=snippet_mime_type,
                                                       target_mime_type=target_mime_type,
                                                       transform_content=transform['code'],
                                                       metadata=metadata,
                                                       input_data=snippet['code'],
                                                       sandbox_dir=transform_sandboxes.get(
                                                           transform['id'], sandbox_dir),
                                                       _sandbox_base_dir=sandbox_dir,
                                                       ctx=ctx,
                                                       _transforms_registry=transforms_registry)

                try:
                    result = transformer.transform(transform_metadata)
                    logger.debug("Transform %s result: %s", transform['id'], result)
                except Exception as e:
                    result = TransformResult(output=None, success=False,
                                             stderr=f"{type(e).__name__}: {e}\n{traceback.format_exc()}")

                entry = {'success': result.success}
                if not result.success:
                    logger.warning("Transform '%s' failed for %s example %d snippet %d: %s",
                                   transform['id'], bblock.identifier, example_id, snippet_id,
                                   result.stderr or '(no details)')
                    report_items.append(_transform_report_item(
                        transform['id'], result.stderr or 'Transform failed (no details)', is_error=True,
                        example_index=example_id + 1, snippet_index=snippet_id + 1))
                if result.stderr:
                    entry['stderr'] = result.stderr
                if result.binary:
                    entry['binary'] = True
                if result.output:
                    mode = 'wb' if result.binary else 'w'
                    with open(output_fn, mode) as f:
                        f.write(result.output)
                    entry['sizeBytes'] = (len(result.output) if result.binary
                                           else len(result.output.encode('utf-8')))
                    output_rel_path = str(os.path.relpath(output_fn, cwd))
                    if base_url:
                        output_rel_path = urljoin(base_url, output_rel_path)
                    entry['url'] = output_rel_path

                    profiles = (transform.get('outputs') or {}).get('profiles', [])
                    if profiles and bblocks_register:
                        profiles_validation = {}
                        # the snippet's own closures (e.g. facts about related resources) also
                        # apply to its transformed output; resolve them against this bblock
                        snippet_closures = [c if is_url(c) else str(bblock.files_path.joinpath(c).resolve())
                                            for c in snippet.get('shacl-closure') or []]
                        for profile_uri in profiles:
                            profile_id = (profile_uri[len('bblocks://'):]
                                          if profile_uri.startswith('bblocks://') else profile_uri)
                            profile_bblock = bblocks_register.get(profile_id)
                            if profile_bblock is None:
                                logger.warning("Skipping validation against profile '%s': "
                                               "building block not found", profile_id)
                                report_items.append(_transform_report_item(
                                    transform['id'],
                                    f"Cannot validate the output against profile '{profile_id}': "
                                    f"building block not found",
                                    is_error=True, source_type=ValidationItemSourceType.TRANSFORM_OUTPUT,
                                    example_index=example_id + 1, snippet_index=snippet_id + 1,
                                    profile_id=profile_id, filename=output_fn))
                                continue
                            if not isinstance(profile_bblock, BuildingBlock):
                                profile_bblock = ImportedBBlockProxy(profile_bblock)

                            profile_subdir = output_fn.parent / profile_id
                            profile_subdir.mkdir(exist_ok=True)
                            if output_fn.suffix and mimetypes.from_extension(output_fn.suffix.lstrip('.')):
                                profile_output_base = profile_subdir / output_fn.name
                            else:
                                profile_output_base = profile_subdir / (output_fn.name + '._')

                            logger.info("Validating transform '%s' output against profile '%s'",
                                        transform['id'], profile_id)
                            with log_indent():
                                try:
                                    report_item = validate_transform_output(
                                        profile_bblock=profile_bblock,
                                        bblocks_register=bblocks_register,
                                        transform_id=transform['id'],
                                        output_file=output_fn,
                                        profile_output_base=profile_output_base,
                                        plugin_validators=plugin_validators,
                                        additional_shacl_closures=snippet_closures or None,
                                        shacl_allow_warnings=shacl_allow_warnings,
                                        example_index=example_id + 1,
                                        snippet_index=snippet_id + 1,
                                    )
                                except Exception as e:
                                    logger.error("Error validating transform '%s' output against "
                                                 "profile '%s': %s", transform['id'], profile_id,
                                                 e, exc_info=e)
                                    report_items.append(_transform_report_item(
                                        transform['id'],
                                        f"Error validating the output against profile '{profile_id}': "
                                        f"{type(e).__name__}: {e}",
                                        is_error=True, source_type=ValidationItemSourceType.TRANSFORM_OUTPUT,
                                        example_index=example_id + 1, snippet_index=snippet_id + 1,
                                        profile_id=profile_id, filename=output_fn,
                                        exception=type(e).__qualname__))
                                    continue

                            if not report_item.failed:
                                report_item.add_entry(ValidationReportEntry(
                                    section=ValidationReportSection.TRANSFORM,
                                    message=f"Transform output is valid against profile '{profile_id}'",
                                    severity=ValidationItemSeverity.INFO,
                                    payload={'transformId': transform['id'], 'profileId': profile_id},
                                ))
                            report_items.append(report_item)

                            if profile_id not in profile_validation:
                                profile_validation[profile_id] = (profile_bblock, profile_subdir, [])
                            profile_validation[profile_id][2].append(report_item)

                            report_rel = str(os.path.relpath(
                                (profile_subdir / '_report.json').resolve(), cwd))
                            uplifted = {
                                fmt: urljoin(base_url, str(os.path.relpath(fn.resolve(), cwd)))
                                     if base_url else str(os.path.relpath(fn.resolve(), cwd))
                                for fmt, (fn, _) in report_item.uplifted_files.items()
                            }
                            profiles_validation[profile_id] = {
                                'result': not report_item.failed,
                                'report': urljoin(base_url, report_rel) if base_url else report_rel,
                                **(({'upliftedFiles': uplifted}) if uplifted else {}),
                            }

                        if profiles_validation:
                            entry['profilesValidation'] = profiles_validation

                snippet_transform_results = snippet.setdefault('transformResults', {})
                snippet_transform_results[transform['id']] = entry

    # Write one consolidated _report.json per profile subdir
    for profile_id, (profile_bblock, profile_subdir, profile_items) in profile_validation.items():
        json_report = report_to_dict(bblock=profile_bblock, items=profile_items, base_url=base_url)
        with open(profile_subdir / '_report.json', 'w') as f:
            json.dump(json_report, f, indent=2)

    return report_items
