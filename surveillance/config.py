from dataclasses import dataclass
from pathlib import Path

from pyshacl import validate
from rdflib import Graph, Namespace, RDF

from .feeds import https_url

ES = Namespace("https://nkllon.github.io/event-surveillance/v1#")
CONTRACT = Path(__file__).parent / "contracts"
SCHEMA = CONTRACT / "v1.shacl.ttl"


def check_graph(graph):
    valid, _, report = validate(graph, shacl_graph=Graph().parse(SCHEMA))
    if not valid:
        raise ValueError(report)


def strings(graph, node, predicate):
    return tuple(sorted(str(value) for value in graph.objects(node, predicate)))


@dataclass(frozen=True)
class Subscription:
    identity: str
    aliases: tuple[str, ...]
    topics: tuple[str, ...]


@dataclass(frozen=True)
class Source:
    identity: str
    endpoint: str
    adapter: str
    interval: int
    subscriptions: tuple[Subscription, ...]


def load_config(path):
    graph = Graph().parse(path, format="turtle")
    check_graph(graph)
    sources = {}
    intervals = {}
    subscriptions = {}
    for watch in sorted(graph.subjects(RDF.type, ES.SurveillancePolicy)):
        cadence = int(graph.value(watch, ES.intervalSeconds))
        aliases = strings(graph, graph.value(watch, ES.subject), ES.alias)
        routes = [
            Subscription(str(sub), aliases, strings(graph, graph.value(sub, ES.materialityPolicy), ES.topic))
            for sub in sorted(graph.subjects(ES.surveillancePolicy, watch))
            if (sub, RDF.type, ES.Subscription) in graph
        ]
        for node in graph.objects(watch, ES.source):
            intervals.setdefault(node, []).append(cadence)
            subscriptions.setdefault(node, []).extend(routes)

    endpoints = set()
    for node in sorted(intervals):
        endpoint = https_url(str(graph.value(node, ES.endpoint)), strip_tracking=False)
        adapter = str(graph.value(node, ES.adapter))
        if adapter not in {"rss", "atom"}:
            raise ValueError(f"Unsupported adapter for {node}")
        if endpoint in endpoints:
            raise ValueError("Use one Source per feed endpoint and reference it from multiple watches")
        endpoints.add(endpoint)
        interval = max(min(intervals[node]), int(graph.value(node, ES.minIntervalSeconds)))
        sources[node] = Source(str(node), endpoint, adapter, interval, tuple(subscriptions[node]))
    if not sources:
        raise ValueError("At least one surveillance policy with a source is required")
    return tuple(sources.values())
