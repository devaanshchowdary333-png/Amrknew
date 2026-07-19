"""
welcomecard.py
---------------
Welcome Card Generator: renders a Pillow-composited image (background +
member avatar + username + server name + member count) sent alongside
the welcome message when enabled.

Configuration (background upload, colors, positions) is managed
primarily from the AMRK Dashboard's Welcome Card Designer page, since
uploading an image file is much more natural there than through a
slash command. This module is deliberately "render-only" from the
bot's side: it reads whatever `welcome_card_settings` row the
dashboard (or the defaults) produced and turns it into an image.

A couple of small slash commands are still included for people who
only use the bot without the dashboard (`/togglewelcomecard`,
`/resetwelcomecard`), following the same setup(bot) pattern as the
other new modules.
"""

from __future__ import annotations

import io
from typing import Any, Optional

import aiohttp
import discord
from discord import app_commands
from PIL import Image, ImageDraw, ImageFont, ImageOps

import config
import database
import utils

CARD_WIDTH = 960
CARD_HEIGHT = 320
AVATAR_SIZE = 160


def _hex_to_rgb(hex_color: str) -> tuple[int, int, int]:
    """Convert '#RRGGBB' to an (r, g, b) tuple, defaulting to white on bad input."""
    try:
        h = hex_color.lstrip("#")
        return tuple(int(h[i : i + 2], 16) for i in (0, 2, 4))
    except (ValueError, IndexError):
        return (255, 255, 255)


def _default_background() -> Image.Image:
    """
    Procedurally generate a pleasant default gradient background so the
    bot never depends on shipping a static image asset. Used whenever
    `backgroundUrl` is not set (or reset via /resetwelcomecard).
    """
    img = Image.new("RGB", (CARD_WIDTH, CARD_HEIGHT))
    top = (30, 40, 70)
    bottom = (15, 20, 40)
    for y in range(CARD_HEIGHT):
        ratio = y / CARD_HEIGHT
        r = int(top[0] + (bottom[0] - top[0]) * ratio)
        g = int(top[1] + (bottom[1] - top[1]) * ratio)
        b = int(top[2] + (bottom[2] - top[2]) * ratio)
        ImageDraw.Draw(img).line([(0, y), (CARD_WIDTH, y)], fill=(r, g, b))
    return img


async def _fetch_background(url: str) -> Optional[Image.Image]:
    """
    Download and decode a background image from `url`. Returns None
    (rather than raising) on any failure, so a broken/unreachable URL
    falls back to the default background instead of crashing the join
    event.
    """
    try:
        async with aiohttp.ClientSession() as session:
            async with session.get(url, timeout=aiohttp.ClientTimeout(total=10)) as resp:
                if resp.status != 200:
                    return None
                data = await resp.read()
        img = Image.open(io.BytesIO(data)).convert("RGB")
        return ImageOps.fit(img, (CARD_WIDTH, CARD_HEIGHT))
    except Exception as error:  # noqa: BLE001 - any failure just falls back to default
        config.logger.warning("Failed to load welcome card background: %s", error)
        return None


async def _fetch_avatar(member: discord.Member) -> Image.Image:
    """Download the member's avatar and return it as a circular-masked image."""
    avatar_asset = member.display_avatar.with_size(256).with_format("png")
    data = await avatar_asset.read()
    avatar = Image.open(io.BytesIO(data)).convert("RGBA").resize((AVATAR_SIZE, AVATAR_SIZE))

    mask = Image.new("L", (AVATAR_SIZE, AVATAR_SIZE), 0)
    ImageDraw.Draw(mask).ellipse((0, 0, AVATAR_SIZE, AVATAR_SIZE), fill=255)
    circular = Image.new("RGBA", (AVATAR_SIZE, AVATAR_SIZE))
    circular.paste(avatar, (0, 0), mask=mask)
    return circular


def _position_to_xy(position: str, settings: dict[str, Any], is_avatar: bool) -> tuple[int, int]:
    """
    Turn a position preset ('left'/'center'/'right' for avatar,
    'top'/'center'/'bottom' for text) into pixel coordinates, honoring
    explicit X/Y overrides from the settings if present.
    """
    if is_avatar:
        override_x, override_y = settings.get("avatarX"), settings.get("avatarY")
        y = (CARD_HEIGHT - AVATAR_SIZE) // 2
        presets = {
            "left": (60, y),
            "center": ((CARD_WIDTH - AVATAR_SIZE) // 2, y),
            "right": (CARD_WIDTH - AVATAR_SIZE - 60, y),
        }
        x, y = presets.get(position, presets["center"])
    else:
        override_x, override_y = settings.get("textX"), settings.get("textY")
        presets = {
            "top": (CARD_WIDTH // 2, 50),
            "center": (CARD_WIDTH // 2, CARD_HEIGHT // 2 + 70),
            "bottom": (CARD_WIDTH // 2, CARD_HEIGHT - 60),
        }
        x, y = presets.get(position, presets["bottom"])

    if override_x is not None:
        x = override_x
    if override_y is not None:
        y = override_y
    return x, y


async def generate_welcome_card(member: discord.Member, settings: dict[str, Any]) -> discord.File:
    """
    Render the full welcome card for `member` using `settings` (a row
    from welcome_card_settings) and return it as a ready-to-send
    discord.File named 'welcome-card.png'.
    """
    background_url = settings.get("backgroundUrl")
    background = await _fetch_background(background_url) if background_url else None
    if background is None:
        background = _default_background()

    canvas = background.convert("RGBA")

    # Darken slightly for text legibility regardless of the background image.
    overlay = Image.new("RGBA", canvas.size, (0, 0, 0, 90))
    canvas = Image.alpha_composite(canvas, overlay)

    avatar = await _fetch_avatar(member)
    avatar_x, avatar_y = _position_to_xy(settings.get("avatarPosition", "center"), settings, is_avatar=True)
    canvas.paste(avatar, (avatar_x, avatar_y), avatar)

    draw = ImageDraw.Draw(canvas)
    font_size = settings.get("fontSize", 36)
    title_font = ImageFont.load_default(size=font_size)
    subtitle_font = ImageFont.load_default(size=max(int(font_size * 0.55), 14))
    text_color = _hex_to_rgb(settings.get("textColor", "#FFFFFF"))

    text_x, text_y = _position_to_xy(settings.get("textPosition", "bottom"), settings, is_avatar=False)

    title = f"Welcome, {member.display_name}!"
    subtitle = f"{member.guild.name} • Member #{member.guild.member_count}"

    title_bbox = draw.textbbox((0, 0), title, font=title_font)
    subtitle_bbox = draw.textbbox((0, 0), subtitle, font=subtitle_font)
    title_w = title_bbox[2] - title_bbox[0]
    subtitle_w = subtitle_bbox[2] - subtitle_bbox[0]

    draw.text((text_x - title_w / 2, text_y - font_size), title, font=title_font, fill=text_color)
    draw.text(
        (text_x - subtitle_w / 2, text_y + 6),
        subtitle,
        font=subtitle_font,
        fill=text_color,
    )

    buffer = io.BytesIO()
    canvas.convert("RGB").save(buffer, format="PNG")
    buffer.seek(0)
    return discord.File(buffer, filename="welcome-card.png")


async def handle_member_join(member: discord.Member) -> Optional[discord.File]:
    """
    If welcome cards are enabled for this guild, generate one for the
    joining member. Returns None (never raises) if disabled or if
    generation fails for any reason, so a rendering bug never blocks
    the plain welcome message from sending.
    """
    try:
        settings = await database.get_welcome_card_settings(member.guild.id)
        if not settings["enabled"]:
            return None
        return await generate_welcome_card(member, settings)
    except Exception as error:  # noqa: BLE001 - never block the welcome message
        config.logger.error("Error generating welcome card: %s", error)
        return None


def setup(bot) -> None:
    """Register the Welcome Card slash commands onto the given bot instance."""

    @bot.tree.command(name="togglewelcomecard", description="Enable or disable the Welcome Card image.")
    @utils.has_manage_permissions()
    async def togglewelcomecard(interaction: discord.Interaction) -> None:
        new_state = await database.toggle_welcome_card(interaction.guild_id)
        await database.log_activity(
            interaction.guild_id, interaction.user.id, "welcomecard.settings.update",
            field="enabled", old_value=str(not new_state), new_value=str(new_state),
        )
        status = "enabled ✅" if new_state else "disabled ❌"
        await interaction.response.send_message(f"Welcome Card is now **{status}**.", ephemeral=True)

    @bot.tree.command(name="resetwelcomecard", description="Reset the Welcome Card to the default background and style.")
    @utils.has_manage_permissions()
    async def resetwelcomecard(interaction: discord.Interaction) -> None:
        await database.reset_welcome_card(interaction.guild_id)
        await database.log_activity(
            interaction.guild_id, interaction.user.id, "welcomecard.settings.reset",
        )
        await interaction.response.send_message("♻️ Welcome Card reset to the default background and style.", ephemeral=True)

    @bot.tree.command(name="previewwelcomecard", description="Preview the current Welcome Card design.")
    @utils.has_manage_permissions()
    async def previewwelcomecard(interaction: discord.Interaction) -> None:
        await interaction.response.defer(ephemeral=True)
        settings = await database.get_welcome_card_settings(interaction.guild_id)
        card = await generate_welcome_card(interaction.user, settings)
        await interaction.followup.send(
            content="**Preview:** (this is how your welcome card currently looks)",
            file=card,
            ephemeral=True,
        )
