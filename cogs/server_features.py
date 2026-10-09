"""Server-scoped sticky messages and per-member booster roles."""

import asyncio
import logging
import re

import discord
from discord import app_commands
from discord.ext import commands

from core import database
from core.checks import has_mod_permission
from core.components import SimpleLayout, notice

logger = logging.getLogger(__name__)
_HEX_RE = re.compile(r"^#?[0-9a-fA-F]{6}$")


class ServerFeaturesCog(commands.Cog, name="ServerFeaturesCog"):
    def __init__(self, bot: commands.Bot):
        self.bot = bot
        self._sticky_cache = {}
        self._sticky_refresh_tasks = {}
        self._sticky_routes_cache = {}
        self._sticky_routes_locks = {}

    async def _get_sticky_channel_routes(self, guild_id):
        loop = asyncio.get_running_loop()
        cached = self._sticky_routes_cache.get(guild_id)
        if cached and cached[0] > loop.time():
            return cached[1], cached[2]

        lock = self._sticky_routes_locks.setdefault(guild_id, asyncio.Lock())
        async with lock:
            cached = self._sticky_routes_cache.get(guild_id)
            if cached and cached[0] > loop.time():
                return cached[1], cached[2]
            try:
                default_channel_id, configured_channels = (
                    await database.async_get_sticky_channel_settings(guild_id)
                )
                configured_channels = dict(configured_channels or {})
                self._sticky_routes_cache[guild_id] = (
                    loop.time() + 30, default_channel_id, configured_channels
                )
                return default_channel_id, configured_channels
            except Exception:
                logger.warning(
                    "Sticky channel settings lookup failed for guild %s",
                    guild_id, exc_info=True,
                )
                # Keep stale routing briefly during a DB hiccup, and avoid
                # retrying a failed lookup for every incoming chat message.
                if cached:
                    default_channel_id, configured_channels = cached[1], cached[2]
                else:
                    default_channel_id, configured_channels = None, {}
                self._sticky_routes_cache[guild_id] = (
                    loop.time() + 10, default_channel_id, configured_channels
                )
                return default_channel_id, configured_channels

    async def _refresh_sticky_channel_routes(self, guild_id):
        default_channel_id, configured_channels = (
            await database.async_get_sticky_channel_settings(guild_id)
        )
        self._sticky_routes_cache[guild_id] = (
            asyncio.get_running_loop().time() + 30,
            default_channel_id,
            dict(configured_channels or {}),
        )

    async def _get_sticky(self, guild_id, channel_id, slot):
        key = (guild_id, channel_id, slot)
        if key not in self._sticky_cache:
            self._sticky_cache[key] = await database.async_get_sticky_slot(
                guild_id, channel_id, slot
            )
        return self._sticky_cache[key]

    async def _delete_sticky_message(self, channel, sticky):
        message_id = sticky.get("message_id") if sticky else None
        if not message_id:
            return
        try:
            message = await channel.fetch_message(int(message_id))
            await message.delete()
        except (discord.NotFound, discord.Forbidden, discord.HTTPException):
            logger.debug("Could not remove previous sticky message", exc_info=True)

    async def _post_sticky(self, channel, slot, sticky):
        sent = await channel.send(
            view=SimpleLayout(sticky["content"]),
            allowed_mentions=discord.AllowedMentions.none(),
        )
        await database.async_set_sticky_slot(
            channel.guild.id, channel.id, slot, sticky["content"], sent.id
        )
        self._sticky_cache[(channel.guild.id, channel.id, slot)] = {
            "guild_id": channel.guild.id,
            "channel_id": channel.id,
            "slot": slot,
            "content": sticky["content"],
            "message_id": sent.id,
            "enabled": True,
        }

    @commands.hybrid_command(
        name="stickmessage",
        aliases=["sm"],
        description="Manage one of five sticky messages; use channel #channel or off for a slot.",
    )
    @has_mod_permission()
    @app_commands.describe(message="Use: <text>, 1 <text> through 5 <text>, channel #channel, or off")
    async def stickmessage(self, ctx: commands.Context, *, message: str):
        if not ctx.guild:
            await ctx.send(view=notice("This command can only be used in a server."), ephemeral=True)
            return
        text = message.strip()
        if text.casefold() == "list":
            lines = ["STICKY MESSAGES"]
            default_channel_id = await database.async_get_sticky_channel(ctx.guild.id)
            for slot in range(1, 6):
                channel_id = await database.async_get_sticky_slot_channel(ctx.guild.id, slot) or default_channel_id
                channel = ctx.guild.get_channel(channel_id) if channel_id else None
                sticky = await self._get_sticky(ctx.guild.id, channel.id, slot) if channel else None
                if sticky:
                    lines.append(f"Slot {slot}: {channel.mention} · {sticky['content'][:80]}")
            await ctx.send(view=SimpleLayout("\n".join(lines)), ephemeral=bool(ctx.interaction))
            return
        if text.casefold().startswith("delete"):
            parts = text.split()
            if len(parts) != 2 or not parts[1].isdigit() or not 1 <= int(parts[1]) <= 5:
                await ctx.send(view=notice("Use sm delete 1 through sm delete 5."), ephemeral=True)
                return
            slot = int(parts[1])
            target_id = await database.async_get_sticky_slot_channel(ctx.guild.id, slot)
            target_id = target_id or await database.async_get_sticky_channel(ctx.guild.id)
            target = ctx.guild.get_channel(target_id) if target_id else ctx.channel
            sticky = await self._get_sticky(ctx.guild.id, target.id, slot)
            if sticky:
                await self._delete_sticky_message(target, sticky)
                await database.async_clear_sticky_slot(ctx.guild.id, target.id, slot)
            self._sticky_cache.pop((ctx.guild.id, target.id, slot), None)
            await ctx.send(view=notice(f"Sticky message {slot} deleted."), ephemeral=True)
            return

        if not text:
            await ctx.send(view=notice("Use sm <message>, sm 2 <message>, sm channel #channel, or sm off."), ephemeral=True)
            return

        if text.casefold().startswith("channel "):
            channel_parts = text.split(None, 2)
            channel_slot = None
            if len(channel_parts) == 3 and channel_parts[1].isdigit():
                channel_slot = int(channel_parts[1])
                value = channel_parts[2].strip()
                if not 1 <= channel_slot <= 5:
                    await ctx.send(view=notice("Sticky slots must be numbered 1 through 5."), ephemeral=True)
                    return
            else:
                value = text.split(None, 1)[1].strip()
            match = re.fullmatch(r"<#(\d+)>", value)
            channel = ctx.guild.get_channel(int(match.group(1))) if match else None
            if channel is None:
                channel = discord.utils.find(
                    lambda item: item.name.casefold() == value.lstrip("#").casefold(),
                    ctx.guild.text_channels,
                )
            if not isinstance(channel, discord.TextChannel):
                await ctx.send(view=notice("Choose a text channel mention, such as sm channel 1 #music."), ephemeral=True)
                return
            if channel_slot is None:
                await database.async_set_sticky_channel(ctx.guild.id, channel.id)
                await self._refresh_sticky_channel_routes(ctx.guild.id)
                await ctx.send(view=notice(f"Sticky messages will now target {channel.mention} by default."), ephemeral=True)
            else:
                await database.async_set_sticky_slot_channel(ctx.guild.id, channel_slot, channel.id)
                await self._refresh_sticky_channel_routes(ctx.guild.id)
                await ctx.send(view=notice(f"Sticky message {channel_slot} will now target {channel.mention}."), ephemeral=True)
            return

        slot = 1
        parts = text.split(None, 1)
        if parts[0].isdigit() and 1 <= int(parts[0]) <= 5:
            slot = int(parts[0])
            text = parts[1].strip() if len(parts) > 1 else ""
        target_id = await database.async_get_sticky_slot_channel(ctx.guild.id, slot)
        if target_id is None:
            target_id = await database.async_get_sticky_channel(ctx.guild.id)
        target = ctx.guild.get_channel(target_id) if target_id else ctx.channel
        if not isinstance(target, discord.TextChannel):
            await ctx.send(view=notice("The configured sticky channel is unavailable."), ephemeral=True)
            return

        if text.casefold() == "off":
            sticky = await self._get_sticky(ctx.guild.id, target.id, slot)
            if sticky:
                await self._delete_sticky_message(target, sticky)
                await database.async_clear_sticky_slot(ctx.guild.id, target.id, slot)
            self._sticky_cache.pop((ctx.guild.id, target.id, slot), None)
            await ctx.send(view=notice(f"Sticky message {slot} disabled in {target.mention}."), ephemeral=True)
            return
        if len(text) > 4000:
            await ctx.send(view=notice("Sticky messages are limited to 4000 characters."), ephemeral=True)
            return

        previous = await self._get_sticky(ctx.guild.id, target.id, slot)
        if previous:
            await self._delete_sticky_message(target, previous)
        await self._post_sticky(target, slot, {"content": text})
        await ctx.send(view=notice(f"Sticky message {slot} set in {target.mention}."), ephemeral=True)

    async def _refresh_sticky_channel(self, guild, channel):
        default_channel_id, configured_channels = (
            await self._get_sticky_channel_routes(guild.id)
        )
        slots = [
            slot for slot in range(1, 6)
            if (configured_channels.get(slot) or default_channel_id) == channel.id
        ]
        for slot in slots:
            sticky = await self._get_sticky(guild.id, channel.id, slot)
            if not sticky:
                continue
            try:
                await self._delete_sticky_message(channel, sticky)
                await self._post_sticky(channel, slot, sticky)
            except (discord.Forbidden, discord.HTTPException):
                logger.warning(
                    "Sticky repost failed in guild=%s channel=%s slot=%s",
                    guild.id, channel.id, slot,
                )

    def _schedule_sticky_refresh(self, message):
        key = (message.guild.id, message.channel.id)
        task = self._sticky_refresh_tasks.get(key)
        if task and not task.done():
            return
        task = asyncio.create_task(self._refresh_sticky_channel(message.guild, message.channel))
        self._sticky_refresh_tasks[key] = task

        def clear_finished(done):
            if self._sticky_refresh_tasks.get(key) is done:
                self._sticky_refresh_tasks.pop(key, None)
            if not done.cancelled() and done.exception():
                logger.warning("Sticky refresh failed for guild=%s channel=%s", *key, exc_info=done.exception())

        task.add_done_callback(clear_finished)

    @commands.Cog.listener()
    async def on_message(self, message: discord.Message):
        if message.author.bot or not message.guild:
            return
        self._schedule_sticky_refresh(message)

    def cog_unload(self):
        for task in self._sticky_refresh_tasks.values():
            task.cancel()
        self._sticky_refresh_tasks.clear()

    @staticmethod
    def _role(guild: discord.Guild, role_id):
        return guild.get_role(int(role_id)) if role_id else None

    @staticmethod
    def _tier_anchor(config, count):
        return config.get("two_anchor_role_id") if count >= 2 else config.get("one_anchor_role_id")

    async def _move_above(self, role: discord.Role, anchor: discord.Role | None):
        me = role.guild.me
        if not me or role >= me.top_role:
            return False, f"I cannot manage {role.mention}; it is at or above my highest role."
        if anchor and anchor >= me.top_role:
            return False, f"I cannot use {anchor.mention}; it is at or above my highest role."
        if anchor and role.id == anchor.id:
            return False, "A booster role cannot be positioned above itself."
        if anchor:
            await role.edit(position=min(anchor.position + 1, me.top_role.position - 1))
        return True, None

    async def _apply_member_role(self, member: discord.Member, count: int, config=None):
        config = config or await database.async_get_booster_role_config(member.guild.id)
        if not config:
            return
        assignment = await database.async_get_booster_role_assignment(
            member.guild.id, member.id
        )
        role = self._role(member.guild, assignment.get("role_id") if assignment else None)
        if not role:
            return
        if count < 1:
            if role in member.roles:
                await member.remove_roles(role, reason="Booster role removed")
            return
        anchor = self._role(member.guild, self._tier_anchor(config, count))
        ok, error = await self._move_above(role, anchor)
        if not ok:
            logger.warning("Could not position booster role for %s: %s", member.id, error)
            return
        if role not in member.roles:
            await member.add_roles(role, reason=f"Booster role tier {2 if count >= 2 else 1}")

    async def _sync_member(self, member: discord.Member, config):
        if not member.premium_since:
            await self._apply_member_role(member, 0, config)
            return
        count = await database.async_get_booster_count(member.guild.id, member.id)
        if count < 1:
            count = 1
            await database.async_set_booster_count(member.guild.id, member.id, count)
        await self._apply_member_role(member, count, config)

    @commands.hybrid_group(
        name="boosterrole",
        aliases=["br"],
        description="Configure per-member booster roles and their hierarchy anchors.",
        invoke_without_command=True,
    )
    async def boosterrole(self, ctx: commands.Context):
        if not ctx.guild:
            await ctx.send(view=notice("This command can only be used in a server."), ephemeral=True)
            return
        config = await database.async_get_booster_role_config(ctx.guild.id)
        assignments = await database.async_get_booster_role_assignments(ctx.guild.id)
        if not config or not config.get("one_anchor_role_id"):
            await ctx.send(view=notice("Run br setup @one-boost-base @two-boost-base first."), ephemeral=True)
            return
        one = self._role(ctx.guild, config.get("one_anchor_role_id"))
        two = self._role(ctx.guild, config.get("two_anchor_role_id"))
        await ctx.send(view=SimpleLayout(
            f"## BOOSTER ROLES\n"
            f"1 boost roles go above {one.mention if one else 'missing role'}\n"
            f"2+ boost roles go above {two.mention if two else 'missing role'}\n"
            f"Assigned personal roles: {len(assignments)}"
        ), ephemeral=bool(ctx.interaction))

    @boosterrole.command(name="setup", description="Set the anchors for one-boost and two-plus-boost roles.")
    @has_mod_permission()
    @app_commands.describe(
        one_base="Every assigned role for a member with 1 boost is moved above this role",
        two_base="Every assigned role for a member with 2 or more boosts is moved above this role",
    )
    async def boosterrole_setup(
        self, ctx: commands.Context, one_base: discord.Role, two_base: discord.Role
    ):
        if not ctx.guild:
            return
        if one_base.id == two_base.id:
            await ctx.send(view=notice("Use two different anchor roles."), ephemeral=True)
            return
        me = ctx.guild.me
        if not me or one_base >= me.top_role or two_base >= me.top_role:
            await ctx.send(view=notice("Both anchor roles must be below my highest role."), ephemeral=True)
            return
        old = await database.async_get_booster_role_config(ctx.guild.id) or {}
        await database.async_set_booster_role_config(
            ctx.guild.id,
            old.get("one_role_id"),
            old.get("two_role_id"),
            one_base.id,
            two_base.id,
            old.get("one_color"),
            old.get("two_color"),
            old.get("one_icon"),
            old.get("two_icon"),
        )
        await ctx.send(view=notice(
            f"Configured 1-boost roles above {one_base.mention} and 2+ boost roles above {two_base.mention}."
        ), ephemeral=True)

    @boosterrole.command(name="create", description="Create and link your personal booster role.")
    @app_commands.describe(name="Optional custom role name")
    async def boosterrole_create(self, ctx: commands.Context, *, name: str = None):
        if not ctx.guild or not isinstance(ctx.author, discord.Member):
            return
        member = ctx.author
        existing = await database.async_get_booster_role_assignment(ctx.guild.id, member.id)
        if existing and self._role(ctx.guild, existing.get("role_id")):
            await ctx.send(view=notice("You already have a linked booster role."), ephemeral=True)
            return
        role_name = (name or f"{member.display_name} Booster").strip()
        role = await ctx.guild.create_role(
            name=(role_name or f"{member.display_name} Booster")[:100],
            reason=f"Personal booster role for {member}",
        )
        await database.async_set_booster_role_assignment(ctx.guild.id, member.id, role.id)
        config = await database.async_get_booster_role_config(ctx.guild.id)
        if member.premium_since and config:
            await self._sync_member(member, config)
        await ctx.send(view=notice(f"Created and linked {role.mention} for you."), ephemeral=True)

    @boosterrole.command(name="list", description="List linked personal booster roles.")
    @has_mod_permission()
    async def boosterrole_list(self, ctx: commands.Context):
        assignments = await database.async_get_booster_role_assignments(ctx.guild.id)
        lines = ["BOOSTER ROLE ASSIGNMENTS"]
        for assignment in assignments:
            member = ctx.guild.get_member(int(assignment["user_id"]))
            role = self._role(ctx.guild, assignment.get("role_id"))
            if member and role:
                lines.append(f"- {member.display_name}: {role.mention}")
        await ctx.send(view=SimpleLayout("\n".join(lines)), ephemeral=bool(ctx.interaction))

    @boosterrole.command(name="delete", aliases=["remove", "del"], description="Delete and unlink a member's personal booster role.")
    @has_mod_permission()
    async def boosterrole_delete(self, ctx: commands.Context, member: discord.Member):
        assignment = await database.async_get_booster_role_assignment(ctx.guild.id, member.id)
        role = self._role(ctx.guild, assignment.get("role_id") if assignment else None)
        if role and role in member.roles:
            await member.remove_roles(role, reason="Personal booster role deleted")
        if role:
            try:
                await role.delete(reason="Personal booster role deleted")
            except discord.HTTPException:
                logger.exception("Could not delete personal booster role")
        await database.async_delete_booster_role_assignment(ctx.guild.id, member.id)
        await ctx.send(view=notice(f"Deleted {member.mention}'s linked booster role."), ephemeral=True)

    @boosterrole.command(name="include", description="Link a member's existing personal role to their booster status.")
    @has_mod_permission()
    @app_commands.describe(role="The member's personal booster role", member="The member who owns this role")
    async def boosterrole_include(self, ctx: commands.Context, role: discord.Role, member: discord.Member):
        if not ctx.guild:
            return
        if role.is_default() or role.managed:
            await ctx.send(view=notice("Choose a normal server role, not @everyone or an integration role."), ephemeral=True)
            return
        await database.async_set_booster_role_assignment(ctx.guild.id, member.id, role.id)
        config = await database.async_get_booster_role_config(ctx.guild.id)
        if member.premium_since and config:
            await self._sync_member(member, config)
        await ctx.send(view=notice(f"{role.mention} is now linked to {member.mention}."), ephemeral=True)

    @boosterrole.command(name="exclude", aliases=["unlink"], description="Unlink a member's personal booster role.")
    @has_mod_permission()
    @app_commands.describe(member="Member whose personal role should be unlinked")
    async def boosterrole_exclude(self, ctx: commands.Context, member: discord.Member):
        if not ctx.guild:
            return
        assignment = await database.async_get_booster_role_assignment(ctx.guild.id, member.id)
        if assignment:
            role = self._role(ctx.guild, assignment.get("role_id"))
            if role and role in member.roles:
                await member.remove_roles(role, reason="Booster role assignment removed")
        await database.async_delete_booster_role_assignment(ctx.guild.id, member.id)
        await ctx.send(view=notice(f"Unlinked {member.mention}'s personal booster role."), ephemeral=True)

    async def _assigned_role(self, ctx, member):
        assignment = await database.async_get_booster_role_assignment(ctx.guild.id, member.id)
        role = self._role(ctx.guild, assignment.get("role_id") if assignment else None)
        if not role:
            await ctx.send(view=notice("That member has no linked booster role. Use br include @role @member first."), ephemeral=True)
        return role

    @boosterrole.command(name="color", description="Change a member's personal booster role color.")
    @has_mod_permission()
    @app_commands.describe(member="Member whose role should change", color="Six-digit hex color, such as #ff55aa")
    async def boosterrole_color(self, ctx: commands.Context, member: discord.Member, color: str):
        if not ctx.guild:
            return
        role = await self._assigned_role(ctx, member)
        if not role:
            return
        value = color.strip()
        if not _HEX_RE.fullmatch(value):
            await ctx.send(view=notice("Use a six-digit hex color such as #ff55aa."), ephemeral=True)
            return
        await role.edit(color=discord.Color(int(value.lstrip("#"), 16)), reason="Booster role color update")
        await ctx.send(view=notice(f"Updated {role.mention}."), ephemeral=True)

    @boosterrole.command(name="icon", description="Change a member's personal booster role icon.")
    @has_mod_permission()
    @app_commands.describe(member="Member whose role should change", icon="Unicode emoji, image URL, or off")
    async def boosterrole_icon(self, ctx: commands.Context, member: discord.Member, icon: str):
        if not ctx.guild:
            return
        role = await self._assigned_role(ctx, member)
        if not role:
            return
        value = icon.strip()
        display_icon = None
        if value.casefold() != "off":
            if value.startswith(("http://", "https://")):
                session = getattr(self.bot, "http_session", None)
                if not session:
                    await ctx.send(view=notice("The bot HTTP session is unavailable."), ephemeral=True)
                    return
                async with session.get(value, timeout=8) as response:
                    if response.status != 200:
                        await ctx.send(view=notice("I could not download that icon URL."), ephemeral=True)
                        return
                    display_icon = await response.read()
                    if len(display_icon) > 256 * 1024:
                        await ctx.send(view=notice("Role icons must be 256 KB or smaller."), ephemeral=True)
                        return
            else:
                display_icon = value
        try:
            await role.edit(display_icon=display_icon, reason="Booster role icon update")
        except (discord.Forbidden, discord.HTTPException, TypeError):
            await ctx.send(view=notice("Discord rejected that role icon or the server does not support role icons."), ephemeral=True)
            return
        await ctx.send(view=notice(f"Updated {role.mention}."), ephemeral=True)

    @boosterrole.command(name="set", description="Set a member's observed boost count.")
    @has_mod_permission()
    async def boosterrole_set(
        self, ctx: commands.Context, member: discord.Member,
        count: app_commands.Range[int, 0, 99],
    ):
        if not ctx.guild:
            return
        await database.async_set_booster_count(ctx.guild.id, member.id, count)
        config = await database.async_get_booster_role_config(ctx.guild.id)
        if config:
            await self._apply_member_role(member, count, config)
        await ctx.send(view=notice(f"Set {member.mention}'s boost count to {count}."), ephemeral=True)

    @boosterrole.command(name="sync", description="Reposition and apply every linked booster role.")
    @has_mod_permission()
    async def boosterrole_sync(self, ctx: commands.Context):
        if not ctx.guild:
            return
        config = await database.async_get_booster_role_config(ctx.guild.id)
        if not config or not config.get("one_anchor_role_id"):
            await ctx.send(view=notice("Run br setup first."), ephemeral=True)
            return
        assignments = await database.async_get_booster_role_assignments(ctx.guild.id)
        for assignment in assignments:
            member = ctx.guild.get_member(int(assignment["user_id"]))
            if member:
                await self._sync_member(member, config)
        await ctx.send(view=notice(f"Synchronized {len(assignments)} linked booster roles."), ephemeral=True)

    @boosterrole.command(name="disable", description="Disable automatic per-member booster roles.")
    @has_mod_permission()
    async def boosterrole_disable(self, ctx: commands.Context):
        if not ctx.guild:
            return
        config = await database.async_get_booster_role_config(ctx.guild.id)
        assignments = await database.async_get_booster_role_assignments(ctx.guild.id)
        if config:
            for assignment in assignments:
                member = ctx.guild.get_member(int(assignment["user_id"]))
                if member:
                    await self._apply_member_role(member, 0, config)
        await database.async_set_booster_role_config(ctx.guild.id)
        await ctx.send(view=notice("Automatic booster roles disabled."), ephemeral=True)

    @commands.Cog.listener()
    async def on_member_update(self, before: discord.Member, after: discord.Member):
        was_boosting = before.premium_since is not None
        is_boosting = after.premium_since is not None
        if was_boosting == is_boosting:
            return
        config = await database.async_get_booster_role_config(after.guild.id)
        if not config:
            return
        if not was_boosting and is_boosting:
            count = await database.async_increment_booster_count(after.guild.id, after.id)
            await self._apply_member_role(after, count, config)
        else:
            await self._apply_member_role(after, 0, config)

    @commands.Cog.listener()
    async def on_ready(self):
        for guild in self.bot.guilds:
            config = await database.async_get_booster_role_config(guild.id)
            if not config:
                continue
            assignments = await database.async_get_booster_role_assignments(guild.id)
            for assignment in assignments:
                member = guild.get_member(int(assignment["user_id"]))
                if member:
                    await self._sync_member(member, config)


async def setup(bot: commands.Bot):
    await bot.add_cog(ServerFeaturesCog(bot))
