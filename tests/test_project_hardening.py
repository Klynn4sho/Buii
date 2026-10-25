import ast
import re
import subprocess
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


class ProjectHardeningTests(unittest.TestCase):
    def test_dashboard_has_no_inline_script_or_event_handlers(self):
        html = (ROOT / "web_static" / "index.html").read_text()
        self.assertNotRegex(html, r"<script(?![^>]*src=)[^>]*>")
        self.assertNotRegex(html, r"\son(?:click|input|change|submit|load|keydown|keyup)=")
        self.assertIn('<script src="./js/app.js?v=', html)

    def test_frontend_escapes_html_and_uses_safe_dom_for_api_values(self):
        js = (ROOT / "web_static" / "js" / "app.js").read_text()
        self.assertIn("function escapeHTML(value)", js)
        self.assertIn("textContent = join.user_name", js)
        self.assertIn("textContent = command.description", js)
        # The only remaining innerHTML assignment is the controlled helper used
        # for ranking markup whose interpolated values are escaped first.
        self.assertEqual(js.count("innerHTML = html"), 1)
        self.assertNotIn("onclick=", js)

    def test_dashboard_session_stays_small_and_guilds_are_live(self):
        api = (ROOT / "web" / "api.py").read_text()
        bridge = (ROOT / "web" / "bridge.py").read_text()
        app = (ROOT / "web" / "app.py").read_text()
        self.assertIn("session.clear()", api)
        self.assertIn("get_user_manageable_guilds", api)
        self.assertNotIn('session["manageable_guilds"] = manageable', api)
        self.assertIn("async def get_user_manageable_guilds", bridge)
        self.assertIn('SESSION_COOKIE_NAME="buii_session"', app)
        self.assertIn('SESSION_COOKIE_PATH="/"', app)

    def test_music_card_controls_and_statuses_are_wired(self):
        views = (ROOT / "views" / "music_views.py").read_text()
        helpers = (ROOT / "core" / "helpers.py").read_text()
        music = (ROOT / "cogs" / "music.py").read_text()
        utils = (ROOT / "core" / "music_utils.py").read_text()
        self.assertIn("class LyricsButton", views)
        self.assertIn("fetch_lyrics", views)
        self.assertIn("ephemeral=True", views)
        self.assertIn("_requester_text", views)
        self.assertIn('status: str = "open"', helpers)
        self.assertIn("ADDED TO PLAYLIST", helpers)
        self.assertNotIn("rectangle([0, 0, 8 * SCALE", helpers)
        self.assertIn("refresh_song_message", music)
        self.assertIn("async def fetch_lyrics", utils)

    def test_live_permission_and_config_validation_are_wired(self):
        api = (ROOT / "web" / "api.py").read_text()
        bridge = (ROOT / "web" / "bridge.py").read_text()
        self.assertIn("verify_guild_manager", api)
        self.assertIn("validate_guild_config_ids", api)
        self.assertIn("await guild.fetch_member(user_id)", bridge)
        self.assertIn("isinstance(channel, discord.TextChannel)", bridge)

    def test_growth_analytics_casts_text_timestamps(self):
        db = (ROOT / "core" / "database.py").read_text()
        self.assertIn("join_date::timestamptz >= NOW() - INTERVAL '24 hours'", db)
        self.assertIn("join_date::timestamptz >= NOW() - INTERVAL '7 days'", db)

    def test_music_leaderboard_is_paginated(self):
        db = (ROOT / "core" / "database.py").read_text()
        views = (ROOT / "views" / "music_views.py").read_text()
        music = (ROOT / "cogs" / "music.py").read_text()
        self.assertIn("if limit is not None:", db)
        self.assertIn("PAGE_SIZE = 10", views)
        self.assertIn("on_next_page", views)
        self.assertIn("limit=None", music)

    def test_command_suggestion_buttons_acknowledge_and_report_failures(self):
        main = (ROOT / "main.py").read_text()
        self.assertIn("interaction.response.defer(thinking=True)", main)
        self.assertIn("asyncio.wait_for(ctx.invoke(target), timeout=25)", main)
        self.assertIn("interaction.followup.send", main)

    def test_preview_ack_and_invite_diagnostics_are_wired(self):
        views = (ROOT / "views" / "music_views.py").read_text()
        growth = (ROOT / "cogs" / "growth.py").read_text()
        db = (ROOT / "core" / "database.py").read_text()
        manifest = (ROOT / "web" / "commands_manifest.py").read_text()
        self.assertIn("Sending audio preview", views)
        self.assertIn("async_get_invite_code_detail", growth)
        self.assertIn("changed_invites", growth)
        self.assertIn("ambiguous", growth)
        self.assertIn("def _raw_get_invite_code_detail", db)
        self.assertIn('"name": "inviteinfo"', manifest)

    def test_unnecessary_mentions_are_suppressed(self):
        music = (ROOT / "cogs" / "music.py").read_text()
        growth = (ROOT / "cogs" / "growth.py").read_text()
        self.assertIn("display_name = member.display_name", music)
        self.assertIn("AllowedMentions.none()", music)
        self.assertIn("Posted by **{requester.display_name}**", music)
        self.assertIn("alert_role_mention", growth)
        self.assertIn("AllowedMentions(users=True, roles=True)", growth)

    def test_recent_joins_are_limited_in_sql(self):
        db = (ROOT / "core" / "database.py").read_text()
        self.assertIn("def _raw_get_joins_in_range(guild_id, start_dt=None, limit=None, newest_first=False)", db)
        self.assertIn('query += " LIMIT %s"', db)
        api = (ROOT / "web" / "api.py").read_text()
        self.assertIn("limit=limit, newest_first=True", api)

    def test_dashboard_command_manifest_covers_new_commands(self):
        manifest = (ROOT / "web" / "commands_manifest.py").read_text()
        for command in (
            "analytics", "userinfo", "memberhistory", "serverinfo",
            "diagnostics", "storage", "spotify", "musicprofile",
        ):
            self.assertRegex(manifest, rf'"name": "{command}"')
        self.assertNotRegex(manifest, r'\{"name": "myratings"')
        self.assertIn('"server": "Server Information"', manifest)

    def test_production_server_and_security_headers(self):
        main = (ROOT / "main.py").read_text()
        app = (ROOT / "web" / "app.py").read_text()
        self.assertIn("from waitress import serve", main)
        self.assertIn('script-src \'self\'', app)
        self.assertIn('X-Content-Type-Options', app)
        self.assertIn('frame-ancestors \'none\'', app)

    def test_oauth_does_not_force_silent_authorization(self):
        oauth = (ROOT / "web" / "oauth.py").read_text()
        self.assertNotIn('"prompt": "none"', oauth)

    def test_development_bypass_is_disabled_in_production(self):
        config = (ROOT / "core" / "config.py").read_text()
        self.assertIn('APP_ENV != "production" and _bypass_raw', config)

    def test_requirements_are_pinned(self):
        lines = [line.strip() for line in (ROOT / "requirements.txt").read_text().splitlines() if line.strip() and not line.startswith("#")]
        self.assertTrue(lines)
        for line in lines:
            self.assertRegex(line, r"^[A-Za-z0-9_.-]+==[^=]+$")

    def test_server_features_are_wired_and_sticky_messages_are_removed(self):
        cog = (ROOT / "cogs" / "server_features.py").read_text()
        main = (ROOT / "main.py").read_text()
        db = (ROOT / "core" / "database.py").read_text()
        manifest = (ROOT / "web" / "commands_manifest.py").read_text()
        self.assertNotIn("sticky", cog.lower())
        self.assertNotIn("sticky_", db)
        self.assertIn('aliases=["br"]', cog)
        self.assertIn("booster_role_config", db)
        self.assertIn('"cogs.server_features"', main)
        self.assertNotIn('"name": "stickmessage"', manifest)
        self.assertRegex(manifest, r'"name": "boosterrole".*"aliases": \["br"\]')

    def test_server_management_features_are_wired(self):
        database = (ROOT / "core" / "database.py").read_text()
        features = (ROOT / "cogs" / "server_features.py").read_text()
        moderation = (ROOT / "cogs" / "moderation.py").read_text()
        growth = (ROOT / "cogs" / "growth.py").read_text()
        main = (ROOT / "main.py").read_text()
        api = (ROOT / "web" / "api.py").read_text()
        self.assertIn("server_messages", database)
        self.assertIn("moderation_actions", database)
        self.assertIn('name="create"', features)
        self.assertIn('name="list"', features)
        self.assertIn('name="delete"', features)
        self.assertIn('name="bans"', moderation)
        self.assertIn('name="welcome"', growth)
        self.assertIn('name="leave"', growth)
        self.assertIn('"cogs.moderation"', main)
        self.assertIn("/api/guilds/<guild_id>/features", api)
        self.assertIn("/api/guilds/<guild_id>/moderation-history", api)

    def test_music_utilities_are_single_source_and_parse_deezer_links(self):
        music = (ROOT / "core" / "music_utils.py").read_text()
        self.assertEqual(music.count("def find_music_link("), 1)
        self.assertIn('re.search(r"/track/(\\d+)", url)', music)

    def test_embed_configuration_validates_and_checks_saved_rows(self):
        api = (ROOT / "web" / "api.py").read_text()
        growth = (ROOT / "cogs" / "growth.py").read_text()
        self.assertIn("_validate_embed_patch", api)
        self.assertIn("Embed not found.", api)
        self.assertIn("async_get_custom_embed", growth)
        self.assertIn("Saved embed", growth)

    def test_pool_release_resets_transactions(self):
        pool = (ROOT / "core" / "db" / "pool.py").read_text()
        self.assertIn("conn.rollback()", pool)
        self.assertIn("db_pool.putconn(conn, close=close)", pool)
        self.assertIn("Database pool acquisition waited", pool)
        self.assertIn("Database pool exhausted", pool)

    def test_layout_summaries_use_real_newlines(self):
        for relative in ("cogs/server_features.py", "cogs/moderation.py"):
            source = (ROOT / relative).read_text()
            self.assertNotIn('SimpleLayout("\\\\n".join(lines))', source)
            self.assertIn('SimpleLayout("\\n".join(lines))', source)

    def test_manifest_has_no_duplicate_command_names(self):
        manifest = (ROOT / "web" / "commands_manifest.py").read_text()
        names = re.findall(r'\{"name": "([^"]+)"', manifest)
        self.assertEqual(len(names), len(set(names)))

    def test_embed_autocomplete_is_bounded_and_edits_return_previews(self):
        embeds = (ROOT / "cogs" / "embeds.py").read_text()
        self.assertIn("asyncio.create_task(_refresh_embed_name_cache(guild_id))", embeds)
        self.assertIn("on_ready", embeds)
        self.assertGreaterEqual(embeds.count('embed=self.make(updated)'), 3)
        self.assertIn('content="Embed updated."', embeds)

    def test_embed_names_are_normalized_and_previews_have_safe_fallbacks(self):
        embeds = (ROOT / "cogs" / "embeds.py").read_text()
        self.assertIn('name = (name or "").strip()', embeds)
        self.assertIn('description=description or " "', embeds)
        self.assertIn('if name else None', embeds)

    def test_embed_update_returns_named_columns_for_preview_rendering(self):
        database = (ROOT / "core" / "database.py").read_text()
        self.assertIn("cursor = conn.cursor(cursor_factory=RealDictCursor)", database)
        self.assertIn('"RETURNING *"', database)

    def test_bans_command_treats_first_user_as_target(self):
        moderation = (ROOT / "cogs" / "moderation.py").read_text()
        self.assertIn("self, ctx: commands.Context, member: discord.User = None,", moderation)
        self.assertIn("target_user_id=member.id if member else None", moderation)

    def test_editor_has_toggleable_split_preview_panels(self):
        html = (ROOT / "web_static" / "index.html").read_text()
        js = (ROOT / "web_static" / "js" / "app.js").read_text()
        css = (ROOT / "web_static" / "style.css").read_text()
        self.assertIn('data-editor-mode="embed"', html)
        self.assertIn('data-editor-mode="component"', html)
        self.assertIn('editor-embed-panel', js)
        self.assertIn('editor-component-panel', js)
        self.assertIn(".editor-split", css)

    def test_component_editor_offers_common_components_and_theme_accent(self):
        html = (ROOT / "web_static" / "index.html").read_text()
        css = (ROOT / "web_static" / "style.css").read_text()
        js = (ROOT / "web_static" / "js" / "app.js").read_text()
        for item in ("text", "separator", "button", "section", "container"):
            self.assertIn(f'data-component-add="{item}"', html)
        self.assertIn("background: var(--accent)", css)
        self.assertIn("function addStudioComponent(type)", js)
        self.assertIn("component-live-preview", html)

    def test_visual_component_builder_hides_raw_json_and_embed_hex(self):
        html = (ROOT / "web_static" / "index.html").read_text()
        js = (ROOT / "web_static" / "js" / "app.js").read_text()
        self.assertIn('id="studioComponentItems"', html)
        self.assertIn('class="component-json-source" hidden', html)
        self.assertIn("function renderStudioComponentPreview(value)", js)
        self.assertIn("--embed-preview-color", js)

    def test_nested_component_containers_remain_while_sticky_messages_are_removed(self):
        html = (ROOT / "web_static" / "index.html").read_text()
        js = (ROOT / "web_static" / "js" / "app.js").read_text()
        css = (ROOT / "web_static" / "style.css").read_text()
        features = (ROOT / "cogs" / "server_features.py").read_text()
        manifest = (ROOT / "web" / "commands_manifest.py").read_text()
        self.assertIn("function renderStudioComponentItem", js)
        self.assertIn("item.items.push", js)
        self.assertIn("path.concat(index)", js)
        self.assertNotIn("featureWelcomeContent", html)
        self.assertNotIn("featureLeaveContent", html)
        self.assertIn("Choose whether a plain-text welcome message is sent and where.", html)
        self.assertIn('<select id="featureWelcomeMode"><option>off</option><option>text</option></select>', html)
        self.assertNotIn("featureStickyChannels", html + js)
        self.assertNotIn("saveStickyChannels", js)
        self.assertNotIn("stickmessage", manifest)
        self.assertNotIn("sticky", features.lower())
        self.assertIn('id="configGrid"', html)
        self.assertIn("appendStudioComponentPreview(container, child)", js)
        self.assertIn("border-left: 1px solid var(--line)", css)

    def test_python_files_parse(self):
        for path in ROOT.rglob("*.py"):
            if "__pycache__" in path.parts:
                continue
            ast.parse(path.read_text(), filename=str(path))

    def test_app_js_parses(self):
        result = subprocess.run(
            ["node", "--check", str(ROOT / "web_static" / "js" / "app.js")],
            capture_output=True,
            text=True,
        )
        self.assertEqual(result.returncode, 0, result.stderr)


if __name__ == "__main__":
    unittest.main()
