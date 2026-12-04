"""
Run-wide cache of translated SPARQL queries.

rdflib parses and translates a query string every time it is evaluated, and pyshacl evaluates the
same few queries (SHACL SPARQL constraints, targets and rules) over and over, once per focus node,
which made up about a third of the time spent validating. Here ``SPARQLProcessor.query`` is wrapped
so that each distinct (query, base, namespaces) is translated only once, and the resulting
``Query`` object is evaluated each time. Those objects are meant to be reused (that is what
``rdflib.plugins.sparql.prepareQuery`` returns), and anything that varies between evaluations
(``NOW()``, bindings, the graph) lives in the per-evaluation ``QueryContext``, not in the query.

Not thread-safe: evaluating an expression temporarily stores the evaluation context on the shared
algebra node (rdflib's ``Expr.eval`` sets ``self.ctx`` and clears it afterwards), so two threads
evaluating the same cached query at once could clear each other's context and get wrong values.
Validation is sequential today; if it is ever parallelized, use processes (each gets its own
cache) or one cache per thread, not threads sharing this one.

The cache is keyed on the exact objects the translation depends on, so a mismatch can only cause
a cache miss, never a wrong result. Queries that cannot be keyed are processed as rdflib would.
"""
from __future__ import annotations

import functools
from typing import Any

from rdflib.plugins.sparql import processor
from rdflib.plugins.sparql.algebra import translateQuery
from rdflib.plugins.sparql.parser import parseQuery

MAX_CACHED_QUERIES = 4096

_original_query = None


@functools.lru_cache(maxsize=MAX_CACHED_QUERIES)
def _translate(query: str, base: str | None, init_ns: tuple):
    return translateQuery(parseQuery(query), base, dict(init_ns))


def _cached_query(self, strOrQuery, initBindings=None, initNs=None, base=None, DEBUG=False):
    if isinstance(strOrQuery, str):
        try:
            key = (strOrQuery, base, tuple((initNs or {}).items()))
            hash(key)
        except TypeError:
            return _original_query(self, strOrQuery, initBindings, initNs, base, DEBUG)
        strOrQuery = _translate(*key)
    return _original_query(self, strOrQuery, initBindings, initNs, base, DEBUG)


def install() -> None:
    """Enables the cache (does nothing if it already is)."""
    global _original_query
    if _original_query is None:
        _original_query = processor.SPARQLProcessor.query
        processor.SPARQLProcessor.query = _cached_query


def uninstall() -> None:
    global _original_query
    if _original_query is not None:
        processor.SPARQLProcessor.query = _original_query
        _original_query = None
    _translate.cache_clear()


def is_installed() -> bool:
    return processor.SPARQLProcessor.query is _cached_query


def cache_info() -> Any:
    return _translate.cache_info()
