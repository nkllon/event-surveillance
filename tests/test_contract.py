import unittest
from pathlib import Path

from pyshacl import validate
from rdflib import Graph, Literal, Namespace, RDF, URIRef
from rdflib.namespace import PROV

ROOT = Path(__file__).resolve().parents[1]
CONTRACT = ROOT / "surveillance/contracts"
ES = Namespace("https://nkllon.github.io/event-surveillance/v1#")
EX = Namespace("urn:example:")
NVDA = Namespace("urn:nkllon:example:nvda:")


def conforms(graph):
    return validate(graph, shacl_graph=Graph().parse(CONTRACT / "v1.shacl.ttl"))[:3:2]


class ContractTests(unittest.TestCase):
    def test_ontology_parses(self):
        self.assertIn((ES.Observation, RDF.type, URIRef("http://www.w3.org/2002/07/owl#Class")),
                      Graph().parse(CONTRACT / "v1.ttl"))

    def test_complete_evidence_is_valid(self):
        valid, report = conforms(Graph().parse(ROOT / "tests/fixtures/evidence.ttl"))
        self.assertTrue(valid, report)

    def test_evidence_rejects_missing_provenance_and_invalid_digest(self):
        for statement in [(EX.observation, PROV.wasGeneratedBy, EX.fetch),
                          (EX.fetch, PROV.wasAssociatedWith, EX.adapter)]:
            with self.subTest(statement=statement):
                graph = Graph().parse(ROOT / "tests/fixtures/evidence.ttl")
                graph.remove(statement)
                self.assertFalse(conforms(graph)[0])
        graph = Graph().parse(ROOT / "tests/fixtures/evidence.ttl")
        graph.set((EX.fetch, ES.payloadSha256, Literal("partial-hash")))
        self.assertFalse(conforms(graph)[0])

    def test_notification_rejects_an_unrelated_event(self):
        graph = Graph().parse(ROOT / "tests/fixtures/evidence.ttl")
        graph.add((EX.other, RDF.type, ES.Event))
        graph.add((EX.other, ES.article, URIRef("https://example.org/article/2")))
        graph.set((EX.notification, ES.event, EX.other))
        self.assertFalse(conforms(graph)[0])

    def test_nvda_example_validates_and_rejects_invalid_cadence(self):
        graph = Graph().parse(ROOT / "examples/nvda.ttl")
        valid, report = conforms(graph)
        self.assertTrue(valid, report)
        graph.set((NVDA.watch, ES.intervalSeconds, Literal(0)))
        self.assertFalse(conforms(graph)[0])

    def test_subscription_requires_a_typed_materiality_policy(self):
        graph = Graph().parse(ROOT / "examples/nvda.ttl")
        graph.set((NVDA.updates, ES.materialityPolicy, EX.missing))
        self.assertFalse(conforms(graph)[0])
