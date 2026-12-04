"""Tests for ogc.bblocks.sparql_cache, run against the real rdflib (the cache wraps its internals,
so a mock would not catch upgrade breakage)."""
import time
from unittest import mock

import pytest
from rdflib import Graph, Literal, Namespace, URIRef
from rdflib.plugins.sparql import processor
from rdflib.plugins.sparql.parser import parseQuery

from ogc.bblocks import sparql_cache

EX = Namespace('http://e/')

QUERIES = [
    "SELECT ?s ?o WHERE { ?s <http://e/p> ?o . FILTER(?o > 1) }",
    "SELECT ?s (COUNT(?o) AS ?c) WHERE { ?s <http://e/p> ?o } GROUP BY ?s",
    "SELECT ?s WHERE { ?s <http://e/p> ?o . OPTIONAL { ?s <http://e/q> ?z } "
    "FILTER NOT EXISTS { ?s <http://e/r> ?o } } ORDER BY ?s LIMIT 5",
    "SELECT ?s WHERE { ?s <http://e/p>/<http://e/q>* ?o . MINUS { ?s <http://e/r> [] } }",
    "SELECT ?this WHERE { VALUES ?this { <http://e/s1> <http://e/z> } ?this <http://e/p> ?v }",
    "ASK { ?s <http://e/p> 3 }",
]


def _graph(offset=0):
    g = Graph()
    g.bind('ex', EX)
    for i in range(5):
        g.add((EX[f's{i}'], EX.p, Literal(i + offset)))
        g.add((EX[f's{i}'], EX.q, EX[f's{(i + 1) % 5}']))
    return g


def _rows(result):
    if result.type == 'ASK':
        return result.askAnswer
    return sorted(repr(row) for row in result)


@pytest.fixture
def cache():
    sparql_cache.uninstall()
    sparql_cache.install()
    yield sparql_cache
    sparql_cache.uninstall()


def test_install_is_idempotent_and_reversible():
    original = processor.SPARQLProcessor.query
    sparql_cache.install()
    sparql_cache.install()
    assert sparql_cache.is_installed()
    sparql_cache.uninstall()
    assert not sparql_cache.is_installed()
    assert processor.SPARQLProcessor.query is original


def test_results_match_uncached_for_every_query_graph_and_binding(cache):
    graphs = [_graph(), _graph(offset=2)]
    bindings = [None, {'s': EX.s1}, {'this': EX.z}]
    cached = {}
    for _ in range(3):  # repeated evaluations of the same cached query objects
        for qi, q in enumerate(QUERIES):
            for gi, g in enumerate(graphs):
                for bi, b in enumerate(bindings):
                    cached.setdefault((qi, gi, bi), []).append(_rows(g.query(q, initBindings=b)))

    cache.uninstall()
    for (qi, gi, bi), runs in cached.items():
        expected = _rows(graphs[gi].query(QUERIES[qi], initBindings=bindings[bi]))
        assert all(run == expected for run in runs), (QUERIES[qi], gi, bindings[bi])


def test_cached_query_is_translated_only_once(cache):
    g = _graph()
    with mock.patch.object(sparql_cache, 'translateQuery', wraps=sparql_cache.translateQuery) as translate:
        for _ in range(5):
            list(g.query(QUERIES[0]))
    assert translate.call_count == 1


def test_values_that_change_per_evaluation_are_not_frozen(cache):
    g = _graph()
    q = "SELECT ?now ?uuid ?rand WHERE { BIND(NOW() AS ?now) BIND(UUID() AS ?uuid) BIND(RAND() AS ?rand) }"
    first = list(g.query(q))[0]
    time.sleep(0.01)
    second = list(g.query(q))[0]
    info = sparql_cache.cache_info()
    assert (info.misses, info.hits) == (1, 1)  # the second evaluation reused the translated query
    assert first.now != second.now
    assert first.uuid != second.uuid
    assert first.rand != second.rand


def test_different_namespaces_are_cached_separately(cache):
    g = _graph()
    q = "SELECT ?s WHERE { ?s x:p 1 }"
    assert [str(r.s) for r in g.query(q, initNs={'x': EX})] == [str(EX.s1)]
    assert list(g.query(q, initNs={'x': Namespace('http://other/')})) == []
    assert [str(r.s) for r in g.query(q, initNs={'x': EX})] == [str(EX.s1)]


def test_graph_namespaces_are_used_when_none_are_given(cache):
    g = _graph()
    q = "SELECT ?s WHERE { ?s ex:p 1 }"
    assert [str(r.s) for r in g.query(q)] == [str(EX.s1)]
    other = Graph()
    other.bind('ex', Namespace('http://other/'))
    other.add((URIRef('http://other/a'), URIRef('http://other/p'), Literal(1)))
    assert [str(r.s) for r in other.query(q)] == ['http://other/a']


def test_prepared_query_objects_are_passed_through(cache):
    g = _graph()
    prepared = processor.prepareQuery(QUERIES[0])
    assert _rows(g.query(prepared)) == _rows(g.query(QUERIES[0]))


def test_unhashable_namespaces_fall_back_to_rdflib(cache):
    g = _graph()

    class Unhashable(str):
        __hash__ = None

    q = "SELECT ?s WHERE { ?s x:p 1 }"
    assert [str(r.s) for r in g.query(q, initNs={'x': Unhashable(EX)})] == [str(EX.s1)]


def test_invalid_queries_still_raise(cache):
    with pytest.raises(Exception):
        _graph().query("SELEKT nothing")
    with pytest.raises(Exception):
        _graph().query("SELEKT nothing")  # failures are not cached either
