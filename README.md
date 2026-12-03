# Marrow — Horde Discord bot

Marrow is Byron's little helper zombie in The House of the Horde on Discord. Gender-neutral, they/them.

Live since 14 Nov 2026, hosted free on FadeHost, deployed from this repo. When code is pushed here, FadeHost redeploys it.

## What Marrow does

- Listens in Discord, answers only when spoken to with Hey Marrow.
- Answers Horde questions: Monday drops, Colour Me, Ko-fi, Loot Crates.
- Takes WAX names for the WANT ON THE LIST drop: "Hey Marrow my WAX is yourname.wam", saves Discord ID to WAX name in discord-wallets.json.
- Passes reward requests to Muse: "Hey Marrow give Tony a reward NFT", Byron only. Marrow logs it in rewards-log.md and replies that it passed it on.
- Marrow never sends DHC, WAX or NFT itself. No WAX key lives on the host. Muse sends rewards directly from horderewards on their own computer, then reports back.
- Drop feed: every 5 minutes Marrow reads Byron's own WAX drop contract (hordedrop421) and posts new drops plus sold-out updates to the channel in `drop_feed_channel_id`. Off while that ID is 0. State lives in `/data/drop-feed-state.json` on the host, so a restart never re-posts.

## Files

- `bot.py` — the bot, discord.py 2.7.1
- `drop_feed.py` — the drop feed (read-only WAX polling, new-drop + sold-out posts)
- `test-drop-feed.py` — dry-run the feed against the live chain, posts nothing
- `config.json` — Byron Discord ID, server ID, allowed channels, reward limits
- `discord-wallets.json` — Discord user ID to WAX account, filled in as people register. On FadeHost this file lives in /data, so a redeploy does not wipe it. The copy in this repo is only the starter.
- `prize-pool.json` — prize NFTs, currently example only
- `rewards-log.md` — reward requests, registrations, whitelist adds. On FadeHost this also lives in /data.
- `requirements.txt` — discord.py==2.7.1, aiohttp==3.14.5

## Commands

```
Hey Marrow my WAX is yourname.wam      anyone, get on the list
Hey Marrow give @user 10 DHC           Byron only, passed to Muse
Hey Marrow give @user a reward NFT     Byron only, passed to Muse
Hey Marrow register @user waxaccount   Byron only
Hey Marrow help                        Byron only
```

## Safety

No secrets in this repo. No Discord token, no WAX private key, no seed. Token is the DISCORD_BOT_TOKEN environment variable on the host. Reward limits: max 100 DHC, 5 WAX, 1 NFT per reward, 500 DHC per day, at least 30 seconds between rewards. `dry_run` stays true until Byron says go live — while it is true, reward requests are logged as dry runs and Muse must not send them.

Drop feed: only the Horde collections (`myhordeonwax`, `byronartset1`) are ever announced — any other collection's drop on the contract is skipped. State is saved only after a post succeeds, so a failed post retries next poll instead of vanishing. Claim links are allowlisted to artistbyron.ca.

Self-registration: a WAX name already claimed by another Discord ID is refused, names that do not exist on chain are refused, and every self-registration is flagged UNVERIFIED for Muse to check before whitelisting. Re-registering the same name is ignored.

`.gitignore` covers `config.json`, `discord-wallets.json`, `rewards-log.md` and all host state — those files are never pushed. `config.json` is already in the repo's history (it holds only IDs and limits, no secret); the gitignore stops future secret-bearing edits from going public.
