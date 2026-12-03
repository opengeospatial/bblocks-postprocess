"""Shared handling of a plugin entry's ``pip`` dependencies and its published source info.

Transform, validator and build plugins all publish the same ``pip`` / ``url`` fields
into ``register.json``; keep that logic here so there is a single place to change.
"""
import re
from typing import Any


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
    # PEP 508 direct reference: "name @ <url>" (e.g. "name @ git+https://...@ref")
    if ' @ ' in pip_spec:
        return pip_to_url(pip_spec.split(' @ ', 1)[1].strip())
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
