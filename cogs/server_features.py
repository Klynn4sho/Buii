"""Server-scoped sticky messages and configurable booster roles."""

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

    async def _get_sticky(self, guild_id, channel_id):
        key = (guild_id, channel_id)
        if key not in self._sticky_cache:
            self._sticky_cache[key] = await database.async_get_sticky_message(
                guild_id, channel_id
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

    async def _post_sticky(self, channel, sticky):
        sent = await channel.send(
            view=SimpleLayout(sticky["content"]),
            allowed_mentions=discord.AllowedMentions.none(),
        )
        await database.async_set_sticky_message(
            channel.guild.id, channel.id, sticky["content"], sent.id
        )
        self._sticky_cache[(channel.guild.id, channel.id)] = {
            "guild_id": channel.guild.id,
            "channel_id": channel.id,
            "content": sticky["content"],
            "message_id": sent.id,
            "enabled": True,
        }
        return sent

    @commands.hybrid_command(
        name="stickmessage",
        aliases=["sm"],
        description="Create or replace the sticky message in the current channel. Use off to remove it.",
    )
    @has_mod_permission()
    @app_commands.describe(message="Message to keep at the bottom of this channel, or off to disable it")
    async def stickmessage(self, ctx: commands.Context, *, message: str):
        if not ctx.guild or not ctx.channel:
            await ctx.send(view=notice("This command can only be used in a server."), ephemeral=True)
            return
        text = message.strip()
        if text.casefold() == "off":
            sticky = await self._get_sticky(ctx.guild.id, ctx.channel.id)
            if sticky:
                await self._delete_sticky_message(ctx.channel, sticky)
                await database.async_clear_sticky_message(ctx.guild.id, ctx.channel.id)
            self._sticky_cache.pop((ctx.guild.id, ctx.channel.id), None)
            await ctx.send(view=notice("Sticky message disabled in this channel."), ephemeral=True)
            return
        if not text:
            await ctx.send(view=notice("The sticky message cannot be empty."), ephemeral=True)
            return
        if len(text) > 4000:
            await ctx.send(view=notice("Sticky messages are limited to 4000 characters."), ephemeral=True)
            return

        previous = await self._get_sticky(ctx.guild.id, ctx.channel.id)
        if previous:
            await self._delete_sticky_message(ctx.channel, previous)
        await self._post_sticky(ctx.channel, {"content": text})
        await ctx.send(
            view=notice("Sticky message set. It will be reposted after new messages."),
            ephemeral=True,
        )

    @commands.Cog.listener()
    async def on_message(self, message: discord.Message):
        if message.author.bot or not message.guild:
            return
        sticky = await self._get_sticky(message.guild.id, message.channel.id)
        if not sticky:
            return
        try:
            await self._delete_sticky_message(message.channel, sticky)
            await self._post_sticky(message.channel, sticky)
        except (discord.Forbidden, discord.HTTPException):
            logger.warning(
                "Sticky message repost failed in guild=%s channel=%s",
                message.guild.id, message.channel.id,
            )

    @staticmethod
    def _tier_value(tier: str) -> int | None:
        value = (tier or "").strip().casefold()
        if value in {"1", "one", "single"}:
            return 1
        if value in {"2", "two", "double", "two-plus", "two_plus"}:
            return 2
        return None

    @staticmethod
    def _role(guild: discord.Guild, role_id):
        return guild.get_role(int(role_id)) if role_id else None

    async def _move_above(self, role: discord.Role, anchor: discord.Role | None):
        me = role.guild.me
        if not me or role >= me.top_role:
            return False, f"I cannot manage {role.mention}; it is at or above my highest role."
        if anchor and anchor >= me.top_role:
            return False, f"I cannot use {anchor.mention} as an anchor because it is at or above my highest role."
        if anchor and role.id == anchor.id:
            return False, "A booster role cannot be positioned above itself."
        if anchor:
            await role.edit(position=min(anchor.position + 1, me.top_role.position - 1))
        return True, None

    async def _apply_member_role(self, member: discord.Member, count: int, config=None):
        config = config or await database.async_get_booster_role_config(member.guild.id)
        if not config:
            return
        one_role = self._role(member.guild, config.get("one_role_id"))
        two_role = self._role(member.guild, config.get("two_role_id"))
        managed = [role for role in (one_role, two_role) if role]
        target = two_role if count >= 2 else one_role if count >= 1 else None
        removable = [role for role in managed if role != target and role in member.roles]
        if removable:
            await member.remove_roles(*removable, reason="Booster role tier update")
        if target and target not in member.roles:
            me = member.guild.me
            if me and target < me.top_role:
                await member.add_roles(target, reason=f"Booster role tier {2 if count >= 2 else 1}")

    async def _sync_member(self, member: discord.Member, config=None):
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
        description="Configure automatic one-boost and two-plus-boost roles.",
        invoke_without_command=True,
    )
    @has_mod_permission()
    async def boosterrole(self, ctx: commands.Context):
        if not ctx.guild:
            await ctx.send(view=notice("This command can only be used in a server."), ephemeral=True)
            return
        config = await database.async_get_booster_role_config(ctx.guild.id)
        if not config or not config.get("one_role_id"):
            await ctx.send(view=notice("Booster roles are not configured. Use br setup @one @two [@base]."), ephemeral=True)
            return
        one = self._role(ctx.guild, config.get("one_role_id"))
        two = self._role(ctx.guild, config.get("two_role_id"))
        one_anchor = self._role(ctx.guild, config.get("one_anchor_role_id"))
        two_anchor = self._role(ctx.guild, config.get("two_anchor_role_id"))
        text = (
            "## BOOSTER ROLES\n"
            f"1 boost · {one.mention if one else 'missing role'} · above {one_anchor.mention if one_anchor else 'current position'}\n"
            f"2+ boosts · {two.mention if two else 'not configured'} · above {two_anchor.mention if two_anchor else 'current position'}\n"
            f"Colors · {config.get('one_color') or 'default'} / {config.get('two_color') or 'default'}\n"
            f"Icons · {config.get('one_icon') or 'none'} / {config.get('two_icon') or 'none'}"
        )
        await ctx.send(view=SimpleLayout(text), ephemeral=bool(ctx.interaction))

    @boosterrole.command(name="setup", description="Set booster tier roles and hierarchy anchors.")
    @has_mod_permission()
    @app_commands.describe(
        one_role="Role assigned after one observed boost",
        two_role="Role assigned after two or more observed boosts",
        one_base="Role the one-boost role should sit above",
        two_base="Role the two-plus-boost role should sit above",
    )
    async def boosterrole_setup(
        self, ctx: commands.Context, one_role: discord.Role, two_role: discord.Role,
        one_base: discord.Role = None, two_base: discord.Role = None,
    ):
        if not ctx.guild:
            return
        if one_role.id == two_role.id:
            await ctx.send(view=notice("The one-boost and two-plus-boost roles must be different."), ephemeral=True)
            return
        ok, error = await self._move_above(one_role, one_base)
        if not ok:
            await ctx.send(view=notice(error), ephemeral=True)
            return
        two_anchor = two_base or one_base
        ok, error = await self._move_above(two_role, two_anchor)
        if not ok:
            await ctx.send(view=notice(error), ephemeral=True)
            return
        old = await database.async_get_booster_role_config(ctx.guild.id) or {}
        await database.async_set_booster_role_config(
            ctx.guild.id, one_role.id, two_role.id,
            one_base.id if one_base else None,
            two_anchor.id if two_anchor else None,
            old.get("one_color"), old.get("two_color"),
            old.get("one_icon"), old.get("two_icon"),
        )
        await ctx.send(view=notice(f"Booster tiers configured: {one_role.mention} for 1 boost and {two_role.mention} for 2+ boosts."), ephemeral=True)

    @boosterrole.command(name="color", description="Set a booster tier role color.")
    @has_mod_permission()
    @app_commands.describe(tier="one or two", color="Six-digit hex color, such as #ff55aa")
    async def boosterrole_color(self, ctx: commands.Context, tier: str, color: str):
        if not ctx.guild:
            return
        tier_value = self._tier_value(tier)
        if tier_value is None or not _HEX_RE.fullmatch(color.strip()):
            await ctx.send(view=notice("Use br color one #ff55aa or br color two #55aaff."), ephemeral=True)
            return
        config = await database.async_get_booster_role_config(ctx.guild.id)
        if not config:
            await ctx.send(view=notice("Run br setup first."), ephemeral=True)
            return
        role = self._role(ctx.guild, config.get("one_role_id" if tier_value == 1 else "two_role_id"))
        if not role:
            await ctx.send(view=notice("The configured booster role no longer exists."), ephemeral=True)
            return
        normalized = color.strip().lower()
        await role.edit(color=discord.Color(int(normalized.lstrip("#"), 16)), reason="Booster role color update")
        colors = [config.get("one_color"), config.get("two_color")]
        colors[tier_value - 1] = normalized
        await database.async_set_booster_role_config(
            ctx.guild.id, config.get("one_role_id"), config.get("two_role_id"),
            config.get("one_anchor_role_id"), config.get("two_anchor_role_id"),
            colors[0], colors[1], config.get("one_icon"), config.get("two_icon"),
        )
        await ctx.send(view=notice(f"Updated {role.mention} to {normalized}."), ephemeral=True)

    @boosterrole.command(name="icon", description="Set an emoji or image URL as a booster role icon.")
    @has_mod_permission()
    @app_commands.describe(tier="one or two", icon="Unicode emoji, image URL, or off")
    async def boosterrole_icon(self, ctx: commands.Context, tier: str, icon: str):
        if not ctx.guild:
            return
        tier_value = self._tier_value(tier)
        if tier_value is None:
            await ctx.send(view=notice("Choose tier one or two."), ephemeral=True)
            return
        config = await database.async_get_booster_role_config(ctx.guild.id)
        if not config:
            await ctx.send(view=notice("Run br setup first."), ephemeral=True)
            return
        role = self._role(ctx.guild, config.get("one_role_id" if tier_value == 1 else "two_role_id"))
        if not role:
            await ctx.send(view=notice("The configured booster role no longer exists."), ephemeral=True)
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
            await ctx.send(view=notice("Discord rejected that role icon. The server may not support role icons or the icon is invalid."), ephemeral=True)
            return
        icons = [config.get("one_icon"), config.get("two_icon")]
        icons[tier_value - 1] = None if value.casefold() == "off" else value
        await database.async_set_booster_role_config(
            ctx.guild.id, config.get("one_role_id"), config.get("two_role_id"),
            config.get("one_anchor_role_id"), config.get("two_anchor_role_id"),
            config.get("one_color"), config.get("two_color"),
            icons[0], icons[1],
        )
        await ctx.send(view=notice(f"Updated {role.mention} icon."), ephemeral=True)

    @boosterrole.command(name="set", description="Set a member's observed boost count.")
    @has_mod_permission()
    @app_commands.describe(member="Member to update", count="Observed boost count")
    async def boosterrole_set(self, ctx: commands.Context, member: discord.Member, count: app_commands.Range[int, 0, 99]):
        if not ctx.guild:
            return
        await database.async_set_booster_count(ctx.guild.id, member.id, count)
        await self._apply_member_role(member, count)
        await ctx.send(view=notice(f"Set {member.mention}'s booster tier to {count}."), ephemeral=True)

    @boosterrole.command(name="sync", description="Apply configured tiers to current boosters.")
    @has_mod_permission()
    async def boosterrole_sync(self, ctx: commands.Context):
        if not ctx.guild:
            return
        config = await database.async_get_booster_role_config(ctx.guild.id)
        if not config:
            await ctx.send(view=notice("Run br setup first."), ephemeral=True)
            return
        updated = 0
        for member in ctx.guild.members:
            if member.premium_since:
                await self._sync_member(member, config)
                updated += 1
            else:
                await self._apply_member_role(member, 0, config)
        await ctx.send(view=notice(f"Synchronized booster roles for {updated} current boosters."), ephemeral=True)

    @boosterrole.command(name="disable", description="Disable automatic booster roles.")
    @has_mod_permission()
    async def boosterrole_disable(self, ctx: commands.Context):
        if not ctx.guild:
            return
        config = await database.async_get_booster_role_config(ctx.guild.id)
        if config:
            for member in ctx.guild.members:
                await self._apply_member_role(member, 0, config)
        await database.async_set_booster_role_config(ctx.guild.id)
        await ctx.send(view=notice("Booster roles disabled."), ephemeral=True)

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
            for member in guild.members:
                if member.premium_since:
                    await self._sync_member(member, config)
                else:
                    await self._apply_member_role(member, 0, config)


async def setup(bot: commands.Bot):
    await bot.add_cog(ServerFeaturesCog(bot))
