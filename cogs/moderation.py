"""Moderation commands with persistent action history and moderator searches."""

import logging
from datetime import timedelta

import discord
from discord import app_commands
from discord.ext import commands
from core import database
from core.checks import has_mod_permission
from core.components import SimpleLayout, notice

logger = logging.getLogger(__name__)


class ModerationCog(commands.Cog, name="ModerationCog"):
    def __init__(self, bot: commands.Bot):
        self.bot = bot

    async def _record(self, guild, target, moderator, action, reason):
        await database.async_save_moderation_action(
            guild.id, target.id, getattr(target, "display_name", str(target)),
            moderator.id, getattr(moderator, "display_name", str(moderator)),
            action, reason,
        )

    @commands.hybrid_command(name="warn", description="Warn a member and record the moderation action.")
    @has_mod_permission()
    async def warn(self, ctx: commands.Context, member: discord.Member, *, reason: str = "No reason provided"):
        await self._record(ctx.guild, member, ctx.author, "warn", reason)
        await ctx.send(view=notice(f"Recorded a warning for {member.mention}."), ephemeral=bool(ctx.interaction))

    @commands.hybrid_command(name="kick", description="Kick a member and record the moderation action.")
    @commands.has_permissions(kick_members=True)
    async def kick(self, ctx: commands.Context, member: discord.Member, *, reason: str = "No reason provided"):
        await member.kick(reason=reason)
        await self._record(ctx.guild, member, ctx.author, "kick", reason)
        await ctx.send(view=notice(f"Kicked {member.mention}."), ephemeral=bool(ctx.interaction))

    @commands.hybrid_command(name="ban", description="Ban a member and record the moderation action.")
    @commands.has_permissions(ban_members=True)
    @app_commands.describe(delete_message_days="Days of messages to delete, from 0 to 7")
    async def ban(
        self, ctx: commands.Context, member: discord.Member,
        delete_message_days: app_commands.Range[int, 0, 7] = 0,
        *, reason: str = "No reason provided",
    ):
        await member.ban(reason=reason, delete_message_seconds=delete_message_days * 86400)
        await self._record(ctx.guild, member, ctx.author, "ban", reason)
        await ctx.send(view=notice(f"Banned {member.mention}."), ephemeral=bool(ctx.interaction))

    @commands.hybrid_command(name="timeout", aliases=["mute"], description="Timeout a member and record the moderation action.")
    @commands.has_permissions(moderate_members=True)
    async def timeout(self, ctx: commands.Context, member: discord.Member, minutes: app_commands.Range[int, 1, 40320], *, reason: str = "No reason provided"):
        until = discord.utils.utcnow() + timedelta(minutes=minutes)
        await member.timeout(until, reason=reason)
        await self._record(ctx.guild, member, ctx.author, "timeout", reason)
        await ctx.send(view=notice(f"Timed out {member.mention} for {minutes} minutes."), ephemeral=bool(ctx.interaction))

    @commands.hybrid_command(name="unban", description="Unban a user and record the moderation action.")
    @commands.has_permissions(ban_members=True)
    async def unban(self, ctx: commands.Context, user: discord.User, *, reason: str = "No reason provided"):
        await ctx.guild.unban(user, reason=reason)
        await self._record(ctx.guild, user, ctx.author, "unban", reason)
        await ctx.send(view=notice(f"Unbanned {user.mention}."), ephemeral=bool(ctx.interaction))

    @commands.hybrid_command(name="bans", description="Search moderation history by moderator, member, or action.")
    @has_mod_permission()
    @app_commands.describe(
        moderator="Show actions performed by this moderator",
        member="Show actions against this member",
        action="Optional action filter: ban, kick, warn, timeout, or unban",
    )
    async def bans(
        self, ctx: commands.Context, moderator: discord.Member = None,
        member: discord.User = None, action: str = "ban",
    ):
        rows = await database.async_get_moderation_actions(
            ctx.guild.id,
            target_user_id=member.id if member else None,
            moderator_user_id=moderator.id if moderator else None,
            action=action.strip().lower() if action else None,
            limit=50,
        )
        if not rows:
            await ctx.send(view=notice("No matching moderation actions were found."), ephemeral=bool(ctx.interaction))
            return
        lines = ["MODERATION HISTORY"]
        for row in rows[:20]:
            stamp = row["created_at"].strftime("%Y-%m-%d %H:%M") if row.get("created_at") else "unknown time"
            lines.append(
                "- %s · %s · %s · by %s · %s"
                % (stamp, row["action"], row["target_name"], row["moderator_name"], row.get("reason") or "No reason")
            )
        if len(rows) > 20:
            lines.append("Showing 20 of %s matching actions." % len(rows))
        await ctx.send(view=SimpleLayout("\\n".join(lines)), ephemeral=bool(ctx.interaction))


async def setup(bot: commands.Bot):
    await bot.add_cog(ModerationCog(bot))
