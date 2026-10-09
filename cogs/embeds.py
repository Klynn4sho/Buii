"""Reusable named embeds."""
import asyncio
import logging
import re
import discord
from discord import app_commands
from discord.ext import commands
from core import database
from core.checks import has_mod_permission
from core.components import SimpleLayout, notice

NAME_RE = re.compile(r"^[A-Za-z0-9_-]{1,16}$")
URL_RE = re.compile(r"^https?://", re.I)
logger = logging.getLogger(__name__)
_embed_name_cache = {}


async def _refresh_embed_name_cache(guild_id):
    try:
        rows = await database.async_list_custom_embeds(guild_id)
        names = []
        for row in rows:
            raw_name = row.get("name") if hasattr(row, "get") else row[0]
            name = str(raw_name or "").strip()
            if name and NAME_RE.fullmatch(name) and name not in names:
                names.append(name)
        _embed_name_cache[guild_id] = names
    except Exception as error:
        logger.warning("Embed cache refresh failed for guild %s: %s", guild_id, error)


async def embed_name_autocomplete(interaction: discord.Interaction, current: str):
    """Return cached names immediately; refreshes never block Discord autocomplete."""
    guild_id = interaction.guild_id
    if not guild_id:
        return []
    if guild_id not in _embed_name_cache:
        asyncio.create_task(_refresh_embed_name_cache(guild_id))
    names = _embed_name_cache.get(guild_id, [])
    query = (current or "").strip().casefold()
    return [
        app_commands.Choice(name=name, value=name)
        for name in names
        if not query or query in name.casefold()
    ][:25]


class EmbedsCog(commands.Cog, name="EmbedsCog"):
    def __init__(self, bot):
        self.bot = bot

    @commands.Cog.listener()
    async def on_ready(self):
        # Avoid a simultaneous database checkout per guild at startup. The
        # bot and dashboard share a small pool on free-tier hosting, so refresh
        # each guild cache sequentially instead of exhausting all pool slots.
        for guild in self.bot.guilds:
            await _refresh_embed_name_cache(guild.id)

    slash_embed = app_commands.Group(name="embed", description="Create and manage reusable embeds.")
    slash_edit = app_commands.Group(
        name="edit",
        description="Edit a reusable embed.",
        parent=slash_embed,
    )

    def name_ok(self, name):
        name = (name or "").strip()
        return name if NAME_RE.fullmatch(name) else None

    def make(self, row):
        """Build a Discord embed from a saved row without dropping the preview."""
        raw_color = str(row.get("color") or "5865f2").strip().lstrip("#")
        try:
            color = discord.Color(int(raw_color, 16))
        except (TypeError, ValueError):
            color = discord.Color(0x5865F2)

        description = (row.get("description") or "").replace("{newline}", "\n")
        embed = discord.Embed(
            title=row.get("title") or None,
            description=description or " ",
            url=row.get("url") or None,
            color=color,
            timestamp=discord.utils.utcnow() if row.get("use_timestamp") else None,
        )
        if row.get("image_url"):
            embed.set_image(url=str(row["image_url"]))
        if row.get("thumbnail_url"):
            embed.set_thumbnail(url=str(row["thumbnail_url"]))
        if row.get("footer"):
            footer = {"text": str(row["footer"])}
            if row.get("footer_icon_url"):
                footer["icon_url"] = str(row["footer_icon_url"])
            embed.set_footer(**footer)
        if row.get("author_name"):
            author = {"name": str(row["author_name"])}
            if row.get("author_icon_url"):
                author["icon_url"] = str(row["author_icon_url"])
            embed.set_author(**author)
        return embed

    async def get_row(self, ctx, name):
        name = self.name_ok(name)
        if not name:
            await ctx.send(view=notice("Embed names must be 1–16 characters with no spaces."), ephemeral=True)
            return None
        row = await database.async_get_custom_embed(ctx.guild.id, name)
        if not row:
            await ctx.send(view=notice(f"Embed {name} does not exist."), ephemeral=True)
        return row

    @commands.hybrid_group(name="embed", aliases=["embeds"], description="Create and manage reusable server embeds.", invoke_without_command=True, with_app_command=False)
    @has_mod_permission()
    async def embed(self, ctx):
        await ctx.send(view=notice("Use embed create, list, show, edit, or delete."), ephemeral=bool(ctx.interaction))

    @embed.command(name="create", description="Create a reusable named embed.")
    @has_mod_permission()
    async def create(self, ctx, name: str):
        name = self.name_ok(name)
        if not name:
            await ctx.send(view=notice("Use 1–16 letters, numbers, underscores, or hyphens with no spaces."), ephemeral=True)
            return
        if len(await database.async_list_custom_embeds(ctx.guild.id)) >= 5:
            await ctx.send(view=notice("This server has reached the five-embed limit."), ephemeral=True)
            return
        if not await database.async_create_custom_embed(ctx.guild.id, name):
            await ctx.send(view=notice("That embed already exists."), ephemeral=True)
            return
        await _refresh_embed_name_cache(ctx.guild.id)
        await ctx.send(view=notice(f"Created {name}. Edit it with embed edit all {name}."), ephemeral=True)

    @embed.command(name="list", description="List reusable server embeds.")
    @has_mod_permission()
    async def list_embeds(self, ctx):
        rows = await database.async_list_custom_embeds(ctx.guild.id)
        await ctx.send(view=SimpleLayout("## EMBEDS\n" + ("\n".join("- " + r["name"] for r in rows) if rows else "No embeds created.")), ephemeral=bool(ctx.interaction))

    @embed.command(name="show", description="Preview a reusable embed.")
    @app_commands.autocomplete(name=embed_name_autocomplete)
    @has_mod_permission()
    async def show(self, ctx, name: str):
        row = await self.get_row(ctx, name)
        if row:
            await ctx.send(embed=self.make(row), allowed_mentions=discord.AllowedMentions.none())

    @embed.command(name="delete", description="Delete a reusable embed.")
    @app_commands.autocomplete(name=embed_name_autocomplete)
    @has_mod_permission()
    async def delete(self, ctx, name: str):
        name = self.name_ok(name)
        if not name or not await database.async_delete_custom_embed(ctx.guild.id, name):
            await ctx.send(view=notice("That embed does not exist."), ephemeral=True)
            return
        await _refresh_embed_name_cache(ctx.guild.id)
        await ctx.send(view=notice(f"Deleted {name}."), ephemeral=True)

    @embed.group(name="edit", description="Edit a reusable embed property.", invoke_without_command=True)
    @has_mod_permission()
    async def edit(self, ctx):
        await ctx.send(view=notice("Available: author, color, description, footer, image, thumbnail, timestamp, title, all."), ephemeral=True)

    async def update(self, ctx, name, field, value):
        row = await self.get_row(ctx, name)
        if not row:
            return
        if field == "color":
            value = value.strip().lstrip("#")
            if value.casefold() == "off":
                value = None
            elif not re.fullmatch(r"[0-9a-fA-F]{6}", value):
                await ctx.send(view=notice("Use a six-digit hex color such as #5865f2."), ephemeral=True)
                return
            else:
                value = value.lower()
        elif field.endswith("_url"):
            if value.casefold() in {"off", "none"}:
                value = None
            elif not URL_RE.match(value):
                await ctx.send(view=notice("Use a valid http(s) URL or off."), ephemeral=True)
                return
        elif field != "use_timestamp":
            value = None if value.casefold() in {"off", "none"} else value.replace("{newline}", "\n")
        updated = await database.async_update_custom_embed(ctx.guild.id, row["name"], field, value)
        await ctx.send(
            content="Embed updated.",
            embed=self.make(updated),
            allowed_mentions=discord.AllowedMentions.none(),
            ephemeral=bool(ctx.interaction),
        )

    @edit.command(name="title", description="Edit the embed title.")
    @app_commands.autocomplete(name=embed_name_autocomplete)
    @has_mod_permission()
    async def title(self, ctx, name: str, *, value: str = "off"):
        await self.update(ctx, name, "title", value)

    @edit.command(name="description", description="Edit the embed description.")
    @app_commands.autocomplete(name=embed_name_autocomplete)
    @has_mod_permission()
    async def description(self, ctx, name: str, *, value: str = "off"):
        await self.update(ctx, name, "description", value)

    @edit.command(name="color", description="Edit the embed color.")
    @app_commands.autocomplete(name=embed_name_autocomplete)
    @has_mod_permission()
    async def color(self, ctx, name: str, value: str):
        await self.update(ctx, name, "color", value)

    @edit.command(name="image", description="Edit the main image.")
    @app_commands.autocomplete(name=embed_name_autocomplete)
    @has_mod_permission()
    async def image(self, ctx, name: str, value: str = "off", attachment: discord.Attachment = None):
        if attachment:
            value = attachment.url
        await self.update(ctx, name, "image_url", value)

    @edit.command(name="thumbnail", description="Edit the thumbnail.")
    @app_commands.autocomplete(name=embed_name_autocomplete)
    @has_mod_permission()
    async def thumbnail(self, ctx, name, value: str = "off", attachment: discord.Attachment = None):
        if attachment:
            value = attachment.url
        await self.update(ctx, name, "thumbnail_url", value)

    @edit.command(name="footer", description="Edit footer text.")
    @app_commands.autocomplete(name=embed_name_autocomplete)
    @has_mod_permission()
    async def footer(self, ctx, name: str, *, value: str = "off"):
        await self.update(ctx, name, "footer", value)

    @edit.command(name="author", description="Edit author text.")
    @app_commands.autocomplete(name=embed_name_autocomplete)
    @has_mod_permission()
    async def author(self, ctx, name: str, *, value: str = "off"):
        await self.update(ctx, name, "author_name", value)

    @edit.command(name="timestamp", description="Enable or disable the timestamp.")
    @app_commands.autocomplete(name=embed_name_autocomplete)
    @has_mod_permission()
    async def timestamp(self, ctx, name: str, enabled: bool):
        await self.update(ctx, name, "use_timestamp", enabled)

    @edit.command(name="all", description="Edit properties with key=value pairs separated by |.")
    @app_commands.autocomplete(name=embed_name_autocomplete)
    @has_mod_permission()
    async def all_properties(self, ctx, name: str, *, values: str):
        row = await self.get_row(ctx, name)
        if not row:
            return
        fields = {"title": "title", "description": "description", "color": "color", "image": "image_url", "thumbnail": "thumbnail_url", "footer": "footer", "timestamp": "use_timestamp"}
        updated = row
        for part in values.split("|"):
            if "=" not in part:
                continue
            key, value = [x.strip() for x in part.split("=", 1)]
            field = fields.get(key.casefold())
            if field:
                if field == "use_timestamp":
                    value = value.casefold() in {"true", "yes", "on", "1"}
                updated = await self.update_silent(ctx, row["name"], field, value)
        await ctx.send(
            content="Embed updated.",
            embed=self.make(updated),
            allowed_mentions=discord.AllowedMentions.none(),
            ephemeral=bool(ctx.interaction),
        )

    async def update_silent(self, ctx, name, field, value):
        if field == "color":
            value = value.strip().lstrip("#").lower()
        elif field.endswith("_url"):
            value = None if value.casefold() in {"off", "none"} else value
        elif field != "use_timestamp":
            value = None if value.casefold() in {"off", "none"} else value.replace("{newline}", "\n")
        return await database.async_update_custom_embed(ctx.guild.id, name, field, value)


    async def _app_allowed(self, interaction):
        if interaction.guild and (
            interaction.user.guild_permissions.manage_guild
            or interaction.user.guild_permissions.administrator
        ):
            return True
        if not interaction.response.is_done():
            await interaction.response.send_message(
                "You need Manage Server to manage embeds.",
                ephemeral=True,
            )
        return False

    async def _app_begin(self, interaction, *, ephemeral=True):
        if not await self._app_allowed(interaction):
            return False
        await interaction.response.defer(ephemeral=ephemeral)
        return True

    async def _app_send(self, interaction, *args, **kwargs):
        return await interaction.followup.send(*args, **kwargs)

    async def _app_update(self, interaction, name: str, field: str, value):
        if not await self._app_begin(interaction):
            return
        name = self.name_ok(name)
        row = await database.async_get_custom_embed(interaction.guild.id, name) if name else None
        if not row:
            await self._app_send(interaction, "That embed does not exist.", ephemeral=True)
            return
        if field == "color":
            value = value.strip().lstrip("#")
            if value.casefold() == "off":
                value = None
            elif not re.fullmatch(r"[0-9a-fA-F]{6}", value):
                await self._app_send(interaction, "Use a six-digit hex color.", ephemeral=True)
                return
        elif field.endswith("_url"):
            if value.casefold() in {"off", "none"}:
                value = None
            elif not URL_RE.match(value):
                await self._app_send(interaction, "Use a valid http(s) URL or off.", ephemeral=True)
                return
        elif field != "use_timestamp":
            value = None if value.casefold() in {"off", "none"} else value.replace("{newline}", "\n")
        updated = await database.async_update_custom_embed(interaction.guild.id, name, field, value)
        await self._app_send(
            interaction,
            content="Embed updated.",
            embed=self.make(updated),
            allowed_mentions=discord.AllowedMentions.none(),
            ephemeral=True,
        )

    @slash_embed.command(name="create", description="Create a reusable named embed.")
    async def _app_create(self, interaction: discord.Interaction, name: str):
        if not await self._app_begin(interaction):
            return
        name = self.name_ok(name)
        if not name:
            await self._app_send(
                interaction,
                "Embed names must be 1–16 characters with no spaces.",
                ephemeral=True,
            )
            return
        if len(await database.async_list_custom_embeds(interaction.guild.id)) >= 5:
            await self._app_send(
                interaction,
                "This server has reached the five-embed limit.",
                ephemeral=True,
            )
            return
        if not await database.async_create_custom_embed(interaction.guild.id, name):
            await self._app_send(interaction, "That embed already exists.", ephemeral=True)
            return
        await self._app_send(interaction, "Embed created.", ephemeral=True)

    @slash_embed.command(name="list", description="List reusable embeds.")
    async def _app_list(self, interaction: discord.Interaction):
        if not await self._app_begin(interaction):
            return
        rows = await database.async_list_custom_embeds(interaction.guild.id)
        _embed_name_cache[interaction.guild.id] = [
            str(row.get("name") or "").strip()
            for row in rows
            if row.get("name") and NAME_RE.fullmatch(str(row["name"]).strip())
        ]
        await self._app_send(
            interaction,
            view=SimpleLayout(
                "## EMBEDS\n"
                + ("\n".join("- " + row["name"] for row in rows) if rows else "No embeds created.")
            ),
            ephemeral=True,
        )

    @slash_embed.command(name="show", description="Preview a reusable embed.")
    @app_commands.autocomplete(name=embed_name_autocomplete)
    async def _app_show(self, interaction: discord.Interaction, name: str):
        if not await self._app_begin(interaction, ephemeral=False):
            return
        name = self.name_ok(name)
        row = await database.async_get_custom_embed(interaction.guild.id, name) if name else None
        if not row:
            await self._app_send(interaction, "That embed does not exist.", ephemeral=True)
            return
        await self._app_send(
            interaction,
            embed=self.make(row),
            allowed_mentions=discord.AllowedMentions.none(),
        )

    @slash_embed.command(name="delete", description="Delete a reusable embed.")
    @app_commands.autocomplete(name=embed_name_autocomplete)
    async def _app_delete(self, interaction: discord.Interaction, name: str):
        if not await self._app_begin(interaction):
            return
        if not await database.async_delete_custom_embed(interaction.guild.id, name):
            await self._app_send(interaction, "That embed does not exist.", ephemeral=True)
            return
        await self._app_send(interaction, "Embed deleted.", ephemeral=True)

    async def _app_edit_simple(self, interaction, name: str, value: str, field: str):
        await self._app_update(interaction, name, field, value)

    @slash_edit.command(name="title", description="Edit title.")
    @app_commands.autocomplete(name=embed_name_autocomplete)
    async def _app_edit_title(self, interaction: discord.Interaction, name: str, value: str = "off"):
        await self._app_edit_simple(interaction, name, value, "title")

    @slash_edit.command(name="description", description="Edit description.")
    @app_commands.autocomplete(name=embed_name_autocomplete)
    async def _app_edit_description(self, interaction: discord.Interaction, name: str, value: str = "off"):
        await self._app_edit_simple(interaction, name, value, "description")

    @slash_edit.command(name="color", description="Edit color.")
    @app_commands.autocomplete(name=embed_name_autocomplete)
    async def _app_edit_color(self, interaction: discord.Interaction, name: str, value: str):
        await self._app_edit_simple(interaction, name, value, "color")

    @slash_edit.command(name="image", description="Edit image URL.")
    @app_commands.autocomplete(name=embed_name_autocomplete)
    async def _app_edit_image(self, interaction: discord.Interaction, name: str, value: str = "off"):
        await self._app_edit_simple(interaction, name, value, "image_url")

    @slash_edit.command(name="thumbnail", description="Edit thumbnail URL.")
    @app_commands.autocomplete(name=embed_name_autocomplete)
    async def _app_edit_thumbnail(self, interaction: discord.Interaction, name: str, value: str = "off"):
        await self._app_edit_simple(interaction, name, value, "thumbnail_url")

    @slash_edit.command(name="footer", description="Edit footer.")
    @app_commands.autocomplete(name=embed_name_autocomplete)
    async def _app_edit_footer(self, interaction: discord.Interaction, name: str, value: str = "off"):
        await self._app_edit_simple(interaction, name, value, "footer")

    @slash_edit.command(name="author", description="Edit author.")
    @app_commands.autocomplete(name=embed_name_autocomplete)
    async def _app_edit_author(self, interaction: discord.Interaction, name: str, value: str = "off"):
        await self._app_edit_simple(interaction, name, value, "author_name")

    @slash_edit.command(name="timestamp", description="Toggle timestamp.")
    @app_commands.autocomplete(name=embed_name_autocomplete)
    async def _app_edit_timestamp(self, interaction: discord.Interaction, name: str, enabled: bool):
        await self._app_update(interaction, name, "use_timestamp", enabled)

    @slash_edit.command(name="all", description="Edit using key=value pairs separated by |.")
    @app_commands.autocomplete(name=embed_name_autocomplete)
    async def _app_edit_all(self, interaction: discord.Interaction, name: str, values: str):
        if not await self._app_begin(interaction):
            return
        name = self.name_ok(name)
        row = await database.async_get_custom_embed(interaction.guild.id, name) if name else None
        if not row:
            await self._app_send(interaction, "That embed does not exist.", ephemeral=True)
            return
        fields = {
            "title": "title",
            "description": "description",
            "color": "color",
            "image": "image_url",
            "thumbnail": "thumbnail_url",
            "footer": "footer",
            "timestamp": "use_timestamp",
        }
        updated = row
        for part in values.split("|"):
            if "=" not in part:
                continue
            key, value = [item.strip() for item in part.split("=", 1)]
            field = fields.get(key.casefold())
            if field:
                if field == "use_timestamp":
                    value = value.casefold() in {"true", "yes", "on", "1"}
                updated = await database.async_update_custom_embed(interaction.guild.id, name, field, value)
        await self._app_send(
            interaction,
            content="Embed updated.",
            embed=self.make(updated),
            allowed_mentions=discord.AllowedMentions.none(),
            ephemeral=True,
        )

async def setup(bot):
    await bot.add_cog(EmbedsCog(bot))
