import hashlib
import logging
import os
import sqlite3
import subprocess
import tempfile
import time
from contextlib import closing, contextmanager
from dataclasses import dataclass
from datetime import UTC, datetime
from fcntl import LOCK_EX, LOCK_NB, flock
from http.client import HTTPException
from pathlib import Path

from rdflib import Graph

from .config import check_graph
from .evidence import assessment, digest, matching_topics, notification, observation
from .feeds import parse_feed, retrieve, retry_delay

LOG = logging.getLogger(__name__)

SCHEMA = """
CREATE TABLE IF NOT EXISTS cursors (
    source_key TEXT PRIMARY KEY,
    last_started REAL NOT NULL,
    next_due REAL NOT NULL,
    etag TEXT,
    modified TEXT,
    failures INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS observations (
    id TEXT PRIMARY KEY,
    turtle TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS outbox (
    id TEXT PRIMARY KEY,
    subscription_key TEXT NOT NULL,
    turtle TEXT NOT NULL,
    delivered INTEGER NOT NULL DEFAULT 0,
    analysis_due REAL NOT NULL DEFAULT 0,
    analyzed INTEGER NOT NULL DEFAULT 0
);
"""


@dataclass
class Outcome:
    polled: int = 0
    delivered: int = 0
    failures: int = 0
    skipped: int = 0
    busy: bool = False


@contextmanager
def database(state):
    with closing(sqlite3.connect(state / "state.sqlite3")) as db:
        db.row_factory = sqlite3.Row
        db.executescript(SCHEMA)
        yield db


def set_cursor(db, key, started, due, etag, modified, failures=0):
    db.execute("INSERT OR REPLACE INTO cursors VALUES (?, ?, ?, ?, ?, ?)",
               (key, started, due, etag, modified, failures))


def ingest(db, source, response, received, items):
    body_hash = hashlib.sha256(response.body).hexdigest()
    for item in items:
        graph, obs, event = observation(source, item, received, body_hash)
        stored = db.execute("SELECT turtle FROM observations WHERE id = ?", (str(obs),)).fetchone()
        if stored is None:
            payload = graph.serialize(format="turtle")
            db.execute("INSERT INTO observations VALUES (?, ?)", (str(obs), payload))
        else:
            payload = stored["turtle"]
        for sub in source.subscriptions:
            topics = matching_topics(sub, item.title)
            if topics:
                route = Graph().parse(data=payload, format="turtle")
                notice = notification(route, obs, event, sub, topics)
                db.execute("INSERT OR IGNORE INTO outbox (id, subscription_key, turtle) VALUES (?, ?, ?)",
                           (str(notice), digest(sub.identity), route.serialize(format="turtle")))


def poll(db, source, transport, clock, outcome):
    source_key = digest(source.identity, source.endpoint, source.adapter)
    cursor = db.execute("SELECT * FROM cursors WHERE source_key = ?", (source_key,)).fetchone()
    started = clock()
    if cursor and started < max(cursor["next_due"], cursor["last_started"] + source.interval):
        return
    etag = cursor["etag"] if cursor else None
    modified = cursor["modified"] if cursor else None
    request_headers = {name: value for name, value in (
        ("If-None-Match", etag), ("If-Modified-Since", modified)
    ) if value}

    # Reserve the source's minimum cadence before attempting any network I/O.
    with db:
        set_cursor(db, source_key, started, started + source.interval, etag, modified,
                   cursor["failures"] if cursor else 0)
    outcome.polled += 1
    retry_after = None
    try:
        response = transport(source.endpoint, request_headers)
        retry_after = response.retry_after
        if response.status == 200:
            items, skipped = parse_feed(response.body, source.adapter)
        elif response.status == 304 and request_headers:
            items, skipped = (), 0
        else:
            raise ValueError(f"HTTP {response.status}")
    except (HTTPException, OSError, ValueError) as error:
        failed = (cursor["failures"] if cursor else 0) + 1
        now = clock()
        backoff = min(source.interval * 2 ** min(failed - 1, 10), 86400)
        with db:
            set_cursor(db, source_key, started, now + max(source.interval, backoff, retry_delay(retry_after, now)),
                       etag, modified, failed)
        outcome.failures += 1
        LOG.warning("Acquisition failed for %s (%s)", source.identity, type(error).__name__)
        return

    now = clock()
    with db:
        if response.status == 200:
            ingest(db, source, response, datetime.fromtimestamp(now, UTC), items)
            etag, modified = response.etag, response.modified
        else:
            etag, modified = response.etag or etag, response.modified or modified
        set_cursor(db, source_key, started, max(now, started + source.interval), etag, modified)
    outcome.skipped += skipped
    if skipped:
        LOG.warning("Skipped %d unsupported entries for %s", skipped, source.identity)


def sync_directory(path):
    fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def write_atomically(path, payload, *, keep_existing=True):
    new_dirs = []
    parent = path.parent
    while not parent.exists():
        new_dirs.append(parent)
        parent = parent.parent
    for directory in reversed(new_dirs):
        directory.mkdir(exist_ok=True, mode=0o700)
        sync_directory(directory.parent)
    if keep_existing and path.exists():
        if path.read_text(encoding="utf-8") != payload:
            raise OSError("Destination contains different content")
        sync_directory(path.parent)
        return
    with tempfile.NamedTemporaryFile(dir=path.parent, prefix=".pending-", delete=False) as stream:
        temporary = stream.name
        try:
            stream.write(payload.encode("utf-8"))
            stream.flush()
            os.fsync(stream.fileno())
            os.replace(temporary, path)
            sync_directory(path.parent)
        finally:
            if os.path.exists(temporary):
                os.unlink(temporary)


def deliver(db, state, outcome):
    for row in db.execute("SELECT * FROM outbox WHERE delivered = 0 ORDER BY id").fetchall():
        filename = row["id"].rsplit(":", 1)[1] + ".ttl"
        try:
            write_atomically(state / "inbox" / row["subscription_key"] / filename, row["turtle"])
        except OSError:
            outcome.failures += 1
            LOG.warning("Delivery failed for %s", row["id"])
            continue
        with db:
            db.execute("UPDATE outbox SET delivered = 1 WHERE id = ?", (row["id"],))
        outcome.delivered += 1


def analyze(db, state, command, clock, outcome):
    rows = db.execute(
        "SELECT * FROM outbox WHERE delivered = 1 AND analyzed = 0 AND analysis_due <= ? ORDER BY id LIMIT 1",
        (clock(),),
    ).fetchall()
    for row in rows:
        filename = row["id"].rsplit(":", 1)[1] + ".ttl"
        path = state / "analysis" / filename
        try:
            # An existing file is the receipt if the process stopped before recording delivery.
            if path.exists():
                sync_directory(path.parent)
            else:
                result = subprocess.run(command, input=row["turtle"].encode("utf-8"), stdout=subprocess.PIPE,
                                        stderr=subprocess.DEVNULL, timeout=30, check=True)
                output = result.stdout.decode("utf-8").strip()
                if not output or len(result.stdout) > 16384 or "\x00" in output:
                    raise ValueError("Invalid analyzer output")
                graph = assessment(row["turtle"], Path(command[0]).name, output)
                check_graph(graph)
                write_atomically(path, graph.serialize(format="turtle"))
        except (OSError, ValueError, subprocess.SubprocessError):
            with db:
                db.execute("UPDATE outbox SET analysis_due = ? WHERE id = ?", (clock() + 900, row["id"]))
            outcome.failures += 1
            LOG.warning("Analysis failed for %s", row["id"])
            continue
        with db:
            db.execute("UPDATE outbox SET analyzed = 1 WHERE id = ?", (row["id"],))


def run_once(sources, state, *, transport=retrieve, clock=time.time, analyzer=None):
    outcome = Outcome()
    state.mkdir(parents=True, exist_ok=True, mode=0o700)
    with (state / "run.lock").open("a") as lock:
        try:
            flock(lock, LOCK_EX | LOCK_NB)
        except BlockingIOError:
            outcome.busy = True
            return outcome
        with database(state) as db:
            for source in sources:
                poll(db, source, transport, clock, outcome)
            deliver(db, state, outcome)
            if analyzer:
                analyze(db, state, analyzer, clock, outcome)
    return outcome


def export_evidence(state, destination):
    if not (state / "state.sqlite3").is_file():
        raise ValueError("No surveillance state exists")
    graph = Graph()
    with database(state) as db:
        for row in db.execute("SELECT turtle FROM observations ORDER BY id"):
            graph.parse(data=row["turtle"], format="turtle")
    check_graph(graph)
    write_atomically(destination, graph.serialize(format="turtle"), keep_existing=False)
