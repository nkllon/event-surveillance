# Nkllon Event Surveillance

Poll public RSS and Atom feeds for configurable subjects. Store provenance-bearing observations, evaluate them against each subscriber's context, and deliver new matches to durable local inboxes. The scope of this release is news and evidence.

## Install and run

Python 3.11 or later on Linux or macOS, with a local writable state directory.

```sh
python3 -m venv .venv
.venv/bin/python -m pip install .
.venv/bin/event-surveillance validate-config --config examples/nvda.ttl
.venv/bin/python -m unittest discover -s tests -v
```

The tests use synthetic feeds and never poll a publisher. After reviewing the terms for your use, run one tick against the configured live source:

```sh
.venv/bin/event-surveillance run-once --config examples/nvda.ttl --state-dir .state
.venv/bin/event-surveillance export-evidence --state-dir .state --output /path/to/evidence.ttl
```

A first HTTP 200 can alert on matching items already in the feed. Subsequent ticks suppress an alert once its event/subscription pair has been queued. The command exits with status 1 for operational failures. Other sources and the inbox queue continue after an individual feed or notification fails. An overlapping invocation exits successfully and leaves work to the tick already holding the state lock.

## Configure subjects, sources, and subscriptions

Use [the NVDA policy](examples/nvda.ttl) as a template. Register each feed endpoint once, pick the `rss` (RSS 2.0) or `atom` adapter, and set a publisher-specific minimum interval in seconds. A watch pairs a subject with one or more sources and a requested cadence. Each subscription links one watch with one materiality policy. Subject aliases and topic phrases match case-insensitively against normalized headlines at word boundaries. The same item can match different topic rules for different subscriptions. The NVIDIA example watches the official Newsroom feed at a nominal 15 minutes and includes financial releases, export controls, demand, and supply. Its coverage is limited to the publisher and configured phrases.

Shared sources are polled at the shortest requested cadence, subject to the source floor. All subscriptions on that source evaluate the returned items at acquisition time. Use a stable subscription IRI for delivery continuity. Changing a subscription or policy applies to later HTTP 200 bodies, including any older entries still in those bodies. A 304 response has no entries to reevaluate. Provision one process/state directory per set of sources to avoid multiplying request volume.

Use official feeds explicitly offered for automated consumption and follow their terms for the intended purpose and distribution. Review the [NVIDIA RSS directory](https://nvidianews.nvidia.com/rss) and [NVIDIA terms](https://www.nvidia.com/en-us/about-nvidia/terms-of-service/) before enabling the example. Its 900-second floor is a project default. Review publisher limits and raise the floor when needed. The adapters use conditional GET with ETag and Last-Modified and honor Retry-After with exponential backoff. They require direct public HTTPS endpoints and absolute HTTPS article links. Feed redirects, DTDs, entities, article fetching, full-text retention, and scraping are outside the adapter scope. Use operator-reviewed settings and enforce public-only egress on the deployment host if the network requires it. The software license covers repository code, contracts, and synthetic fixtures. Publisher material remains subject to its own terms.

## Evidence, deduplication, and notifications

The [ontology](surveillance/contracts/v1.ttl), [SHACL shapes](surveillance/contracts/v1.shacl.ttl), and [conformance fixtures](tests/fixtures) define the v1 exchange contract using [PROV-O](https://www.w3.org/TR/prov-o/). Each observation carries its source item ID and headline, the publisher timestamp when parseable, and a link to an acquisition with retrieval time, adapter identity, source URI, and SHA-256 of the fetched body. The service stores headline metadata and the hash. Operators who need byte-for-byte replay must arrange separate, authorized body retention. Evidence indicates what the publisher supplied at acquisition time.

An event ID represents the canonical HTTPS article URL. Normalization removes fragments, default ports, and common tracking query parameters. Meaningful query parameters are preserved. Identical article URLs share an event across feeds. Different URLs may describe the same real-world occurrence. Observations preserve their source and change with relevant headline, link, or publication metadata. Revisions can trigger a first matching alert for a subscription. Later matches for the same event/subscription pair retain their evidence and reuse that notification identity.

Each matching alert is an independently valid Turtle graph written atomically to `STATE/inbox/<subscription-hash>/<notification-hash>.ttl`. Consumers can route or archive these files and use the notification IRI as their idempotency key. Leave receipts in place while the service is running so it can recognize a write that preceded an interrupted acknowledgement. External delivery can be added by a consumer of this inbox. The core requires no mail, chat, or model credentials.

The [Nkllon RTAI repository](https://github.com/nkllon/rtai) can validate and ingest the output of `export-evidence` or individual notification graphs against v1 SHACL. Observation and event IRIs give consumers stable references for citations. RTAI owns its own scoring, hypothesis interpretation, and any future ingest mapping.

## Optional analysis and secrets

Append `--analyzer /absolute/path/to/executable [args ...]` to `run-once`. The executable receives one notification graph on stdin and returns a plain UTF-8 assessment of at most 16 KiB on stdout. The service invokes it without a shell, with a 30-second timeout. One due notification is analyzed per tick, after delivery, and failures retry after at least 15 minutes. Successful analyses are optional SHACL-valid Turtle sidecars under `STATE/analysis`. The executable basename identifies the analysis agent, so include a version in its filename if that identity needs to distinguish releases. Replacing or omitting the executable leaves existing analysis receipts intact.

Use only trusted executables. Treat headlines and any other evidence as untrusted input to an LLM. Give the analyzer a read-only purpose and keep decisions about acquisition, routing, and delivery in the deterministic core. Confirm your rights to send evidence to any hosted model before enabling it. Provide credentials through your deployment secret mechanism, such as [systemd LoadCredential](https://www.freedesktop.org/software/systemd/man/latest/systemd.exec.html#LoadCredential=) and a wrapper that reads its assigned credential file. Keep secrets out of Turtle, command-line arguments, state exports, and the repository.

## Scheduling and recovery

Any scheduler can invoke the same `run-once` command. The [systemd service](deploy/event-surveillance.service) and [persistent timer](deploy/event-surveillance.timer) show a one-minute heartbeat. The durable cursor controls which sources are due. A 900-second source therefore normally polls every 15–16 minutes, subject to scheduler delays, downtime, feed processing, and publisher backoff. A missed interval does not generate one request per missed tick.

For a Linux installation, install the package in the root-owned virtual environment at `/opt/event-surveillance/.venv`. Validate your policy and install it as a service-readable file at `/etc/event-surveillance/policy.ttl` (the provided unit uses a dynamic account). Install both units in `/etc/systemd/system/`. Run `systemd-analyze verify` on the installed units and confirm a manually started service succeeds before enabling the timer with `sudo systemctl enable --now event-surveillance.timer`. Inspect `systemctl list-timers event-surveillance.timer` and `journalctl -u event-surveillance.service`. Keep the state directory private and use local storage for SQLite and the process lock.

The service stores HTTP validators and retry state by source identity, endpoint, and adapter. It commits observations, queued alerts, and the updated cursor in one SQLite transaction. On failure the tick retains the last accepted representation and can retry. Feed windows can roll over during outages. Recovery reads the current publisher window, which may omit missed items. Inspect logs, address access or format failures, and allow the next due tick to retry. Fix inbox permissions or storage issues to drain the durable queue. To back up or restore, stop the timer and wait for any active oneshot to exit, then copy or restore the complete state directory, including inbox and any analysis receipts. Preserve the original when investigating corruption. Capacity planning and retention are operator-managed in this initial release.

## License

[Apache License 2.0](LICENSE).
