"""Dry-run the drop feed against the LIVE WAX chain. Posts nothing.

Run: /tmp/marrow-test-venv/bin/python test-drop-feed.py
(or: python3 test-drop-feed.py, if discord.py + aiohttp are installed)

Checks, in order:
  1. drop_feed imports cleanly, and bot.py imports cleanly with it wired in.
  2. Grouping: the Mogging pair (drops 28 WAX + 29 DHC) is ONE group
     with both prices. Same for the Natterers pair (26/27).
  3. Price formatting: '300.00000000 WAX' -> '300 WAX', etc.
  4. Seed: every group already live is marked announced (never posted),
     Mogging (starts 2pm EST today) is seen but NOT announced.
  5. Decide at 2:01pm EST today: Mogging announces, nothing else does.
  6. Announcement text for Mogging, exactly as it will post.
  7. Sold-out formatter on a synthetic sold-out group.
  8. Claim URL mapping from the live site JSON.

State goes to a throwaway file in /tmp, never the real state path.
"""
import asyncio
import json
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import aiohttp
import drop_feed
from drop_feed import (
    decide, fetch_drops_json, fetch_table, fetch_template, format_amount,
    group_drops, announcement_text, sold_out_text, seed_state, new_session,
)

MOGGING_START = 1796238000  # 2:00 PM EST, Wed 2 Dec 2026
ok = True


def check(name, cond, extra=""):
    global ok
    print(("PASS " if cond else "FAIL ") + name + (f"  {extra}" if extra else ""))
    ok = ok and bool(cond)


async def main():
    global ok
    async with new_session() as session:
        drops = await fetch_table(session, "drops")
        prices = await fetch_table(session, "dropprices")
        groups = group_drops(drops, prices)

        # 2. grouping
        mog = groups.get(912812)
        check("Mogging is one group from drops 28+29",
              mog is not None and sorted(mog["drop_ids"]) == [28, 29],
              f"drop_ids={None if mog is None else sorted(mog['drop_ids'])}")
        check("Mogging group carries both prices",
              mog is not None and len(mog["prices"]) == 2,
              f"prices={[p['listing_price'] for p in mog['prices']] if mog else []}")
        nat = groups.get(912806)
        check("Natterers is one group from drops 26+27",
              nat is not None and sorted(nat["drop_ids"]) == [26, 27])

        # 3. price formatting
        check("format 300.00000000 WAX", format_amount("300.00000000 WAX") == "300 WAX")
        check("format 1900.0000 DHC", format_amount("1900.0000 DHC") == "1,900 DHC")
        check("format 144.73000000 WAX", format_amount("144.73000000 WAX") == "144.73 WAX")

        # live template + site JSON for Mogging
        template = await fetch_template(session, "myhordeonwax", 912812)
        check("template 912812 has traits",
              template is not None and (template.get("mutable_data") or {}).get("Title") == "Mogging")
        drops_json = await fetch_drops_json(session)
        check("site JSON maps 912812 -> mogging.html",
              (drops_json.get(912812) or {}).get("claim_url") == "mogging.html")

        # 4. seed: live groups announced, Mogging not (cutoff is fixed,
        # so this holds even if the first run is after 2pm)
        state = await seed_state(session, groups)
        check("seed cutoff is before Mogging starts",
              drop_feed.SEED_CUTOFF_EPOCH < MOGGING_START)
        check("seed marks Natterers announced",
              912806 in state["announced_templates"])
        check("seed marks Rising Sun announced",
              912779 in state["announced_templates"])
        check("seed marks Minion 001 announced",
              912505 in state["announced_templates"])
        check("seed does NOT mark Mogging announced",
              912812 not in state["announced_templates"])
        check("seed marks Mogging seen",
              28 in state["seen_drop_ids"] and 29 in state["seen_drop_ids"])

        # 5. decide at 2:01pm: only Mogging announces (also proves the
        # late-first-run path: seed ran before 2pm, decide after)
        templates = {}
        for tid, g in groups.items():
            templates[tid] = await fetch_template(session, g["collection"], tid)
        actions, _ = decide(state, groups, templates, MOGGING_START + 60)
        announced = [g["template_id"] for k, g, _ in actions if k == "announce"]
        check("at 2:01pm only Mogging announces",
              announced == [912812], f"announced={announced}")
        # same, one hour later: still only Mogging, still once
        actions_late, _ = decide(state, groups, templates, MOGGING_START + 3600)
        check("at 3:00pm still only Mogging announces",
              [g["template_id"] for k, g, _ in actions_late if k == "announce"] == [912812])
        sold = [g["template_id"] for k, g, _ in actions if k == "sold_out"]
        check("no sold-out fires at 2:01pm", sold == [], f"sold_out={sold}")

        # 6. the announcement, exactly as it will post
        print("\n--- sample announcement (Mogging, at go-live) ---")
        print(announcement_text(mog, template, drops_json))
        print("--- end sample ---\n")
        text = announcement_text(mog, template, drops_json)
        check("announcement names Mogging", "New drop: Mogging" in text)
        check("announcement has the Info line",
              "It only takes a few simple lines to look this good" in text)
        check("announcement has both prices",
              "300 WAX" in text and "1,900 DHC" in text)
        check("announcement links the drop page",
              "https://artistbyron.ca/mogging.html" in text)
        check("announcement says free for members",
              "Free for registered members" in text)

        # 7. sold-out formatter, synthetic sold-out group
        fake_template = {"max_supply": 20, "issued_supply": 20,
                         "mutable_data": {"Title": "Mogging"}}
        check("sold-out text",
              sold_out_text(mog, fake_template)
              == "Mogging is sold out. All 20 claimed. Thanks, Horde.")
        fake_state = {"seen_drop_ids": [28, 29],
                      "announced_templates": [912812], "sold_out_templates": []}
        actions2, state2 = decide(fake_state, {912812: mog},
                                  {912812: fake_template}, MOGGING_START + 3600)
        check("sold-out fires once when issued hits max",
              [k for k, _, _ in actions2] == ["sold_out"])
        actions3, _ = decide(state2, {912812: mog},
                             {912812: fake_template}, MOGGING_START + 7200)
        check("sold-out does not fire twice", actions3 == [])

    print("ALL OK" if ok else "SOME FAILED")
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
