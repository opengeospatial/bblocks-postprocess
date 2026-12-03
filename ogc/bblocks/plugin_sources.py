"""Shared handling of a plugin entry's ``pip`` dependencies and its published source info.

Transform, validator and build plugins all publish the same ``pip`` / ``url`` fields
into ``register.json``; keep that logic here so there is a single place to change.
"""
import re
from typing import Any
from urllib.parse import urlsplit, urlunsplit

# PEP 508 direct reference: "name[extras] @ <url>"; whitespace around "@" is optional.
# A package name can't contain ":" or "/", so this doesn't match "git+https://...@ref"
# or "https://user@host/...", and requiring "://" after "@" skips invalid "name@1.0".
_DIRECT_REF = re.compile(r'^\s*[A-Za-z0-9][A-Za-z0-9._-]*\s*(?:\[[^\]]*\])?\s*@\s*(\S+://.+)$')


def normalize_pip(plugin: dict) -> list[str]:
    """Return a plugin entry's ``pip`` setting as a list (it may be a string, a list or absent)."""
    pip = plugin.get('pip')
    if not pip:
        return []
    if isinstance(pip, str):
        return [pip]
    return list(pip)


def pip_to_url(pip_spec: str) -> str | None:
    """Derive a human-facing URL from a pip install specifier, or None if not applicable."""
    if not pip_spec:
        return None
    # Local paths — no meaningful URL
    if pip_spec.startswith(('/', './', '../')):
        return None
    # PEP 508 direct reference (e.g. "name @ git+https://...@ref" or "name@git+https://...")
    if m := _DIRECT_REF.match(pip_spec):
        return pip_to_url(m.group(1).strip())
    # VCS URL: git+https://.../.git[@ref][#egg=...]
    if pip_spec.startswith('git+'):
        parts = urlsplit(pip_spec[4:])            # strip git+
        # Strip @ref from the path only, so "git@host" in the netloc is kept
        path = re.sub(r'@[^@]*$', '', parts.path)
        path = re.sub(r'\.git$', '', path.rstrip('/'))  # strip .git
        return urlunsplit((parts.scheme, parts.netloc, path, '', ''))
    # Plain archive/wheel URL
    if pip_spec.startswith(('https://', 'http://')):
        return pip_spec
    # Standard package name, possibly with version specifier or extras
    name = re.split(r'[>=<!~\[@\s]', pip_spec)[0].strip()
    if name:
        return f'https://pypi.org/project/{name}'
    return None


def plugin_source_fields(plugin: dict) -> dict[str, Any]:
    """Build the source-related fields of a plugin's ``register.json`` entry.

    Returns ``{}`` for plugins without pip dependencies. Otherwise:

    - ``pip``: always a list with one ``{"spec": <pip specifier>, "url": <URL or None>}``
      object per dependency, in declaration order (``url`` is ``None`` when there is no
      meaningful one, e.g. for local paths).
    - ``url`` (only if explicitly configured): the URL of the plugin itself.
    """
    specs = normalize_pip(plugin)
    if not specs:
        return {}
    fields: dict[str, Any] = {}
    if explicit_url := plugin.get('url'):
        fields['url'] = explicit_url
    fields['pip'] = [{'spec': spec, 'url': pip_to_url(spec)} for spec in specs]
    return fields
