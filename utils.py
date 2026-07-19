"""
utils.py
--------
Shared helper functions for the welcome/leave system:

- format_message(): replaces {variables} in a template with real values.
  Supports the full variable set shared with the dashboard's Variables
  page (see amrk-dashboard/backend/src/services/variables.ts — keep
  both lists in sync if you add one).
- build_embed(): builds a fully customized embed from a settings dict
  (color, title, author, footer, thumbnail, image, timestamp, fields)
  exactly as configured on the dashboard's Welcome/Leave Embed Editor.
- has_manage_permissions(): permission check for configuration commands.
- safe_get_channel(): fetches a channel without ever raising if it's
  missing, deleted, or the bot lacks access.
"""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Any, Optional

import discord
from discord import app_commands

import config


def _format_relative(past: datetime) -> str:
    """Turn a past datetime into a human string like '4 years ago'."""
    now = datetime.now(timezone.utc)
    days = (now - past).days
    if days < 1:
        return "today"
    if days < 30:
        return f"{days} day{'s' if days != 1 else ''} ago"
    months = days // 30
    if months < 12:
        return f"{months} month{'s' if months != 1 else ''} ago"
    years = months // 12
    return f"{years} year{'s' if years != 1 else ''} ago"


def format_message(template: str, member: discord.Member) -> str:
    """
    Replace all supported {variable} placeholders in `template` with
    real values derived from `member` and their guild. Mirrors the
    dashboard's TypeScript formatMessage() exactly - keep both in sync.
    """
    guild = member.guild
    now = datetime.now(timezone.utc)

    created_ts = f"<t:{int(member.created_at.timestamp())}:D>"
    joined_ts = (
        f"<t:{int(member.joined_at.timestamp())}:D>" if member.joined_at else "just now"
    )

    # Best-effort extras. These rely on the bot's member/guild cache and
    # may be approximate if the bot lacks Presence Intent or hasn't
    # fully chunked members yet - they degrade gracefully rather than
    # raising if the data isn't available.
    owner = guild.owner if guild else None
    online_count = (
        sum(1 for m in guild.members if m.status != discord.Status.offline)
        if guild and guild.members
        else guild.member_count if guild else 0
    )
    bot_count = sum(1 for m in guild.members if m.bot) if guild and guild.members else 0

    replacements = {
        "{user}": member.mention,
        "{username}": str(member.name),
        "{displayname}": member.display_name,
        "{userid}": str(member.id),
        "{server}": guild.name if guild else "this server",
        "{servername}": guild.name if guild else "this server",
        "{servercount}": str(guild.member_count) if guild else "?",
        "{membercount}": str(guild.member_count) if guild else "?",
        "{created}": created_ts,
        "{joined}": joined_ts,
        "{joindate}": joined_ts,
        "{owner}": owner.display_name if owner else "Unknown",
        "{ownerid}": str(guild.owner_id) if guild and guild.owner_id else "Unknown",
        "{boostcount}": str(guild.premium_subscription_count) if guild else "0",
        "{boostlevel}": str(guild.premium_tier) if guild else "0",
        "{onlinecount}": str(online_count),
        "{botcount}": str(bot_count),
        "{day}": now.strftime("%d"),
        "{month}": now.strftime("%m"),
        "{year}": now.strftime("%Y"),
        "{time}": now.strftime("%H:%M"),
        "{date}": now.strftime("%Y-%m-%d"),
        "{accountage}": _format_relative(member.created_at),
    }

    formatted = template
    for placeholder, value in replacements.items():
        formatted = formatted.replace(placeholder, value)
    return formatted


def build_embed(settings: dict[str, Any], text: str, *, is_welcome: bool) -> discord.Embed:
    """
    Build a fully customized embed from a welcome/leave settings dict,
    matching every option exposed on the dashboard's Embed Editor:
    color, title, author, footer, thumbnail, image, timestamp, fields.
    Falls back to sensible defaults for anything left blank.
    """
    color_hex = (settings.get("embedColor") or ("#2ECC71" if is_welcome else "#E74C3C")).lstrip("#")
    color = discord.Color(int(color_hex, 16))

    title = settings.get("embedTitle") or ("🎉 New Member!" if is_welcome else "👋 Goodbye!")

    embed = discord.Embed(description=text, color=color, title=title)

    author_name = settings.get("embedAuthorName")
    if author_name:
        embed.set_author(name=author_name, icon_url=settings.get("embedAuthorIcon") or None)

    footer_text = settings.get("embedFooterText") or config.BOT_FOOTER
    embed.set_footer(text=footer_text, icon_url=settings.get("embedFooterIcon") or None)

    thumbnail = settings.get("embedThumbnail")
    embed.set_thumbnail(url=thumbnail) if thumbnail else None

    image = settings.get("embedImage")
    embed.set_image(url=image) if image else None

    if settings.get("embedTimestamp"):
        embed.timestamp = datetime.now(timezone.utc)

    for field in settings.get("embedFields") or []:
        embed.add_field(
            name=field.get("name", "\u200b"),
            value=field.get("value", "\u200b"),
            inline=bool(field.get("inline", False)),
        )

    return embed


def build_ping_content(settings: dict[str, Any], member: discord.Member) -> Optional[str]:
    """
    Build the plain-text mention prefix (if any) based on the ping
    toggles in `settings`. Embeds don't trigger notification pings on
    their own, so this content is sent alongside the embed (or
    prepended to plain text) whenever a ping option is enabled.
    """
    mentions = []
    if settings.get("pingUser"):
        mentions.append(member.mention)
    if settings.get("pingRoleId"):
        mentions.append(f"<@&{settings['pingRoleId']}>")
    if settings.get("pingEveryone"):
        mentions.append("@everyone")
    return " ".join(mentions) if mentions else None


def build_allowed_mentions(settings: dict[str, Any]) -> discord.AllowedMentions:
    """Only allow the specific pings the settings explicitly enabled."""
    return discord.AllowedMentions(
        everyone=bool(settings.get("pingEveryone")),
        users=True,
        roles=bool(settings.get("pingRoleId")),
    )


def has_manage_permissions() -> app_commands.check:
    """
    Reusable slash-command check requiring Manage Server permission.
    Administrator automatically satisfies this too, since Discord
    grants every permission (including Manage Server) to admins.
    """
    return app_commands.checks.has_permissions(manage_guild=True)


async def safe_get_channel(
    guild: discord.Guild, channel_id: Optional[int]
) -> Optional[discord.TextChannel]:
    """
    Look up a text channel by ID without ever raising. Returns None if
    the ID is missing, the channel was deleted, or the bot lacks
    access - callers should treat None as "silently skip sending".
    """
    if channel_id is None:
        return None

    channel = guild.get_channel(int(channel_id))
    if channel is None:
        try:
            channel = await guild.fetch_channel(int(channel_id))
        except (discord.NotFound, discord.Forbidden, discord.HTTPException):
            return None

    if not isinstance(channel, discord.TextChannel):
        return None

    return channel
