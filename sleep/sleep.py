import asyncio
import random
import re
from datetime import datetime, timedelta, timezone

import discord
from discord.ext import commands

from core import checks
from core.models import PermissionLevel

DEFAULT_ROLE_NAME_FALLBACK = "Muted"  # used only if no role has been configured
MODERATE_PERMISSION_LEVEL = PermissionLevel.MODERATOR  # who can mute/wake others & set the role

EMBED_COLOR = 0xFFD6FF
SLEEP_FOOTERS = [
    "Garner your strength for the battles ahead.",
    "Sweet dreams!",
    "Sleep tight.",
    "Rest well.",
    "One fish. Two fish. Blue fish. Pink fish.",
    "See you tomorrow!",
]


class MuteRoleNotConfigured(Exception):
    pass

DURATION_RE = re.compile(r"(\d+)\s*([dhms])", re.IGNORECASE)
UNIT_SECONDS = {"d": 86400, "h": 3600, "m": 60, "s": 1}


def parse_duration(text: str) -> int:
    """Parse strings like '10m', '1h30m', '2d', '45s' into seconds.

    Raises ValueError if nothing valid could be parsed.
    """
    text = text.strip().lower()
    matches = DURATION_RE.findall(text)
    if not matches:
        raise ValueError(f"Could not parse a duration from `{text}`.")
    total = 0
    for amount, unit in matches:
        total += int(amount) * UNIT_SECONDS[unit]
    if total <= 0:
        raise ValueError("Duration must be greater than zero.")
    return total


def human_readable(seconds: int) -> str:
    seconds = int(seconds)
    parts = []
    for unit, unit_seconds in (("d", 86400), ("h", 3600), ("m", 60), ("s", 1)):
        value, seconds = divmod(seconds, unit_seconds)
        if value:
            parts.append(f"{value}{unit}")
    return " ".join(parts) if parts else "0s"


def energy_level(seconds: int) -> int:
    """Flavour number for the 'Energy levels +X' footer, scaled to the
    coarsest unit in the duration (mirrors the old Carl-bot command)."""
    if seconds >= 86400:
        return 16
    if seconds >= 3600:
        return 8
    if seconds >= 60:
        return 4
    return 1


class Sleep(commands.Cog, name="Sleep"):
    """Self-mute / mod-mute commands: `sleep` and `wake`."""

    def __init__(self, bot):
        self.bot = bot
        self.coll = bot.api.get_plugin_partition(self)
        self.active_tasks: dict[int, asyncio.Task] = {}

    async def cog_load(self):
        # Resume any mutes that were still active when the bot last stopped.
        # Only pick documents that are actual mute records (they have an
        # `end_time`) — the `config:<guild>` and `sleepban:<guild>` documents
        # stored in the same collection don't, and would crash this loop.
        async for doc in self.coll.find({"end_time": {"$exists": True}}):
            self._schedule_task(doc["_id"], doc["guild_id"], doc["end_time"])

    def cog_unload(self):
        for task in self.active_tasks.values():
            task.cancel()

    # ------------------------------------------------------------------ #
    # Helpers
    # ------------------------------------------------------------------ #

    async def _can_moderate(self, ctx: commands.Context) -> bool:
        """Gate for muting/waking someone else.

        Reuses Modmail's own permission system: True if `ctx.author` meets
        `MODERATE_PERMISSION_LEVEL` (configured via `{prefix}permissions`
        in your Modmail server), same as any other mod-only command.
        """
        try:
            return await checks.has_permissions_predicate(MODERATE_PERMISSION_LEVEL)(ctx)
        except commands.CheckFailure:
            return False

    async def _get_reply_target(self, ctx: commands.Context) -> discord.Member | None:
        """If the command message is a reply, resolve the replied-to
        message's author as a guild Member — so replying counts the same
        as mentioning them."""
        ref = ctx.message.reference
        if ref is None:
            return None

        resolved = ref.resolved
        if resolved is None:
            try:
                resolved = await ctx.channel.fetch_message(ref.message_id)
            except (discord.NotFound, discord.Forbidden):
                return None
        if isinstance(resolved, discord.DeletedReferencedMessage) or resolved is None:
            return None

        author = resolved.author
        if isinstance(author, discord.Member):
            return author

        member = ctx.guild.get_member(author.id)
        if member is None:
            try:
                member = await ctx.guild.fetch_member(author.id)
            except discord.NotFound:
                return None
        return member

    async def _get_mute_role(self, guild: discord.Guild) -> discord.Role:
        """Look up the mute role to use — never creates one.

        Resolution order:
        1. The role configured via `{prefix}sleep role <@role>` for this guild.
        2. A role literally named "Muted", as a convenience fallback.
        Raises MuteRoleNotConfigured if neither is found.
        """
        config = await self.coll.find_one({"_id": f"config:{guild.id}"})
        if config and config.get("role_id"):
            role = guild.get_role(config["role_id"])
            if role is not None:
                return role

        role = discord.utils.get(guild.roles, name=DEFAULT_ROLE_NAME_FALLBACK)
        if role is not None:
            return role

        raise MuteRoleNotConfigured(
            f"No mute role is configured for this server. "
            f"A moderator can set one with `{self.bot.prefix}sleep role <@role>`."
        )

    async def _is_sleep_banned(self, guild_id: int, user_id: int) -> bool:
        doc = await self.coll.find_one({"_id": f"sleepban:{guild_id}"})
        return bool(doc and user_id in doc.get("user_ids", []))

    async def _sleep_ban(self, guild_id: int, user_id: int):
        await self.coll.update_one(
            {"_id": f"sleepban:{guild_id}"},
            {"$addToSet": {"user_ids": user_id}},
            upsert=True,
        )

    async def _sleep_unban(self, guild_id: int, user_id: int):
        await self.coll.update_one(
            {"_id": f"sleepban:{guild_id}"},
            {"$pull": {"user_ids": user_id}},
        )

    def _schedule_task(self, member_id: int, guild_id: int, end_time: datetime):
        # Motor/pymongo return naive UTC datetimes when reading back from
        # MongoDB, even though we stored an aware one — reattach UTC so the
        # subtraction below doesn't blow up on cog_load.
        if end_time.tzinfo is None:
            end_time = end_time.replace(tzinfo=timezone.utc)
        delay = (end_time - datetime.now(timezone.utc)).total_seconds()
        task = self.bot.loop.create_task(self._unmute_after(delay, guild_id, member_id))
        self.active_tasks[member_id] = task

    async def _unmute_after(self, delay: float, guild_id: int, member_id: int):
        if delay > 0:
            await asyncio.sleep(delay)
        await self._remove_mute(guild_id, member_id)

    async def _remove_mute(self, guild_id: int, member_id: int):
        guild = self.bot.get_guild(guild_id)
        if guild is not None:
            member = guild.get_member(member_id)
            try:
                role = await self._get_mute_role(guild)
            except MuteRoleNotConfigured:
                role = None
            if member is not None and role is not None and role in member.roles:
                try:
                    await member.remove_roles(role, reason="Sleep plugin: mute expired.")
                except discord.Forbidden:
                    pass

        await self.coll.delete_one({"_id": member_id})
        task = self.active_tasks.pop(member_id, None)
        if task is not None:
            task.cancel()

    # ------------------------------------------------------------------ #
    # Commands
    # ------------------------------------------------------------------ #

    DEFAULT_DURATION = "1h"

    @commands.group(name="sleep", invoke_without_command=True)
    @commands.guild_only()
    async def sleep_(self, ctx: commands.Context, *, arg: str = None):
        """
        Mute yourself, or (moderators only) mute someone else.

        Usage:
        `{prefix}sleep` - mute yourself for 1h (default)
        `{prefix}sleep <duration>` - mute yourself
        `{prefix}sleep <member>` - mute someone else for 1h (mod only)
        `{prefix}sleep <member> <duration>` - mute someone else (mod only)
        `{prefix}sleep role <@role>` - configure which role to use (mod only)
        `{prefix}sleep ban <member>` - block someone from using this command (mod only)
        `{prefix}sleep unban <member>` - allow them to use it again (mod only)

        Duration examples: `10m`, `1h`, `1h30m`, `2d`, `45s`
        """
        if await self._is_sleep_banned(ctx.guild.id, ctx.author.id):
            embed = discord.Embed(color=EMBED_COLOR, description="You seem to have insomnia.")
            await ctx.send(embed=embed)
            return

        parts = arg.split(maxsplit=1) if arg else []
        member = None
        duration_str = self.DEFAULT_DURATION

        if len(parts) == 0:
            # `{prefix}sleep` with nothing at all -> self-mute, default duration.
            pass
        elif len(parts) == 1:
            # Single token: either just a duration, or just a target with no duration.
            try:
                member = await commands.MemberConverter().convert(ctx, parts[0])
                duration_str = self.DEFAULT_DURATION
            except commands.BadArgument:
                member = None
                duration_str = parts[0]
        else:
            try:
                member = await commands.MemberConverter().convert(ctx, parts[0])
                duration_str = parts[1]
            except commands.BadArgument:
                member = None
                duration_str = arg

        if member is None:
            member = await self._get_reply_target(ctx)

        target = member or ctx.author

        if target != ctx.author and not await self._can_moderate(ctx):
            await ctx.send("Only moderators can put someone else to sleep.")
            return

        try:
            seconds = parse_duration(duration_str)
        except ValueError as exc:
            await ctx.send(str(exc))
            return

        try:
            role = await self._get_mute_role(ctx.guild)
        except MuteRoleNotConfigured as exc:
            await ctx.send(str(exc))
            return

        if role in target.roles:
            await ctx.send(f"{target.mention} is already asleep.")
            return

        await target.add_roles(role, reason=f"Sleep plugin: muted by {ctx.author}.")

        end_time = datetime.now(timezone.utc) + timedelta(seconds=seconds)
        await self.coll.update_one(
            {"_id": target.id},
            {"$set": {"guild_id": ctx.guild.id, "end_time": end_time}},
            upsert=True,
        )

        old_task = self.active_tasks.pop(target.id, None)
        if old_task is not None:
            old_task.cancel()
        self._schedule_task(target.id, ctx.guild.id, end_time)

        if target == ctx.author:
            embed = discord.Embed(
                color=EMBED_COLOR,
                description=(
                    f"Goodnight, {target.mention}!\n"
                    f"{target.mention} has been muted for {human_readable(seconds)}."
                ),
            )
            footer_choices = SLEEP_FOOTERS + [f"Energy levels +{energy_level(seconds)}."]
            embed.set_footer(text=random.choice(footer_choices))
        else:
            embed = discord.Embed(
                color=EMBED_COLOR,
                description=(
                    f"Goodnight, {target.mention}!\n"
                    f"{target.mention} has been muted for {human_readable(seconds)} "
                    f"by {ctx.author.mention}."
                ),
            )
        await ctx.send(embed=embed)

    @sleep_.command(name="role")
    @commands.guild_only()
    @checks.has_permissions(MODERATE_PERMISSION_LEVEL)
    async def sleep_role(self, ctx: commands.Context, role: discord.Role):
        """
        Set which existing role `sleep`/`wake` should use on this server.

        Usage: `{prefix}sleep role <@role or role name>`

        This does NOT touch the role's permissions — make sure it already
        denies sending messages / speaking wherever it should.
        """
        await self.coll.update_one(
            {"_id": f"config:{ctx.guild.id}"},
            {"$set": {"role_id": role.id}},
            upsert=True,
        )
        await ctx.send(
            f"Mute role set to {role.mention}. "
            f"Make sure it already has the right permission overwrites on your channels."
        )

    @sleep_.command(name="ban")
    @commands.guild_only()
    @checks.has_permissions(MODERATE_PERMISSION_LEVEL)
    async def sleep_ban(self, ctx: commands.Context, member: discord.Member):
        """
        Prevent someone from using `{prefix}sleep` at all on this server. Moderators only.

        Usage: `{prefix}sleep ban <member>`
        """
        await self._sleep_ban(ctx.guild.id, member.id)
        await ctx.send(f"{member.mention} can no longer use `{ctx.prefix}sleep`.")

    @sleep_.command(name="unban")
    @commands.guild_only()
    @checks.has_permissions(MODERATE_PERMISSION_LEVEL)
    async def sleep_unban(self, ctx: commands.Context, member: discord.Member):
        """
        Allow someone to use `{prefix}sleep` again. Moderators only.

        Usage: `{prefix}sleep unban <member>`
        """
        await self._sleep_unban(ctx.guild.id, member.id)
        await ctx.send(f"{member.mention} can use `{ctx.prefix}sleep` again.")

    @commands.command(name="wake")
    @commands.guild_only()
    @checks.has_permissions(MODERATE_PERMISSION_LEVEL)
    async def wake_(self, ctx: commands.Context, member: discord.Member = None):
        """
        Wake someone up early, removing their mute role. Moderators only.

        Usage: `{prefix}wake <member>`
        """
        if member is None:
            member = await self._get_reply_target(ctx)

        if member is None:
            embed = discord.Embed(
                color=EMBED_COLOR,
                description=(
                    "You wake yourself up and remember that you have to\n"
                    "*Mention the target or provide their ID*"
                ),
            )
            await ctx.send(embed=embed)
            return

        try:
            role = await self._get_mute_role(ctx.guild)
        except MuteRoleNotConfigured as exc:
            await ctx.send(str(exc))
            return

        if role not in member.roles:
            await ctx.send(f"{member.mention} isn't asleep.")
            return

        await self._remove_mute(ctx.guild.id, member.id)
        embed = discord.Embed(
            color=EMBED_COLOR,
            description=f"Goodmorning, {member.mention}!\nMuterole removed from {member.mention}.",
        )
        await ctx.send(embed=embed)


async def setup(bot):
    await bot.add_cog(Sleep(bot))
