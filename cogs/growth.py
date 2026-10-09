"""
Invite tracking & growth analytics: join/leave logging, risk scoring for
new accounts, the live auto-refreshing dashboard panel, growth graphs,
inviter leaderboard, and the guild config commands (log channel, alert
role, mod role, prefix).

Every response here is a Components V2 layout inside a Container (see
core/components.py). Containers carry NO accent by default; an accent is
set only for invite content: the join alert and /testjoin use the risk
tier color (red/yellow/green, matching the 🚨/⚠️/🟢 status and the
🟥/🟨/🟩 maturity bar), and /leaderboard, /invites, the dashboard and the
graph picker use the brand color. Config confirmations and errors are
plain, un-accented containers.
"""

import logging

logger = logging.getLogger(__name__)
import asyncio
import io
import json
import re
from datetime import datetime, timezone

import discord
from discord import app_commands, ui
from discord.ext import commands, tasks

from core import database
from core.checks import has_mod_permission
from core.components import SimpleLayout, Layout, footer_line, notice
from core.config import COLOR_BRAND, COLOR_DANGER, COLOR_WARNING, COLOR_SUCCESS
from core.helpers import make_bar, account_maturity_bar, build_joins_graph_async, create_join_card, create_invite_stats_card
from views.growth_views import DashboardView, GraphView, JoinAlertView, JoinValueButton, InviteStatsView


def _risk_status(account_age_days: int) -> str:
    if account_age_days < 7:
        return "🚨 EXTREME RISK (New Account)"
    elif account_age_days < 30:
        return "⚠️ HIGH RISK (Under 30 Days)"
    return "🟢 LOW RISK (Established User)"


def _risk_color(account_age_days: int) -> discord.Color:
    if account_age_days < 7:
        return COLOR_DANGER
    elif account_age_days < 30:
        return COLOR_WARNING
    return COLOR_SUCCESS


def _discord_timestamp(value, style="F"):
    """Render timestamps in each Discord viewer's local timezone.

    Naive timestamps from the legacy database are UTC.
    """
    if isinstance(value, str):
        raw = value.strip()
        try:
            value = datetime.fromisoformat(raw.replace("Z", "+00:00"))
        except ValueError:
            try:
                value = datetime.strptime(raw, "%Y-%m-%d %H:%M:%S").replace(
                    tzinfo=timezone.utc
                )
            except ValueError:
                return raw or "Unknown"
    if not isinstance(value, datetime):
        return "Unknown"
    if value.tzinfo is None:
        value = value.replace(tzinfo=timezone.utc)
    return f"<t:{int(value.timestamp())}:{style}>"


async def saved_embed_autocomplete(interaction: discord.Interaction, current: str):
    if not interaction.guild:
        return []
    try:
        rows = await database.async_list_custom_embeds(interaction.guild.id)
        names = [
            str((row.get("name") if hasattr(row, "get") else row[0]) or "").strip()
            for row in rows
        ]
    except Exception:
        logger.exception("Saved embed autocomplete lookup failed for guild %s", interaction.guild.id)
        names = []
    query = (current or "").strip().casefold()
    return [
        app_commands.Choice(name=name, value=name)
        for name in names
        if re.fullmatch(r"[A-Za-z0-9_-]{1,16}", name)
        and (not query or query in name.casefold())
    ][:25]


class GrowthCog(commands.Cog, name="GrowthCog"):
    def __init__(self, bot: commands.Bot):
        self.bot = bot
        self.invites_cache: dict[int, dict[str, int]] = {}
        self.invite_locks: dict[int, asyncio.Lock] = {}
        self.log_channel_cache: dict[int, tuple[float, int | None]] = {}
        self._background_tasks: set[asyncio.Task] = set()
        self._ready_once = False

    async def cog_load(self):
        # Persistent-view registration is purely local dispatch-table
        # bookkeeping — discord.py never transmits these objects anywhere,
        # so DashboardView()'s placeholder content and GraphView's dummy
        # placeholder file (never actually uploaded) are both safe to use
        # here; only the buttons'/select's custom_ids need to match.
        self.bot.add_dynamic_items(JoinValueButton)
        self.bot.add_view(DashboardView())
        self.bot.add_view(GraphView(days=30, graph_file=discord.File(
            fp=io.BytesIO(b""), filename="joins_graph.png"
        )))

    def cog_unload(self):
        self.panel_refresh_loop.cancel()

    def _member_snapshot_record(self, member: discord.Member, is_member: bool = True):
        # Store IDs so offline member cards can still render clickable role mentions.
        roles = [str(role.id) for role in member.roles if not role.is_default()]
        badges = []
        try:
            for item in member.public_flags.all():
                if isinstance(item, tuple):
                    name, enabled = item
                    if enabled:
                        badges.append(str(name).replace("_", " ").title())
                else:
                    name = getattr(item, "name", str(item))
                    badges.append(str(name).replace("_", " ").title())
        except Exception:
            logger.debug("Non-fatal exception suppressed", exc_info=True)

        return (
            member.guild.id, member.id, member.name, member.display_name,
            member.display_avatar.url, member.created_at, member.joined_at,
            member.premium_since is not None, roles, badges, is_member,
        )

    async def snapshot_member(self, member: discord.Member, is_member: bool = True):
        await database.async_upsert_member_snapshot(
            *self._member_snapshot_record(member, is_member=is_member)
        )

    def _track_background_task(self, coroutine):
        task = asyncio.create_task(coroutine)
        self._background_tasks.add(task)
        task.add_done_callback(self._background_tasks.discard)
        return task

    async def _snapshot_member_for_event(self, member, is_member=True):
        try:
            await self.snapshot_member(member, is_member=is_member)
        except Exception:
            logger.exception(
                "[growth] Event-time member snapshot failed guild=%s member=%s is_member=%s",
                member.guild.id, member.id, is_member,
            )

    async def _save_join_for_event(self, guild_id, member, inviter, used_code,
                                   account_age_days, inviter_id, used_uses,
                                   invite_source):
        try:
            await database.async_save_join(
                guild_id, member.id, member.name, inviter, used_code, account_age_days,
                inviter_id=inviter_id, invite_uses=used_uses, invite_source=invite_source,
            )
        except Exception:
            logger.exception(
                "[growth] Could not persist join record guild=%s member=%s",
                guild_id, member.id,
            )

    async def _send_configured_join_welcome(self, member):
        try:
            configured_message = await database.async_get_server_message(
                member.guild.id, "welcome"
            )
        except Exception:
            logger.exception(
                "[growth] Could not load configured welcome message guild=%s",
                member.guild.id,
            )
            return
        if configured_message:
            try:
                await self._send_configured_message(configured_message, member, "welcome")
            except Exception:
                logger.exception(
                    "[growth] Configured welcome message failed guild=%s member=%s",
                    member.guild.id, member.id,
                )

    # ------------------------------------------------------------------
    # Background loop: refresh every live dashboard panel once an hour
    # ------------------------------------------------------------------
    @tasks.loop(seconds=3600)
    async def panel_refresh_loop(self):
        for guild in self.bot.guilds:
            config = await database.async_get_panel_config(guild.id)
            if config:
                channel_id, msg_id = int(config[0]), int(config[1])
                channel = guild.get_channel(channel_id)
                if channel:
                    try:
                        message = await channel.fetch_message(msg_id)
                        new_view = await DashboardView.build(guild)
                        await message.edit(view=new_view, attachments=[new_view.file])
                    except Exception:
                        logger.debug("Non-fatal exception suppressed", exc_info=True)

    @panel_refresh_loop.before_loop
    async def before_panel_refresh_loop(self):
        await self.bot.wait_until_ready()

    # ------------------------------------------------------------------
    # Events
    # ------------------------------------------------------------------
    @commands.Cog.listener()
    async def on_ready(self):
        # on_ready can fire again after a reconnect — only warm the invite
        # cache and start the loop once per process.
        loop = asyncio.get_running_loop()
        for guild in self.bot.guilds:
            # Warm the join-alert destination once at startup, so a transient
            # DB pool outage during a join cannot make the alert lose its
            # configured channel. setlog refreshes this cache when changed.
            try:
                channel_id = await database.async_get_guild_log_channel(guild.id)
                self.log_channel_cache[guild.id] = (loop.time() + 60, channel_id)
            except Exception:
                logger.exception("[growth] Could not warm join-log channel cache guild=%s", guild.id)

            try:
                self.invites_cache[guild.id] = {inv.code: inv.uses for inv in await guild.invites()}
            except discord.Forbidden:
                pass
            except discord.HTTPException:
                logger.exception("[growth] Could not warm invite cache guild=%s", guild.id)
            except Exception:
                logger.exception("[growth] Unexpected invite-cache startup failure guild=%s", guild.id)

        if not self._ready_once:
            self._ready_once = True
            self.panel_refresh_loop.start()

    @commands.Cog.listener()
    async def on_guild_join(self, guild: discord.Guild):
        try:
            self.invites_cache[guild.id] = {inv.code: inv.uses for inv in await guild.invites()}
        except discord.Forbidden:
            pass
        except Exception:
            logger.exception("[growth] Could not initialize invite cache for joined guild=%s", guild.id)

    @commands.Cog.listener()
    async def on_invite_create(self, invite: discord.Invite):
        guild_cache = self.invites_cache.setdefault(invite.guild.id, {})
        guild_cache[invite.code] = invite.uses or 0

    @commands.Cog.listener()
    async def on_invite_delete(self, invite: discord.Invite):
        guild_cache = self.invites_cache.get(invite.guild.id)
        if guild_cache is not None:
            guild_cache.pop(invite.code, None)

    def _message_text(self, value, member):
        # Replace the longer token first; otherwise {user.mention}
        # becomes "<display name>.mention" and never reaches Discord as a ping.
        return (value or "").replace("{user.mention}", member.mention).replace(
            "{user}", member.display_name
        ).replace("{server}", member.guild.name).replace(
            "{member_count}", str(member.guild.member_count or 0)
        )

    async def _send_configured_message(self, config, member, event):
        channel = member.guild.get_channel(int(config["channel_id"])) if config.get("channel_id") else None
        if not isinstance(channel, discord.TextChannel):
            return False
        content = self._message_text(config.get("content"), member)
        mode = (config.get("mode") or "text").casefold()
        if mode == "embed" and content.startswith("{embed:") and content.endswith("}"):
            embed_name = content[7:-1].strip()
            custom = await database.async_get_custom_embed(member.guild.id, embed_name)
            if custom:
                def replace(value):
                    return self._message_text(value, member) if value else value
                embed = discord.Embed(
                    title=replace(custom.get("title")),
                    description=replace(custom.get("description")).replace("{newline}", "\n") if custom.get("description") else None,
                    url=custom.get("url") or None,
                    color=discord.Color(int((custom.get("color") or "5865f2").lstrip("#"))),
                    timestamp=discord.utils.utcnow() if custom.get("use_timestamp") else None,
                )
                if custom.get("image_url"):
                    embed.set_image(url=replace(custom["image_url"]))
                if custom.get("thumbnail_url"):
                    embed.set_thumbnail(url=replace(custom["thumbnail_url"]))
                if custom.get("footer"):
                    embed.set_footer(text=replace(custom["footer"]), icon_url=custom.get("footer_icon_url")) if custom.get("footer_icon_url") else embed.set_footer(text=replace(custom["footer"]))
                if custom.get("author_name"):
                    embed.set_author(name=replace(custom["author_name"]), icon_url=custom.get("author_icon_url")) if custom.get("author_icon_url") else embed.set_author(name=replace(custom["author_name"]))
                await channel.send(embed=embed, allowed_mentions=discord.AllowedMentions(users=True))
                return True
        if mode == "embed":
            embed = discord.Embed(
                title=self._message_text(config.get("title"), member) or None,
                description=content or None,
                color=discord.Color(int((config.get("color") or "5865f2").lstrip("#"), 16)),
            )
            footer = self._message_text(config.get("footer"), member)
            if footer:
                embed.set_footer(text=footer)
            await channel.send(embed=embed, allowed_mentions=discord.AllowedMentions(users=True))
        elif mode == "component":
            title = self._message_text(config.get("title"), member)
            await channel.send(
                view=SimpleLayout((f"## {title}\n" if title else "") + content),
                allowed_mentions=discord.AllowedMentions(users=True),
            )
        else:
            await channel.send(content=content, allowed_mentions=discord.AllowedMentions(users=True))
        return True

    async def _configure_server_message(self, ctx, event, mode, channel, payload):
        mode = mode.casefold()
        if mode == "off":
            await database.async_clear_server_message(ctx.guild.id, event)
            await ctx.send(view=notice(f"{event.title()} message disabled."), ephemeral=bool(ctx.interaction))
            return
        if mode == "channel":
            channel = channel or ctx.channel
            if not isinstance(channel, discord.TextChannel):
                await ctx.send(view=notice("Choose a text channel."), ephemeral=True)
                return
            existing = await database.async_get_server_message(ctx.guild.id, event)
            if existing:
                await database.async_set_server_message(
                    ctx.guild.id, event, channel.id, existing["mode"],
                    existing.get("content"), existing.get("title"),
                    existing.get("color"), existing.get("footer"),
                    existing.get("components"),
                )
            else:
                await database.async_set_server_message(
                    ctx.guild.id, event, channel.id, "text",
                    "{user.mention} joined {server}." if event == "welcome"
                    else "{user} left {server}.",
                    None, "5865f2", None, None,
                )
            await ctx.send(view=notice(f"{event.title()} channel set to {channel.mention}."), ephemeral=True)
            return
        if mode not in {"text", "embed", "component"} or channel is None:
            await ctx.send(view=notice(
                f"Use {event} channel #channel, {event} text|embed|component #channel content, or {event} off."
            ), ephemeral=bool(ctx.interaction))
            return
        parts = [part.strip() for part in payload.split("|")]
        content = parts[0] if parts else ""
        title = parts[1] if len(parts) > 1 else None
        color = parts[2].lstrip("#") if len(parts) > 2 and parts[2] else "5865f2"
        footer = parts[3] if len(parts) > 3 else None
        if len(content) > 4000 or len(color) != 6:
            await ctx.send(view=notice("Message content must be under 4000 characters and color must be a six-digit hex value."), ephemeral=bool(ctx.interaction))
            return
        try:
            int(color, 16)
        except ValueError:
            await ctx.send(view=notice("Color must be a six-digit hex value such as #5865f2."), ephemeral=True)
            return
        await database.async_set_server_message(
            ctx.guild.id, event, channel.id, mode, content, title, color, footer, None
        )
        await ctx.send(view=notice(
            f"{event.title()} message saved as {mode} in {channel.mention}. "
            "Placeholders: {user}, {user.mention}, {server}, {member_count}."
        ), ephemeral=bool(ctx.interaction))

    @commands.Cog.listener()
    async def on_member_join(self, member: discord.Member):
        guild = member.guild
        logger.info("[growth] Join event received guild=%s member=%s", guild.id, member.id)
        # Snapshot the member data from the join event immediately, but don't
        # make alert delivery wait for a contended database connection.
        self._track_background_task(self._snapshot_member_for_event(member))

        loop = asyncio.get_running_loop()
        cached_log_channel = self.log_channel_cache.get(guild.id)
        if cached_log_channel and cached_log_channel[0] > loop.time():
            log_channel_id = cached_log_channel[1]
        else:
            try:
                log_channel_id = await database.async_get_guild_log_channel(guild.id)
                self.log_channel_cache[guild.id] = (loop.time() + 60, log_channel_id)
            except Exception:
                logger.exception(
                    "[growth] Could not load join-log channel guild=%s; using cached channel or #welcome",
                    guild.id,
                )
                # Keep the last-known-good destination during a DB outage.
                # Invalidate it only when setlog changes the stored channel.
                log_channel_id = cached_log_channel[1] if cached_log_channel else None
                self.log_channel_cache[guild.id] = (loop.time() + 10, log_channel_id)
        welcome_channel = (
            guild.get_channel(log_channel_id) if log_channel_id else None
        )
        if not isinstance(welcome_channel, discord.TextChannel):
            welcome_channel = discord.utils.get(guild.text_channels, name="welcome")

        # Configurable welcome delivery is independent of the invite alert.
        self._track_background_task(self._send_configured_join_welcome(member))

        now = datetime.now(timezone.utc)
        account_age_days = (now - member.created_at).days
        alert_status = _risk_status(account_age_days)

        await asyncio.sleep(1)

        i_mention = "N/A"
        inviter = "Unknown / Custom Link"
        inviter_id = None
        used_code = "Unknown"
        used_uses = None

        # Serialize invite diff+cache-update per guild so two members joining
        # within the same second can't both match against the same stale
        # cache entry (which previously could misattribute the second join).
        lock = self.invite_locks.setdefault(guild.id, asyncio.Lock())
        async with lock:
            try:
                current_invites = await guild.invites()
                old_invites = self.invites_cache.get(guild.id, {})

                changed_invites = [
                    inv for inv in current_invites
                    if inv.code in old_invites and inv.uses > old_invites[inv.code]
                ]
                if len(changed_invites) == 1:
                    inv = changed_invites[0]
                    if inv.inviter is not None:
                        inviter = inv.inviter.name
                        inviter_id = inv.inviter.id
                    used_code = inv.code
                    used_uses = inv.uses
                elif len(changed_invites) > 1:
                    # More than one invite changed before the snapshot. Do not
                    # guess an inviter; record the event as ambiguous instead.
                    inviter = "Ambiguous / Multiple Invite Changes"
                    used_code = "Ambiguous"
                    invite_source = "ambiguous"

                self.invites_cache[guild.id] = {inv.code: inv.uses for inv in current_invites}
            except (discord.Forbidden, AttributeError, discord.HTTPException):
                logger.warning(
                    "[growth] Invite lookup unavailable guild=%s member=%s",
                    guild.id, member.id, exc_info=True,
                )
            except Exception:
                logger.exception(
                    "[growth] Unexpected invite lookup failure guild=%s member=%s",
                    guild.id, member.id,
                )

            # Vanity joins do not appear in the normal invite diff.
            if used_code == "Unknown":
                try:
                    vanity = await guild.vanity_invite()
                    if vanity:
                        used_code = vanity.code
                        inviter = "Unknown / Vanity Link"
                        invite_source = "vanity"
                    else:
                        invite_source = "unknown"
                except (discord.Forbidden, discord.HTTPException, AttributeError):
                    invite_source = "unknown"
                except Exception:
                    logger.exception(
                        "[growth] Unexpected vanity-invite lookup failure guild=%s member=%s",
                        guild.id, member.id,
                    )
                    invite_source = "unknown"
            elif used_code != "Ambiguous":
                invite_source = "invite"

        # Save analytics without blocking the visible alert on the DB pool.
        self._track_background_task(self._save_join_for_event(
            guild.id, member, inviter, used_code, account_age_days,
            inviter_id, used_uses, invite_source,
        ))

        if not isinstance(welcome_channel, discord.TextChannel):
            logger.warning(
                "[growth] Join for member %s in guild %s was recorded, but no "
                "join-log channel is configured or a #welcome channel exists.",
                member.id, guild.id,
            )
            return

        maturity_bar = account_maturity_bar(account_age_days)

        alert_role_mention = ""
        if account_age_days < 7:
            try:
                alert_role_id = await database.async_get_alert_role(guild.id)
            except Exception:
                logger.exception("[growth] Could not load alert role guild=%s", guild.id)
                alert_role_id = None
            if alert_role_id:
                alert_role = guild.get_role(alert_role_id)
                if alert_role:
                    alert_role_mention = alert_role.mention + "\n"

        ping_text = " ".join(part for part in (alert_role_mention.strip(), member.mention) if part)
        try:
            card_buf = await create_join_card(
                self.bot.http_session, member.display_avatar.url, member.display_name, member.name,
                member.id, inviter, inviter_id, used_code, account_age_days, alert_status,
                guild.member_count, _risk_color(account_age_days).to_rgb(),
            )
            view = JoinAlertView(
                discord.File(fp=card_buf, filename=f"join-{member.id}.png"),
                ping_text, member.id, inviter_id, used_code,
                _risk_color(account_age_days), member.id,
            )
            await welcome_channel.send(
                view=view, file=view.file,
                allowed_mentions=discord.AllowedMentions(users=True, roles=True),
            )
            logger.info(
                "[growth] Join alert sent guild=%s channel=%s member=%s",
                guild.id, welcome_channel.id, member.id,
            )
        except Exception:
            logger.exception(
                "[growth] Join card delivery failed; attempting plain embed guild=%s channel=%s member=%s",
                guild.id, welcome_channel.id, member.id,
            )
            try:
                fallback = discord.Embed(
                    title=f"{member.display_name} joined",
                    description=(
                        f"Account age: {account_age_days} day(s)\n"
                        f"Invite: {used_code}\nInviter: {inviter}"
                    ),
                    color=_risk_color(account_age_days),
                )
                await welcome_channel.send(
                    content=ping_text or None,
                    embed=fallback,
                    allowed_mentions=discord.AllowedMentions(users=True, roles=True),
                )
                logger.info(
                    "[growth] Plain join alert sent guild=%s channel=%s member=%s",
                    guild.id, welcome_channel.id, member.id,
                )
            except Exception:
                logger.exception(
                    "[growth] Plain join alert fallback failed guild=%s channel=%s member=%s",
                    guild.id, welcome_channel.id, member.id,
                )

    @commands.Cog.listener()
    async def on_member_remove(self, member: discord.Member):
        await self.snapshot_member(member, is_member=False)
        await database.async_save_leave(member.guild.id, member.id)
        configured_message = await database.async_get_server_message(member.guild.id, "leave")
        if configured_message:
            try:
                await self._send_configured_message(configured_message, member, "leave")
            except discord.HTTPException:
                logger.exception("Configured leave message failed")

    # ------------------------------------------------------------------
    # Commands
    # ------------------------------------------------------------------
    @commands.hybrid_command(name="welcome", description="Configure a welcome message or set its channel.")
    @has_mod_permission()
    async def welcome(self, ctx: commands.Context, mode: str, channel: discord.TextChannel = None, *, payload: str = ""):
        await self._configure_server_message(ctx, "welcome", mode, channel, payload)

    @commands.hybrid_command(name="leave", aliases=["goodbye"], description="Configure a leave message or set its channel.")
    @has_mod_permission()
    async def leave(self, ctx: commands.Context, mode: str, channel: discord.TextChannel = None, *, payload: str = ""):
        await self._configure_server_message(ctx, "leave", mode, channel, payload)

    @commands.hybrid_command(name="welcomeembed", aliases=["wembed"], description="Use a saved embed for the welcome message.")
    @has_mod_permission()
    @app_commands.autocomplete(embed_name=saved_embed_autocomplete)
    async def welcomeembed(self, ctx: commands.Context, channel: discord.TextChannel, embed_name: str):
        embed_name = embed_name.strip()
        if not await database.async_get_custom_embed(ctx.guild.id, embed_name):
            await ctx.send(view=notice(f"Saved embed {embed_name!r} was not found."), ephemeral=bool(ctx.interaction))
            return
        await database.async_set_server_message(
            ctx.guild.id, "welcome", channel.id, "embed",
            "{embed:" + embed_name + "}", None, "5865f2", None, None,
        )
        await ctx.send(view=notice(f"Welcome embed {embed_name} will be sent in {channel.mention}."), ephemeral=bool(ctx.interaction))

    @commands.hybrid_command(name="leaveembed", aliases=["lembed"], description="Use a saved embed for the leave message.")
    @has_mod_permission()
    @app_commands.autocomplete(embed_name=saved_embed_autocomplete)
    async def leaveembed(self, ctx: commands.Context, channel: discord.TextChannel, embed_name: str):
        embed_name = embed_name.strip()
        if not await database.async_get_custom_embed(ctx.guild.id, embed_name):
            await ctx.send(view=notice(f"Saved embed {embed_name!r} was not found."), ephemeral=bool(ctx.interaction))
            return
        await database.async_set_server_message(
            ctx.guild.id, "leave", channel.id, "embed",
            "{embed:" + embed_name + "}", None, "5865f2", None, None,
        )
        await ctx.send(view=notice(f"Leave embed {embed_name} will be sent in {channel.mention}."), ephemeral=bool(ctx.interaction))

    @commands.hybrid_command(name="testjoin", aliases=["tj"], description="Simulate a member join event to test and preview the join alert layout.")
    @has_mod_permission()
    async def testjoin(self, ctx: commands.Context, account_age_days: int = 2):
        if ctx.interaction:
            await ctx.defer()

        alert_status = _risk_status(account_age_days)
        maturity_bar = account_maturity_bar(account_age_days)

        alert_role_mention = ""
        if account_age_days < 7:
            alert_role_id = await database.async_get_alert_role(ctx.guild.id)
            if alert_role_id:
                alert_role = ctx.guild.get_role(alert_role_id)
                if alert_role:
                    alert_role_mention = alert_role.mention

        card_buf = await create_join_card(
            self.bot.http_session, ctx.author.display_avatar.url,
            f"{ctx.author.display_name} (TEST PREVIEW)", ctx.author.name, ctx.author.id,
            ctx.author.name, ctx.author.id, "TESTCODE", account_age_days, alert_status,
            ctx.guild.member_count, _risk_color(account_age_days).to_rgb(),
        )
        # Keep the preview consistent with real join alerts: show and allow
        # the actual user mention instead of plain display-name text.
        ping_text = " · ".join(part for part in (alert_role_mention, ctx.author.mention) if part)
        view = JoinAlertView(
            discord.File(fp=card_buf, filename=f"test-join-{ctx.author.id}.png"),
            ping_text, ctx.author.id, ctx.author.id, "TESTCODE",
            _risk_color(account_age_days), ctx.author.id,
        )
        await ctx.send(
            view=view, file=view.file,
            allowed_mentions=discord.AllowedMentions(users=True, roles=True),
        )

    @commands.hybrid_command(name="analytics", aliases=["an", "growthreport"], description="Show reliable growth, retention, risk, and inviter analytics.")
    async def analytics(self, ctx: commands.Context):
        totals, left_count, top_inviters = await database.async_get_growth_analytics(ctx.guild.id)
        total = int(totals["total_joins"] or 0)
        retained = max(total - int(left_count or 0), 0)
        retention = (retained / total * 100) if total else 0
        risk = int(totals["high_risk"] or 0)
        risk_pct = (risk / total * 100) if total else 0
        lines = [
            "## GROWTH ANALYTICS",
            f"**Joins** · {total} total · {int(totals['joins_24h'] or 0)} in 24h · {int(totals['joins_7d'] or 0)} in 7d",
            f"**Retention** · {retained} retained · {int(left_count or 0)} left · {retention:.0f}%",
            f"**Risk** · {risk} accounts under 7 days · {risk_pct:.0f}% of recorded joins",
            f"**Inviters** · {int(totals['unique_inviters'] or 0)} uniquely identified",
            "",
            "**Top inviters**",
        ]
        lines.extend(
            f"{index:02d}. `{row['inviter']}` · **{row['joins_count']}** joins"
            for index, row in enumerate(top_inviters, start=1)
        )
        if not top_inviters:
            lines.append("*No inviter data recorded yet.*")
        lines.append(footer_line("Growth Analytics"))
        await ctx.send(view=SimpleLayout("\n".join(lines)))

    @commands.hybrid_command(name="leaderboard", aliases=["lb", "top"], description="Displays top inviters based on recorded join history.")
    async def leaderboard(self, ctx: commands.Context):
        results = await database.async_get_leaderboard(ctx.guild.id, limit=10)

        lines = [
            "## INVITER LEADERBOARD",
            "-# Ranked by recorded server joins.",
            "",
        ]
        if results:
            for index, (name, count) in enumerate(results, start=1):
                lines.append(f"**{index:02d}.** **{name}**  ·  **{count}** join{'s' if count != 1 else ''}")
        else:
            lines.append("*No tracked join data available yet.*")
        lines.extend(["", footer_line("Server Growth")])

        await ctx.send(view=SimpleLayout("\n".join(lines)))

    @commands.hybrid_command(
        name='userinfo', aliases=['ui', 'whois', 'user'],
        description='View saved profile and membership information for a user.',
    )
    @discord.app_commands.describe(user='The member or user to inspect')
    async def userinfo(self, ctx: commands.Context, user: discord.User = None):
        target = user or ctx.author
        user_id = target.id
        live_member = ctx.guild.get_member(user_id) if ctx.guild else None
        if live_member:
            await self.snapshot_member(live_member)
        snapshot = await database.async_get_member_snapshot(ctx.guild.id, user_id) if ctx.guild else None

        target_name = getattr(target, 'name', None) or (snapshot or {}).get('username') or str(user_id)
        display_name = getattr(target, 'display_name', None) or (snapshot or {}).get('display_name') or target_name
        names = [target_name, display_name]
        if snapshot:
            names.extend([snapshot.get('username'), snapshot.get('display_name')])
        latest_join, invite_count = await database.async_get_member_invite_summary(ctx.guild.id, user_id, names)

        created_at = getattr(target, 'created_at', None) or (snapshot or {}).get('created_at')
        joined_at = ((live_member.joined_at if live_member else None) or (snapshot or {}).get('joined_at') or (latest_join or {}).get('join_date'))
        avatar_url = (live_member.display_avatar.url if live_member else (snapshot or {}).get('avatar_url') or getattr(target.display_avatar, 'url', None))
        avatar_url = avatar_url or 'https://cdn.discordapp.com/embed/avatars/0.png'

        def stamp(value):
            return _discord_timestamp(value, "R")

        saved_roles = (snapshot or {}).get('roles') or []
        if live_member:
            role_text = ', '.join(role.mention for role in live_member.roles if not role.is_default()) or 'None recorded'
        else:
            saved_mentions = [
                f'<@&{role}>' if str(role).isdigit() else str(role)
                for role in saved_roles
            ]
            role_text = ', '.join(saved_mentions) if saved_mentions else 'None recorded'
        if len(role_text) > 850:
            role_text = role_text[:847] + '...'
        status = '✅ In this server' if live_member else '⚪ Not currently in this server'
        boosting = live_member.premium_since is not None if live_member else bool((snapshot or {}).get('boosting'))
        inviter = (latest_join or {}).get('inviter_name') or 'Unknown'
        invite_code = (latest_join or {}).get('invite_code') or 'Unknown'
        join_age = (latest_join or {}).get('account_age_days')
        join_detail = f'{join_age} days old at join' if join_age is not None else 'No join record'

        header = ui.Section(
            ui.TextDisplay(f'## **{display_name}**\n-# ID `{user_id}`'),
            accessory=ui.Thumbnail(media=avatar_url),
        )
        summary = ui.TextDisplay(
            f'**Membership**  ·  {status}\n'
            f'**Created**  ·  {stamp(created_at)}\n'
            f'**Joined**  ·  {stamp(joined_at)}\n'
            f'**Boosting**  ·  {"✅ Yes" if boosting else "No"}'
        )
        invites = ui.TextDisplay(
            f'**Invited by**  ·  `{inviter}`\n'
            f'**Invite code**  ·  `{invite_code}`\n'
            f'**Invites**  ·  {invite_count}\n'
            f'-# {join_detail}'
        )
        details = ui.TextDisplay(
            f'**Roles**\n{role_text}'
        )
        items = [
            header,
            ui.Separator(spacing=discord.SeparatorSpacing.small),
            summary,
            ui.Separator(spacing=discord.SeparatorSpacing.small),
            invites,
            ui.Separator(spacing=discord.SeparatorSpacing.small),
            details,
        ]


        items.extend([
            ui.TextDisplay(footer_line(f'Last saved {stamp((snapshot or {}).get("last_seen_at"))}')),
            ui.ActionRow(ui.Button(label='View Profile', style=discord.ButtonStyle.link, url=f'https://discord.com/users/{user_id}')),
        ])
        await ctx.send(
            view=Layout(*items),
            allowed_mentions=discord.AllowedMentions(users=False, roles=False),
            ephemeral=bool(ctx.interaction),
        )
    @commands.hybrid_command(name="invites", aliases=["iv"], description="View a member's invite history and stats.")
    async def invites(self, ctx: commands.Context, member: discord.Member = None):
        member = member or ctx.author
        totals, left_count, recent = await database.async_get_inviter_stats(ctx.guild.id, member.name)

        total_joins = totals["total_joins"] if totals else 0
        if not total_joins:
            await ctx.send(view=notice(f"❌ No recorded joins are credited to **{member.display_name}** yet."), ephemeral=True)
            return

        flagged_alts = totals["flagged_alts"] or 0
        code_rows = await database.async_get_invite_code_stats(ctx.guild.id, member.name)
        card_buf = await create_invite_stats_card(
            self.bot.http_session,
            member.display_avatar.url,
            member.display_name,
            member.name,
            total_joins,
            total_joins - left_count,
            left_count,
            flagged_alts,
            recent,
        )
        view = InviteStatsView(
            discord.File(fp=card_buf, filename=f"invite-stats-{member.id}.png"),
            ctx.guild.id,
            member.name,
            code_rows,
        )
        await ctx.send(view=view, file=view.file)

    @commands.hybrid_command(
        name="inviteinfo", aliases=["ii", "invitecode", "codeinfo"],
        description="Inspect recorded uses, attribution, and invitees for an invite code.",
    )
    @discord.app_commands.describe(code="The Discord invite code to inspect")
    async def inviteinfo(self, ctx: commands.Context, code: str):
        code = code.strip().removeprefix("https://discord.gg/").removeprefix("http://discord.gg/").strip("/")
        summaries, invitees = await database.async_get_invite_code_detail(ctx.guild.id, code)
        if not summaries:
            await ctx.send(view=notice(f"❌ No recorded joins were found for invite code \x60{code}\x60."))
            return

        total = sum(int(row["join_count"] or 0) for row in summaries)
        lines = [
            f"## INVITE CODE · {code}",
            f"**Recorded joins** · {total}",
            "",
            "**Attribution records**",
        ]
        for row in summaries:
            inviter_name = row.get("inviter_name") or "Unknown"
            inviter_id = f" · ID \x60{row['inviter_id']}\x60" if row.get("inviter_id") else ""
            source = row.get("invite_source") or "unknown"
            uses = f" · latest uses {row['latest_uses']}" if row.get("latest_uses") is not None else ""
            lines.append(
                f"• **{inviter_name}**{inviter_id} · {row['join_count']} join(s) · "
                f"{row['flagged_count']} new account(s) · source \x60{source}\x60{uses}"
            )

        lines.extend(["", "**Recent invitees**"])
        for row in invitees[:10]:
            flag = " · new account" if int(row["account_age_days"] or 0) < 7 else ""
            lines.append(
                f"• **{row['user_name']}** · {row['join_date']} · "
                f"{row['account_age_days']}d old{flag}"
            )
        lines.extend([
            "",
            "-# Attribution is inferred from invite-use changes. Concurrent joins or missing invite permissions can make it unknown or ambiguous.",
            footer_line("Invite Code Diagnostics"),
        ])
        await ctx.send(view=SimpleLayout("\n".join(lines)))

    @commands.hybrid_command(name="memberhistory", aliases=["mh", "joinhistory"], description="Show saved joins and leaves for a member.")
    @discord.app_commands.describe(user="The member or user whose history you want to inspect")
    async def memberhistory(self, ctx: commands.Context, user: discord.User = None):
        target = user or ctx.author
        rows = await database.async_get_member_history(ctx.guild.id, target.id)
        lines = [f"## MEMBER HISTORY · {target.display_name}", f"-# ID `{target.id}`", ""]
        if not rows:
            lines.append("*No saved join or leave events for this user.*")
        else:
            for row in rows:
                event = "Joined" if row["event_type"] == "join" else "Left"
                date = row["event_date"]
                date_text = (
                    f"{_discord_timestamp(date, 'F')} · "
                    f"{_discord_timestamp(date, 'R')}"
                )
                details = []
                if row["event_type"] == "join":
                    if row.get("invite_code"):
                        details.append(f"code `{row['invite_code']}`")
                    if row.get("inviter_name"):
                        details.append(f"by **{row['inviter_name']}**")
                lines.append(f"**{event}** · {date_text}" + (f" · {' · '.join(details)}" if details else ""))
        lines.append(footer_line("Persistent Member Records"))
        await ctx.send(view=SimpleLayout("\n".join(lines)))

    @commands.hybrid_command(name="statspanel", aliases=["stats", "sp"], description="Deploys an auto-refreshing live server growth dashboard.")
    @has_mod_permission()
    async def statspanel(self, ctx: commands.Context):
        if ctx.interaction:
            await ctx.defer()
        config = await database.async_get_panel_config(ctx.guild.id)
        if config:
            old_channel_id, old_msg_id = int(config[0]), int(config[1])
            old_channel = ctx.guild.get_channel(old_channel_id)
            if old_channel:
                try:
                    old_msg = await old_channel.fetch_message(old_msg_id)
                    await old_msg.delete()
                except Exception:
                    logger.debug("Non-fatal exception suppressed", exc_info=True)

        view = await DashboardView.build(ctx.guild)
        panel_message = await ctx.send(view=view, file=view.file)
        await database.async_save_panel_config(ctx.guild.id, ctx.channel.id, panel_message.id)

    @commands.hybrid_command(name="graph", aliases=["gg", "g"], description="Displays daily growth trend charts.")
    @has_mod_permission()
    async def graph(self, ctx: commands.Context, days: int = 30):
        if ctx.interaction:
            await ctx.defer()
        view = await GraphView.build(ctx.guild.id, days=days)
        await ctx.send(view=view, file=view.file)

    @commands.hybrid_command(name="setlog", aliases=["sl"], description="Lock incoming join alert notifications to this channel.")
    @has_mod_permission()
    async def setlog(self, ctx: commands.Context):
        if not isinstance(ctx.channel, discord.TextChannel):
            await ctx.send(view=notice("Run this command in a normal text channel so I can post join alerts there."), ephemeral=bool(ctx.interaction))
            return
        me = ctx.guild.me
        permissions = ctx.channel.permissions_for(me) if me else None
        if not permissions or not (
            permissions.view_channel and permissions.send_messages and permissions.attach_files
        ):
            await ctx.send(view=notice("I need View Channel, Send Messages, and Attach Files in this channel before it can be used for join alerts."), ephemeral=bool(ctx.interaction))
            return
        await database.async_set_guild_log_channel(ctx.guild.id, ctx.channel.id)
        self.log_channel_cache[ctx.guild.id] = (asyncio.get_running_loop().time() + 60, ctx.channel.id)
        await ctx.send(view=SimpleLayout(f"🎯 **LOG CHANNEL LOCKED**\nJoin notification alerts successfully locked to #{ctx.channel.name}."))

    @commands.hybrid_command(name="setalertrole", aliases=["sar"], description="Set the role pinged when a high-risk (new account) join is detected.")
    @has_mod_permission()
    async def setalertrole(self, ctx: commands.Context, role: discord.Role = None):
        if role is None:
            await database.async_set_alert_role(ctx.guild.id, None)
            text = "🔕 **ALERT ROLE CLEARED**\nExtreme-risk join alerts will no longer ping a role."
        else:
            await database.async_set_alert_role(ctx.guild.id, role.id)
            text = f"🚨 **ALERT ROLE SET**\nWill now ping {role.name} when an extreme-risk (new account, <7d old) join is detected."
        await ctx.send(view=SimpleLayout(text))

    @commands.hybrid_command(name="setmodrole", aliases=["smrole"], description="Set a role that can manage bot config commands without full Manage Server permission.")
    @commands.has_permissions(administrator=True)
    async def setmodrole(self, ctx: commands.Context, role: discord.Role = None):
        # Deliberately administrator-gated, not @has_mod_permission() — a
        # mod role shouldn't be able to grant/change/revoke itself.
        if role is None:
            await database.async_set_mod_role(ctx.guild.id, None)
            text = "🔕 **MOD ROLE CLEARED**\nOnly members with Manage Server can use bot config commands now."
        else:
            await database.async_set_mod_role(ctx.guild.id, role.id)
            text = f"🛠️ **MOD ROLE SET**\n{role.name} can now use bot config commands (setlog, setprefix, music settings, etc.) without needing Manage Server."
        await ctx.send(view=SimpleLayout(text))

    @commands.hybrid_command(name="setprefix", aliases=["prefix", "pfx"], description="Modify server command prefix.")
    @has_mod_permission()
    async def setprefix(self, ctx: commands.Context, new_prefix: str):
        if len(new_prefix) > 5:
            await ctx.send(view=notice("⚠️ Prefix length must be 5 characters or fewer."))
            return
        await database.async_set_prefix(ctx.guild.id, new_prefix)
        await ctx.send(view=SimpleLayout(f"🔧 **PREFIX UPDATED**\nServer prefix successfully updated to `{new_prefix}`"))


async def setup(bot: commands.Bot):
    await bot.add_cog(GrowthCog(bot))
