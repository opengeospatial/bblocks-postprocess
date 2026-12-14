from __future__ import annotations

import csv
import dataclasses
import functools
import json
import logging
import os.path
import re
import sys

logger = logging.getLogger(__name__)
from collections import deque
from hashlib import sha256
from pathlib import Path
from typing import Any, Sequence, Callable
from urllib.parse import urljoin, urlparse, urlunparse

import pathvalidate
import requests
from rdflib import Graph, URIRef, BNode
from ogc.na.annotate_schema import ContextBuilder, ResolvedProperty
from ogc.na.util import load_yaml as na_load_yaml, is_url

from typing import TYPE_CHECKING
if TYPE_CHECKING:
    from ogc.bblocks.models import BuildingBlockRegister

# (connect, read) timeouts in seconds, so that a stalled server cannot hang the build
HTTP_TIMEOUT = (10, 60)

BBLOCKS_REF_ANNOTATION = 'x-bblocks-ref'
BBLOCKS_URI_PREFIX = 'bblocks://'


_AUTO_PREFIX = re.compile(r'ns\d+')


# Above these limits graphs are used as they are, trading output reproducibility for speed.
# The node count alone doesn't bound the time, which grows quadratically with the number of nodes
# that look alike (or that form a long chain), so the work done is limited too: it is counted in
# node signatures computed, and 3M of them take about 5 seconds
MAX_CANONICALIZE_BNODES = 10_000
MAX_CANONICALIZE_WORK = 3_000_000


def _relabel_blank_nodes(graph: Graph) -> list[tuple] | None:
    """Return the triples of ``graph`` with blank node labels derived from its contents.

    Nodes are told apart by their connections (colour refinement). When some are still tied, one
    of them is singled out and refinement goes on, without ever backtracking. This is why it is
    used instead of rdflib's ``to_canonical_graph``, which explores the alternatives and can take
    practically forever on a few dozen identical nodes (e.g. repeated SHACL results).

    The price is that this is not a full canonicalization: in some regular structures, tied nodes
    are not interchangeable (e.g. blank node rings of different sizes), and the labels may then
    differ between runs. The graph itself is always preserved.

    Returns None if it would take more than ``MAX_CANONICALIZE_WORK``.
    """
    triples = list(graph)
    edges: dict[BNode, list[tuple]] = {}
    for s, p, o in triples:
        if isinstance(s, BNode):
            edges.setdefault(s, []).append(('>', p.n3(), o if isinstance(o, BNode) else o.n3()))
        if isinstance(o, BNode):
            edges.setdefault(o, []).append(('<', p.n3(), s if isinstance(s, BNode) else s.n3()))

    colours = dict.fromkeys(edges, 0)
    count = 1
    work = 0
    while True:
        while True:  # refine until no group of same-coloured nodes splits any further
            work += len(edges)
            if work > MAX_CANONICALIZE_WORK:
                return None
            signatures = {
                node: (colours[node], tuple(sorted(
                    (direction, predicate, f'_{colours[other]:08}' if isinstance(other, BNode) else other)
                    for direction, predicate, other in node_edges)))
                for node, node_edges in edges.items()
            }
            ranks = {signature: i for i, signature in enumerate(sorted(set(signatures.values())))}
            colours = {node: ranks[signature] for node, signature in signatures.items()}
            if len(ranks) == count:
                break
            count = len(ranks)
        if count == len(edges):
            break
        seen: set[int] = set()
        tied = min(c for c in colours.values() if c in seen or seen.add(c))
        picked = next(node for node, c in colours.items() if c == tied)
        colours = {node: c * 2 + (node != picked) for node, c in colours.items()}

    def key(term):
        return f'_{colours[term]:08}' if isinstance(term, BNode) else term.n3()

    # The digest of the whole graph keeps labels from clashing when graphs are later merged
    digest = sha256('\n'.join(sorted(' '.join(map(key, t)) for t in triples)).encode()).hexdigest()[:16]
    labels = {node: BNode(f'cb{digest}x{c}') for node, c in colours.items()}
    return [(labels.get(s, s), p, labels.get(o, o)) for s, p, o in triples]


def canonicalize_graph(graph: Graph) -> Graph:
    """Return a copy of ``graph`` whose blank node labels are derived from the graph's contents
    instead of being minted randomly on each run, so that serializing it (and anything that
    prints blank node labels) is reproducible. Namespace bindings are preserved.

    Graphs that would be too slow to canonicalize (see ``MAX_CANONICALIZE_BNODES`` and
    ``MAX_CANONICALIZE_WORK``) are returned unchanged (and not copied)."""
    bnode_count = len({term for triple in graph for term in triple if isinstance(term, BNode)})
    if bnode_count > MAX_CANONICALIZE_BNODES:
        logger.info("Not canonicalizing graph with %d blank nodes (over the %d limit): "
                    "its serialization may vary between runs", bnode_count, MAX_CANONICALIZE_BNODES)
        return graph
    triples = _relabel_blank_nodes(graph)
    if triples is None:
        logger.info("Not canonicalizing graph with %d blank nodes (too many of them look alike): "
                    "its serialization may vary between runs", bnode_count)
        return graph
    canonical = Graph()
    for prefix, ns in graph.namespaces():
        if _AUTO_PREFIX.fullmatch(prefix):
            # Auto-generated (ns1, ns2...) in whatever order they were met: let the serializer
            # number them again, in its own deterministic traversal order
            continue
        canonical.bind(prefix, ns, override=True, replace=True)
    for triple in triples:
        canonical.add(triple)
    # rdflib invents prefixes (ns1, ns2...) for unbound predicate namespaces in whatever order it
    # meets them, which varies between processes: assign them here, in a fixed order
    for predicate in sorted(set(str(p) for p in canonical.predicates() if isinstance(p, URIRef))):
        try:
            canonical.namespace_manager.compute_qname(predicate, generate=True)
        except Exception:
            pass  # not splittable into a namespace and a local name: serialized as a full IRI
    return canonical


def strip_bblocks_uri(v: str) -> str:
    return v[len(BBLOCKS_URI_PREFIX):] if v.startswith(BBLOCKS_URI_PREFIX) else v


def add_bblocks_uri(v: str) -> str:
    return v if v.startswith(BBLOCKS_URI_PREFIX) else f'{BBLOCKS_URI_PREFIX}{v}'


def normalize_license(license_value: dict | str | None) -> dict | None:
    """
    A plain string "license" (in bblock.json or bblocks-config.yaml) is shorthand for
    {name: <string>} (e.g. an SPDX identifier like "Apache-2.0"). Leaves an already-object
    value (or None) untouched.
    """
    if isinstance(license_value, str):
        return {'name': license_value}
    return license_value

loaded_schemas: dict[str, dict] = {}


class CustomJSONEncoder(json.JSONEncoder):

    def default(self, obj):
        if isinstance(obj, set):
            return list(obj)
        elif isinstance(obj, Path):
            return os.path.relpath(obj.resolve())
        elif isinstance(obj, PathOrUrl):
            return obj.url if obj.is_url else os.path.relpath(obj.resolve())
        else:
            return json.JSONEncoder.default(self, obj)


@functools.lru_cache
def load_file_cached(fn):
    return load_file(fn)


def load_file(fn, remote_cache_dir: Path | None = None, binary: bool = False,
             headers: dict[str, str] | None = None, return_content_type: bool = False):
    if isinstance(fn, PathOrUrl):
        fn = fn.value
    if isinstance(fn, str) and is_url(fn):
        r = requests.get(fn, headers=headers, timeout=HTTP_TIMEOUT)
        r.raise_for_status()

        if remote_cache_dir:
            url_hash = sha256(fn.encode('utf-8')).hexdigest()
            try:
                remote_cache_dir.mkdir(exist_ok=True, parents=True)
                with open(remote_cache_dir / url_hash, 'wb') as f:
                    f.write(r.content)
            except Exception as e:
                logger.warning("Could not store cached version of remote file in %s: %s",
                               remote_cache_dir / url_hash, e)

        if binary:
            try:
                contents = r.content.decode('utf-8')
            except UnicodeDecodeError:
                contents = r.content
        else:
            contents = r.text
        if return_content_type:
            content_type = r.headers.get('Content-Type', '').split(';', 1)[0].strip().lower()
            return contents, content_type
        return contents
    with open(fn, 'rb') as f:
        data = f.read()
    try:
        contents = data.decode('utf-8')
    except UnicodeDecodeError:
        if binary:
            contents = data
        else:
            raise
    if return_content_type:
        return contents, None
    return contents


def get_schema(t: str) -> dict:
    if t not in loaded_schemas:
        loaded_schemas[t] = load_yaml(Path(__file__).parent / f'schemas/{t}.schema.yaml')
    return loaded_schemas[t]


def pathify(v: str | Path):
    if not v:
        return Path(v)
    if isinstance(v, Path):
        return v
    return v if is_url(v) else Path(v)


class PathOrUrl:

    def __init__(self, value: str | Path | PathOrUrl):
        if not value:
            raise ValueError('Empty value provided')
        if isinstance(value, PathOrUrl):
            self.value = value.value
            self.is_path = value.is_path
        else:
            self.value: [str | Path] = value
            self.is_path = isinstance(value, Path) or not is_url(value)
            if self.is_path:
                self.value = Path(value).resolve()
                self.path = self.value
            else:
                self.url = self.value
        self.is_url = not self.is_path
        self.parsed_url = None if self.is_path else urlparse(self.value)

    def __str__(self) -> str:
        return str(self.value)

    def resolve(self) -> str | Path:
        """
        Emulates Path.resolve()
        :return: the wrapped value if this is a URL, or the resolved path
        """
        if self.is_url:
            return self.url
        return self.path.resolve()

    def resolve_ref(self, ref: str | Path) -> PathOrUrl | None:
        """
        Resolves a (relative, absolute or full URL) reference from the wrapped value
        :param ref:
        :return:
        """
        ref = pathify(ref)
        if isinstance(ref, str):
            return PathOrUrl(ref)
        if self.is_url:
            return PathOrUrl(urljoin(self.url, str(ref)))
        elif self.path.is_dir():
            return PathOrUrl(self.path / ref)
        else:
            return PathOrUrl(self.path.parent / ref)

    def as_uri(self):
        if self.is_path:
            return self.value.as_uri()
        return self.value

    def with_name(self, name: str):
        if self.is_path:
            return self.value.with_name(name)
        if self.parsed_url.path:
            newpath = Path(self.parsed_url.path).with_name(name)
        else:
            newpath = name
        return urlunparse(self.parsed_url[0:2] + (str(newpath),) + self.parsed_url[3:])

    @functools.cache
    def to_url(self, base: str):
        if self.is_url:
            return self.value
        return urljoin(base, os.path.relpath(self.value))

    @property
    def parent(self):
        """
        Emulates Path.parent
        :return:
        """
        if self.is_path:
            return PathOrUrl(self.value.parent)
        elif self.parsed_url.path:
            parsed_path = Path(self.parsed_url.path)
            return PathOrUrl(str(urlunparse(self.parsed_url[0:2] + (str(parsed_path.parent),) + self.parsed_url[3:])))
        else:
            return self

    def is_file(self):
        return self.exists

    @functools.cache
    def load_yaml(self):
        try:
            if self.is_url:
                return load_yaml(url=self.url)
            else:
                return load_yaml(filename=self.path)
        except Exception as e:
            raise IOError(f'Error loading YAML file from {self.url if self.is_url else self.path}') from e

    @property
    def exists(self):
        return self.is_url or self.path.is_file()

    def with_base_url(self, base_url: str | None, from_dir: Path | str | None = None) -> str:
        if self.is_url:
            return self.url
        if not from_dir:
            from_dir = '.'
        relpath = os.path.relpath(self.path.resolve(), from_dir)
        if base_url:
            return f"{base_url}{relpath}"
        else:
            return f"./{relpath}"

    def __repr__(self):
        t = 'url' if self.is_url else 'path'
        return f"PathOrUrl[{t}={self.value}]"


def write_jsonld_context(annotated_schema: Path | str,
                         bblocks_register: BuildingBlockRegister) -> tuple[Path | None, Path | None]:
    if not isinstance(annotated_schema, Path):
        annotated_schema = Path(annotated_schema)
    ctx_builder = ContextBuilder(annotated_schema, schema_resolver=bblocks_register.schema_resolver)
    output_dir = annotated_schema.resolve().parent

    context_fn = None
    if ctx_builder.context.get('@context'):
        context_fn = output_dir / 'context.jsonld'
        with open(context_fn, 'w') as f:
            json.dump(ctx_builder.context, f, indent=2)
        with open(output_dir / '_visited_properties.tsv', 'w', newline='') as f:
            writer = csv.writer(f, delimiter='\t')
            writer.writerow(['path', '@id', 'schema'])
            writer.writerows((k, *v) for k, v in ctx_builder.visited_properties.items())
        with open(output_dir / '_unbound_local_properties.tsv', 'w', newline='') as fm:
            fm.write('path\n')
            for mp in ctx_builder.missed_properties:
                fm.write(f"{mp}\n")

    resolved_fn = None
    if ctx_builder.resolved_properties:
        resolved_fn = output_dir / 'resolvedProperties.json'

        def _serialize_rp(rp):
            d = dataclasses.asdict(rp)
            d['sources'] = [
                f"bblocks://{bblock_id}"
                for s in rp.sources
                if (bblock_id := (
                    bblocks_register.local_bblock_files.get(
                        s if isinstance(s, str) and is_url(s) else os.path.relpath(s))
                    or bblocks_register.imported_bblock_files.get(str(s))
                ))
            ]
            d['effectiveId'] = rp.effective_id
            return {k: v for k, v in d.items() if v is not None and (k == 'const' or (v != [] and v is not False))}

        # Assign short numeric IDs to def keys to minimise file size
        key_map = {k: str(i) for i, k in enumerate(ctx_builder.resolved_property_defs)}

        def _with_short_ref(d):
            if 'ref' in d and d['ref'] in key_map:
                d['ref'] = key_map[d['ref']]
            return d

        properties_list = [_with_short_ref(_serialize_rp(rp))
                           for rp in ctx_builder.resolved_properties.values()]
        defs = {
            key_map[k]: [_with_short_ref(_serialize_rp(e)) for e in entries]
            for k, entries in ctx_builder.resolved_property_defs.items()
        }
        with open(resolved_fn, 'w') as f:
            json.dump({'defs': defs, 'properties': properties_list}, f, separators=(',', ':'))

    return context_fn, resolved_fn


def update_refs(schema: Any, updater: Callable[[str], str]):
    pending = deque()
    pending.append(schema)

    while pending:
        sub_schema = pending.popleft()
        if isinstance(sub_schema, dict):
            for k in list(sub_schema.keys()):
                if k == '$ref' and isinstance(sub_schema[k], str):
                    sub_schema[k] = updater(sub_schema[k])
                else:
                    pending.append(sub_schema[k])
        elif isinstance(sub_schema, Sequence) and not isinstance(sub_schema, str):
            pending.extend(sub_schema)

    return schema


def get_github_repo(url: str) -> tuple[str, str] | None:
    if not url:
        return None
    # the .git suffix is optional: `git clone https://github.com/org/repo` leaves it off the remote
    m = re.match(r'^(?:git@|https?://(?:www\.)?)github\.com[:/]([^/]+)/([^/]+?)(?:\.git)?/?$', url)
    if m:
        groups = m.groups()
        return groups[0], groups[1]
    return None


def get_git_repo_url(url: str) -> str:
    gh_repo = get_github_repo(url)
    if gh_repo:
        return f"https://github.com/{gh_repo[0]}/{gh_repo[1]}"
    return url


def get_git_submodules(repo_path=Path()) -> list[tuple[str, str]]:
    # Workaround to avoid git errors when using git.Repo.submodules directly
    from git.objects.submodule.util import SubmoduleConfigParser
    parser = SubmoduleConfigParser(repo_path / '.gitmodules', read_only=True)
    return [(parser.get(sms, "path"), str(parser.get(sms, "url"))) for sms in parser.sections()]


def sanitize_filename(fn: str):
    return pathvalidate.sanitize_filename(fn)


def find_references_yaml(fn: PathOrUrl) -> set[str]:
    """
    Finds references to other JSON/YAML documents.

    :param fn: JSON/YAML document
    :return: a set of the referenced documents
    """
    if not fn.exists:
        return set()

    document = fn.load_yaml()

    deps = set()

    def walk(branch):
        if isinstance(branch, dict):
            ref = branch.get(BBLOCKS_REF_ANNOTATION, branch.get('$ref'))
            if isinstance(ref, str):
                # Remove fragment
                ref = re.sub(r'#.*$', '', ref)
                deps.add(ref)

            for prop, val in branch.items():
                if prop not in (BBLOCKS_REF_ANNOTATION, '$ref') or not isinstance(val, str):
                    walk(val)
        elif isinstance(branch, list):
            for item in branch:
                walk(item)

    walk(document)
    return deps


def find_references_xml(contents) -> set[str]:
    """
    Finds references to other XML documents.
    :param contents: XML contents (raw str)
    :return: a set of the referenced documents
    """
    # TODO: Implement for XML schemas
    pass


def load_yaml(filename: str | Path | None = None,
              content: Any | None = None,
              url: str | None = None,
              test_alternate_suffix=True,
              warn_on_suffix_swap=False) -> list | dict:
    if test_alternate_suffix and filename:
        p = Path(filename)
        if p.suffix in ('.yml', '.yaml') and not p.is_file():
            p = p.with_suffix('.yml' if p.suffix == '.yaml' else '.yaml')
            if p.is_file():
                if warn_on_suffix_swap:
                    logger.warning("%s not found, using %s with alternate extension", filename, p)
                filename = p
    return na_load_yaml(filename, content, url, safe=True)


def resolve_shacl_allow_warnings(bb_config: dict | None) -> bool:
    """Effective ``shacl.allow-warnings`` setting from bblocks-config.yaml (default: true)."""
    shacl_config = (bb_config or {}).get('shacl') or {}
    value = shacl_config.get('allow-warnings')
    return True if value is None else bool(value)
