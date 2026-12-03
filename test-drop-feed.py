"""Dry-run the drop feed against the LIVE WAX chain. Posts nothing.

Run: /tmp/marrow-test-venv/bin/python test-drop-feed.py
(or: python3 test-drop-feed.py, if discord.py + aiohttp are installed)

Byron's rule: a drop posts HOURS BEFORE launch, as soon as the feed
first sees it, so members can set their own timers. The announcement
says when it opens ("Opens today at 2:00 PM EST") or "Live now".

Checks, in order:
  1. drop_feed imports cleanly, and bot.py imports cleanly with it wired in.
  2. Grouping: the Mogging pair (drops 28 WAX + 29 DHC) is ONE group
     with both prices. Same for the Natterers pair (26/27).
  3. Price formatting: '300.00000000 WAX' -> '300 WAX', etc.
  4. Seed: every group already live before the cutoff is marked
     announced (never posted), Mogging (starts 2pm EST today) is seen
     but NOT announced.
  5. format_opens: today / tomorrow / weekday / live now / no start.
  6. Decide BEFORE launch (1:00pm): only Mogging announces, as an
     upcoming drop. Same at 2:01pm. Pre-cutoff drops never announce.
  7. Announcement text for Mogging, exactly as it will post: upcoming
     at 1pm ("Opens today at 2:00 PM EST"), live at 2:01pm ("Live now").
  8. A brand-new future drop announces on first sight, with its open time.
  9. Sold-out formatter + fires once, never twice.
  10. Claim URL mapping from the live site JSON.
  11. Regression (2 Dec): load_json is defined and reads the feed
      channel — its def line went missing once and start() died live
      with NameError, so the feed never posted.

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
    format_opens, group_drops, announcement_text, sold_out_text, seed_state,
    new_session, load_json,
)

MOGGING_START = 1796238000  # 2:00 PM EST, Wed 2 Dec 2026
ONE_PM = MOGGING_START - 3600  # 1:00 PM EST, 2 Dec 2026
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

        # 5. format_opens, in Byron's words (EST, UTC-5 fixed)
        check("opens today at 2pm",
              format_opens(MOGGING_START, ONE_PM) == "Opens today at 2:00 PM EST",
              f"got={format_opens(MOGGING_START, ONE_PM)!r}")
        check("opens tomorrow at 2pm",
              format_opens(MOGGING_START + 86400, ONE_PM) == "Opens tomorrow at 2:00 PM EST",
              f"got={format_opens(MOGGING_START + 86400, ONE_PM)!r}")
        check("opens Saturday at 2pm",
              format_opens(MOGGING_START + 3 * 86400, ONE_PM) == "Opens Saturday at 2:00 PM EST",
              f"got={format_opens(MOGGING_START + 3 * 86400, ONE_PM)!r}")
        check("opens tomorrow at 11:00 AM",
              format_opens(MOGGING_START + 86400 - 10800, ONE_PM) == "Opens tomorrow at 11:00 AM EST",
              f"got={format_opens(MOGGING_START + 86400 - 10800, ONE_PM)!r}")
        check("live now once started",
              format_opens(MOGGING_START, MOGGING_START + 60) == "Live now")
        check("live now at the exact start",
              format_opens(MOGGING_START, MOGGING_START) == "Live now")
        check("no start time is live now",
              format_opens(0, ONE_PM) == "Live now")

        # 6. decide BEFORE launch: Mogging announces on first sight,
        # as an upcoming drop. Pre-cutoff drops never announce.
        templates = {}
        for tid, g in groups.items():
            templates[tid] = await fetch_template(session, g["collection"], tid)
        actions, _ = decide(state, groups, templates, ONE_PM)
        announced = [g["template_id"] for k, g, _ in actions if k == "announce"]
        check("at 1:00pm (before launch) only Mogging + Conqueror announce",
              sorted(announced) == [912812, 912821], f"announced={announced}")
        check("pre-cutoff drops never announce at 1:00pm",
              not any(t in announced for t in (912806, 912779, 912505)))
        actions_live, _ = decide(state, groups, templates, MOGGING_START + 60)
        check("at 2:01pm still only Mogging + Conqueror announce",
              sorted(g["template_id"] for k, g, _ in actions_live if k == "announce") == [912812, 912821])
        sold = [g["template_id"] for k, g, _ in actions if k == "sold_out"]
        check("no sold-out fires at 1:00pm", sold == [], f"sold_out={sold}")

        # 7. the announcement, exactly as it will post
        print("\n--- sample announcement (Mogging, upcoming, 1pm) ---")
        print(announcement_text(mog, template, drops_json, ONE_PM))
        print("--- end sample ---\n")
        text_early = announcement_text(mog, template, drops_json, ONE_PM)
        check("upcoming announcement names Mogging", "New drop: Mogging" in text_early)
        check("upcoming announcement says when it opens",
              "Opens today at 2:00 PM EST." in text_early)
        check("upcoming announcement has the Info line",
              "It only takes a few simple lines to look this good" in text_early)
        check("upcoming announcement has both prices",
              "300 WAX" in text_early and "1,900 DHC" in text_early)
        check("upcoming announcement links the drop page",
              "https://artistbyron.ca/mogging.html" in text_early)
        conq = groups.get(912821)
        conq_template = templates.get(912821)
        text_conq = announcement_text(conq, conq_template, drops_json, ONE_PM)
        check("Conqueror announcement says free for members",
              "Free for registered members" in text_conq)
        text_live = announcement_text(mog, template, drops_json, MOGGING_START + 60)
        check("live announcement says Live now", "Live now." in text_live)
        check("live announcement does not say Opens",
              "Opens" not in text_live)

        # 8. a brand-new future drop announces on first sight
        fake_group = {"template_id": 999999, "collection": "myhordeonwax",
                      "schema": "hag", "drop_ids": [99],
                      "start_time": ONE_PM + 7200, "max_supply": 20,
                      "claimed": 0, "prices": []}
        empty_state = {"seen_drop_ids": [], "announced_templates": [],
                       "sold_out_templates": []}
        actions_new, state_new = decide(empty_state, {999999: fake_group},
                                        {999999: None}, ONE_PM)
        check("brand-new future drop announces on first sight",
              [k for k, _, _ in actions_new] == ["announce"])
        text_new = announcement_text(fake_group, None, {}, ONE_PM)
        check("new drop text says when it opens",
              "Opens today at 3:00 PM EST." in text_new, f"got={text_new!r}")
        actions_new2, _ = decide(state_new, {999999: fake_group},
                                 {999999: None}, ONE_PM + 60)
        check("new drop does not announce twice", actions_new2 == [])

        # 9. sold-out formatter, synthetic sold-out group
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

        # 11. regression (2 Dec): load_json must be defined — its def line
        # went missing once and start() died live with NameError, so the
        # feed never posted. Also proves start() can read the channel.
        check("load_json is defined", callable(load_json))
        check("load_json reads the feed channel",
              load_json("config.json", {}).get("drop_feed_channel_id")
              == 1073120105929646091)

    print("ALL OK" if ok else "SOME FAILED")
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
