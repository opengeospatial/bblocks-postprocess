"""Tests for ogc.bblocks.validation.rdf.shacl_validate, run against the real pyshacl
(it relies on pyshacl internals, so a mocked pyshacl would not catch upgrade breakage)."""
import pytest
from rdflib import Graph, URIRef

from ogc.bblocks.validation.rdf import merge_closures, shacl_validate

DATA = """
@prefix ex: <http://example.com/> .
ex:a ex:dim ex:spatial .
"""

# Instance data (not an RDFS/OWL axiom), as found in SKOS vocabularies used as closures
CLOSURE = """
@prefix ex: <http://example.com/> .
@prefix skos: <http://www.w3.org/2004/02/skos/core#> .
ex:spatial a skos:Concept .
"""

SHAPES = """
@prefix sh: <http://www.w3.org/ns/shacl#> .
@prefix ex: <http://example.com/> .
@prefix skos: <http://www.w3.org/2004/02/skos/core#> .
ex:S a sh:NodeShape ;
  sh:targetSubjectsOf ex:dim ;
  sh:property [ sh:path ex:dim ; sh:class skos:Concept ] .
"""


def _graph(ttl):
    return Graph().parse(data=ttl, format='turtle')


def test_closure_instance_data_is_visible_to_sh_class():
    conforms, _, _, _ = shacl_validate(_graph(DATA), _graph(SHAPES), closure_graphs=_graph(CLOSURE))
    assert conforms


def test_without_closure_sh_class_fails():
    conforms, _, _, _ = shacl_validate(_graph(DATA), _graph(SHAPES))
    assert not conforms


def test_data_graph_is_not_modified_by_the_closure():
    data = _graph(DATA)
    before = len(data)
    shacl_validate(data, _graph(SHAPES), closure_graphs=_graph(CLOSURE))
    assert len(data) == before


def test_focus_nodes_come_from_the_data_not_the_closure():
    _, _, _, focus_nodes = shacl_validate(_graph(DATA), _graph(SHAPES), closure_graphs=_graph(CLOSURE))
    assert {n for nodes in focus_nodes.values() for n in nodes} == {URIRef('http://example.com/a')}


def test_closure_can_be_split_across_several_graphs():
    # e.g. the block's closure plus a snippet's own, neither of which is copied beforehand
    empty = Graph()
    conforms, _, _, _ = shacl_validate(_graph(DATA), _graph(SHAPES), closure_graphs=[empty, _graph(CLOSURE)])
    assert conforms
    conforms, _, _, _ = shacl_validate(_graph(DATA), _graph(SHAPES), closure_graphs=[empty])
    assert not conforms


RULE_SHAPES = SHAPES + """
ex:R a sh:NodeShape ;
  sh:targetSubjectsOf ex:dim ;
  sh:rule [ a sh:TripleRule ; sh:subject sh:this ; sh:predicate ex:inferred ; sh:object ex:x ] .
"""


@pytest.mark.parametrize('shapes', [SHAPES, RULE_SHAPES])
def test_shared_merged_graph_is_not_modified(shapes):
    # Several shapes graphs are validated against the same merged data + closure, so neither
    # plain validation nor SHACL-AF rules may leave anything behind in it
    data, closure = _graph(DATA), _graph(CLOSURE)
    merged = merge_closures(data, closure)
    before = set(merged)
    for _ in range(2):
        conforms, _, _, _ = shacl_validate(data, _graph(shapes), closure, merged=merged)
        assert conforms
    assert set(merged) == before
    assert len(data) == 1


def test_merge_closures_without_closures_is_none():
    assert merge_closures(_graph(DATA), None) is None
    assert merge_closures(_graph(DATA), [Graph()]) is None
