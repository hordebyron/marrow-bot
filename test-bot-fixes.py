"""Tests for the H6 bot.py fixes (3 Dec 2026). No Discord connection.

Run: /tmp/marrow-test-venv/bin/python test-bot-fixes.py

Stubs discord like test-match.py and drives Marrow.on_message with
fake messages. All state goes to a throwaway dir in /tmp, never the
real wallets/log files.

Checks:
  1. Reward target @everyone / @here is refused (no ping ever goes out).
  2. Self-register: a WAX name already claimed by another Discord ID
     is refused; re-registering the same name is silently ignored
     (no rewrite, no reply, no log); a fresh name is saved and flagged
     UNVERIFIED in the pending file for Muse to check.
  3. Self-register cooldown: a second, different name from the same
     user within 5 minutes is dropped silently.
  4. Puzzle: after a win, only the winner's "yes" starts the next
     puzzle; anyone else's "yes" is ignored.
  5. Reward limits: a second live reward within min_seconds_between_
     rewards is refused; DHC past the daily cap is refused. (Dry-run
     mode is on in the repo config, so these run with dry_run off in
     a patched copy of the module state.)
  6. Empty allowed-channel list answers nowhere (fail closed).
"""
import asyncio
import importlib.util
import json
import sys
import tempfile
import types
from pathlib import Path

HERE = Path(__file__).resolve().parent

# --- stub discord (same shape as test-match.py) ------------------------
discord = types.ModuleType("discord")


class _Client:
    def __init__(self, *a, **k):
        self.user = None

    def get_channel(self, channel_id):
        return None

    async def fetch_channel(self, channel_id):
        raise RuntimeError("no live discord in tests")


class _Message:
    pass


class _Intents:
    def __init__(self):
        self.message_content = True

    @staticmethod
    def default():
        return _Intents()


class _Embed:
    def __init__(self, title=None, description=None, url=None):
        self.title = title
        self.description = description
        self.url = url

    def set_image(self, url=None):
        self.image = url


discord.Client = _Client
discord.Message = _Message
discord.Intents = _Intents
discord.Embed = _Embed
sys.modules["discord"] = discord

ext = types.ModuleType("discord.ext")
tasks = types.ModuleType("discord.ext.tasks")


def _loop(*a, **k):
    def deco(fn):
        fn.before_loop = lambda *x, **y: (lambda f: f)(lambda: None)
        fn.start = lambda *x, **y: None
        fn.is_running = lambda: False
        return fn

    return deco


tasks.loop = _loop
ext.tasks = tasks
sys.modules["discord.ext"] = ext
sys.modules["discord.ext.tasks"] = tasks

spec = importlib.util.spec_from_file_location("bot", str(HERE / "bot.py"))
bot = importlib.util.module_from_spec(spec)
spec.loader.exec_module(bot)

ok = True


def check(name, cond, extra=""):
    global ok
    print(("PASS " if cond else "FAIL ") + name + (f"  {extra}" if extra else ""))
    ok = ok and bool(cond)


# --- throwaway state dir -------------------------------------------------
tmp = Path(tempfile.mkdtemp(prefix="marrow-bot-test-"))
bot.DATA_DIR = tmp
bot.WALLETS_PATH = tmp / "discord-wallets.json"
bot.LOG_PATH = tmp / "rewards-log.md"
bot.PENDING_PATH = tmp / "discord-wallets-pending.json"
bot.REWARD_STATE_PATH = tmp / "rewards-state.json"
bot.USED_PATH = tmp / "puzzle-used.json"
bot.LAST_ACTIVITY_PATH = tmp / "last-activity.json"
bot.ALLOWED_CHANNEL_IDS = {872566495291514923}
CHANNEL = 872566495291514923
BYRON = bot.BYRON_DISCORD_ID
assert BYRON, "byron_discord_id missing from config.json"


class FakeAuthor:
    def __init__(self, user_id, name="user"):
        self.id = user_id
        self.bot = False
        self.name = name
        self.mention = f"<@{user_id}>"

    def __str__(self):
        return self.name


class FakeChannel:
    def __init__(self):
        self.id = CHANNEL
        self.name = "general"


class FakeMessage:
    def __init__(self, author_id, content):
        self.author = FakeAuthor(author_id)
        self.channel = FakeChannel()
        self.content = content
        self.replies = []
        self.mentions = []

    async def reply(self, text):
        self.replies.append(text)
        return None


async def send(client, author_id, content):
    msg = FakeMessage(author_id, content)
    await client.on_message(msg)
    return msg


async def main():
    global ok
    client = bot.Marrow(bot.discord.Intents.default())

    # WAX existence check: pretend every plausible name exists, except
    # one that definitely does not, so the check itself is exercised.
    async def fake_exists(name):
        return False if name == "nosuchwax" else True

    bot.wax_account_exists = fake_exists

    # --- 1. @everyone / @here reward target ----------------------------
    m = await send(client, BYRON, "Hey Marrow give everyone 10 DHC")
    check("@everyone reward refused",
          m.replies and "cannot send a reward to everyone" in m.replies[0].lower(),
          f"replies={m.replies}")
    check("@everyone never appears in a reply",
          not any("@everyone" in r for r in m.replies))
    bot._cooldowns.clear()
    m = await send(client, BYRON, "Hey Marrow give here 10 DHC")
    check("@here reward refused",
          m.replies and "cannot send a reward to everyone" in m.replies[0].lower())
    bot._cooldowns.clear()

    # --- 2 + 3. self-register ------------------------------------------
    m = await send(client, 111, "Hey Marrow my WAX is hordesmuse42")
    check("fresh self-register saved",
          bot.wallets().get("111") == "hordesmuse42")
    check("fresh self-register flagged UNVERIFIED",
          bot.pending_registrations().get("111", {}).get("wax") == "hordesmuse42")
    check("fresh self-register reply mentions verification",
          m.replies and "verif" in m.replies[0].lower())
    log_before = (bot.LOG_PATH.read_text() if bot.LOG_PATH.exists() else "")
    m = await send(client, 111, "Hey Marrow my WAX is hordesmuse42")
    check("same-name re-register ignored silently",
          m.replies == [] and bot.LOG_PATH.read_text() == log_before)
    m = await send(client, 222, "Hey Marrow my WAX is hordesmuse42")
    check("duplicate WAX name refused for another user",
          m.replies and "already registered" in m.replies[0].lower())
    check("duplicate did not overwrite the mapping",
          bot.wallets().get("222") is None
          and bot.wallets().get("111") == "hordesmuse42")
    m = await send(client, 333, "Hey Marrow my WAX is nosuchwax")
    check("nonexistent WAX name refused",
          m.replies and "not a wax account" in m.replies[0].lower())
    # Stricter cooldown: same user, different name, inside 5 minutes.
    bot._cooldowns.clear()
    m = await send(client, 444, "Hey Marrow my WAX is byronjrempel")
    check("first name from user 444 saved",
          bot.wallets().get("444") == "byronjrempel")
    m = await send(client, 444, "Hey Marrow my WAX is hordesmuse42")
    check("second name inside cooldown dropped silently",
          m.replies == [] and bot.wallets().get("444") == "byronjrempel")
    bot._cooldowns.clear()

    # --- 4. puzzle: only the winner starts the next one ---------------
    puzzle = bot.PUZZLES[0]
    answer = sorted(puzzle["answers"])[0]
    bot._active_puzzles[CHANNEL] = puzzle
    bot._pending_another.clear()
    m = await send(client, 555, f"I think it is {answer}")
    check("correct answer wins",
          CHANNEL not in bot._active_puzzles
          and CHANNEL in bot._pending_another)
    pending = bot._pending_another[CHANNEL]
    check("pending winner recorded", pending["winner"] == 555)
    m = await send(client, 666, "yes")
    check("non-winner 'yes' ignored (no new puzzle)",
          CHANNEL not in bot._active_puzzles
          and CHANNEL in bot._pending_another)
    m = await send(client, 555, "yes")
    check("winner 'yes' starts the next puzzle",
          CHANNEL in bot._active_puzzles
          and CHANNEL not in bot._pending_another)
    bot._active_puzzles.clear()
    bot._pending_another.clear()
    bot._cooldowns.clear()

    # --- 5. reward limits (live mode: dry_run off for this section) ----
    bot.DRY_RUN = False
    bot._save_reward_state({"date": "2099-01-01", "dhc_today": 0.0,
                            "last_reward_at": 0.0})
    m = await send(client, BYRON, "Hey Marrow give <@777> 10 DHC")
    check("first live reward passes",
          m.replies and "Passed to Muse" in m.replies[0])
    bot._cooldowns.clear()
    m = await send(client, BYRON, "Hey Marrow give <@777> 10 DHC")
    check("second reward inside min gap refused",
          m.replies and "too soon" in m.replies[0].lower())
    # Fast-forward past the gap, then fill the daily cap.
    state = bot._load_reward_state()
    state["last_reward_at"] = 0.0
    state["dhc_today"] = 495.0
    bot._save_reward_state(state)
    bot._cooldowns.clear()
    m = await send(client, BYRON, "Hey Marrow give <@777> 10 DHC")
    check("reward past the daily DHC cap refused",
          m.replies and "dhc cap" in m.replies[0].lower())
    state = bot._load_reward_state()
    state["last_reward_at"] = 0.0
    state["dhc_today"] = 490.0
    bot._save_reward_state(state)
    bot._cooldowns.clear()
    m = await send(client, BYRON, "Hey Marrow give <@777> 10 DHC")
    check("reward inside the daily cap passes",
          m.replies and "Passed to Muse" in m.replies[0])
    check("daily cap state counted the DHC",
          abs(bot._load_reward_state()["dhc_today"] - 500.0) < 0.001)
    bot.DRY_RUN = True
    bot._cooldowns.clear()
    m = await send(client, BYRON, "Hey Marrow give <@777> 10 DHC")
    check("dry-run reward is tagged dry run",
          m.replies and "dry run" in m.replies[0].lower())

    # --- 6. empty allowed-channel list answers nowhere -----------------
    bot.ALLOWED_CHANNEL_IDS = set()
    m = await send(client, 111, "Hey Marrow my WAX is byronjrempel")
    check("empty channel list answers nowhere (fail closed)",
          m.replies == [])
    bot.ALLOWED_CHANNEL_IDS = {CHANNEL}

    print("ALL OK" if ok else "SOME FAILED")
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
