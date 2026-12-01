import hashlib
import re
import unicodedata

from rdflib import Graph, Literal, RDF, URIRef, XSD
from rdflib.namespace import PROV

from .config import ES


def digest(*parts):
    hash_ = hashlib.sha256()
    for part in parts:
        data = part.encode("utf-8") if isinstance(part, str) else part
        hash_.update(len(data).to_bytes(8, "big"))
        hash_.update(data)
    return hash_.hexdigest()


def identity(kind, *parts):
    return URIRef(f"urn:nkllon:event-surveillance:v1:{kind}:{digest(*parts)}")


def timestamp(value):
    return Literal(value.isoformat().replace("+00:00", "Z"), datatype=XSD.dateTimeStamp)


def add_entity(graph, node, kind, *facts):
    graph.add((node, RDF.type, kind))
    for predicate, value in facts:
        graph.add((node, predicate, value))


def observation(source, item, received, body_hash):
    graph = Graph(bind_namespaces="core")
    graph.bind("es", ES)
    graph.bind("prov", PROV)
    source_id = identity("source", source.identity, source.endpoint)
    agent = identity("acquisition-agent", source.adapter, "1")
    acquired = identity("acquisition", str(source_id), body_hash, received.isoformat())
    event = identity("event", item.url)
    obs = identity("observation", str(source_id), item.source_key, item.url,
                   item.title, item.published.isoformat() if item.published else "")
    add_entity(graph, source_id, ES.Source, (ES.endpoint, URIRef(source.endpoint)))
    graph.add((source_id, PROV.specializationOf, URIRef(source.identity)))
    add_entity(graph, agent, ES.AcquisitionAgent, (ES.label, Literal(f"{source.adapter} adapter v1")))
    add_entity(graph, acquired, ES.Acquisition, (ES.source, source_id),
               (PROV.wasAssociatedWith, agent), (PROV.endedAtTime, timestamp(received)),
               (ES.payloadSha256, Literal(body_hash)))
    add_entity(graph, event, ES.Event, (ES.article, URIRef(item.url)))
    add_entity(graph, obs, ES.Observation, (ES.event, event), (PROV.wasGeneratedBy, acquired),
               (ES.title, Literal(item.title)), (ES.sourceItemId, Literal(item.source_key)))
    if item.published:
        graph.add((obs, ES.publishedAt, timestamp(item.published)))
    return graph, obs, event


def normalized_phrase(text):
    return " ".join(unicodedata.normalize("NFKC", text).casefold().split())


def contains_phrase(text, phrase):
    return re.search(r"(?<!\w)" + re.escape(normalized_phrase(phrase)) + r"(?!\w)", text)


def matching_topics(subscription, title):
    text = normalized_phrase(title)
    if any(contains_phrase(text, alias) for alias in subscription.aliases):
        return tuple(topic for topic in subscription.topics if contains_phrase(text, topic))
    return ()


def notification(graph, obs, event, subscription, topics):
    notice = identity("notification", str(event), subscription.identity)
    add_entity(graph, notice, ES.Notification, (ES.event, event), (ES.observation, obs),
               (ES.subscription, URIRef(subscription.identity)))
    for topic in topics:
        graph.add((notice, ES.topic, Literal(topic)))
    return notice


def assessment(payload, command_name, output):
    graph = Graph().parse(data=payload, format="turtle")
    notice = next(graph.subjects(RDF.type, ES.Notification))
    agent = identity("analysis-agent", command_name)
    analysis = identity("analysis", str(notice), str(agent))
    add_entity(graph, agent, ES.AnalysisAgent, (ES.label, Literal(command_name)))
    add_entity(graph, analysis, ES.Analysis, (PROV.wasAttributedTo, agent),
               (PROV.wasDerivedFrom, notice), (ES.assessment, Literal(output)))
    return graph
