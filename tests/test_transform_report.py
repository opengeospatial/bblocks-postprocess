"""Tests for transform-related items in the per-bblock validation report: apply_transforms()
returns report items (failed runs, skips, profile validation), and add_transform_items()
merges them into the bblock's report dict, counting towards its result."""
from pathlib import Path
from types import SimpleNamespace

import pytest

from ogc.bblocks import transform as transform_mod
from ogc.bblocks.models import BuildingBlock, Transformer, TransformResult
from ogc.bblocks.transform import apply_transforms
from ogc.bblocks.transformers import transformers
from ogc.bblocks.validate import add_transform_items, report_to_dict, write_report
from ogc.bblocks.validation import (ValidationItemSeverity, ValidationItemSource, ValidationItemSourceType, ValidationReportEntry,
                                    ValidationReportItem, ValidationReportSection)

JSON = 'application/json'


class StubTransformer(Transformer):

    def __init__(self, result: TransformResult | Exception):
        super().__init__(['stub'], default_inputs=[JSON], default_outputs=[JSON])
        self.result = result

    def transform(self, metadata):
        if isinstance(self.result, Exception):
            raise self.result
        return self.result


def _bblock(transforms, examples=True, identifier='test.bblock'):
    return SimpleNamespace(
        identifier=identifier,
        name='Test',
        subdirs=identifier,
        transforms=transforms,
        examples=[{'snippets': [{'language': 'json', 'code': '{}'}]}] if examples is True else examples,
        example_prefixes={},
        shaclClosures=[],
        files_path=Path('.'),
    )


def _transform(**kwargs):
    return {'id': 'tf', 'type': 'stub', 'code': '', **kwargs}


@pytest.fixture(autouse=True)
def _stubs(mocker, monkeypatch):
    mocker.patch.object(transform_mod, '_bblock_context_dict', return_value={
        'bblock_id': 'test.bblock', 'bblock_name': 'Test', 'bblock_version': None, 'bblock_tags': [],
        'bblock_files_path': None, 'bblock_annotated_path': None, 'bblock_metadata': {},
        'source_schema_path': None, 'annotated_schema_path': None, 'jsonld_context_path': None,
    })
    mocker.patch.object(transform_mod, 'TransformContext', side_effect=lambda **kw: SimpleNamespace(**kw))
    mocker.patch.object(transform_mod, 'TransformMetadata', side_effect=lambda **kw: SimpleNamespace(**kw))
    mocker.patch.object(transform_mod, '_ensure_transform_sandboxes', return_value={})
    monkeypatch.setitem(transformers, 'stub', StubTransformer(TransformResult(output='{}', success=True)))


def _run(bblock, tmp_path, **kwargs):
    return apply_transforms(bblock, outputs_path=tmp_path, **kwargs)


def test_no_transforms_returns_empty_list(tmp_path):
    assert _run(_bblock([]), tmp_path) == []


def test_successful_transform_without_profiles_reports_nothing(tmp_path):
    assert _run(_bblock([_transform()]), tmp_path) == []


def test_failed_transform_is_reported_with_the_stored_stderr(tmp_path, monkeypatch):
    monkeypatch.setitem(transformers, 'stub', StubTransformer(
        TransformResult(output=None, success=False, stderr='boom: bad input')))
    bblock = _bblock([_transform()])

    items = _run(bblock, tmp_path)

    assert len(items) == 1
    item = items[0]
    assert item.failed
    assert item.source.type == ValidationItemSourceType.TRANSFORM
    assert item.source.transform_id == 'tf'
    # 1-based, like the other report items
    assert (item.source.example_index, item.source.snippet_index) == (1, 1)
    [entry] = item.sections[ValidationReportSection.TRANSFORM]
    assert entry.is_error
    stored = bblock.examples[0]['snippets'][0]['transformResults']['tf']['stderr']
    assert entry.message == stored == 'boom: bad input'
    assert entry.payload['transformId'] == 'tf'


def test_transformer_exception_is_reported_as_failure(tmp_path, monkeypatch):
    monkeypatch.setitem(transformers, 'stub', StubTransformer(RuntimeError('kaput')))

    [item] = _run(_bblock([_transform()]), tmp_path)

    assert item.failed
    assert 'RuntimeError: kaput' in item.sections[ValidationReportSection.TRANSFORM][0].message


def test_skipped_for_unregistered_type_is_reported_as_info(tmp_path):
    [item] = _run(_bblock([_transform(type='nonexistent')]), tmp_path)

    assert not item.failed
    assert item.source.example_index is None
    [entry] = item.sections[ValidationReportSection.TRANSFORM]
    assert not entry.is_error
    assert "no transformer registered for type 'nonexistent'" in entry.message


def test_skipped_for_denied_permission_is_reported_as_info(tmp_path):
    [item] = _run(_bblock([_transform(type='python')]), tmp_path, allowed_transform_types=set())

    assert not item.failed
    [entry] = item.sections[ValidationReportSection.TRANSFORM]
    assert "'python' was not permitted" in entry.message


def test_skipped_for_unmet_python_version_is_reported_as_info(tmp_path):
    transform = _transform(type='python', metadata={'dependencies': {'python': '>=99'}})

    [item] = _run(_bblock([transform]), tmp_path)

    assert not item.failed
    assert 'requires Python >=99' in item.sections[ValidationReportSection.TRANSFORM][0].message


def test_skips_are_not_reported_for_bblocks_without_examples(tmp_path):
    assert _run(_bblock([_transform(type='nonexistent')], examples=[]), tmp_path) == []


def test_language_filtered_snippets_are_not_reported(tmp_path):
    bblock = _bblock([_transform()], examples=[{'snippets': [{'language': 'xml', 'code': '<a/>'}]}])

    assert _run(bblock, tmp_path) == []


# --- profile validation -------------------------------------------------------------------------

def _profile_bblock(mocker, identifier='profile.bblock'):
    profile = mocker.create_autospec(BuildingBlock, instance=True)
    profile.identifier = identifier
    profile.name = 'Profile'
    return profile


def _register(mocker, profile=None):
    register = mocker.Mock()
    register.get.side_effect = lambda i: profile if profile is not None and i == profile.identifier else None
    register.get_inherited_closure_sources.return_value = []
    mocker.patch.object(transform_mod, '_build_transforms_registry', return_value={})
    return register


def _profiled(profile_id='profile.bblock'):
    return _bblock([_transform(outputs={'profiles': [f'bblocks://{profile_id}']})])


def test_profile_not_found_is_reported_as_error(mocker, tmp_path):
    [item] = _run(_profiled('missing.profile'), tmp_path, bblocks_register=_register(mocker))

    assert item.failed
    assert item.source.type == ValidationItemSourceType.TRANSFORM_OUTPUT
    assert item.source.profile_id == 'missing.profile'
    assert 'building block not found' in item.sections[ValidationReportSection.TRANSFORM][0].message


def test_validator_exception_is_reported_as_error(mocker, tmp_path):
    profile = _profile_bblock(mocker)
    mocker.patch.object(transform_mod, 'validate_transform_output', side_effect=ValueError('bad shape'))

    [item] = _run(_profiled(), tmp_path, bblocks_register=_register(mocker, profile))

    assert item.failed
    assert item.source.type == ValidationItemSourceType.TRANSFORM_OUTPUT
    [entry] = item.sections[ValidationReportSection.TRANSFORM]
    assert 'ValueError: bad shape' in entry.message
    assert entry.payload['exception'] == 'ValueError'


def test_valid_output_gets_an_info_entry(mocker, tmp_path):
    profile = _profile_bblock(mocker)
    validated = ValidationReportItem(ValidationItemSource(
        type=ValidationItemSourceType.TRANSFORM_OUTPUT, transform_id='tf', profile_id='profile.bblock'))
    validate = mocker.patch.object(transform_mod, 'validate_transform_output', return_value=validated)

    items = _run(_profiled(), tmp_path, bblocks_register=_register(mocker, profile))

    assert items == [validated]
    assert not validated.failed
    [entry] = validated.sections[ValidationReportSection.TRANSFORM]
    assert not entry.is_error
    assert "valid against profile 'profile.bblock'" in entry.message
    assert (validate.call_args.kwargs['example_index'], validate.call_args.kwargs['snippet_index']) == (1, 1)


def test_failed_output_validation_keeps_its_own_entries_without_info(mocker, tmp_path):
    profile = _profile_bblock(mocker)
    failed = ValidationReportItem(ValidationItemSource(
        type=ValidationItemSourceType.TRANSFORM_OUTPUT, transform_id='tf', profile_id='profile.bblock'))
    failed.add_entry(ValidationReportEntry(section=ValidationReportSection.JSON_SCHEMA, message='nope',
                                           is_error=True))
    mocker.patch.object(transform_mod, 'validate_transform_output', return_value=failed)

    [item] = _run(_profiled(), tmp_path, bblocks_register=_register(mocker, profile))

    assert item.failed
    assert not item.sections[ValidationReportSection.TRANSFORM]


# --- report serialization / merging -------------------------------------------------------------

def _bblock_report(items=()):
    return report_to_dict(SimpleNamespace(identifier='test.bblock', name='Test'), list(items))


def _item(failed=False, **source_kwargs):
    item = ValidationReportItem(ValidationItemSource(type=ValidationItemSourceType.TRANSFORM, **source_kwargs))
    item.add_entry(ValidationReportEntry(section=ValidationReportSection.TRANSFORM, message='msg',
                                         is_error=failed))
    return item


def test_report_to_dict_keeps_zero_indexes_and_emits_profile_id():
    report = _bblock_report([_item(transform_id='tf', profile_id='p', example_index=0, snippet_index=0)])

    source = report['items'][0]['source']
    assert source['exampleIndex'] == 0
    assert source['snippetIndex'] == 0
    assert source['profileId'] == 'p'
    assert source['transformId'] == 'tf'


def test_add_transform_items_without_items_changes_nothing():
    report = _bblock_report()

    assert add_transform_items(report, []) is False
    assert 'transforms' not in report
    assert report['result']


def test_add_transform_items_counts_towards_result_and_counts():
    report = _bblock_report([_item()])
    assert report['counts'] == {'total': 1, 'passed': 1, 'failed': 0}

    failed = add_transform_items(report, [_item(transform_id='ok'), _item(failed=True, transform_id='bad')])

    assert failed is True
    assert report['result'] is False
    assert report['counts'] == {'total': 3, 'passed': 2, 'failed': 1}
    assert [i['source']['transformId'] for i in report['transforms']] == ['ok', 'bad']
    assert len(report['items']) == 1


def test_add_transform_items_with_only_passing_items_keeps_result_and_computes_warnings():
    report = _bblock_report([_item()])
    warning = _item(transform_id='w')
    warning.sections[ValidationReportSection.TRANSFORM][0].severity = ValidationItemSeverity.WARNING

    assert add_transform_items(report, [warning]) is False

    assert report['result'] is True
    assert report['hasWarnings'] is True


def test_add_transform_items_never_flips_a_failed_report_back_to_passed():
    report = _bblock_report([_item(failed=True)])

    assert add_transform_items(report, [_item()]) is True
    assert report['result'] is False
    assert report['counts'] == {'total': 2, 'passed': 1, 'failed': 1}


def test_add_transform_items_merges_global_errors():
    global_item = _item(failed=True, transform_id='tf')
    global_item.sections[ValidationReportSection.TRANSFORM][0].is_global = True
    report = _bblock_report()

    add_transform_items(report, [global_item])

    assert 'TRANSFORM' in report['globalErrors']
    assert report['result'] is False


def test_html_report_renders_transform_items_without_filename(tmp_path):
    report = _bblock_report([_item()])
    add_transform_items(report, [
        _item(failed=True, transform_id='tf', example_index=1, snippet_index=2),
        _item(transform_id='tf2', profile_id='some.profile'),
    ])
    out = tmp_path / 'report.html'

    write_report([report], report_fn=out, json_report_fn=tmp_path / 'report.json')

    html = out.read_text()
    assert 'Transform tf (example 1, snippet 2)' in html
    assert 'Transform tf2 → profile some.profile' in html
    assert '>Transforms</h6>' in html
