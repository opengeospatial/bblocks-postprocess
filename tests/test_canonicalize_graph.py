import random

from rdflib import BNode, Graph, Literal, URIRef
from rdflib.compare import isomorphic

from ogc.bblocks import util
from ogc.bblocks.util import canonicalize_graph

EX = 'http://example.com/'


def _rerun(graph: Graph) -> Graph:
    """The same graph with new blank node ids and triple order, as a new run would produce it."""
    ids: dict = {}
    triples = list(graph)
    random.shuffle(triples)
    result = Graph()
    for triple in triples:
        result.add(tuple(ids.setdefault(t, BNode()) if isinstance(t, BNode) else t for t in triple))
    return result


def _identical_results(groups: int = 6, per_group: int = 10) -> Graph:
    # Shaped like a SHACL report with many results that nothing tells apart: rdflib's
    # to_canonical_graph() does not finish on this in any reasonable time
    graph = Graph()
    report = BNode()
    for g in range(groups):
        focus = BNode()
        graph.add((focus, URIRef(EX + 'name'), Literal(f'group {g % 2}')))
        for _ in range(per_group):
            result = BNode()
            graph.add((report, URIRef(EX + 'result'), result))
            graph.add((result, URIRef(EX + 'focusNode'), focus))
    return graph


def test_identical_blank_nodes_are_labelled_reproducibly():
    graph = _identical_results()
    outputs = {canonicalize_graph(_rerun(graph)).serialize(format='nt') for _ in range(5)}
    assert len({''.join(sorted(o.splitlines())) for o in outputs}) == 1


def test_graph_is_preserved():
    graph = _identical_results(groups=2, per_group=3)
    assert isomorphic(graph, canonicalize_graph(graph))


def test_merging_different_graphs_does_not_fuse_blank_nodes():
    graphs = []
    for value in ('a', 'b'):
        graph = Graph()
        graph.add((BNode(), URIRef(EX + 'value'), Literal(value)))
        graphs.append(canonicalize_graph(graph))

    merged = graphs[0] + graphs[1]

    assert len(set(merged.subjects())) == 2


def test_graph_is_left_as_is_when_labelling_takes_too_much_work(monkeypatch):
    monkeypatch.setattr(util, 'MAX_CANONICALIZE_WORK', 100)
    graph = _identical_results()

    assert canonicalize_graph(graph) is graph
