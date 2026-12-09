import asyncio
import logging
import random

import discord
from discord.ext import commands

from core import checks
from core.models import PermissionLevel

logger = logging.getLogger(__name__)

CONFIG_ID = "config"
DEFAULT_MESSAGES = [
    "Hello, do you need help with anything?",
    "Hi, how can we help you?",
    "Hey, what can we help you with?",
    "Hi there, how can we help?",
    "Hello, how can we help you today?",
    "Hey, is there something we can help you with?",
    "Hi, what do you need help with?",
    "Hello! What can we do for you?",
    "Hey there, need help with something?",
    "Hi, how can we assist you?",
]
MODES = ("random", "anonymous")
MAX_DELAY = 300
MAX_MESSAGE_LENGTH = 2000


def vary_case(text: str) -> str:
    """Half of the time, lowercase the first letter so replies don't all look
    identically capitalized. Leaves "I ..." / "I'm ..." and acronyms alone."""
    if random.random() < 0.5:
        return text
    if not text or not text[0].isupper():
        return text
    if text[0] == "I" and (len(text) == 1 or not text[1].isalpha()):
        return text  # the pronoun "I", "I'm", "I'll"
    if len(text) > 1 and text[1].isupper():
        return text  # acronym such as "FAQ"
    return text[0].lower() + text[1:]


class _AutoMessage:
    """Minimal stand-in for the `discord.Message` a moderator would have sent.

    `Thread.reply` / `Thread.send` read the author, content, attachments,
    stickers, embeds, id, timestamp and channel of that message, so those are
    provided here. Any other plain data attribute is read from a real message
    of the thread (its genesis message); methods are never delegated, so
    nothing can act on that real message.
    """

    def __init__(self, base, channel, author, content):
        self._base = base
        self.channel = channel
        self.guild = channel.guild
        self.author = author
        self.content = content
        self.attachments = []
        self.stickers = []
        self.embeds = []
        self.created_at = discord.utils.utcnow()
        self.id = discord.utils.time_snowflake(self.created_at)

    async def delete(self, *args, **kwargs):
        # `Thread.send` deletes the invoking command message of a real reply.
        # There is no such message here.
        return None

    async def add_reaction(self, *args, **kwargs):
        # A real reply gets a "sent" reaction on the mod's command message.
        return None

    def __getattr__(self, name):
        base = self.__dict__.get("_base")
        if base is None:
            raise AttributeError(name)
        value = getattr(base, name)
        if callable(value):
            raise AttributeError(name)
        return value


class AutoReply(commands.Cog, name="AutoReply"):
    """Automatically replies when someone opens a new Modmail thread."""

    def __init__(self, bot):
        self.bot = bot
        self.coll = bot.api.get_plugin_partition(self)

    # ------------------------------------------------------------------ #
    # Config helpers
    # ------------------------------------------------------------------ #

    async def _get_config(self) -> dict:
        doc = await self.coll.find_one({"_id": CONFIG_ID}) or {}

        messages = doc.get("messages")
        if not messages and doc.get("message"):  # older single-message config
            messages = [doc["message"]]
        role_ids = doc.get("role_ids")
        if not role_ids and doc.get("role_id"):  # older single-role config
            role_ids = [doc["role_id"]]

        return {
            "enabled": doc.get("enabled", False),
            "mode": doc.get("mode", "anonymous"),
            "messages": list(messages) if messages else list(DEFAULT_MESSAGES),
            "role_ids": list(role_ids or []),
            "delay_min": doc.get("delay_min", 3),
            "delay_max": doc.get("delay_max", 8),
            "vary_case": doc.get("vary_case", True),
        }

    async def _set(self, **fields):
        await self.coll.update_one({"_id": CONFIG_ID}, {"$set": fields}, upsert=True)

    def _pick_mod(self, guild: discord.Guild, role_ids):
        """Random non-bot member among all configured roles, or None."""
        members = {}
        for role_id in role_ids:
            role = guild.get_role(role_id)
            if role is None:
                continue
            for member in role.members:
                if not member.bot:
                    members[member.id] = member
        return random.choice(list(members.values())) if members else None

    # ------------------------------------------------------------------ #
    # Listener
    # ------------------------------------------------------------------ #

    @commands.Cog.listener()
    async def on_thread_ready(self, thread, creator, category, initial_message):
        cfg = await self._get_config()
        if not cfg["enabled"]:
            return

        recipients = list(thread.recipients)
        if not recipients:
            return

        # Skip threads opened by staff with ?contact.
        if creator is not None and creator.id not in {r.id for r in recipients}:
            return

        channel = thread.channel
        guild = channel.guild

        # Wait a few seconds so it doesn't look instantaneous.
        low, high = sorted((cfg["delay_min"], cfg["delay_max"]))
        await asyncio.sleep(random.uniform(low, high))

        # The thread may have been closed in the meantime.
        if guild.get_channel(channel.id) is None:
            return

        mod = self._pick_mod(guild, cfg["role_ids"]) if cfg["mode"] == "random" else None
        anonymous = mod is None
        author = mod or guild.me

        text = random.choice(cfg["messages"])
        if cfg["vary_case"]:
            text = vary_case(text)
        text = text.replace("{user}", recipients[0].name)
        try:
            base = await thread.get_genesis_message()
        except Exception:
            base = None
        message = _AutoMessage(base, channel, author, text)

        try:
            await thread.reply(message, anonymous=anonymous)
        except Exception:
            logger.exception("AutoReply: failed to send the automatic reply.")

    # ------------------------------------------------------------------ #
    # Commands
    # ------------------------------------------------------------------ #

    @commands.group(name="autoreply", invoke_without_command=True)
    @checks.has_permissions(PermissionLevel.ADMINISTRATOR)
    async def autoreply(self, ctx: commands.Context):
        """
        Show the current auto-reply settings.

        Subcommands: `toggle`, `messages`, `mode`, `roles`, `delay`.
        """
        cfg = await self._get_config()
        roles = [ctx.guild.get_role(rid) for rid in cfg["role_ids"]]
        roles_text = " ".join(r.mention for r in roles if r) or "not set"
        embed = discord.Embed(title="Auto-reply", color=self.bot.main_color)
        embed.add_field(name="Enabled", value="yes" if cfg["enabled"] else "no")
        embed.add_field(name="Mode", value=cfg["mode"])
        embed.add_field(name="Delay", value=f"{cfg['delay_min']:g}-{cfg['delay_max']:g}s")
        embed.add_field(name="Moderator roles", value=roles_text, inline=False)
        embed.add_field(name="Messages", value=f"{len(cfg['messages'])} (see `{ctx.prefix}autoreply messages`)")
        embed.add_field(name="Random lowercase start", value="on" if cfg["vary_case"] else "off")
        await ctx.send(embed=embed)

    @autoreply.command(name="toggle")
    @checks.has_permissions(PermissionLevel.ADMINISTRATOR)
    async def autoreply_toggle(self, ctx: commands.Context):
        """Enable or disable the auto-reply."""
        cfg = await self._get_config()
        new_state = not cfg["enabled"]
        await self._set(enabled=new_state)
        await ctx.send(f"Auto-reply is now {'enabled' if new_state else 'disabled'}.")

    @autoreply.command(name="casing")
    @checks.has_permissions(PermissionLevel.ADMINISTRATOR)
    async def autoreply_casing(self, ctx: commands.Context):
        """
        Toggle the random capitalization: when on, about half of the replies
        start with a lowercase letter.
        """
        cfg = await self._get_config()
        new_state = not cfg["vary_case"]
        await self._set(vary_case=new_state)
        await ctx.send(f"Random lowercase start is now {'on' if new_state else 'off'}.")

    @autoreply.group(name="messages", aliases=["message"], invoke_without_command=True)
    @checks.has_permissions(PermissionLevel.ADMINISTRATOR)
    async def autoreply_messages(self, ctx: commands.Context):
        """
        List the possible auto-reply messages. One is picked at random each time.

        Subcommands: `add`, `remove`, `reset`.
        """
        cfg = await self._get_config()
        lines = [f"`{i}.` {text}" for i, text in enumerate(cfg["messages"], start=1)]
        embed = discord.Embed(
            title="Auto-reply messages",
            description="\n".join(lines)[:4000],
            color=self.bot.main_color,
        )
        embed.set_footer(text="{user} in a message is replaced by the user's name.")
        await ctx.send(embed=embed)

    @autoreply_messages.command(name="add")
    @checks.has_permissions(PermissionLevel.ADMINISTRATOR)
    async def autoreply_messages_add(self, ctx: commands.Context, *, text: str):
        """
        Add a possible message. `{user}` is replaced by the user's name.

        Usage: `{prefix}autoreply messages add Hi {user}, how can we help?`
        """
        if len(text) > MAX_MESSAGE_LENGTH:
            await ctx.send(f"Messages are limited to {MAX_MESSAGE_LENGTH} characters.")
            return
        cfg = await self._get_config()
        messages = cfg["messages"] + [text]
        await self._set(messages=messages)
        await ctx.send(f"Message added ({len(messages)} total).")

    @autoreply_messages.command(name="remove")
    @checks.has_permissions(PermissionLevel.ADMINISTRATOR)
    async def autoreply_messages_remove(self, ctx: commands.Context, number: int):
        """
        Remove a message by its number in the list.

        Usage: `{prefix}autoreply messages remove 2`
        """
        cfg = await self._get_config()
        messages = cfg["messages"]
        if not 1 <= number <= len(messages):
            await ctx.send(f"Pick a number between 1 and {len(messages)}.")
            return
        removed = messages.pop(number - 1)
        await self._set(messages=messages)
        note = "" if messages else " The list is empty, so the default messages are used again."
        await ctx.send(f"Removed: {removed}{note}")

    @autoreply_messages.command(name="reset")
    @checks.has_permissions(PermissionLevel.ADMINISTRATOR)
    async def autoreply_messages_reset(self, ctx: commands.Context):
        """Go back to the default messages."""
        await self._set(messages=list(DEFAULT_MESSAGES))
        await ctx.send("Messages reset to the defaults.")

    @autoreply.command(name="mode")
    @checks.has_permissions(PermissionLevel.ADMINISTRATOR)
    async def autoreply_mode(self, ctx: commands.Context, mode: str):
        """
        `random`: sent like a normal reply from a random member of the configured roles.
        `anonymous`: sent like an anonymous reply.
        """
        mode = mode.lower()
        if mode not in MODES:
            await ctx.send(f"Mode must be one of: {', '.join(MODES)}.")
            return
        await self._set(mode=mode)
        reply = f"Mode set to `{mode}`."
        if mode == "random":
            cfg = await self._get_config()
            if not cfg["role_ids"]:
                reply += f" Set the pool with `{ctx.prefix}autoreply roles <@role> [<@role> ...]`."
        await ctx.send(reply)

    @autoreply.command(name="roles", aliases=["role"])
    @checks.has_permissions(PermissionLevel.ADMINISTRATOR)
    async def autoreply_roles(self, ctx: commands.Context, roles: commands.Greedy[discord.Role]):
        """
        Set the roles whose members can be picked in `random` mode (replaces the list).
        A random member among all of them is chosen.

        Usage: `{prefix}autoreply roles @Admin @Moderator`
        """
        if not roles:
            await ctx.send(f"Usage: `{ctx.prefix}autoreply roles <@role> [<@role> ...]`")
            return
        await self._set(role_ids=[r.id for r in roles])
        await ctx.send("Random replies will be sent as a member of: " + " ".join(r.mention for r in roles))

    @autoreply.command(name="delay")
    @checks.has_permissions(PermissionLevel.ADMINISTRATOR)
    async def autoreply_delay(self, ctx: commands.Context, minimum: float, maximum: float = None):
        """
        Set how long to wait after the thread is created, in seconds.
        The actual delay is random between the two values.

        Usage: `{prefix}autoreply delay 3 8`
        """
        maximum = minimum if maximum is None else maximum
        if not (0 <= minimum <= MAX_DELAY and 0 <= maximum <= MAX_DELAY):
            await ctx.send(f"Delays must be between 0 and {MAX_DELAY} seconds.")
            return
        low, high = sorted((minimum, maximum))
        await self._set(delay_min=low, delay_max=high)
        await ctx.send(f"Delay set to {low:g}-{high:g} seconds.")


async def setup(bot):
    await bot.add_cog(AutoReply(bot))
