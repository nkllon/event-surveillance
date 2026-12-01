import re
from dataclasses import dataclass
from datetime import UTC, datetime
from email.utils import parsedate_to_datetime
from ipaddress import ip_address
from urllib.error import HTTPError
from urllib.parse import unquote_plus, urlsplit, urlunsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener
from xml.etree.ElementTree import ParseError

from defusedxml.ElementTree import fromstring
from defusedxml.common import DefusedXmlException

MAX_BYTES = 4 * 1024 * 1024
TRACKING = {"fbclid", "gclid", "mc_cid", "mc_eid"}
ATOM = "{http://www.w3.org/2005/Atom}"


@dataclass(frozen=True)
class FeedResponse:
    status: int
    body: bytes = b""
    etag: str | None = None
    modified: str | None = None
    retry_after: str | None = None


@dataclass(frozen=True)
class Item:
    source_key: str
    url: str
    title: str
    published: datetime | None


def https_url(value, *, strip_tracking=True):
    if re.search(r"[\x00-\x20\x7f-\x9f\\]", value):
        raise ValueError("URL contains an invalid character")
    url = urlsplit(value)
    host = url.hostname
    if url.scheme != "https" or not host or url.username is not None or url.password is not None:
        raise ValueError("Expected an HTTPS URL without embedded credentials")
    if strip_tracking:
        query = "&".join(
            part for part in url.query.split("&")
            if (key := unquote_plus(part.partition("=")[0]).casefold()) not in TRACKING
            and not key.startswith("utm_")
        )
    else:
        query = url.query
    port = url.port
    host = f"[{host}]" if ":" in host else host
    authority = f"{host}:{port}" if port not in (None, 443) else host
    return urlunsplit(("https", authority, url.path or "/", query, ""))


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def retrieve(url, headers):
    host = urlsplit(url).hostname
    try:
        address = ip_address(host)
    except ValueError:
        if "." not in host or host.rstrip(".").endswith(".localhost"):
            raise ValueError("Expected a public feed hostname") from None
    else:
        if not address.is_global:
            raise ValueError("Expected a public feed address")
    request = Request(url, headers={
        "User-Agent": "Nkllon-Event-Surveillance/1.0 (+https://github.com/nkllon/event-surveillance)",
        "Accept": "application/rss+xml, application/atom+xml, application/xml, text/xml;q=0.9",
        **headers,
    })
    try:
        with build_opener(NoRedirect()).open(request, timeout=15) as response:
            body = response.read(MAX_BYTES + 1)
            if len(body) > MAX_BYTES:
                raise ValueError("Feed exceeds size limit")
            return FeedResponse(response.status, body, response.headers.get("ETag"),
                                response.headers.get("Last-Modified"))
    except HTTPError as response:
        with response:
            return FeedResponse(response.code, etag=response.headers.get("ETag"),
                                modified=response.headers.get("Last-Modified"),
                                retry_after=response.headers.get("Retry-After"))


def feed_date(value, *, iso=False):
    if not value:
        return None
    try:
        stamp = datetime.fromisoformat(value) if iso else parsedate_to_datetime(value)
        return stamp.astimezone(UTC) if stamp.tzinfo is not None else None
    except (ValueError, OverflowError, TypeError):
        return None


def retry_delay(value, now):
    if value and re.fullmatch(r"[0-9]{1,12}", value):
        return int(value)
    stamp = feed_date(value)
    return max(0, int(stamp.timestamp() - now)) if stamp else 0


def normalize(text):
    return " ".join(text.split())


def parse_feed(body, adapter):
    if len(body) > MAX_BYTES:
        raise ValueError("Feed exceeds size limit")
    try:
        root = fromstring(body, forbid_dtd=True, forbid_entities=True, forbid_external=True)
    except (ParseError, DefusedXmlException) as error:
        raise ValueError("Invalid feed XML") from error
    if adapter == "rss" and root.tag == "rss" and (channel := root.find("channel")) is not None:
        entries = [
            (item.findtext("guid"), item.findtext("link"), item.findtext("title"),
             feed_date(item.findtext("pubDate")))
            for item in channel.findall("item")
        ]
    elif adapter == "atom" and root.tag == f"{ATOM}feed":
        entries = [
            (item.findtext(f"{ATOM}id"),
             next((link.get("href") for link in item.findall(f"{ATOM}link")
                   if link.get("href") and link.get("rel", "alternate") == "alternate"), None),
             "".join(title.itertext()) if (title := item.find(f"{ATOM}title")) is not None else "",
             feed_date(item.findtext(f"{ATOM}published"), iso=True))
            for item in root.findall(f"{ATOM}entry")
        ]
    else:
        raise ValueError(f"Response is not a supported {adapter} feed")
    items = []
    skipped = 0
    for source_id, link, title, published in entries:
        try:
            url = https_url((link or "").strip())
        except ValueError:
            skipped += 1
            continue
        title = normalize(title or "")
        if not title:
            skipped += 1
            continue
        items.append(Item(normalize(source_id or "") or url, url, title, published))
    if entries and not items:
        raise ValueError("Feed contains no supported entries")
    return items, skipped
