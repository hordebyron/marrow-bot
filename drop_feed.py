"""Drop feed for Marrow: watch Byron's own WAX drop contract and announce
new drops plus sold-out updates in Discord.

Reads ONLY from public sources, never writes anything on chain:
  - hordedrop421 drops + dropprices tables (WAX RPC)
  - AtomicAssets template API (name, traits, art, issued supply)
  - artistbyron.ca/data/wax-drops.json (claim page + FREE badge)

One "drop" here means one piece (one template). A piece can have two
drop rows on chain, one per payment currency (WAX + DHC), so rows are
grouped by template_id and announced once, with both prices shown.

Sold-out is decided from the template's issued_supply, not from the
drop rows' claimed counts. Free claims mint straight from the template
and never touch the drop contract, so the drop rows undercount. The
template's issued supply counts every mint of the piece, on every path.

State lives in drop-feed-state.json next to the other Marrow state
(/data on FadeHost, so a redeploy does not wipe it). It records which
drop rows have been seen, which pieces have been announced, and which
have had their sold-out post, so a restart never re-posts.

Channel: config.json "drop_feed_channel_id". 0 means off: the loop
does not start and nothing is marked announced, so setting a channel
later still posts anything pending. Byron picks the channel (or makes
a #drops channel and gives its ID).
"""

import asyncio
import json
import re
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

import aiohttp
import discord
from discord.ext import tasks

# Byron's clock: UTC-5 fixed, no daylight savings. All times shown to
# members are labelled EST.
EST = timezone(timedelta(hours=-5))

HERE = Path(__file__).resolve().parent
CONFIG_PATH = HERE / "config.json"
# FadeHost keeps /data across deploys, repo files do not. Same rule as
# the wallets file: state must live in /data on the host.
DATA_DIR = Path("/data") if Path("/data").exists() else HERE
STATE_PATH = DATA_DIR / "drop-feed-state.json"

WAX_RPC = "https://wax.greymass.com/v1/chain/get_table_rows"
AA_TEMPLATE = "https://wax.api.atomicassets.io/atomicassets/v1/templates/{collection}/{template_id}"
DROPS_JSON_URL = "https://artistbyron.ca/data/wax-drops.json"
SITE = "https://artistbyron.ca"
IPFS_GATEWAY = "https://gateway.pinata.cloud/ipfs/{cid}"
POLL_MINUTES = 5

DROP_CONTRACT = "hordedrop421"

# Collections the feed is allowed to announce. Confirmed 3 Dec 2026
# against the live drops table: only these two collections have drops
# on hordedrop421 (myhordeonwax + byronartset1, 24 rows). Any other
# collection author can create a drop on the contract, but Marrow
# must never announce it as a Horde drop. FAIL CLOSED: if this list
# is ever empty, nothing announces.
ALLOWED_COLLECTIONS = frozenset({"myhordeonwax", "byronartset1"})

# Discord embed limits: title 256 chars, description 4096 chars.
EMBED_TITLE_MAX = 256
EMBED_DESC_MAX = 4096

# IPFS CID shapes: CIDv0 (Qm + 44 base58) or CIDv1 (baf + base32).
CID_RE = re.compile(r"^(Qm[1-9A-HJ-NP-Za-km-z]{44}|baf[a-z0-9]{50,})$")
URL_RE = re.compile(r"https?://\S+")
# Only Byron's own site may be linked as a claim URL. Anything else
# falls back to the market page, so a compromised site JSON or a
# hostile template can never turn Marrow into a phishing link.
ALLOWED_CLAIM_HOST = "artistbyron.ca"

# Drops live before the feed was built never get announced. Anything
# starting after this posts as soon as the feed first sees it, even if
# that is hours before it opens, so members can set their own timers
# (so Mogging still posts if the channel is only picked after 2pm today).
SEED_CUTOFF_EPOCH = 1796229600  # 2 Dec 2026, 11:40 AM EST (16:40 UTC)


def new_session():
    """One shared session. trust_env=True so the bot honours the host's
    proxy settings when it runs behind one; harmless when it does not."""
    return aiohttp.ClientSession(trust_env=True)


def load_json(path, default):
    try:
        return json.loads(Path(path).read_text())
    except (FileNotFoundError, json.JSONDecodeError):
        return default


def save_state(state):
    STATE_PATH.parent.mkdir(parents=True, exist_ok=True)
    STATE_PATH.write_text(json.dumps(state, indent=2, sort_keys=True) + "\n")


def load_state():
    """Load the feed state, validating its shape. A corrupt state file
    fails loudly (the poll aborts, nothing posts) instead of silently
    re-posting or stalling — the file is hand-editable on the host and
    a bad edit once stamped wrong Mint numbers on chain."""
    state = load_json(STATE_PATH, None)
    if state is None:
        return None
    if not isinstance(state, dict):
        raise ValueError(f"drop feed state is not an object: {STATE_PATH}")
    for key in ("seen_drop_ids", "announced_templates", "sold_out_templates"):
        value = state.get(key)
        if not isinstance(value, list) or not all(
            isinstance(v, int) for v in value
        ):
            raise ValueError(
                f"drop feed state {key!r} is not a list of ints: {STATE_PATH}"
            )
    return state


def new_state():
    return {"seen_drop_ids": [], "announced_templates": [], "sold_out_templates": []}


# --- reading the chain ------------------------------------------------

async def fetch_table(session, table, code=DROP_CONTRACT, scope=DROP_CONTRACT):
    """Read a whole table, paginating with lower_bound/next_key. A
    single limit:100 read only ever returns the OLDEST 100 rows, so
    once the drops table passes 100 rows every new drop would be
    invisible forever. Returns all rows."""
    rows = []
    lower_bound = None
    while True:
        body = {
            "json": True,
            "code": code,
            "scope": scope,
            "table": table,
            "limit": 100,
        }
        if lower_bound is not None:
            body["lower_bound"] = lower_bound
        async with session.post(WAX_RPC, json=body, timeout=aiohttp.ClientTimeout(total=20)) as resp:
            resp.raise_for_status()
            data = await resp.json()
        rows.extend(data.get("rows", []))
        if not data.get("more"):
            break
        lower_bound = data.get("next_key")
        if lower_bound is None:
            break
    return rows


async def fetch_template(session, collection, template_id):
    url = AA_TEMPLATE.format(collection=collection, template_id=template_id)
    async with session.get(url, timeout=aiohttp.ClientTimeout(total=20)) as resp:
        if resp.status != 200:
            return None
        data = await resp.json()
    return data.get("data") or None


_drops_json_cache = {"at": 0.0, "data": {}}


async def fetch_drops_json(session):
    """template_id -> {claim_url, badge, image}. Cached 1 hour."""
    now = time.time()
    if _drops_json_cache["data"] and now - _drops_json_cache["at"] < 3600:
        return _drops_json_cache["data"]
    try:
        async with session.get(DROPS_JSON_URL, timeout=aiohttp.ClientTimeout(total=20)) as resp:
            if resp.status != 200:
                return _drops_json_cache["data"]
            data = await resp.json()
    except Exception:
        return _drops_json_cache["data"]
    out = {}
    for row in (data.get("drops") or []):
        try:
            out[int(row["template_id"])] = row
        except (KeyError, TypeError, ValueError):
            continue
    _drops_json_cache["at"] = now
    _drops_json_cache["data"] = out
    return out


# --- grouping + formatting (pure, no Discord) -------------------------

def group_drops(drops, prices):
    """Group drop rows by template_id. One group = one piece.
    Rows whose collection is not on ALLOWED_COLLECTIONS are skipped
    here, so a stranger's drop on the contract never reaches the
    feed at all. Fail closed: an empty allowlist groups nothing."""
    by_id = {}
    for row in drops:
        try:
            by_id[int(row["drop_id"])] = row
        except (KeyError, TypeError, ValueError):
            continue
    price_by_drop = {}
    for row in prices:
        try:
            price_by_drop.setdefault(int(row["drop_id"]), []).append(row)
        except (KeyError, TypeError, ValueError):
            continue
    groups = {}
    if not ALLOWED_COLLECTIONS:
        return groups
    for row in by_id.values():
        if row.get("collection_name", "") not in ALLOWED_COLLECTIONS:
            continue
        try:
            template_id = int(row["template_id"])
        except (KeyError, TypeError, ValueError):
            continue
        g = groups.setdefault(template_id, {
            "template_id": template_id,
            "collection": row.get("collection_name", ""),
            "schema": row.get("schema_name", ""),
            "drop_ids": [],
            "start_time": None,
            "max_supply": 0,
            "claimed": 0,
            "prices": [],
        })
        g["drop_ids"].append(int(row["drop_id"]))
        start = int(row.get("start_time") or 0)
        if g["start_time"] is None or start < g["start_time"]:
            g["start_time"] = start
        g["max_supply"] = max(g["max_supply"], int(row.get("max_supply") or 0))
        g["claimed"] += int(row.get("claimed") or 0)
        g["prices"].extend(price_by_drop.get(int(row["drop_id"]), []))
    return groups


def format_amount(asset_str):
    """'300.00000000 WAX' -> '300 WAX', '144.73000000 WAX' -> '144.73 WAX'."""
    try:
        amount, symbol = str(asset_str).split()
        if "." in amount:
            amount = amount.rstrip("0").rstrip(".")
        whole, _, frac = amount.partition(".")
        whole = f"{int(whole):,}"
        return f"{whole}.{frac} {symbol}" if frac else f"{whole} {symbol}"
    except (ValueError, AttributeError):
        return str(asset_str)


def price_line(group):
    seen = []
    for row in group["prices"]:
        text = format_amount(row.get("listing_price", ""))
        if text and text not in seen:
            seen.append(text)
    return " or ".join(seen)


def clean_text(text, max_len):
    """Template text is untrusted (any collection author can write it):
    strip URLs out of it so it can never carry a phishing link, drop
    control characters, and truncate to the caller's limit."""
    text = URL_RE.sub("", str(text or ""))
    text = "".join(ch for ch in text if ch == "\n" or ord(ch) >= 32)
    text = re.sub(r"[ \t]+", " ", text).strip()
    if len(text) > max_len:
        text = text[:max_len].rstrip() + "…"
    return text


def valid_cid(img):
    """True when img looks like an IPFS CID, so only a real content
    hash ever becomes the embed image. Anything else is ignored."""
    return bool(img) and bool(CID_RE.match(str(img).strip()))


def template_traits(template):
    """Name, info, medium, art CID from the AtomicAssets template data.
    All text is cleaned (URLs stripped, truncated) because template
    content is untrusted."""
    if not template:
        return {"title": "", "info": "", "medium": "", "img": ""}
    data = {}
    data.update(template.get("immutable_data") or {})
    data.update(template.get("mutable_data") or {})
    img = str(data.get("img") or "").strip()
    return {
        "title": clean_text(data.get("Title") or data.get("name") or "", 200),
        "info": clean_text(data.get("Info") or "", 4000),
        "medium": clean_text(data.get("Medium") or "", 200),
        "img": img if valid_cid(img) else "",
    }


def claim_url_for(template_id, drops_json):
    """Claim URL, allowlisted to artistbyron.ca only. A relative path
    is joined onto the site; anything else (another host, a weird
    scheme, a javascript: URL) falls back to the market page."""
    from urllib.parse import urlparse

    row = drops_json.get(template_id) or {}
    url = (row.get("claim_url") or "").strip()
    if not url:
        return SITE + "/market.html"
    if "://" in url or url.startswith("//"):
        parsed = urlparse(url)
        if parsed.scheme == "https" and parsed.netloc == ALLOWED_CLAIM_HOST:
            return url
        return SITE + "/market.html"
    # A scheme without "//" (javascript:, data:, mailto:) is not a
    # relative path either — only a plain path joins the site.
    if re.match(r"^[a-zA-Z][a-zA-Z0-9+.-]*:", url):
        return SITE + "/market.html"
    return SITE + "/" + url.lstrip("/")


def format_opens(start_time, now):
    """When a drop opens, in Byron's words, so members can set timers.

    'Opens today at 2:00 PM EST', 'Opens tomorrow at 11:00 AM EST',
    'Opens Thursday at 2:00 PM EST', or 'Live now' once it has started.
    Times are EST (UTC-5 fixed, no daylight savings)."""
    try:
        start = int(start_time)
    except (TypeError, ValueError):
        return "Live now"
    if not start or start <= now:
        return "Live now"
    start_dt = datetime.fromtimestamp(start, tz=EST)
    now_dt = datetime.fromtimestamp(now, tz=EST)
    if start_dt.date() == now_dt.date():
        day = "today"
    elif start_dt.date() == (now_dt + timedelta(days=1)).date():
        day = "tomorrow"
    else:
        day = start_dt.strftime("%A")
    hour = start_dt.hour % 12 or 12
    ampm = "AM" if start_dt.hour < 12 else "PM"
    return f"Opens {day} at {hour}:{start_dt.minute:02d} {ampm} EST"


def announcement_text(group, template, drops_json, now=None):
    """Plain-text version of the announcement (also the embed text)."""
    if now is None:
        now = int(time.time())
    traits = template_traits(template)
    title = traits["title"] or f"Template {group['template_id']}"
    max_supply = int((template or {}).get("max_supply") or group["max_supply"] or 0)
    url = claim_url_for(group["template_id"], drops_json)
    badge = str((drops_json.get(group["template_id"]) or {}).get("badge") or "")
    lines = [f"New drop: {title}",
             format_opens(group.get("start_time") or 0, now) + "."]
    if traits["info"]:
        lines.append(traits["info"])
    bits = []
    if traits["medium"]:
        bits.append(traits["medium"])
    if max_supply:
        bits.append(f"{max_supply} editions")
    if bits:
        lines.append(". ".join(bits) + ".")
    prices = price_line(group)
    if "FREE" in badge.upper():
        lines.append(
            f"Free for registered members right now."
            + (f" After that, {prices}." if prices else "")
        )
    elif prices:
        lines.append(prices + ".")
    lines.append(f"Claim it here: {url}")
    text = "\n".join(lines)
    if len(text) > EMBED_DESC_MAX:
        text = text[: EMBED_DESC_MAX - 1].rstrip() + "…"
    return text


def sold_out_text(group, template):
    traits = template_traits(template)
    title = traits["title"] or f"Template {group['template_id']}"
    max_supply = int((template or {}).get("max_supply") or group["max_supply"] or 0)
    if max_supply:
        return f"{title} is sold out. All {max_supply} claimed. Thanks, Horde."
    return f"{title} is sold out. Thanks, Horde."


def is_sold_out(template, group):
    if not template:
        return False
    max_supply = int(template.get("max_supply") or 0)
    issued = int(template.get("issued_supply") or 0)
    return bool(max_supply) and issued >= max_supply


def decide(state, groups, templates, now):
    """Pure decision step. Returns (actions, new_state).

    actions: list of ("announce", group, template) or ("sold_out", group, template).
    A group announces the first time the feed sees it, whether it has
    started or not; the announcement says when it opens, so members can
    set their own timers. A group that was already live before the feed
    was built is seeded as announced, so it never posts. Sold-out posts
    once per group.
    """
    actions = []
    announced = set(state.get("announced_templates") or [])
    sold_out = set(state.get("sold_out_templates") or [])
    seen = set(state.get("seen_drop_ids") or [])
    if not ALLOWED_COLLECTIONS:
        # Fail closed: an empty allowlist announces nothing.
        return actions, {
            "seen_drop_ids": sorted(seen),
            "announced_templates": sorted(announced),
            "sold_out_templates": sorted(sold_out),
        }
    for template_id, group in groups.items():
        seen.update(group["drop_ids"])
        if group.get("collection", "") not in ALLOWED_COLLECTIONS:
            continue
        template = templates.get(template_id)
        if template_id not in announced:
            actions.append(("announce", group, template))
            announced.add(template_id)
        if template_id in announced and template_id not in sold_out:
            if is_sold_out(template, group):
                actions.append(("sold_out", group, template))
                sold_out.add(template_id)
    new_state = {
        "seen_drop_ids": sorted(seen),
        "announced_templates": sorted(announced),
        "sold_out_templates": sorted(sold_out),
    }
    return actions, new_state


async def seed_state(session, groups):
    """First run: everything already live before the feed was built is
    treated as already announced, so the feed never posts old drops at
    startup. A group starting after the cutoff stays unannounced, so it
    posts on first sight, as an upcoming drop if it has not opened yet.
    A group already sold out is marked sold out."""
    templates = {}
    for template_id, group in groups.items():
        templates[template_id] = await fetch_template(
            session, group["collection"], template_id
        )
    state = new_state()
    for template_id, group in groups.items():
        state["seen_drop_ids"].extend(group["drop_ids"])
        if (group["start_time"] or 0) <= SEED_CUTOFF_EPOCH:
            state["announced_templates"].append(template_id)
        if is_sold_out(templates.get(template_id), group):
            state["sold_out_templates"].append(template_id)
    state["seen_drop_ids"] = sorted(set(state["seen_drop_ids"]))
    state["announced_templates"] = sorted(set(state["announced_templates"]))
    state["sold_out_templates"] = sorted(set(state["sold_out_templates"]))
    return state


# --- the Discord loop ---------------------------------------------------

class DropFeed:
    def __init__(self, client, channel_id):
        self.client = client
        self.channel_id = channel_id

    async def run_once(self):
        """One poll. Returns a list of action descriptions for the log.

        The first run seeds state and then carries on into the normal
        decide step in the same run, so a pending drop (Mogging) posts
        on the very first live run, as an upcoming drop, instead of
        waiting for the next poll."""
        state = load_state()
        async with new_session() as session:
            drops = await fetch_table(session, "drops")
            prices = await fetch_table(session, "dropprices")
            groups = group_drops(drops, prices)
            print(f"drop feed poll: {len(drops)} drop rows, "
                  f"{len(prices)} price rows, {len(groups)} pieces")
            seeded = False
            if state is None:
                state = await seed_state(session, groups)
                seeded = True
            templates = {}
            for template_id, group in groups.items():
                templates[template_id] = await fetch_template(
                    session, group["collection"], template_id
                )
            drops_json = await fetch_drops_json(session)
            actions, _ = decide(state, groups, templates, int(time.time()))
            # Post FIRST, save state only after each successful post.
            # The old code saved state before posting, so one bad post
            # (an over-long title, a bad image URL) marked every drop
            # in the poll announced-but-never-posted, and never retried.
            # Each post is wrapped: one failure cannot kill the poll.
            working = {
                "seen_drop_ids": sorted(
                    set(state.get("seen_drop_ids") or [])
                    | {d for g in groups.values() for d in g["drop_ids"]}
                ),
                "announced_templates": sorted(
                    set(state.get("announced_templates") or [])
                ),
                "sold_out_templates": sorted(
                    set(state.get("sold_out_templates") or [])
                ),
            }
            done = []
            if seeded:
                waiting = [g for g in groups.values()
                           if g["template_id"] not in state["announced_templates"]]
                done.append(f"drop feed seeded: {len(groups)} pieces seen, "
                            f"{len(state['announced_templates'])} already live (never posted), "
                            f"{len(waiting)} pending")
            for kind, group, template in actions:
                try:
                    if kind == "announce":
                        await self.post_announcement(group, template, drops_json)
                    else:
                        await self.post_sold_out(group, template)
                except Exception as e:
                    print(f"drop feed post failed for template "
                          f"{group['template_id']}: {e} (will retry next poll)")
                    continue
                if kind == "announce":
                    working["announced_templates"] = sorted(
                        set(working["announced_templates"]) | {group["template_id"]}
                    )
                    done.append(f"announced template {group['template_id']}")
                else:
                    working["sold_out_templates"] = sorted(
                        set(working["sold_out_templates"]) | {group["template_id"]}
                    )
                    done.append(f"sold out template {group['template_id']}")
                save_state(working)
            save_state(working)
            return done

    async def post_announcement(self, group, template, drops_json):
        channel = self.client.get_channel(self.channel_id)
        if channel is None:
            channel = await self.client.fetch_channel(self.channel_id)
        traits = template_traits(template)
        title = traits["title"] or f"Template {group['template_id']}"
        url = claim_url_for(group["template_id"], drops_json)
        embed_title = f"New drop: {title}"
        if len(embed_title) > EMBED_TITLE_MAX:
            embed_title = embed_title[: EMBED_TITLE_MAX - 1].rstrip() + "…"
        embed = discord.Embed(
            title=embed_title,
            description=announcement_text(group, template, drops_json, int(time.time())),
            url=url,
        )
        if traits["img"]:
            embed.set_image(url=IPFS_GATEWAY.format(cid=traits["img"]))
        await channel.send(embed=embed)

    async def post_sold_out(self, group, template):
        channel = self.client.get_channel(self.channel_id)
        if channel is None:
            channel = await self.client.fetch_channel(self.channel_id)
        await channel.send(sold_out_text(group, template))

    @tasks.loop(minutes=POLL_MINUTES)
    async def _loop(self):
        try:
            done = await self.run_once()
            for line in done:
                print(f"drop feed: {line}")
        except Exception as e:
            print(f"drop feed poll failed: {e}")

    @_loop.before_loop
    async def _wait_ready(self):
        await self.client.wait_until_ready()


def start(client):
    """Start the feed if a channel is set in config. Returns True when
    started. Channel 0 means off: nothing is marked announced, so
    setting a channel later still posts anything pending."""
    config = load_json(CONFIG_PATH, {})
    try:
        channel_id = int(config.get("drop_feed_channel_id") or 0)
    except (TypeError, ValueError):
        channel_id = 0
    if not channel_id:
        print("drop feed off: no drop_feed_channel_id in config.json")
        return False
    feed = DropFeed(client, channel_id)
    feed._loop.start()
    print(f"drop feed on: posting to channel {channel_id}")
    return True
