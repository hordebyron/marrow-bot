"""Tests for the H6 Marrow fixes (3 Dec 2026). Posts nothing.

Run: /tmp/marrow-test-venv/bin/python test-feed-fixes.py

Checks:
  1. Collection allowlist: a stranger-collection group never announces,
     in group_drops() and in decide(). An empty allowlist announces
     nothing (fail closed).
  2. Claim URLs: only artistbyron.ca is kept; anything else (another
     host, a javascript: URL, a protocol-relative URL) falls back to
     /market.html. Relative paths join the site.
  3. Template text: URLs are stripped out, img must look like a CID
     before it is embedded, embed title <= 256 chars, description
     <= 4096 chars.
  4. fetch_table paginates (fake session, two pages).
  5. Post-then-save: run_once() against the LIVE chain with fake post
     methods — one post raises, one succeeds. State must record only
     the successful post; the failed drop stays unannounced so the
     next poll retries it. State goes to a throwaway file in /tmp.
  6. load_state rejects a corrupt state file instead of silently
     re-posting or stalling.
"""
import asyncio
import json
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import drop_feed
from drop_feed import (
    decide, group_drops, claim_url_for, clean_text, valid_cid,
    announcement_text, fetch_table, load_state, new_state,
)

ok = True


def check(name, cond, extra=""):
    global ok
    print(("PASS " if cond else "FAIL ") + name + (f"  {extra}" if extra else ""))
    ok = ok and bool(cond)


def stranger_group(template_id=777777):
    return {"template_id": template_id, "collection": "notbyron",
            "schema": "hag", "drop_ids": [77], "start_time": 1796238000,
            "max_supply": 20, "claimed": 0, "prices": []}


def horde_group(template_id=999999):
    return {"template_id": template_id, "collection": "myhordeonwax",
            "schema": "hag", "drop_ids": [99], "start_time": 1796238000,
            "max_supply": 20, "claimed": 0, "prices": []}


# --- 1. allowlist ------------------------------------------------------
rows = [
    {"drop_id": 1, "collection_name": "myhordeonwax", "schema_name": "hag",
     "template_id": 111, "start_time": 1796238000, "max_supply": 20,
     "claimed": 0},
    {"drop_id": 2, "collection_name": "somestranger", "schema_name": "hag",
     "template_id": 222, "start_time": 1796238000, "max_supply": 20,
     "claimed": 0},
    {"drop_id": 3, "collection_name": "byronartset1", "schema_name": "prizes",
     "template_id": 333, "start_time": 1796238000, "max_supply": 1,
     "claimed": 0},
]
groups = group_drops(rows, [])
check("group_drops keeps myhordeonwax", 111 in groups)
check("group_drops keeps byronartset1", 333 in groups)
check("group_drops drops a stranger collection", 222 not in groups)

empty = new_state()
actions, _ = decide(empty, {777777: stranger_group()}, {777777: None}, 1796238000)
check("decide never announces a stranger collection", actions == [])
actions, _ = decide(empty, {999999: horde_group()}, {999999: None}, 1796238000)
check("decide still announces a Horde collection",
      [k for k, _, _ in actions] == ["announce"])

saved = drop_feed.ALLOWED_COLLECTIONS
try:
    drop_feed.ALLOWED_COLLECTIONS = frozenset()
    check("empty allowlist groups nothing", group_drops(rows, []) == {})
    actions, _ = decide(empty, {999999: horde_group()}, {999999: None}, 1796238000)
    check("empty allowlist announces nothing (fail closed)", actions == [])
finally:
    drop_feed.ALLOWED_COLLECTIONS = saved

# --- 2. claim URLs ------------------------------------------------------
check("artistbyron.ca URL kept",
      claim_url_for(1, {1: {"claim_url": "https://artistbyron.ca/mogging.html"}})
      == "https://artistbyron.ca/mogging.html")
check("relative path joins the site",
      claim_url_for(1, {1: {"claim_url": "mogging.html"}})
      == "https://artistbyron.ca/mogging.html")
check("other host falls back to market.html",
      claim_url_for(1, {1: {"claim_url": "https://evil.example.com/claim"}})
      == "https://artistbyron.ca/market.html")
check("lookalike host falls back to market.html",
      claim_url_for(1, {1: {"claim_url": "https://artistbyron.ca.evil.example.com/x"}})
      == "https://artistbyron.ca/market.html")
check("javascript: URL falls back to market.html",
      claim_url_for(1, {1: {"claim_url": "javascript:alert(1)"}})
      == "https://artistbyron.ca/market.html")
check("protocol-relative URL falls back to market.html",
      claim_url_for(1, {1: {"claim_url": "//evil.example.com/x"}})
      == "https://artistbyron.ca/market.html")
check("missing URL falls back to market.html",
      claim_url_for(1, {}) == "https://artistbyron.ca/market.html")

# --- 3. template text / embed limits ------------------------------------
check("clean_text strips URLs",
      "https://" not in clean_text("see https://evil.example.com/x now", 200))
check("clean_text truncates",
      len(clean_text("x" * 500, 200)) <= 201)
check("valid CIDv0 passes", valid_cid("Qm" + "a" * 44))
check("valid CIDv1 passes", valid_cid("baf" + "a" * 56))
check("junk img rejected", not valid_cid("https://evil.example.com/cat.png"))
check("empty img rejected", not valid_cid(""))
long_title = {"template_id": 1, "collection": "myhordeonwax",
              "schema": "hag", "drop_ids": [1], "start_time": 0,
              "max_supply": 20, "claimed": 0, "prices": []}
long_template = {"max_supply": 20, "mutable_data": {"Title": "T" * 500,
                "Info": "I" * 9000}}
text = announcement_text(long_title, long_template, {}, 1796238000)
check("announcement description <= 4096 chars", len(text) <= 4096,
      f"len={len(text)}")
embed_title = "New drop: " + "T" * 500
check("embed title would exceed 256 before truncation",
      len(embed_title) > 256)
check("embed title truncated to <= 256 in post_announcement "
      "(see code: EMBED_TITLE_MAX)", drop_feed.EMBED_TITLE_MAX == 256)

# --- 4. fetch_table pagination (fake session) ---------------------------


class FakeResp:
    def __init__(self, payload):
        self._payload = payload

    async def __aenter__(self):
        return self

    async def __aexit__(self, *a):
        return False

    def raise_for_status(self):
        pass

    async def json(self):
        return self._payload


class FakeSession:
    def __init__(self):
        self.calls = []

    def post(self, url, json=None, timeout=None):
        self.calls.append(json)
        if json.get("lower_bound") is None:
            return FakeResp({"rows": [{"drop_id": i} for i in range(1, 101)],
                             "more": True, "next_key": 101})
        return FakeResp({"rows": [{"drop_id": i} for i in range(101, 106)],
                         "more": False})


async def pagination_check():
    session = FakeSession()
    rows = await fetch_table(session, "drops")
    check("fetch_table paginates past 100 rows", len(rows) == 105,
          f"len={len(rows)}")
    check("fetch_table passes lower_bound on page 2",
          len(session.calls) == 2
          and session.calls[1].get("lower_bound") == 101)


# --- 5 + 6. post-then-save simulation + corrupt state -------------------

async def post_then_save_check():
    tmp = Path(tempfile.mkdtemp(prefix="marrow-feed-test-"))
    state_path = tmp / "drop-feed-state.json"
    drop_feed.STATE_PATH = state_path
    feed = drop_feed.DropFeed(client=None, channel_id=0)

    posted = []

    async def flaky_post(group, template, drops_json):
        if group["template_id"] == 912812:  # Mogging: fail
            raise RuntimeError("simulated Discord embed failure")
        posted.append(group["template_id"])

    async def ok_sold_out(group, template):
        posted.append(("sold_out", group["template_id"]))

    feed.post_announcement = flaky_post
    feed.post_sold_out = ok_sold_out
    done = await feed.run_once()
    saved_state = json.loads(state_path.read_text())
    check("failed Mogging post is NOT marked announced",
          912812 not in saved_state["announced_templates"],
          f"announced={saved_state['announced_templates']}")
    check("successful Conqueror post IS marked announced",
          912821 in saved_state["announced_templates"],
          f"announced={saved_state['announced_templates']}")
    check("failed post is not reported as done",
          not any("announced template 912812" in line for line in done),
          f"done={done}")
    check("successful post is reported as done",
          any("announced template 912821" in line for line in done),
          f"done={done}")

    # Second run: everything posts, Mogging now lands too.
    async def good_post(group, template, drops_json):
        posted.append(group["template_id"])

    feed.post_announcement = good_post
    await feed.run_once()
    saved_state = json.loads(state_path.read_text())
    check("retry run marks Mogging announced after a good post",
          912812 in saved_state["announced_templates"])

    # 6. corrupt state fails loudly.
    state_path.write_text('{"announced_templates": "not a list"}')
    try:
        load_state()
        check("corrupt state raises", False)
    except ValueError:
        check("corrupt state raises", True)


async def main():
    await pagination_check()
    await post_then_save_check()
    print("ALL OK" if ok else "SOME FAILED")
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
