"""
antispam.py
------------
Complete Anti-Spam system: detects identical consecutive messages sent
within a configurable time window, times out the offending member,
deletes the spam, warns the user, and logs the action to a moderation
log channel.

Follows the same setup(bot) pattern as the other new feature modules.
Message tracking is kept in an in-memory dict (not the database) since
it's short-lived, high-frequency, per-process state — persisting it to
Postgres would add write load for no real benefit, and losing it on a
bot restart is harmless (worst case: one spam sequence isn't detected
across a restart boundary).
"""

from __future__ import annotations

import time
from dataclasses import dataclass
from datetime import timedelta
from typing import Optional

import discord
from discord import app_commands

import config
import database
import utils


@dataclass
class _LastMessage:
    content: str
    timestamp: float
    message: discord.Message
    repeat_count: int


# Keyed by (guild_id, user_id) -> the most recent message seen from them.
# This is intentionally simple (only remembers ONE previous message) since
# the requirement is specifically "identical CONSECUTIVE messages", not a
# broader spam-history analysis.
_recent_messages: dict[tuple[int, int], _LastMessage] = {}


def _is_ignored(message: discord.Message, settings: dict) -> bool:
    """Check every configured ignore condition, in cheapest-first order."""
    member = message.author

    if settings.get("ignoreAdmins", True) and member.guild_permissions.administrator:
        return True
    if str(message.channel.id) in settings.get("ignoredChannelIds", []):
        return True
    if str(member.id) in settings.get("ignoredUserIds", []):
        return True
    ignored_role_ids = set(settings.get("ignoredRoleIds", []))
    if ignored_role_ids and any(str(role.id) in ignored_role_ids for role in member.roles):
        return True
    return False


async def _send_warning(message: discord.Message, timeout_seconds: int) -> None:
    """DM the offending user (falling back to a channel reply) explaining the timeout."""
    minutes = max(timeout_seconds // 60, 1)
    warning = (
        f"⚠️ You were timed out for **{minutes} minute{'s' if minutes != 1 else ''}** in "
        f"**{message.guild.name}** for sending the same message repeatedly in a short time "
        "(anti-spam protection). Please avoid repeating messages quickly."
    )
    try:
        await message.author.send(warning)
    except discord.Forbidden:
        try:
            notice = await message.channel.send(f"{message.author.mention} {warning}")
            # Keep the channel tidy - remove the notice after a short delay.
            await notice.delete(delay=15)
        except discord.HTTPException:
            pass


async def _log_to_modlog(message: discord.Message, settings: dict, timeout_seconds: int) -> None:
    """Post an embed describing the timeout to the configured moderation log channel."""
    channel_id = settings.get("modLogChannelId")
    if not channel_id:
        return
    channel = await utils.safe_get_channel(message.guild, channel_id)
    if channel is None:
        return

    embed = discord.Embed(
        title="🛡️ Anti-Spam: Member Timed Out",
        color=config.EMBED_COLOR_LEAVE,
        description=(
            f"**Member:** {message.author.mention} (`{message.author.id}`)\n"
            f"**Channel:** {message.channel.mention}\n"
            f"**Timeout duration:** {timeout_seconds // 60} minute(s)\n"
            f"**Repeated message:** {discord.utils.escape_markdown(message.content[:500])}"
        ),
    )
    embed.set_footer(text=config.BOT_FOOTER)
    embed.timestamp = discord.utils.utcnow()
    try:
        await channel.send(embed=embed)
    except discord.Forbidden:
        config.logger.warning(
            "Missing permission to post to mod log channel in guild %s.", message.guild.id
        )


async def handle_message(message: discord.Message) -> None:
    """
    Main Anti-Spam entrypoint, called from amrkbot.py's on_message
    handler for every non-bot message in a guild. Cheap to call even
    when disabled (one settings lookup, cached-ish via the dict below
    only tracking state after we know it's enabled).
    """
    if message.author.bot or message.guild is None:
        return

    try:
        settings = await database.get_antispam_settings(message.guild.id)
        if not settings["enabled"]:
            return
        if _is_ignored(message, settings):
            return

        key = (message.guild.id, message.author.id)
        now = time.monotonic()
        previous = _recent_messages.get(key)

        time_window = settings["timeWindowSeconds"]
        repeat_limit = settings["repeatLimit"]

        if (
            previous is not None
            and previous.content == message.content
            and (now - previous.timestamp) <= time_window
        ):
            new_count = previous.repeat_count + 1
        else:
            new_count = 1

        _recent_messages[key] = _LastMessage(
            content=message.content, timestamp=now, message=message, repeat_count=new_count
        )

        if new_count < repeat_limit:
            return

        # Threshold reached - take action. Delete both the current and
        # the previous duplicate message if we can.
        timeout_seconds = settings["timeoutSeconds"]

        for msg in ({previous.message, message} if previous else {message}):
            try:
                await msg.delete()
            except (discord.NotFound, discord.Forbidden, discord.HTTPException):
                pass

        try:
            await message.author.timeout(
                discord.utils.utcnow() + timedelta(seconds=timeout_seconds),
                reason="AMRK Bot: Anti-Spam - repeated identical messages",
            )
        except discord.Forbidden:
            config.logger.warning(
                "Missing permission to timeout %s in guild %s.",
                message.author.id, message.guild.id,
            )
        except discord.HTTPException as error:
            config.logger.warning("Failed to timeout member for spam: %s", error)

        await _send_warning(message, timeout_seconds)
        await _log_to_modlog(message, settings, timeout_seconds)
        await database.increment_antispam_timeouts(message.guild.id)

        # Reset tracking for this user so we don't immediately re-trigger.
        _recent_messages.pop(key, None)

    except Exception as error:  # noqa: BLE001 - never let anti-spam crash message handling
        config.logger.error("Error in anti-spam handling: %s", error)


def setup(bot) -> None:
    """Register all Anti-Spam slash commands onto the given bot instance."""

    @bot.tree.command(name="toggleantispam", description="Enable or disable the Anti-Spam system.")
    @utils.has_manage_permissions()
    async def toggleantispam(interaction: discord.Interaction) -> None:
        new_state = await database.toggle_antispam(interaction.guild_id)
        await database.log_activity(
            interaction.guild_id, interaction.user.id, "antispam.settings.update",
            field="enabled", old_value=str(not new_state), new_value=str(new_state),
        )
        status = "enabled ✅" if new_state else "disabled ❌"
        await interaction.response.send_message(f"Anti-Spam system is now **{status}**.", ephemeral=True)

    @bot.tree.command(name="setspamlimit", description="Configure how many repeated messages trigger punishment.")
    @app_commands.describe(limit="Number of identical consecutive messages needed to trigger (minimum 2).")
    @utils.has_manage_permissions()
    async def setspamlimit(interaction: discord.Interaction, limit: app_commands.Range[int, 2, 10]) -> None:
        await database.set_antispam_limit(interaction.guild_id, limit)
        await database.log_activity(
            interaction.guild_id, interaction.user.id, "antispam.settings.update",
            field="repeatLimit", new_value=str(limit),
        )
        await interaction.response.send_message(f"✅ Spam trigger limit set to **{limit}** identical messages.", ephemeral=True)

    @bot.tree.command(name="setspamtime", description="Configure the detection time window (seconds).")
    @app_commands.describe(seconds="How many seconds apart repeated messages still count as spam.")
    @utils.has_manage_permissions()
    async def setspamtime(interaction: discord.Interaction, seconds: app_commands.Range[int, 5, 3600]) -> None:
        await database.set_antispam_time_window(interaction.guild_id, seconds)
        await database.log_activity(
            interaction.guild_id, interaction.user.id, "antispam.settings.update",
            field="timeWindowSeconds", new_value=str(seconds),
        )
        await interaction.response.send_message(f"✅ Detection time window set to **{seconds}** seconds.", ephemeral=True)

    @bot.tree.command(name="settimeout", description="Configure the timeout duration (seconds).")
    @app_commands.describe(seconds="How long a spamming member is timed out for.")
    @utils.has_manage_permissions()
    async def settimeout(interaction: discord.Interaction, seconds: app_commands.Range[int, 30, 2419200]) -> None:
        await database.set_antispam_timeout(interaction.guild_id, seconds)
        await database.log_activity(
            interaction.guild_id, interaction.user.id, "antispam.settings.update",
            field="timeoutSeconds", new_value=str(seconds),
        )
        await interaction.response.send_message(f"✅ Timeout duration set to **{seconds // 60}** minute(s).", ephemeral=True)

    @bot.tree.command(name="setmodlog", description="Configure the moderation log channel.")
    @app_commands.describe(channel="Channel where anti-spam actions will be logged.")
    @utils.has_manage_permissions()
    async def setmodlog(interaction: discord.Interaction, channel: discord.TextChannel) -> None:
        await database.set_antispam_modlog(interaction.guild_id, channel.id)
        await database.log_activity(
            interaction.guild_id, interaction.user.id, "antispam.settings.update",
            field="modLogChannelId", new_value=str(channel.id),
        )
        await interaction.response.send_message(f"✅ Moderation log channel set to {channel.mention}.", ephemeral=True)

    @bot.tree.command(name="antispamsettings", description="Display the current Anti-Spam configuration.")
    @utils.has_manage_permissions()
    async def antispamsettings(interaction: discord.Interaction) -> None:
        settings = await database.get_antispam_settings(interaction.guild_id)

        modlog_channel = None
        if settings.get("modLogChannelId"):
            modlog_channel = interaction.guild.get_channel(int(settings["modLogChannelId"]))

        embed = discord.Embed(
            title="🛡️ Anti-Spam Configuration",
            color=config.EMBED_COLOR if settings["enabled"] else config.EMBED_COLOR_LEAVE,
        )
        embed.add_field(name="Status", value="✅ Enabled" if settings["enabled"] else "❌ Disabled", inline=True)
        embed.add_field(name="Repeat Limit", value=str(settings["repeatLimit"]), inline=True)
        embed.add_field(name="Time Window", value=f"{settings['timeWindowSeconds']}s", inline=True)
        embed.add_field(name="Timeout Duration", value=f"{settings['timeoutSeconds'] // 60} min", inline=True)
        embed.add_field(name="Ignore Admins", value="Yes" if settings["ignoreAdmins"] else "No", inline=True)
        embed.add_field(
            name="Mod Log Channel",
            value=modlog_channel.mention if modlog_channel else "*Not set*",
            inline=True,
        )
        embed.add_field(name="Timeouts Issued", value=str(settings["timeoutsIssued"]), inline=True)
        embed.add_field(
            name="Ignored Channels", value=str(len(settings["ignoredChannelIds"])) + " channel(s)", inline=True
        )
        embed.add_field(
            name="Ignored Roles/Users",
            value=f"{len(settings['ignoredRoleIds'])} role(s), {len(settings['ignoredUserIds'])} user(s)",
            inline=True,
        )
        embed.set_footer(text=config.BOT_FOOTER)
        await interaction.response.send_message(embed=embed, ephemeral=True)

    @bot.tree.command(name="testantispam", description="Test the Anti-Spam configuration.")
    @utils.has_manage_permissions()
    async def testantispam(interaction: discord.Interaction) -> None:
        """
        Dry-run validation: confirms the bot has the permissions needed
        for anti-spam to actually work (Manage Messages to delete spam,
        Moderate Members to timeout, and access to the mod log channel)
        without actually punishing anyone.
        """
        settings = await database.get_antispam_settings(interaction.guild_id)
        me = interaction.guild.me

        checks = []
        checks.append(("Manage Messages (to delete spam)", me.guild_permissions.manage_messages))
        checks.append(("Moderate Members (to timeout)", me.guild_permissions.moderate_members))

        if settings.get("modLogChannelId"):
            channel = await utils.safe_get_channel(interaction.guild, settings["modLogChannelId"])
            checks.append(("Mod log channel accessible", channel is not None))
        else:
            checks.append(("Mod log channel configured", False))

        lines = [f"{'✅' if ok else '❌'} {label}" for label, ok in checks]
        all_ok = all(ok for _, ok in checks)

        embed = discord.Embed(
            title="🧪 Anti-Spam Test Results",
            description="\n".join(lines),
            color=config.EMBED_COLOR if all_ok else config.EMBED_COLOR_LEAVE,
        )
        embed.add_field(
            name="Current Rule",
            value=(
                f"{settings['repeatLimit']} identical messages within "
                f"{settings['timeWindowSeconds']}s → {settings['timeoutSeconds'] // 60} min timeout"
            ),
        )
        embed.set_footer(text=config.BOT_FOOTER)
        await interaction.response.send_message(embed=embed, ephemeral=True)
