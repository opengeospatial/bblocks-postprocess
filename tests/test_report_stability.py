import pyshacl
from rdflib import Graph, Literal, XSD

from ogc.bblocks.validation.rdf import CaptureLogHandler, format_shacl_result, rdflib_logger, shacl_results


def test_nested_shacl_result_path_has_no_blank_node_ids():
    shapes = Graph().parse(format='ttl', data='''
        @prefix sh: <http://www.w3.org/ns/shacl#> .
        @prefix ex: <http://example.com/> .
        ex:S a sh:NodeShape ; sh:targetClass ex:C ; sh:property [ sh:minCount 1 ;
            sh:path ( [ sh:zeroOrMorePath [ sh:oneOrMorePath [ sh:alternativePath
                        ( [ sh:inversePath ex:a ] [ sh:inversePath ex:b ] ) ] ] ] ex:p ) ] .
    ''')
    data = Graph().parse(format='ttl', data='<http://example.com/x> a <http://example.com/C> .')
    _, results_graph, _ = pyshacl.validate(data, shacl_graph=shapes)

    text, payload = format_shacl_result(shacl_results(results_graph)[0], data, shapes, results_graph)

    assert '_:' not in payload['resultPath']
    assert 'example.com/a>|^<http' in payload['resultPath']


def test_captured_rdflib_warnings_are_the_same_in_every_run():
    handler = CaptureLogHandler()
    rdflib_logger.addHandler(handler)
    try:
        Literal('not-a-date', datatype=XSD.dateTime)
    finally:
        rdflib_logger.removeHandler(handler)

    message = handler.getvalue()
    assert 'not-a-date' in message
    assert ' at 0x' not in message and 'Traceback' not in message
