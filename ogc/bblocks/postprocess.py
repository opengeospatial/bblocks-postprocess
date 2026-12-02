from __future__ import annotations

import copy
import itertools
import json
import logging
import os.path
import re
import shutil
import subprocess
import sys
from ogc.bblocks.sandbox import SANDBOX_DIR_NAME, _OLD_SANDBOX_DIR_NAME
from argparse import ArgumentParser
import datetime
from pathlib import Path
import traceback
from urllib.parse import urljoin

from ogc.bblocks.log import log_indent

logger = logging.getLogger('ogc.bblocks.postprocess')

from ogc.na.exceptions import ContextLoadError
from ogc.na.util import is_url, dump_yaml

from ogc.bblocks.extension import Extender
from ogc.bblocks.generate_docs import DocGenerator
from ogc.bblocks.oas30 import oas31_to_oas30
from ogc.bblocks.util import write_jsonld_context, CustomJSONEncoder, \
    PathOrUrl, get_git_repo_url, load_yaml, add_bblocks_uri, normalize_license
from ogc.bblocks.schema import annotate_schema, resolve_all_schema_references, write_annotated_schema
from ogc.bblocks.models import BuildingBlock, BuildingBlockRegister, ImportedBuildingBlocks
from ogc.bblocks.validate import validate_test_resources, jsonld_context_error_item, add_transform_items, write_report, load_validation_plugins
from ogc.bblocks.transform import _rel, apply_transforms, load_transform_plugins, transformers, cleanup_sandbox
from ogc.bblocks.permissions import check_permissions, check_build_plugin_permissions
from ogc.bblocks.build_hooks.plugin import build_hook_context, load_build_plugins, dispatch_before_run, dispatch_after_register, \
    Stage, write_register_snapshot, dispatch_before_bblock, dispatch_after_bblock

# Best-effort breadcrumb of which pipeline stage postprocess() is currently in,
# read by entrypoint.py's on_error dispatch to populate error.phase when
# postprocess() itself raises. Module-level (not thread-local): postprocess()
# is not re-entrant/concurrent within a process. See docs/build-lifecycle-hooks.md's
# on_error "phase" field.
_hook_phase = 'before_run'


def _apply_bblocks_uri_refs(metadata: dict) -> dict:
    result = dict(metadata)
    if result.get('dependsOn'):
        result['dependsOn'] = [add_bblocks_uri(d) for d in result['dependsOn']]
    if result.get('isProfileOf'):
        v = result['isProfileOf']
        v = v if isinstance(v, list) else [v]
        result['isProfileOf'] = [add_bblocks_uri(i) for i in v]
    if result.get('isDescribedBy'):
        v = result['isDescribedBy']
        v = v if isinstance(v, list) else [v]
        result['isDescribedBy'] = [add_bblocks_uri(i) for i in v]
    ep = result.get('extensionPoints')
    if ep:
        result['extensionPoints'] = dict(ep)
        if 'baseBuildingBlock' in ep:
            result['extensionPoints']['baseBuildingBlock'] = add_bblocks_uri(ep['baseBuildingBlock'])
        if 'extensions' in ep:
            result['extensionPoints']['extensions'] = {add_bblocks_uri(k): add_bblocks_uri(v)
                                                       for k, v in ep['extensions'].items()}
    return result


def local_metadata_snapshot(bblock: BuildingBlock, cwd: Path) -> dict:
    """Deep-copy bblock.metadata with any still-local paths re-anchored relative to cwd.

    Must be called before the with_base_url block in do_postprocess() rewrites schema/
    context/etc. paths to published URLs - this is the only point where cwd-relative
    paths and metadata still coexist for a given bblock.
    """
    snap = copy.deepcopy(bblock.metadata)
    for field in ('ldContext', 'schema', 'openAPIDocument'):
        v = snap.get(field)
        if v and isinstance(v, str) and not is_url(v):
            snap[field] = _rel(bblock.files_path / v, cwd)
    shapes = snap.get('shaclRules') or snap.get('shaclShapes')
    if isinstance(shapes, list):
        key = 'shaclRules' if 'shaclRules' in snap else 'shaclShapes'
        snap[key] = [
            _rel(bblock.files_path / s, cwd) if isinstance(s, str) and not is_url(s) else s
            for s in shapes
        ]
    for r in snap.get('resources', []):
        ref = r.get('ref')
        if ref and not is_url(ref):
            r['ref'] = _rel(bblock.files_path / ref, cwd)
    return snap


def _bblock_hook_payload(bblock: BuildingBlock, cwd: Path, urls_resolved: bool) -> dict:
    """Build the `bblock` argument for a before_bblock/after_bblock dispatch.

    Always a fresh local_metadata_snapshot() call - see docs/build-lifecycle-hooks.md's
    "Payload per event": the one rule that holds at all five stages is "current
    metadata, with any still-local paths re-anchored relative to cwd", which is
    exactly what local_metadata_snapshot() already gives do_postprocess(). urls_resolved
    flips False -> True at FINALIZE, once with_base_url rewriting has happened.
    """
    return {
        'identifier': bblock.identifier,
        'metadata': local_metadata_snapshot(bblock, cwd),
        'urlsResolved': urls_resolved,
    }


# OpenAPI extensionPoints went from purely declarative (no-op) to actually merging/
# substituting the OpenAPI document, as of this release - see CLAUDE.md's "OpenAPI
# extension points" note. A bblock whose own files predate this date were authored
# against the old no-op behavior, so its newly-generated OpenAPI document is worth a
# second look. Bump this only if a future change to extension-point processing itself
# warrants re-flagging existing declarations - not on every release.
OAS_EXTENSION_PROCESSING_SINCE = datetime.date(2026, 9, 14)


# Shallow repositories already warned about, so that each one is reported only once
_shallow_repos_warned: set[str] = set()


def _git_last_modified(path: Path) -> datetime.date | None:
    """Date of the last git commit that touched `path`, or None if it can't be
    determined (not a git checkout, path untracked, git not installed, shallow
    clone, etc.).

    Git is run from `path`'s own directory, so that files inside a submodule are
    looked up in the submodule's history. Shallow clones are rejected: their
    oldest commit appears to have created every file, which would give unchanged
    files that commit's date.
    """
    cwd, pathspec = (path, '.') if path.is_dir() else (path.parent, path.name)

    def git(*args: str) -> str:
        return subprocess.run(['git', *args], cwd=cwd, capture_output=True).stdout.decode().strip()

    try:
        shallow, _, repo_root = git('rev-parse', '--is-shallow-repository', '--show-toplevel').partition('\n')
        if shallow == 'true':
            if repo_root not in _shallow_repos_warned:
                _shallow_repos_warned.add(repo_root)
                logger.warning(
                    "%s is a shallow git clone, so last change dates cannot be obtained from git. "
                    "Fetch the full history to get them (e.g. 'fetch-depth: 0' in actions/checkout).",
                    repo_root)
            return None
        return datetime.datetime.fromisoformat(
            git('log', '-1', '--pretty=format:%cI', '--', pathspec)
        ).astimezone(datetime.timezone.utc).date()
    except (ValueError, OSError):
        return None


def resolve_date_of_last_change(bblock: BuildingBlock) -> None:
    """Sets bblock.metadata['dateOfLastChange'] to the later of the bblock.json value
    and the last git commit touching its directory (either one may be missing), or to
    its dateTimeAddition if there is neither. Safe to call more than once.
    """
    candidates = [_git_last_modified(bblock.files_path)]
    try:
        candidates.append(datetime.date.fromisoformat(bblock.metadata.get('dateOfLastChange') or ''))
    except ValueError:
        pass
    last_update = max((d for d in candidates if d), default=None)

    if not last_update:
        date_time_addition = bblock.metadata.get('dateTimeAddition')
        if date_time_addition:
            try:
                last_update = datetime.date.fromisoformat(date_time_addition[:10])
            except ValueError:
                pass

    if last_update:
        bblock.metadata['dateOfLastChange'] = last_update.isoformat()
    else:
        bblock.metadata.pop('dateOfLastChange', None)


def postprocess(registered_items_path: str | Path = 'registereditems',
                output_file: str | Path | None = 'register.json',
                base_url: str | None = None,
                generated_docs_path: str | Path = 'generateddocs',
                templates_dir: str | Path = 'templates',
                fail_on_error: bool = False,
                skip_permissions: bool = False,
                id_prefix: str = '',
                annotated_path: str | Path = 'annotated',
                test_outputs_path: str | Path = 'build/tests',
                github_base_url: str | None = None,
                imported_registers: list[str] | None = None,
                bb_filter: str | None = None,
                steps: list[str] | None = None,
                bbr_config: dict | None = None,
                git_repo_path: Path | None = None,
                viewer_path: str | Path | None = None,
                additional_metadata: dict | None = None,
                schemas_oas30_downcompile=False,
                local_url_mappings: dict | None = None,
                links: list[dict] = None,
                viewer_config: dict | None = None,
                default_license: dict | str | None = None,
                shacl_allow_warnings: bool = True) -> list[dict]:

    cwd = Path().resolve()

    old_sandbox = Path(_OLD_SANDBOX_DIR_NAME)
    sandbox_dir = Path(SANDBOX_DIR_NAME)
    if old_sandbox.is_dir():
        logger.info("Removing legacy sandbox %s", _OLD_SANDBOX_DIR_NAME)
        shutil.rmtree(old_sandbox, ignore_errors=True)
    sandbox_dir.mkdir(exist_ok=True)
    gitignore = sandbox_dir / '.gitignore'
    if not gitignore.exists():
        gitignore.write_text('*\n')

    if skip_permissions:
        allowed_transform_types = None
        allowed_plugin_modules = None
        allowed_validator_modules = None
        allowed_build_classes = None
    else:
        allowed_transform_types, allowed_plugin_modules, allowed_validator_modules = check_permissions(
            sandbox_dir, registered_items_path if isinstance(registered_items_path, Path)
            else Path(registered_items_path),
        )
        allowed_build_classes = check_build_plugin_permissions(sandbox_dir)

    transform_plugins = load_transform_plugins(sandbox_dir, allowed_modules=allowed_plugin_modules)
    plugin_validators, validator_plugins = load_validation_plugins(sandbox_dir, allowed_modules=allowed_validator_modules)
    build_plugins, build_plugin_entries = load_build_plugins(sandbox_dir, allowed_classes=allowed_build_classes)

    if not isinstance(test_outputs_path, Path):
        test_outputs_path = Path(test_outputs_path)
    if not steps or 'tests' in steps:
        test_outputs_path.mkdir(parents=True, exist_ok=True)

    if base_url and base_url[-1] != '/':
        base_url += '/'

    # Register-wide license, inherited by building blocks that do not declare their own.
    # If no license URL is given, a LICENSE file in the root of the repository is looked up;
    # the whole repository is deployed, so it is published under the register's base URL.
    default_license = normalize_license(default_license)
    register_license = dict(default_license) if default_license else {}
    if not register_license.get('url') and base_url:
        license_file = next((fn for fn in ('LICENSE', 'LICENSE.md', 'LICENSE.txt')
                             if (cwd / fn).is_file()), None)
        if license_file:
            register_license['url'] = f"{base_url}{license_file}"

    test_outputs_base_url = None
    if github_base_url:
        if github_base_url[-1] != '/':
            github_base_url += '/'
        test_outputs_base_url = f"{github_base_url}{os.path.relpath(Path(test_outputs_path).resolve(), cwd)}/"

    if not isinstance(registered_items_path, Path):
        registered_items_path = Path(registered_items_path)

    child_bblocks = []
    git_repo_url = additional_metadata.get('gitRepository')
    remote_cache_dir = annotated_path / '_cache'
    imported_bblocks = ImportedBuildingBlocks(imported_registers,
                                              ignore_git_repos=[get_git_repo_url(git_repo_url)]
                                              if git_repo_url else None,
                                              remote_cache_dir=remote_cache_dir,
                                              is_local=bool(local_url_mappings))
    bbr = BuildingBlockRegister(registered_items_path,
                                fail_on_error=fail_on_error,
                                prefix=id_prefix,
                                annotated_path=annotated_path,
                                imported_bblocks=imported_bblocks,
                                base_url=base_url,
                                register_url=(PathOrUrl(output_file).with_base_url(base_url)
                                              if base_url and output_file and output_file != '-' else None))

    if register_license:
        for bblock in bbr.bblocks.values():
            bblock.metadata.setdefault('license', dict(register_license))

    # Run-level config for build plugins, present on every event regardless of
    # whether any are configured - also reused at after_register below.
    hook_context = build_hook_context(
        items_dir=registered_items_path,
        base_url=base_url,
        register_file=output_file,
        steps=steps,
        filter=bb_filter,
        fail_on_error=fail_on_error,
    )

    # Register skeleton (no per-bblock processing done yet) - reused as the
    # before_bblock/after_bblock register payload for every stage (ANNOTATE through
    # DOC), not just before_run: none of those stages assemble output_register_json,
    # so there is no more "real" a register snapshot to offer them. See
    # docs/build-lifecycle-hooks.md's "Payload per event" ("necessarily a *partial*
    # view") and "before_run fires after the register is loaded, not before everything".
    hook_register_skeleton = {'bblocks': sorted(bbr.bblocks.keys())}

    if build_plugins:
        dispatch_before_run(build_plugins, sandbox_dir, hook_register_skeleton, hook_context)

    global _hook_phase
    _hook_phase = 'annotate'

    doc_generator = DocGenerator(base_url=base_url,
                                 output_dir=generated_docs_path,
                                 templates_dir=templates_dir,
                                 id_prefix=id_prefix,
                                 bblocks_register=bbr)

    # bblock id -> its validation report dict (only for bblocks whose tests ran)
    validation_reports: dict[str, dict] = {}

    def do_postprocess(bblock: BuildingBlock, light: bool = False) -> bool:

        resolve_date_of_last_change(bblock)

        output_file_root = Path(output_file).resolve().parent

        # Snapshot metadata with local paths re-anchored to cwd before the
        # with_base_url block rewrites everything to published URLs.
        bblock.pre_baseurl_metadata = local_metadata_snapshot(bblock, cwd)

        if bblock.annotated_schema.is_file():
            schema_url_yaml = PathOrUrl(bblock.annotated_schema).with_base_url(
                base_url, cwd if base_url else output_file_root
            )
            schema_url_json = re.sub(r'\.yaml$', '.json', schema_url_yaml)
            bblock.metadata['schema'] = {
                'application/yaml': schema_url_yaml,
                'application/json': schema_url_json,
            }
            bblock.metadata['sourceSchema'] = bblock.schema.with_base_url(
                base_url, cwd if base_url else output_file_root
            )
        if bblock.metadata.get('ldContext'):
            bblock.metadata['sourceLdContext'] = PathOrUrl(bblock.metadata['ldContext']).with_base_url(
                base_url, cwd if base_url else output_file_root
            )
        if bblock.jsonld_context.is_file():
            bblock.metadata['ldContext'] = PathOrUrl(bblock.jsonld_context).with_base_url(
                base_url, cwd if base_url else output_file_root
            )
        if bblock.resolved_properties.is_file():
            max_size = 1.5 * 1024 * 1024  # 1.5 MB
            if bblock.resolved_properties.stat().st_size <= max_size:
                bblock.metadata['resolvedSchemaProperties'] = PathOrUrl(bblock.resolved_properties).with_base_url(
                    base_url, cwd if base_url else output_file_root
                )
        elif bblock.metadata.get('ldContext') and not is_url(bblock.metadata['ldContext']):
            # Unprocessed JSON-LD context instead of generated from annotations
            ld_context_path = bblock.files_path / bblock.metadata['ldContext']
            bblock.metadata['ldContext'] = PathOrUrl(ld_context_path).with_base_url(
                base_url, cwd if base_url else output_file_root
            )
        if bblock.output_openapi.is_file():
            bblock.metadata['sourceOpenAPIDocument'] = bblock.openapi.with_base_url(
                base_url, cwd if base_url else output_file_root
            )
            bblock.metadata['openAPIDocument'] = PathOrUrl(bblock.output_openapi).with_base_url(
                base_url, cwd if base_url else output_file_root
            )
            if bblock.output_openapi_30.is_file():
                bblock.metadata['openAPI30DowncompiledDocument'] = PathOrUrl(bblock.output_openapi_30).with_base_url(
                    base_url, cwd if base_url else output_file_root
                )

        bblock.metadata['sourceFiles'] = PathOrUrl(bblock.files_path).with_base_url(
            base_url, cwd if base_url else output_file_root
        ) + '/'

        for resource in bblock.metadata.get('resources', []):
            ref = resource.get('ref')
            if ref and not is_url(ref):
                resource['ref'] = PathOrUrl(bblock.files_path / ref).with_base_url(
                    base_url, cwd if base_url else output_file_root
                )

        tests_yaml_path = bblock.files_path / 'tests.yaml'
        if tests_yaml_path.exists():
            tests_entries = load_yaml(tests_yaml_path) or []
            compiled_tests = []
            for test in tests_entries:
                ref = test.get('ref')
                entry = {}
                if test_id := test.get('id'):
                    entry['id'] = test_id
                if method := test.get('method'):
                    entry['method'] = method
                if test.get('require-fail'):
                    entry['require-fail'] = True
                if ref:
                    entry['url'] = PathOrUrl(bblock.files_path / ref).with_base_url(
                        base_url, cwd if base_url else output_file_root
                    ) if not is_url(ref) else ref
                compiled_tests.append(entry)
            if compiled_tests:
                bblock.metadata['testResources'] = compiled_tests

        if not light:
            if not steps or 'tests' in steps:
                logger.info("Running tests")
                validation_passed, test_count, json_report = validate_test_resources(
                    bblock,
                    bblocks_register=bbr,
                    outputs_path=test_outputs_path,
                    base_url=base_url,
                    plugin_validators=plugin_validators,
                    shacl_allow_warnings=shacl_allow_warnings)
                validation_reports[bblock.identifier] = json_report

                bblock.metadata['validationPassed'] = validation_passed
                # if not validation_passed:
                #     bblock.metadata['status'] = 'invalid'
                if test_count and test_outputs_base_url:
                    bblock.metadata['testOutputs'] = f"{test_outputs_base_url}{bblock.subdirs}/"

        if bblock.examples:
            for example in bblock.examples:
                for snippet in example.get('snippets', ()):
                    if load_error := snippet.pop('load_error', None):
                        # 'code' is already None (the ref failed to load; the failure is
                        # recorded in the validation report too) - keep the snippet, with
                        # an explicit 'error', rather than dropping it. An empty 'snippets'
                        # list must only ever mean "no snippets were authored" - not "some
                        # failed to load" - so consumers can tell the two apart.
                        snippet['error'] = load_error
                    path = snippet.pop('path', None)
                    if base_url:
                        if path:
                            snippet['url'] = PathOrUrl(path).with_base_url(base_url, cwd)
                        if ref := snippet.get('ref'):
                            snippet['ref'] = PathOrUrl(bblock.files_path).resolve_ref(ref).with_base_url(base_url, cwd)

        if base_url:
            if bblock.shaclShapes:
                if isinstance(bblock.shaclShapes, list):
                    bblock.metadata['shaclShapes'] = {bblock.identifier: bblock.shaclShapes}
                bblock.metadata['shaclShapes'] = {k: [urljoin(base_url, str(s)) for s in v]
                                                 for k, v in bblock.shaclShapes.items()}
            if bblock.transforms:
                bblock.metadata['transforms'] = []
                for transform in bblock.transforms:
                    if 'ref' in transform:
                        transform['ref'] = urljoin(bblock.metadata['sourceFiles'], transform['ref'])
                    bblock.metadata['transforms'].append(transform)

        if bblock.published_semantic_uplift:
            bblock.metadata['semanticUplift'] = bblock.published_semantic_uplift

        return True

    filter_id = None
    if bb_filter:
        filter_id = False
        filter_p = Path(bb_filter)
        if filter_p.exists():
            # Find closest bblocks.json
            for p in itertools.chain((filter_p,), filter_p.parents):
                p = p.resolve()
                for bb in bbr.bblocks.values():
                    if p in (bb.files_path, bb.tests_dir.resolve(), bb.annotated_path.resolve()):
                        filter_id = bb.identifier
                        break
                if filter_id:
                    break
        else:
            filter_id = bb_filter

    if transformers:
        logger.info("Available transformers:\n%s", ' - ' + '\n - '.join(sorted(transformers)))
    else:
        logger.info("No transformers found")

    extender = Extender(bbr)
    stale_oas_extension_bblocks: list[str] = []
    annotate_register_path = (write_register_snapshot(sandbox_dir, Stage.ANNOTATE, hook_register_skeleton)
                              if build_plugins else None)
    for building_block in bbr.bblocks.values():
        if filter_id is None or building_block.identifier == filter_id:
            if not steps or 'annotate' in steps:
                # Needed by x-bblocks-metadata in the annotated schema, before do_postprocess() runs
                resolve_date_of_last_change(building_block)
                if build_plugins:
                    dispatch_before_bblock(build_plugins, sandbox_dir, Stage.ANNOTATE,
                                           _bblock_hook_payload(building_block, cwd, urls_resolved=False),
                                           annotate_register_path, {**hook_context, 'light': False}, fail_on_error)

                openapi_contents = None
                if building_block.extensionPoints:
                    try:
                        extended_schema, is_openapi = extender.process_extensions(building_block)
                    except Exception as e:
                        raise Exception(f'Error processing extension points for {building_block.identifier}') from e

                    if is_openapi:
                        openapi_contents = extended_schema
                        last_modified = _git_last_modified(building_block.files_path)
                        if last_modified and last_modified < OAS_EXTENSION_PROCESSING_SINCE:
                            logger.warning(
                                "%s declares extensionPoints against an OpenAPI document, and its "
                                "files were last committed on %s - before extensionPoints started "
                                "being actively processed against OpenAPI documents (previously "
                                "declarative-only). Please review %s's newly-generated OpenAPI "
                                "document, then commit any change under its directory (e.g. bump "
                                "bblock.json's dateOfLastChange) to clear this warning.",
                                building_block.identifier, last_modified, building_block.identifier)
                            stale_oas_extension_bblocks.append(building_block.identifier)
                    else:
                        with log_indent():
                            for annotated in write_annotated_schema(bblock=building_block, bblocks_register=bbr,
                                                                    annotated_schema=extended_schema,
                                                                    oas30_downcompile=schemas_oas30_downcompile):
                                logger.info("- %s", annotated)

                elif building_block.schema.exists:

                    if building_block.openapi.exists:
                        raise ValueError('A schema and an OpenAPI document cannot be provided '
                                         'for the same building block')

                    if building_block.schema.is_url:
                        # Force caching remote file
                        _ = building_block.schema_contents

                    # Annotate schema
                    logger.info("Annotating schema for %s", building_block.identifier)

                    if building_block.ldContext:
                        if is_url(building_block.ldContext):
                            # Use URL directly
                            default_jsonld_context = building_block.ldContext
                            # Force caching remote file
                            _ = building_block.jsonld_context_contents
                        else:
                            # Use path relative to bblock.json
                            default_jsonld_context = building_block.files_path / building_block.ldContext
                    else:
                        # Try local context.jsonld
                        default_jsonld_context = building_block.files_path / 'context.jsonld'
                        if not default_jsonld_context.is_file():
                            default_jsonld_context = None

                    if default_jsonld_context:
                        building_block.metadata['ldContext'] = str(default_jsonld_context)

                    try:
                        with log_indent():
                            for annotated in annotate_schema(building_block,
                                                             bblocks_register=bbr,
                                                             context=default_jsonld_context,
                                                             base_url=base_url,
                                                             oas30_downcompile=schemas_oas30_downcompile):
                                logger.info("- %s", annotated)
                    except Exception as e:
                        if fail_on_error:
                            raise Exception(f"Error annotating schema for {building_block.identifier}") from e
                        logger.error("Error annotating schema for %s", building_block.identifier, exc_info=e)

                # When extensionPoints resolved to an OpenAPI document, building_block.openapi (if
                # present) was already consumed inside process_extensions as an additions document
                # (new paths/webhooks/components merged into the base) - don't clobber that result
                # by reloading and treating it as a standalone, full replacement document here.
                openapi_already_processed = building_block.extensionPoints and openapi_contents is not None
                if building_block.openapi.exists and not openapi_already_processed:
                    openapi_contents = building_block.openapi.load_yaml()

                if openapi_contents:
                    logger.info("Annotating OpenAPI document for %s", building_block.identifier)
                    try:
                        openapi_resolved = resolve_all_schema_references(openapi_contents, bbr,
                                                                         building_block, building_block.openapi,
                                                                         base_url)
                        building_block.output_openapi.parent.mkdir(parents=True, exist_ok=True)
                        dump_yaml(openapi_resolved, building_block.output_openapi)
                        with log_indent():
                            logger.info("- %s", os.path.relpath(building_block.output_openapi))

                            if openapi_resolved.get('openapi', '').startswith('3.1') and schemas_oas30_downcompile:
                                logger.info("Downcompiling OpenAPI document to 3.0 for %s",
                                            building_block.identifier)
                                oas30_doc_fn = building_block.output_openapi_30
                                oas30_doc = oas31_to_oas30(openapi_resolved,
                                                           PathOrUrl(oas30_doc_fn).with_base_url(base_url),
                                                           bbr)
                                dump_yaml(oas30_doc, oas30_doc_fn)
                                logger.info("- %s", os.path.relpath(oas30_doc_fn))
                    except Exception as e:
                        logger.warning("%s while processing OpenAPI document for %s: %s",
                                       type(e).__name__, building_block.identifier, e)

                if build_plugins:
                    dispatch_after_bblock(build_plugins, sandbox_dir, Stage.ANNOTATE,
                                          _bblock_hook_payload(building_block, cwd, urls_resolved=False),
                                          annotate_register_path, {**hook_context, 'light': False}, fail_on_error)

            if building_block.ontology.exists:
                building_block.metadata.pop('ontology', None)
                try:
                    if building_block.ontology.is_path and building_block.ontology_graph:
                        building_block.output_ontology.parent.mkdir(parents=True, exist_ok=True)
                        building_block.ontology_graph.serialize(building_block.output_ontology, 'ttl')
                        building_block.metadata['ontology'] = PathOrUrl(building_block.output_ontology)\
                            .with_base_url(base_url)
                    elif building_block.ontology.is_url:
                        # Force cache
                        _ = building_block.ontology_graph
                        building_block.metadata['ontology'] = building_block.ontology.value
                except Exception as e:
                    # Ontology is supplementary metadata (not consumed by schema/JSON-LD/SHACL
                    # generation, only by the optional triplestore ontology upload), so a bad
                    # link is never allowed to fail the whole build, regardless of fail_on_error --
                    # fall back to the user-provided value as-is.
                    logger.warning("Could not process ontology for %s, keeping user-provided value as-is: %s",
                                   building_block.identifier, e)
                    building_block.metadata['ontology'] = building_block.ontology.with_base_url(base_url)

        if base_url and building_block.remote_cache_dir.is_dir():
            building_block.metadata['remoteCacheDir'] = (
                    base_url + os.path.relpath(building_block.remote_cache_dir.resolve(), cwd) + '/'
            )

        if isinstance(building_block.metadata.get('schema'), str):
            building_block.metadata['schema'] = {'application/yaml': building_block.metadata['schema']}

        child_bblocks.append(building_block)

    _hook_phase = 'jsonld'
    if not steps or 'jsonld' in steps:
        logger.info("Writing JSON-LD contexts")
        # Create JSON-LD contexts
        jsonld_register_path = (write_register_snapshot(sandbox_dir, Stage.JSONLD, hook_register_skeleton)
                                if build_plugins else None)
        with log_indent():
            for building_block in child_bblocks:
                if filter_id is not None and building_block.identifier != filter_id:
                    continue
                if build_plugins:
                    dispatch_before_bblock(build_plugins, sandbox_dir, Stage.JSONLD,
                                           _bblock_hook_payload(building_block, cwd, urls_resolved=False),
                                           jsonld_register_path, {**hook_context, 'light': False}, fail_on_error)
                if building_block.annotated_schema.is_file():
                    written_context = None
                    try:
                        written_context, written_resolved = write_jsonld_context(building_block.annotated_schema, bbr)
                        if written_context:
                            try:
                                nodejsrun = subprocess.run([
                                    'node',
                                    str(Path(__file__).parent.joinpath('validation/validate-jsonld.js')),
                                    str(written_context),
                                ], capture_output=True)
                                if nodejsrun.returncode == 26:  # validation error
                                    raise ValueError(nodejsrun.stdout.decode())
                                elif nodejsrun.returncode == 0:
                                    written_context = f"{written_context} (validated)"
                            except FileNotFoundError:
                                # node not installed
                                pass
                            logger.info("- %s", os.path.relpath(written_context))
                        if written_resolved:
                            logger.info("- %s", os.path.relpath(written_resolved))
                    except Exception as e:
                        # A bad JSON-LD context is not a showstopper (the rest of the bblock is still
                        # processed, and anything depending on the context will report its own errors):
                        # log it and surface it in the bblock's validation report, regardless of fail_on_error.
                        written_context_msg = f" ({written_context})" if written_context else ''
                        logger.error("Error writing context for %s%s",
                                     building_block.identifier, written_context_msg, exc_info=e)
                        building_block.build_validation_items.append(
                            jsonld_context_error_item(
                                Path(written_context) if written_context
                                else building_block.annotated_schema.parent / 'context.jsonld',
                                e))
                if build_plugins:
                    dispatch_after_bblock(build_plugins, sandbox_dir, Stage.JSONLD,
                                          _bblock_hook_payload(building_block, cwd, urls_resolved=False),
                                          jsonld_register_path, {**hook_context, 'light': False}, fail_on_error)

    _hook_phase = 'finalize'
    finalize_register_path = (write_register_snapshot(sandbox_dir, Stage.FINALIZE, hook_register_skeleton)
                              if build_plugins else None)
    finalize_context = {**hook_context, 'light': None}
    output_bblocks = []
    for building_block in child_bblocks:
        light = filter_id is not None and building_block.identifier != filter_id
        lightmsg = ' (light)' if light else ''
        logger.info("Postprocessing building block %s%s", building_block.identifier, lightmsg)
        with log_indent():
            if build_plugins:
                finalize_context['light'] = light
                dispatch_before_bblock(build_plugins, sandbox_dir, Stage.FINALIZE,
                                       _bblock_hook_payload(building_block, cwd, urls_resolved=False),
                                       finalize_register_path, finalize_context, fail_on_error)
            if do_postprocess(building_block, light=light):
                output_bblocks.append(building_block.metadata)
            else:
                logger.error("%s failed postprocessing, skipping...", building_block.identifier)
            if build_plugins:
                dispatch_after_bblock(build_plugins, sandbox_dir, Stage.FINALIZE,
                                      _bblock_hook_payload(building_block, cwd, urls_resolved=True),
                                      finalize_register_path, finalize_context, fail_on_error)

    _hook_phase = 'transforms'
    if not steps or 'transforms' in steps:
        logger.info("Running transforms")
        transforms_register_path = (write_register_snapshot(sandbox_dir, Stage.TRANSFORMS, hook_register_skeleton)
                                    if build_plugins else None)
        with log_indent():
            for building_block in child_bblocks:
                light = filter_id is not None and building_block.identifier != filter_id
                if light or not building_block.transforms:
                    continue
                logger.info("%s", building_block.identifier)
                if build_plugins:
                    dispatch_before_bblock(build_plugins, sandbox_dir, Stage.TRANSFORMS,
                                           _bblock_hook_payload(building_block, cwd, urls_resolved=True),
                                           transforms_register_path, {**hook_context, 'light': False}, fail_on_error)
                with log_indent():
                    transform_report_items = apply_transforms(
                                     building_block, outputs_path=test_outputs_path, base_url=base_url,
                                     sandbox_dir=sandbox_dir, bblocks_register=bbr,
                                     github_base_url=github_base_url,
                                     git_repository=additional_metadata.get('gitRepository'),
                                     id_prefix=id_prefix,
                                     imported_register_urls=imported_registers,
                                     transform_plugins=transform_plugins,
                                     allowed_transform_types=allowed_transform_types,
                                     plugin_validators=plugin_validators,
                                     shacl_allow_warnings=shacl_allow_warnings)
                    # Transform results count towards the bblock's own validation report, if it has one
                    # (i.e. the tests step ran for it); never subject to fail_on_error.
                    if transform_report_items and (bblock_report := validation_reports.get(
                            building_block.identifier)):
                        if add_transform_items(bblock_report, transform_report_items, base_url):
                            building_block.metadata['validationPassed'] = False
                if build_plugins:
                    dispatch_after_bblock(build_plugins, sandbox_dir, Stage.TRANSFORMS,
                                          _bblock_hook_payload(building_block, cwd, urls_resolved=True),
                                          transforms_register_path, {**hook_context, 'light': False}, fail_on_error)

    if filter_id is None:
        cleanup_sandbox(sandbox_dir, child_bblocks)

    _hook_phase = 'doc'
    if not steps or 'doc' in steps:
        logger.info("Generating documentation")
        doc_register_path = (write_register_snapshot(sandbox_dir, Stage.DOC, hook_register_skeleton)
                             if build_plugins else None)
        doc_context = {**hook_context, 'light': None}
        with log_indent():
            for building_block in child_bblocks:
                light = filter_id is not None and building_block.identifier != filter_id
                if build_plugins:
                    doc_context['light'] = light
                    dispatch_before_bblock(build_plugins, sandbox_dir, Stage.DOC,
                                           _bblock_hook_payload(building_block, cwd, urls_resolved=True),
                                           doc_register_path, doc_context, fail_on_error)
                if not light:
                    logger.info("%s", building_block.identifier)
                    with log_indent():
                        doc_generator.generate_doc(building_block)
                if base_url and viewer_path:
                    building_block.metadata.setdefault('documentation', {})['bblocks-viewer'] = {
                        'mediatype': 'text/html',
                        'url': urljoin(base_url, f"{viewer_path}/bblock/{building_block.identifier}"),
                    }
                if build_plugins:
                    dispatch_after_bblock(build_plugins, sandbox_dir, Stage.DOC,
                                          _bblock_hook_payload(building_block, cwd, urls_resolved=True),
                                          doc_register_path, doc_context, fail_on_error)
    elif base_url and viewer_path:
        for building_block in child_bblocks:
            building_block.metadata.setdefault('documentation', {})['bblocks-viewer'] = {
                'mediatype': 'text/html',
                'url': urljoin(base_url, f"{viewer_path}/bblock/{building_block.identifier}"),
            }

    full_validation_report_url = None
    full_validation_report_url_json = None
    if not steps or 'tests' in steps:
        logger.info("Writing validation report to %s and %s",
                    test_outputs_path / 'report.html', test_outputs_path / 'report.json')
        if base_url:
            full_validation_report_url = (f"{base_url}{os.path.relpath(Path(test_outputs_path).resolve(), cwd)}"
                                          f"/report.html")
            full_validation_report_url_json = (f"{base_url}{os.path.relpath(Path(test_outputs_path).resolve(), cwd)}"
                                               f"/report.json")
        write_report(json_reports=list(validation_reports.values()),
                     report_fn=test_outputs_path / 'report.html',
                     json_report_fn=test_outputs_path / 'report.json',
                     base_url=base_url)

    _hook_phase = 'register'
    if output_file and (not steps or 'register' in steps):

        output_register_json = {}

        if 'name' not in additional_metadata and git_repo_path:
            output_register_json['name'] = git_repo_path.name

        if base_url:
            output_register_json['baseURL'] = base_url
            if viewer_path:
                output_register_json['viewerURL'] = urljoin(base_url, viewer_path)

        if register_license:
            output_register_json['license'] = register_license

        if full_validation_report_url:
            output_register_json['validationReport'] = full_validation_report_url
        if full_validation_report_url_json:
            output_register_json['validationReportJson'] = full_validation_report_url_json

        if additional_metadata:
            output_register_json = {
                **additional_metadata,
                **output_register_json,
            }

        if imported_bblocks.real_metadata_urls:
            output_register_json['imports'] = list(imported_bblocks.real_metadata_urls.values())
        output_register_json['bblocks'] = [_apply_bblocks_uri_refs(bb) for bb in output_bblocks]

        if viewer_config:
            output_register_json['viewer'] = viewer_config

        if local_url_mappings:
            # Only present when bblocks-config-local.yml is (i.e. never in CI): lets the
            # local viewer serve and use the same mappings.
            output_register_json['localUrlMappings'] = {str(k): str(v) for k, v in local_url_mappings.items()}

        if transform_plugins:
            output_register_json['transformPlugins'] = transform_plugins

        if validator_plugins:
            output_register_json['validatorPlugins'] = validator_plugins

        if build_plugin_entries:
            output_register_json['buildPlugins'] = build_plugin_entries

        remote_cache_dir_url = f"{base_url}{os.path.relpath(Path(remote_cache_dir).resolve(), cwd)}"
        output_register_json['remoteCacheDir'] = remote_cache_dir_url

        self_link = PathOrUrl(output_file).with_base_url(base_url)

        output_register_json['links'] = [
            {
                'rel': 'self',
                'href': self_link,
                'type': 'application/json',
                'title': 'This Building Blocks Register in JSON format',
            }
        ]
        if links:
            for link in links:
                output_register_json['links'].append({
                    **link,
                    'href': PathOrUrl(link['href']).with_base_url(base_url),
                })

        if build_plugins:
            _hook_phase = 'after_register'
            output_register_json = dispatch_after_register(
                build_plugins, sandbox_dir, output_register_json, hook_context)
            _hook_phase = 'register'

        if output_file == '-':
            print(json.dumps(output_register_json, indent=2, cls=CustomJSONEncoder))
        else:
            with open(output_file, 'w') as f:
                json.dump(output_register_json, f, indent=2, cls=CustomJSONEncoder)

            summary_file = Path(output_file).with_name('register-summary.md')
            with open(summary_file, 'w') as f:
                reg_name = output_register_json.get('name', '')
                reg_abstract = output_register_json.get('abstract', '')
                reg_description = output_register_json.get('description', '')

                if reg_name:
                    f.write(f"# {reg_name}\n\n")
                if reg_abstract:
                    f.write(f"{reg_abstract}\n\n")
                if reg_description:
                    f.write(f"{reg_description}\n\n")

                f.write("## Building Blocks\n\n")
                for bb in output_register_json.get('bblocks', []):
                    bb_id = bb.get('itemIdentifier', '')
                    bb_type = bb.get('itemClass', '')
                    bb_name = bb.get('name', '')
                    bb_abstract = bb.get('abstract', '')
                    title = f"`{bb_id}`"
                    if bb_name:
                        title += f" — {bb_name}"
                    f.write(f"### {title}\n\n")
                    if bb_type:
                        f.write(f"**Type:** {bb_type}\n\n")
                    if bb_abstract:
                        f.write(f"{bb_abstract}\n\n")

    logger.info("Finished processing %d building blocks", len(output_bblocks))

    if stale_oas_extension_bblocks:
        banner_width = 78
        logger.warning('\n'.join([
            '=' * banner_width,
            'OpenAPI extensionPoints are now actively processed (previously declarative-only,'
            ' a no-op). The following building blocks declare extensionPoints against an'
            ' OpenAPI document and were last committed before that change - please review'
            ' their newly-generated OpenAPI documents, then commit any change under each'
            ' bblock\'s directory (e.g. bump its bblock.json dateOfLastChange) to clear its'
            ' warning:',
            *(f'  - {bb_id}' for bb_id in stale_oas_extension_bblocks),
            '=' * banner_width,
        ]))

    return output_bblocks


def _main():
    parser = ArgumentParser()

    parser.add_argument(
        'output_register',
        default='register.json',
        help='Output JSON Building Blocks register document',
    )

    parser.add_argument(
        '-u',
        '--base-url',
        help='Base URL for hyperlink generation',
    )

    parser.add_argument(
        'registered_items',
        default='registereditems',
        help='Registered items directory',
    )

    parser.add_argument(
        '-N',
        '--no-output',
        action='store_true',
        help='Do not generate output JSON register document',
    )

    parser.add_argument(
        '-s',
        '--metadata-schema',
        help="JSON schema for Building Block metadata validation",
    )

    parser.add_argument(
        '-t',
        '--templates-dir',
        help='Templates directory',
        default='templates'
    )

    parser.add_argument(
        '--fail-on-error',
        action='store_true',
        help='Fail run if an error is encountered',
    )

    parser.add_argument(
        '-p',
        '--identifier-prefix',
        default='ogc.',
        help='Building blocks identifier prefix',
    )

    args = parser.parse_args()

    postprocess(args.registered_items,
                output_file=None if args.no_output else args.output_register,
                base_url=args.base_url,
                templates_dir=args.templates_dir,
                fail_on_error=args.fail_on_error,
                id_prefix=args.identifier_prefix)


if __name__ == '__main__':
    _main()
