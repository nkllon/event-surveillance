import hashlib
import sqlite3
import sys
import tempfile
import unittest
from contextlib import closing
from pathlib import Path

from rdflib import Graph, Literal, RDF, URIRef
from rdflib.namespace import PROV

from test_contract import conforms, ES, NVDA, ROOT
from surveillance.config import load_config
from surveillance.feeds import FeedResponse, parse_feed, retry_delay
from surveillance.service import run_once

RSS = (ROOT / "tests/fixtures/releases.xml").read_bytes()
ATOM = (ROOT / "tests/fixtures/official.atom").read_bytes()
START = 1796144400


class FixtureTransport:
    def __init__(self, *responses):
        self.responses = iter(responses)
        self.requests = []

    def __call__(self, url, headers):
        self.requests.append((url, dict(headers)))
        return next(self.responses)


class RuntimeTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.home = Path(temp.name)
        self.config = self.home / "settings.ttl"
        self.config.write_bytes((ROOT / "examples/nvda.ttl").read_bytes())
        self.state = self.home / "state"

    def configure(self, *triples):
        graph = Graph().parse(self.config)
        for triple in triples:
            graph.add(triple)
        graph.serialize(self.config, format="turtle")

    def run_tick(self, transport, seconds=0, **kwargs):
        return run_once(load_config(self.config), self.state, transport=transport,
                        clock=lambda: START + seconds, **kwargs)

    def inbox(self):
        return sorted((self.state / "inbox").glob("*/*.ttl"))

    def test_conditional_poll_and_restart_emit_one_valid_notification(self):
        feed = FixtureTransport(FeedResponse(200, RSS, etag='"fixture-1"', modified="Tue, 01 Dec 2026 17:00:00 GMT"),
                                FeedResponse(304), FeedResponse(200, RSS))
        self.assertEqual(self.run_tick(feed).delivered, 1)
        self.run_tick(feed, 899)
        self.assertEqual(len(feed.requests), 1)
        self.assertEqual(self.run_tick(feed, 900).delivered, 0)
        self.assertEqual(feed.requests[-1][1]["If-None-Match"], '"fixture-1"')
        self.assertIn("If-Modified-Since", feed.requests[-1][1])
        self.assertEqual(self.run_tick(feed, 1800).delivered, 0)
        [alert] = self.inbox()
        graph = Graph().parse(alert)
        self.assertTrue(conforms(graph)[0], conforms(graph)[1])
        self.assertIn(Literal(hashlib.sha256(RSS).hexdigest()), graph.objects(None, ES.payloadSha256))
        self.assertIn(URIRef("https://example.org/releases/1?edition=us"), graph.objects(None, ES.article))
        self.assertIn(Literal("NVIDIA announces financial results"), graph.objects(None, ES.title))
        export = self.state / "evidence.ttl"
        from surveillance.service import export_evidence
        export_evidence(self.state, export)
        published = Graph().parse(export)
        self.assertTrue(conforms(published)[0], conforms(published)[1])
        self.assertEqual(len(list(published.subjects(RDF.type, ES.Observation))), 3)

    def test_source_acquired_once_and_contexts_route_selectively(self):
        self.configure(
            (NVDA.brand, RDF.type, ES.MaterialityPolicy), (NVDA.brand, ES.topic, Literal("brand colors")),
            (NVDA.design, RDF.type, ES.Subscription), (NVDA.design, ES.surveillancePolicy, NVDA.watch),
            (NVDA.design, ES.materialityPolicy, NVDA.brand),
        )
        feed = FixtureTransport(FeedResponse(200, RSS))
        self.assertEqual(self.run_tick(feed).delivered, 2)
        self.assertEqual(len(feed.requests), 1)
        routed = {str(next(g.objects(None, ES.subscription))): str(next(g.objects(None, ES.topic)))
                  for g in (Graph().parse(path) for path in self.inbox())}
        self.assertEqual(routed, {str(NVDA.design): "brand colors", str(NVDA.updates): "financial results"})

    def test_cross_source_atom_replay_keeps_evidence_without_realerting(self):
        self.configure(
            (NVDA.secondary, RDF.type, ES.Source),
            (NVDA.secondary, ES.endpoint, URIRef("https://second.example.org/feed.xml")),
            (NVDA.secondary, ES.adapter, Literal("atom")),
            (NVDA.secondary, ES.minIntervalSeconds, Literal(900)),
            (NVDA.watch, ES.source, NVDA.secondary),
        )

        def feed(url, headers):
            return FeedResponse(200, ATOM if "second.example.org" in url else RSS)

        self.assertEqual(self.run_tick(feed).delivered, 1)
        from surveillance.service import export_evidence
        export = self.state / "evidence.ttl"
        export_evidence(self.state, export)
        graph = Graph().parse(export)
        self.assertEqual(len(list(graph.subjects(RDF.type, ES.Event))), 3)
        self.assertEqual(len(list(graph.subjects(RDF.type, ES.Observation))), 4)
        self.assertEqual(len(set(graph.objects(None, PROV.wasGeneratedBy))), 2)

    def test_bad_response_keeps_cursor_and_respects_retry_after(self):
        feed = FixtureTransport(FeedResponse(200, RSS, etag='"good"'),
                                FeedResponse(200, b"<invalid/>", etag='"uncommitted"'),
                                FeedResponse(429, retry_after="1800"), FeedResponse(304))
        self.assertEqual(self.run_tick(feed).failures, 0)
        self.assertEqual(self.run_tick(feed, 900).failures, 1)
        self.assertEqual(self.run_tick(feed, 1800).failures, 1)
        self.run_tick(feed, 3599)
        self.assertEqual(len(feed.requests), 3)
        self.assertEqual(self.run_tick(feed, 3600).failures, 0)
        self.assertEqual(feed.requests[-1][1]["If-None-Match"], '"good"')
        self.assertEqual(len(self.inbox()), 1)

    def test_delivery_failure_recovers_without_refetching_or_duplicate_files(self):
        self.state.mkdir()
        (self.state / "inbox").touch()
        feed = FixtureTransport(FeedResponse(200, RSS))
        first = self.run_tick(feed)
        self.assertEqual((first.delivered, first.failures), (0, 1))
        (self.state / "inbox").unlink()
        self.assertEqual(self.run_tick(feed, 1).delivered, 1)
        self.assertEqual(self.run_tick(feed, 2).delivered, 0)
        self.assertEqual(len(self.inbox()), 1)
        self.assertEqual(len(feed.requests), 1)

    def test_optional_analysis_fails_independently_and_retries(self):
        feed = FixtureTransport(FeedResponse(200, RSS, etag="fixture"), FeedResponse(304))
        command = [sys.executable, "-c", "raise SystemExit(1)"]
        outcome = self.run_tick(feed, analyzer=command)
        self.assertEqual((outcome.delivered, outcome.failures), (1, 1))
        [notice] = self.inbox()
        self.assertFalse(list(Graph().parse(notice).subjects(RDF.type, ES.Analysis)))
        command = [sys.executable, "-c", "import sys; sys.stdin.read(); print('Fixture analysis')"]
        outcome = self.run_tick(feed, 900, analyzer=command)
        self.assertEqual((outcome.delivered, outcome.failures), (0, 0))
        [sidecar] = (self.state / "analysis").glob("*.ttl")
        graph = Graph().parse(sidecar)
        self.assertTrue(conforms(graph)[0], conforms(graph)[1])
        self.assertIn(Literal("Fixture analysis"), graph.objects(None, ES.assessment))

    def test_url_change_does_not_reuse_foreign_cursor(self):
        feed = FixtureTransport(FeedResponse(200, RSS, etag='"original"'), FeedResponse(200, RSS))
        self.run_tick(feed)
        graph = Graph().parse(self.config)
        graph.set((NVDA.newsroom, ES.endpoint, URIRef("https://second.example.org/feed.xml")))
        graph.serialize(self.config, format="turtle")
        self.run_tick(feed, 1)
        self.assertNotIn("If-None-Match", feed.requests[-1][1])
        with closing(sqlite3.connect(self.state / "state.sqlite3")) as db, db:
            self.assertEqual(db.execute("SELECT count(*) FROM observations").fetchone()[0], 6)
        self.assertEqual(len(self.inbox()), 1)

    def test_xml_entities_rejected_and_http_date_retry_supported(self):
        with self.assertRaises(ValueError):
            parse_feed(b'<!DOCTYPE rss [<!ENTITY x "abc">]><rss><channel>&x;</channel></rss>', "rss")
        self.assertEqual(retry_delay("Tue, 01 Dec 2026 17:10:00 GMT", START), 600)

    def test_source_minimum_and_stricter_policy_survive_restart(self):
        feed = FixtureTransport(FeedResponse(200, RSS), FeedResponse(200, RSS))
        graph = Graph().parse(self.config)
        graph.set((NVDA.watch, ES.intervalSeconds, Literal(60)))
        graph.serialize(self.config, format="turtle")
        self.run_tick(feed)
        graph.set((NVDA.newsroom, ES.minIntervalSeconds, Literal(1800)))
        graph.serialize(self.config, format="turtle")
        self.run_tick(feed, 1799)
        self.assertEqual(len(feed.requests), 1)
        self.run_tick(feed, 1800)
        self.assertEqual(len(feed.requests), 2)

    def test_overlapping_tick_does_no_network_or_delivery_work(self):
        def transport(url, headers):
            overlapping = self.run_tick(FixtureTransport())
            self.assertTrue(overlapping.busy)
            return FeedResponse(200, RSS)

        self.assertEqual(self.run_tick(transport).delivered, 1)

    def test_written_file_is_reused_after_interrupted_delivery(self):
        feed = FixtureTransport(FeedResponse(200, RSS))
        self.run_tick(feed)
        [notice] = self.inbox()
        before = notice.stat()
        with closing(sqlite3.connect(self.state / "state.sqlite3")) as db, db:
            db.execute("UPDATE outbox SET delivered = 0")
        self.assertEqual(self.run_tick(feed, 1).delivered, 1)
        self.assertEqual(notice.stat().st_ino, before.st_ino)
        self.assertEqual(len(self.inbox()), 1)

    def test_changed_headline_can_make_a_previous_event_material(self):
        updated = RSS.replace(b"NVIDIA updates brand colors", b"NVIDIA updates pricing")
        feed = FixtureTransport(FeedResponse(200, RSS), FeedResponse(200, updated),
                                FeedResponse(200, updated))
        self.assertEqual(self.run_tick(feed).delivered, 1)
        self.assertEqual(self.run_tick(feed, 900).delivered, 1)
        self.assertEqual(self.run_tick(feed, 1800).delivered, 0)
        self.assertEqual(len(self.inbox()), 2)

    def test_incomplete_response_does_not_block_other_sources(self):
        from http.client import IncompleteRead

        self.configure(
            (NVDA.secondary, RDF.type, ES.Source),
            (NVDA.secondary, ES.endpoint, URIRef("https://second.example.org/feed.xml")),
            (NVDA.secondary, ES.adapter, Literal("rss")),
            (NVDA.secondary, ES.minIntervalSeconds, Literal(900)),
            (NVDA.watch, ES.source, NVDA.secondary),
        )

        def transport(url, headers):
            if "nvidianews.nvidia.com" in url:
                raise IncompleteRead(b"<rss>")
            return FeedResponse(200, RSS)

        result = self.run_tick(transport)
        self.assertEqual((result.polled, result.delivered, result.failures), (2, 1, 1))
