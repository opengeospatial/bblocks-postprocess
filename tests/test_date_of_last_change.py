"""Coverage for postprocess.resolve_date_of_last_change, against real git repositories."""
import logging
import os
import subprocess
from pathlib import Path
from types import SimpleNamespace

import pytest

from ogc.bblocks.postprocess import resolve_date_of_last_change

ADDED = '2020-01-01T00:00:00Z'


def _git(cwd, *args, date=None):
    env = {**os.environ,
           'GIT_AUTHOR_NAME': 'Test', 'GIT_AUTHOR_EMAIL': 'test@example.com',
           'GIT_COMMITTER_NAME': 'Test', 'GIT_COMMITTER_EMAIL': 'test@example.com'}
    if date:
        env['GIT_AUTHOR_DATE'] = env['GIT_COMMITTER_DATE'] = f'{date}T12:00:00+00:00'
    subprocess.run(['git', '-c', 'protocol.file.allow=always', *args],
                   cwd=cwd, check=True, capture_output=True, env=env)


def _commit_file(repo: Path, name: str, date: str):
    path = repo / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(date)
    _git(repo, 'add', name)
    _git(repo, 'commit', '-q', '-m', name, date=date)


def _resolve(path: Path, declared=None) -> str | None:
    metadata = {'dateTimeAddition': ADDED}
    if declared:
        metadata['dateOfLastChange'] = declared
    bblock = SimpleNamespace(files_path=path, metadata=metadata)
    resolve_date_of_last_change(bblock)
    return bblock.metadata.get('dateOfLastChange')


@pytest.fixture
def repo(tmp_path):
    """Block `a` last changed on 2024-01-10, block `b` on 2025-06-20."""
    path = tmp_path / 'repo'
    path.mkdir()
    _git(path, 'init', '-q')
    _commit_file(path, 'a/bblock.json', '2024-01-10')
    _commit_file(path, 'b/bblock.json', '2025-06-20')
    return path


@pytest.mark.parametrize('declared, expected', [
    (None, '2024-01-10'),
    ('2023-01-01', '2024-01-10'),
    ('2026-02-02', '2026-02-02'),
    ('not-a-date', '2024-01-10'),
])
def test_later_of_declared_and_git_date(repo, declared, expected):
    assert _resolve(repo / 'a', declared) == expected


def test_relative_path(repo, monkeypatch):
    monkeypatch.chdir(repo)
    assert _resolve(Path('a')) == '2024-01-10'


@pytest.mark.parametrize('declared, expected', [(None, '2020-01-01'), ('2023-01-01', '2023-01-01')])
def test_without_git(tmp_path, declared, expected):
    assert _resolve(tmp_path, declared) == expected


@pytest.mark.parametrize('declared, expected', [(None, '2020-01-01'), ('2023-01-01', '2023-01-01')])
def test_shallow_clone_ignores_git_and_warns_once(repo, tmp_path, caplog, declared, expected):
    shallow = tmp_path / 'shallow'
    _git(tmp_path, 'clone', '-q', '--depth', '1', repo.as_uri(), str(shallow))

    with caplog.at_level(logging.WARNING, logger='ogc.bblocks.postprocess'):
        assert _resolve(shallow / 'a', declared) == expected
        assert _resolve(shallow / 'b', declared) == expected

    assert len([r for r in caplog.records if 'shallow git clone' in r.getMessage()]) == 1


def test_partial_clone_has_git_dates(repo, tmp_path):
    _git(repo, 'config', 'uploadpack.allowFilter', 'true')
    partial = tmp_path / 'partial'
    _git(tmp_path, 'clone', '-q', '--filter=blob:none', repo.as_uri(), str(partial))
    assert _resolve(partial / 'a') == '2024-01-10'


def test_submodule_uses_its_own_history(repo, tmp_path):
    parent = tmp_path / 'parent'
    parent.mkdir()
    _git(parent, 'init', '-q')
    _git(parent, 'submodule', 'add', '-q', repo.as_uri(), 'ext')
    _git(parent, 'commit', '-q', '-m', 'add submodule', date='2026-07-07')
    assert _resolve(parent / 'ext' / 'a') == '2024-01-10'
