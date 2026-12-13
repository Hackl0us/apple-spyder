import calendar
import os
import re
import time
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from email.utils import parsedate_to_datetime
from typing import Optional

import boto3
import feedparser
import requests
from botocore.exceptions import ClientError
from loguru import logger

from common.telegram import Telegram
from common.weibo import Weibo

# --- Configurations ---
DDB_TABLE_NAME = "apple_software_release_v2"
RSS_FEED_URL = os.getenv("RSS_FEED_URL", "https://developer.apple.com/news/releases/rss/")
CUTOFF_DAYS = int(os.getenv("CUTOFF_DAYS", 3))  # <= 0 disables the age check
RECORD_TTL_DAYS = 365  # DynamoDB TTL attribute: "ttl"
REQUEST_TIMEOUT = 15
USER_AGENT = ("Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) "
              "Chrome/159.0.0.0 Safari/537.36")

# Product names to track.
#   key:   how the product appears in feed titles (lowercase, single spaces). Must match the title text.
#   value: canonical name stored in DynamoDB. Several keys may share one value.
# To track a new product, add a key. To rename a stored product, change only the value
# (fingerprints of already stored records keep the old name; GUID de-duplication is not affected).
PRODUCT_ALIASES = {
    "ios": "iOS", 
    "ipados": "iPadOS", 
    "watchos": "watchOS", 
    "tvos": "tvOS", 
    "macos": "macOS",
    "visionos": "visionOS", 
    "xcode": "Xcode", 
    "homeview software": "HomeView Software",
    "airpods firmware": "AirPods", 
    "airpods": "AirPods", 
}

# Each regex extracts one field from a title such as "iPadOS 27.3 beta 2 v2 (24C5049f)".
# Fields are matched independently, so word order and extra spaces do not matter.
# Longest keys first, so "airpods firmware" is tried before "airpods"; spaces match any whitespace.
_product_keys = sorted(PRODUCT_ALIASES, key=len, reverse=True)
_product_pattern = "|".join(re.escape(k).replace(r"\ ", r"\s+") for k in _product_keys)

# Product name, not glued to other letters (so "iOS" never matches inside "visionOS")
PRODUCT_RE = re.compile(rf"(?<![A-Za-z])({_product_pattern})(?![A-Za-z])", re.IGNORECASE)
# "beta", "RC" or "Release Candidate", optionally followed by a number: "beta 2", "RC 2"
STAGE_RE = re.compile(r"\b(beta|RC|Release\s+Candidate)\b(?:\s*(\d+)\b)?", re.IGNORECASE)
# Re-release marker: "v2", "v.2"
REV_RE = re.compile(r"\bv\.?\s*(\d+)\b", re.IGNORECASE)
# First dotted number: "27", "27.3", "27.2.1"
VERSION_RE = re.compile(r"(?<![\w.])\d+(?:\.\d+)*")
# Text inside parentheses, i.e. the build identifier: "(24C5049f)"
BUILD_RE = re.compile(r"\(([^()]*)\)")

# --- Initialization ---
dynamodb = boto3.resource("dynamodb")
table = dynamodb.Table(DDB_TABLE_NAME)


@dataclass
class Release:
    product: str
    version: str
    stage: str  # "", "beta", "beta 3", "rc", "rc 2"
    rev: str  # "", "v2"
    build: str
    fingerprint: str  # identifies a release independently of its GUID and title formatting

    @property
    def major(self):
        return self.version.split(".")[0] if self.version else ""

    @property
    def platform(self):
        return f"{self.product} {self.major}".strip()

    @property
    def channel(self):
        return "beta" if self.stage else "stable"


@dataclass
class Entry:
    guid: str
    title: str
    pub_dt: Optional[datetime]
    release: Release

    @property
    def pub_ts(self):
        return int(self.pub_dt.timestamp()) if self.pub_dt else 0


def _cut(text, span):
    return text[:span[0]] + " " + text[span[1]:]


def parse_release_title(title: str) -> Optional[Release]:
    """Return None if the title is not a tracked product."""
    core = re.sub(r"\s+", " ", title or "").strip()

    # Take the build out first so its digits are not mistaken for a version
    builds = BUILD_RE.findall(core)
    build = builds[-1].strip() if builds else ""
    core = BUILD_RE.sub(" ", core)

    # Remove each matched field from the text before searching for the next one
    pm = PRODUCT_RE.search(core)
    if not pm:
        return None
    product = PRODUCT_ALIASES[re.sub(r"\s+", " ", pm.group(1)).lower()]
    core = _cut(core, pm.span())

    stage = ""
    sm = STAGE_RE.search(core)
    if sm:
        kind = "beta" if sm.group(1).lower() == "beta" else "rc"
        stage = f"{kind} {sm.group(2)}" if sm.group(2) else kind
        core = _cut(core, sm.span())

    rev = ""
    rm = REV_RE.search(core)
    if rm:
        rev = f"v{rm.group(1)}"
        core = _cut(core, rm.span())

    vm = VERSION_RE.search(core)
    version = vm.group(0) if vm else ""

    fingerprint = "|".join([product, version, stage, rev, build]).lower()
    return Release(product, version, stage, rev, build, fingerprint)


# --- Feed ---
def get_publish_time(entry) -> Optional[datetime]:
    # feedparser's *_parsed values are UTC, so use timegm (mktime would assume local time)
    parsed = entry.get("published_parsed")
    if parsed:
        return datetime.fromtimestamp(calendar.timegm(parsed), tz=timezone.utc)
    try:
        dt = parsedate_to_datetime(entry.get("published", ""))
        return dt.astimezone(timezone.utc) if dt.tzinfo else dt.replace(tzinfo=timezone.utc)
    except (TypeError, ValueError):
        return None


def fetch_entries() -> list[Entry]:
    resp = requests.get(RSS_FEED_URL, headers={"User-Agent": USER_AGENT, "Cache-Control": "no-cache"},
                        timeout=REQUEST_TIMEOUT)
    resp.raise_for_status()
    feed = feedparser.parse(resp.content)

    entries, seen = [], set()
    for e in feed.entries:
        guid = (e.get("id") or e.get("link") or "").strip()
        title = (e.get("title") or "").strip()
        if not guid or guid in seen:
            continue
        seen.add(guid)

        release = parse_release_title(title)
        if release is None:
            logger.debug(f"Ignored (not a tracked product): {title}")
            continue
        entries.append(Entry(guid, title, get_publish_time(e), release))

    # Oldest first, so notifications follow release order
    entries.sort(key=lambda x: (x.pub_ts, x.title))
    return entries


# --- DynamoDB ---
# Table key: "pk" (string). Two kinds of items share the table:
#   pk = <guid>             one item per feed entry
#   pk = FP#<fingerprint>   marker saying this release was already seen, even under another GUID
def fp_key(fingerprint):
    return f"FP#{fingerprint}"


def batch_get(keys) -> dict:
    keys = list(dict.fromkeys(keys))
    found = {}
    for i in range(0, len(keys), 100):  # BatchGetItem accepts at most 100 keys
        request = {DDB_TABLE_NAME: {"Keys": [{"pk": k} for k in keys[i:i + 100]]}}
        for _ in range(5):
            resp = dynamodb.batch_get_item(RequestItems=request)
            for item in resp.get("Responses", {}).get(DDB_TABLE_NAME, []):
                found[item["pk"]] = item
            request = resp.get("UnprocessedKeys")
            if not request:
                break
            time.sleep(0.2)
    return found


def release_attrs(e: Entry, now_ts: int) -> dict:
    r = e.release
    return {"title": e.title, "product": r.product, "version": r.version, "major": r.major, "platform": r.platform,
            "channel": r.channel, "stage": r.stage, "rev": r.rev, "build": r.build, "fingerprint": r.fingerprint,
            "pub_ts": e.pub_ts, "pub_date": e.pub_dt.isoformat() if e.pub_dt else "",
            "ttl": now_ts + RECORD_TTL_DAYS * 86400, }


def fp_item(e: Entry, now_ts: int) -> dict:
    return {"pk": fp_key(e.release.fingerprint), "guid": e.guid, "ttl": now_ts + RECORD_TTL_DAYS * 86400}


def update_attrs(pk: str, attrs: dict):
    names = {f"#a{i}": k for i, k in enumerate(attrs)}
    values = {f":v{i}": v for i, v in enumerate(attrs.values())}
    expr = "SET " + ", ".join(f"#a{i} = :v{i}" for i in range(len(attrs)))
    table.update_item(Key={"pk": pk}, UpdateExpression=expr, ExpressionAttributeNames=names,
                      ExpressionAttributeValues=values)


def claim_record(e: Entry, status: str, now_ts: int) -> bool:
    """Insert a new entry. Returns False if the GUID already exists (e.g. concurrent invocation)."""
    item = {"pk": e.guid, "status": status, "first_seen_at": now_ts, **release_attrs(e, now_ts)}
    try:
        table.put_item(Item=item, ConditionExpression="attribute_not_exists(pk)")
    except ClientError as err:
        if err.response["Error"]["Code"] == "ConditionalCheckFailedException":
            return False
        raise
    table.put_item(Item=fp_item(e, now_ts))
    return True


def bulk_write(batch: list, now_ts: int):
    """Fast path for an empty table (no condition checks)."""
    with table.batch_writer(overwrite_by_pkeys=["pk"]) as writer:
        marked = set()
        for e, status in batch:
            writer.put_item(Item={"pk": e.guid, "status": status, "first_seen_at": now_ts,
                                  **release_attrs(e, now_ts)})
            if e.release.fingerprint not in marked:
                marked.add(e.release.fingerprint)
                writer.put_item(Item=fp_item(e, now_ts))


def sync_existing(rec: dict, e: Entry, now_ts: int):
    """Known GUID: update the stored data if the feed changed it. Never triggers a notification."""
    if rec.get("title") == e.title and int(rec.get("pub_ts", -1)) == e.pub_ts:
        return
    logger.info(f"Silent update: {rec.get('title')!r} -> {e.title!r}")
    update_attrs(e.guid, release_attrs(e, now_ts))
    table.put_item(Item=fp_item(e, now_ts))


# --- Notification ---
def is_pushable(e: Entry, now: datetime) -> bool:
    """Age check relative to now. Entries older than CUTOFF_DAYS (or without a date) are stored silently."""
    if e.pub_dt is None:
        return False
    return CUTOFF_DAYS <= 0 or e.pub_dt >= now - timedelta(days=CUTOFF_DAYS)


def notify(message: str, telegram: Telegram, weibo: Weibo) -> bool:
    # Each channel returns True (sent), False (failed) or None (disabled)
    results = [r for r in (telegram.send_message(message), weibo.post_weibo(message)) if r is not None]
    return not results or any(results)


def send_group(entries: list[Entry], header: str, telegram, weibo, now_ts: int):
    if not entries:
        return
    message = header + "\n\n * " + "\n * ".join(e.title for e in entries)
    logger.info(message)
    status = "sent" if notify(message, telegram, weibo) else "failed"  # "failed" is retried on the next run
    for e in entries:
        update_attrs(e.guid, {"status": status, "notified_at": now_ts})


def lambda_handler(event=None, context=None):
    # {"mode": "sync_only"}: record the feed in DynamoDB without sending any notification
    sync_only = isinstance(event, dict) and event.get("mode") == "sync_only"

    try:
        entries = fetch_entries()
    except Exception as exc:
        logger.exception(f"Failed to fetch or parse the RSS feed: {exc}")
        return {"status": "fetch_error"}
    if not entries:
        logger.warning("No tracked entries found in the feed.")
        return {"status": "no_entries"}

    now = datetime.now(timezone.utc)
    now_ts = int(now.timestamp())

    # 1. Look up stored GUIDs, then fingerprints of the unknown ones
    known = batch_get(e.guid for e in entries)
    unknown = [e for e in entries if e.guid not in known]
    fingerprints = set(batch_get(fp_key(e.release.fingerprint) for e in unknown))

    # Nothing in the table matches the feed (new or wiped table): store everything silently
    seed_mode = not known and not fingerprints
    if seed_mode:
        logger.warning("Table has no matching records: storing the feed without notifications.")

    to_notify = []

    # 2. Known GUIDs: sync silently; retry earlier failed notifications that are still recent
    for e in entries:
        rec = known.get(e.guid)
        if not rec:
            continue
        sync_existing(rec, e, now_ts)
        if rec.get("status") == "failed" and not sync_only and is_pushable(e, now):
            to_notify.append(e)

    # 3. Unknown GUIDs
    stats = {"duplicate": 0, "silent": 0, "pending": 0}
    seed_batch, seen_fp = [], set()
    for e in unknown:
        fp = e.release.fingerprint
        if fp_key(fp) in fingerprints or fp in seen_fp:
            status = "duplicate"  # same release under a new GUID
        elif seed_mode or sync_only or not is_pushable(e, now):
            status = "silent"
        else:
            status = "pending"
        seen_fp.add(fp)

        if seed_mode:
            seed_batch.append((e, status))
            stats[status] += 1
        elif claim_record(e, status, now_ts):
            stats[status] += 1
            if status == "pending":
                to_notify.append(e)

    if seed_batch:
        bulk_write(seed_batch, now_ts)

    # 4. Notify
    if to_notify:
        telegram, weibo = Telegram(), Weibo()
        beta = [e for e in to_notify if e.release.channel == "beta"]
        stable = [e for e in to_notify if e.release.channel == "stable"]
        send_group(beta, "🧪 Apple 发布 [测试版] 软件更新", telegram, weibo, now_ts)
        send_group(stable, "📲 Apple 发布 [正式版] 软件更新", telegram, weibo, now_ts)

    logger.info(f"Done. notified={len(to_notify)} {stats} seed_mode={seed_mode} sync_only={sync_only}")
    return {"status": "ok", "notified": len(to_notify), **stats, "seed_mode": seed_mode, "sync_only": sync_only}


if __name__ == "__main__":
    lambda_handler(event=None, context=None)
