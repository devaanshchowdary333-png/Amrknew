"""
amrkbot.py
----------
Main entrypoint for AMRK Bot -- a focused Discord bot that ONLY handles
welcome and leave (goodbye/thank-you) messages, per-server, with
slash commands for configuration AND full compatibility with the
AMRK Dashboard (shared PostgreSQL database — see /amrk-dashboard).

Run with:
    python amrkbot.py

Project layout:
    amrkbot.py    - this file (bot setup, events, slash commands)
    config.py     - environment loading + constants
    database.py   - async PostgreSQL data access (shared with dashboard)
    utils.py      - message formatting, embeds, permission helpers
    .env          - holds DISCORD_TOKEN + DATABASE_URL
"""

import asyncio

import discord
from discord import app_commands
from discord.ext import commands

import config
import database
import utils
import autorole
import welcomecard
import antispam

# ---------------------------------------------------------------------------
# Intents
# ---------------------------------------------------------------------------
# We need the "members" privileged intent to receive on_member_join and
# on_member_remove events. This must ALSO be enabled in the Discord
# Developer Portal under Bot -> Privileged Gateway Intents.
intents = discord.Intents.default()
intents.members = True


class AmrkBot(commands.Bot):
    """
    Custom Bot subclass. Using a subclass (rather than a bare commands.Bot
    instance) gives us a clean place to hook startup logic via
    setup_hook(), and keeps the door open for adding more structure
    (e.g. cogs) later without reshaping this file.
    """

    def __init__(self) -> None:
        super().__init__(
            command_prefix="!",  # Unused (we're slash-command only) but required.
            intents=intents,
            help_command=None,
        )

    async def setup_hook(self) -> None:
        """
        Called automatically once, before the bot connects to the
        gateway. This is the correct place to initialize resources
        (like the database) and sync slash commands.
        """
        await database.init_db()

        if config.TEST_GUILD_ID:
            guild_obj = discord.Object(id=int(config.TEST_GUILD_ID))
            self.tree.copy_global_to(guild=guild_obj)
            synced = await self.tree.sync(guild=guild_obj)
            config.logger.info(
                "Synced %d slash commands to test guild %s.", len(synced), config.TEST_GUILD_ID
            )
        else:
            synced = await self.tree.sync()
            config.logger.info("Synced %d slash commands globally.", len(synced))


bot = AmrkBot()

# Register slash commands from each feature module. Each module's
# setup() function only adds commands to bot.tree - it doesn't touch
# events, so this is purely additive and can't affect existing
# welcome/leave commands defined further below.
autorole.setup(bot)
welcomecard.setup(bot)
antispam.setup(bot)


# ---------------------------------------------------------------------------
# Lifecycle events
# ---------------------------------------------------------------------------
@bot.event
async def on_ready() -> None:
    config.logger.info("Logged in as %s (ID: %s)", bot.user, bot.user.id)
    config.logger.info("Connected to %d guild(s).", len(bot.guilds))
    await bot.change_presence(
        activity=discord.Activity(type=discord.ActivityType.watching, name="new members join")
    )


@bot.event
async def on_guild_join(guild: discord.Guild) -> None:
    """Ensure default settings rows exist as soon as the bot joins a server."""
    owner_id = guild.owner_id
    await database.ensure_guild(
        guild.id, name=guild.name, icon=guild.icon.key if guild.icon else None,
        owner_id=owner_id, member_count=guild.member_count,
    )
    config.logger.info("Joined new guild: %s (%s)", guild.name, guild.id)


@bot.event
async def on_message(message: discord.Message) -> None:
    """
    Fired for every message the bot can see. This bot is slash-command
    only (no prefix commands are registered), so unlike the discord.py
    default we don't need to call process_commands() here - we only
    need this hook for the Anti-Spam system.
    """
    await antispam.handle_message(message)


async def _auto_delete_later(message: discord.Message, seconds: int) -> None:
    """Background task: delete a sent message after a delay, quietly."""
    try:
        await asyncio.sleep(seconds)
        await message.delete()
    except (discord.NotFound, discord.Forbidden, discord.HTTPException):
        pass


# ---------------------------------------------------------------------------
# Welcome / Leave events
# ---------------------------------------------------------------------------
@bot.event
async def on_member_join(member: discord.Member) -> None:
    """
    Fired whenever a member joins any guild the bot is in.

    Three independent systems run here, each fully gated behind its
    own `enabled` flag so none of them affect servers that haven't
    opted in:
      1. Auto-Role assignment (new)
      2. The welcome message itself (existing behavior, unchanged)
      3. The Welcome Card image (new) - attached to the welcome
         message when both are enabled, or sent alone if the text
         welcome message is disabled but the card isn't.
    Each is wrapped so a failure in one never prevents the others.
    """
    # --- Auto-Role (independent of the welcome message entirely) -----
    await autorole.handle_member_join(member)

    # --- Welcome message + optional Welcome Card ----------------------
    try:
        settings = await database.get_welcome_settings(member.guild.id)
        card_file = await welcomecard.handle_member_join(member)

        if not settings["enabled"]:
            # Text/embed welcome is off. If a card was generated (card
            # system enabled independently), still send it alone so
            # enabling only the card works as its own feature.
            if card_file is not None:
                channel = await utils.safe_get_channel(member.guild, settings.get("channelId"))
                if channel is not None:
                    await channel.send(content=f"{member.mention} 🎉", file=card_file)
            return

        # Optional join delay - re-check membership afterward in case
        # they left again before the delay elapsed.
        delay = settings.get("joinDelaySeconds") or 0
        if delay > 0:
            await asyncio.sleep(delay)
            if member.guild.get_member(member.id) is None:
                return
            # Regenerate the card after the delay in case anything
            # about the member (e.g. avatar) changed while waiting.
            card_file = await welcomecard.handle_member_join(member)

        channel = await utils.safe_get_channel(member.guild, settings.get("channelId"))
        if channel is None:
            config.logger.warning(
                "Welcome channel missing/inaccessible in guild %s.", member.guild.id
            )
        else:
            text = utils.format_message(settings["message"], member)
            ping_content = utils.build_ping_content(settings, member)
            allowed_mentions = utils.build_allowed_mentions(settings)

            if settings["useEmbed"]:
                embed = utils.build_embed(settings, text, is_welcome=True)
                sent = await channel.send(
                    content=ping_content, embed=embed, allowed_mentions=allowed_mentions,
                    file=card_file if card_file else discord.utils.MISSING,
                )
            else:
                content = f"{ping_content}\n{text}" if ping_content else text
                sent = await channel.send(
                    content, allowed_mentions=allowed_mentions,
                    file=card_file if card_file else discord.utils.MISSING,
                )

            await database.increment_welcome_sent(member.guild.id)

            if settings.get("autoDelete") and settings.get("autoDeleteSeconds", 0) > 0:
                asyncio.create_task(_auto_delete_later(sent, settings["autoDeleteSeconds"]))

        # Optional DM to the new member, independent of the channel send.
        if settings.get("dmOnJoin"):
            try:
                text = utils.format_message(settings["message"], member)
                if settings["useEmbed"]:
                    await member.send(embed=utils.build_embed(settings, text, is_welcome=True))
                else:
                    await member.send(text)
            except discord.Forbidden:
                config.logger.info(
                    "Could not DM %s on join (DMs likely closed).", member.id
                )

    except discord.Forbidden:
        config.logger.warning(
            "Missing permission to send welcome message in guild %s.", member.guild.id
        )
    except Exception as error:  # noqa: BLE001 - defensive: never crash the bot
        config.logger.error("Error sending welcome message: %s", error)


@bot.event
async def on_member_remove(member: discord.Member) -> None:
    """
    Fired whenever a member leaves (or is removed from) any guild the
    bot is in. Sends the configured leave/thank-you message if enabled.
    """
    try:
        settings = await database.get_leave_settings(member.guild.id)
        if not settings["enabled"]:
            return

        channel = await utils.safe_get_channel(member.guild, settings.get("channelId"))
        if channel is None:
            config.logger.warning(
                "Leave channel missing/inaccessible in guild %s.", member.guild.id
            )
            return

        text = utils.format_message(settings["message"], member)
        ping_content = utils.build_ping_content(settings, member)
        allowed_mentions = utils.build_allowed_mentions(settings)

        if settings["useEmbed"]:
            embed = utils.build_embed(settings, text, is_welcome=False)
            sent = await channel.send(
                content=ping_content, embed=embed, allowed_mentions=allowed_mentions
            )
        else:
            content = f"{ping_content}\n{text}" if ping_content else text
            sent = await channel.send(content, allowed_mentions=allowed_mentions)

        await database.increment_leave_sent(member.guild.id)

        if settings.get("autoDelete") and settings.get("autoDeleteSeconds", 0) > 0:
            asyncio.create_task(_auto_delete_later(sent, settings["autoDeleteSeconds"]))

    except discord.Forbidden:
        config.logger.warning(
            "Missing permission to send leave message in guild %s.", member.guild.id
        )
    except Exception as error:  # noqa: BLE001 - defensive: never crash the bot
        config.logger.error("Error sending leave message: %s", error)


# ---------------------------------------------------------------------------
# Global slash command error handler
# ---------------------------------------------------------------------------
@bot.tree.error
async def on_app_command_error(
    interaction: discord.Interaction, error: app_commands.AppCommandError
) -> None:
    if isinstance(error, app_commands.MissingPermissions):
        message = (
            "🚫 You need **Administrator** or **Manage Server** permission "
            "to use this command."
        )
    elif isinstance(error, app_commands.CommandOnCooldown):
        message = f"⏳ This command is on cooldown. Try again in {error.retry_after:.1f}s."
    else:
        message = "⚠️ Something went wrong while running that command."
        config.logger.error("Unhandled app command error: %s", error)

    if interaction.response.is_done():
        await interaction.followup.send(message, ephemeral=True)
    else:
        await interaction.response.send_message(message, ephemeral=True)


# ---------------------------------------------------------------------------
# /setup
# ---------------------------------------------------------------------------
@bot.tree.command(name="setup", description="Start the initial welcome/leave setup for this server.")
@utils.has_manage_permissions()
@app_commands.checks.cooldown(1, 5.0)
async def setup_command(interaction: discord.Interaction) -> None:
    guild = interaction.guild
    await database.ensure_guild(
        guild.id, name=guild.name, icon=guild.icon.key if guild.icon else None,
        owner_id=guild.owner_id, member_count=guild.member_count,
    )

    embed = discord.Embed(
        title="✅ AMRK Bot Setup",
        description=(
            "Your server is ready to configure! Default messages have "
            "been applied. Use the commands below, or manage everything "
            "visually from the **AMRK Dashboard** (advanced options like "
            "join delay, DM-on-join, auto-delete, pings, and full embed "
            "styling are only available there):\n\n"
            "**Welcome System**\n"
            "`/setwelcomechannel` – choose the welcome channel\n"
            "`/setwelcomemessage` – customize the welcome text\n"
            "`/togglewelcome` – turn welcome messages on/off\n\n"
            "**Leave System**\n"
            "`/setleavechannel` – choose the leave channel\n"
            "`/setleavemessage` – customize the leave text\n"
            "`/toggleleave` – turn leave messages on/off\n\n"
            "**Utilities**\n"
            "`/preview welcome` or `/preview leave` – preview a message\n"
            "`/test welcome` or `/test leave` – send a live test message\n"
            "`/reset welcome` or `/reset leave` – restore the default text"
        ),
        color=config.EMBED_COLOR,
    )
    embed.set_footer(text=config.BOT_FOOTER)
    await interaction.response.send_message(embed=embed, ephemeral=True)


# ---------------------------------------------------------------------------
# Channel configuration commands
# ---------------------------------------------------------------------------
@bot.tree.command(name="setwelcomechannel", description="Set the channel used for welcome messages.")
@app_commands.describe(channel="The text channel where welcome messages will be sent.")
@utils.has_manage_permissions()
async def set_welcome_channel(interaction: discord.Interaction, channel: discord.TextChannel) -> None:
    old = (await database.get_welcome_settings(interaction.guild_id)).get("channelId")
    await database.set_welcome_channel(interaction.guild_id, channel.id)
    await database.log_activity(
        interaction.guild_id, interaction.user.id, "welcome.settings.update",
        field="channelId", old_value=old, new_value=str(channel.id),
    )
    await interaction.response.send_message(f"✅ Welcome channel set to {channel.mention}.", ephemeral=True)


@bot.tree.command(name="setleavechannel", description="Set the channel used for leave (thank-you) messages.")
@app_commands.describe(channel="The text channel where leave messages will be sent.")
@utils.has_manage_permissions()
async def set_leave_channel(interaction: discord.Interaction, channel: discord.TextChannel) -> None:
    old = (await database.get_leave_settings(interaction.guild_id)).get("channelId")
    await database.set_leave_channel(interaction.guild_id, channel.id)
    await database.log_activity(
        interaction.guild_id, interaction.user.id, "leave.settings.update",
        field="channelId", old_value=old, new_value=str(channel.id),
    )
    await interaction.response.send_message(f"✅ Leave channel set to {channel.mention}.", ephemeral=True)


# ---------------------------------------------------------------------------
# Message configuration commands
# ---------------------------------------------------------------------------
@bot.tree.command(name="setwelcomemessage", description="Set a custom welcome message.")
@app_commands.describe(
    message="The welcome message. Supports {user}, {username}, {displayname}, {userid}, "
    "{server}, {servercount}, {created}, {joined}, and more (see /preview or the dashboard).",
    as_embed="Send this message as an embed instead of plain text.",
)
@utils.has_manage_permissions()
async def set_welcome_message(interaction: discord.Interaction, message: str, as_embed: bool = False) -> None:
    old = (await database.get_welcome_settings(interaction.guild_id)).get("message")
    await database.set_welcome_message(interaction.guild_id, message)
    await database.set_welcome_embed(interaction.guild_id, as_embed)
    await database.log_activity(
        interaction.guild_id, interaction.user.id, "welcome.settings.update",
        field="message", old_value=old, new_value=message,
    )
    await interaction.response.send_message(
        "✅ Welcome message updated. Use `/preview welcome` to see how it looks.", ephemeral=True
    )


@bot.tree.command(name="setleavemessage", description="Set a custom leave (thank-you) message.")
@app_commands.describe(
    message="The leave message. Supports {user}, {username}, {displayname}, {userid}, "
    "{server}, {servercount}, {created}, {joined}, and more (see /preview or the dashboard).",
    as_embed="Send this message as an embed instead of plain text.",
)
@utils.has_manage_permissions()
async def set_leave_message(interaction: discord.Interaction, message: str, as_embed: bool = False) -> None:
    old = (await database.get_leave_settings(interaction.guild_id)).get("message")
    await database.set_leave_message(interaction.guild_id, message)
    await database.set_leave_embed(interaction.guild_id, as_embed)
    await database.log_activity(
        interaction.guild_id, interaction.user.id, "leave.settings.update",
        field="message", old_value=old, new_value=message,
    )
    await interaction.response.send_message(
        "✅ Leave message updated. Use `/preview leave` to see how it looks.", ephemeral=True
    )


# ---------------------------------------------------------------------------
# Toggle commands
# ---------------------------------------------------------------------------
@bot.tree.command(name="togglewelcome", description="Enable or disable welcome messages.")
@utils.has_manage_permissions()
async def toggle_welcome(interaction: discord.Interaction) -> None:
    new_state = await database.toggle_welcome(interaction.guild_id)
    await database.log_activity(
        interaction.guild_id, interaction.user.id, "welcome.settings.update",
        field="enabled", old_value=str(not new_state), new_value=str(new_state),
    )
    status = "enabled ✅" if new_state else "disabled ❌"
    await interaction.response.send_message(f"Welcome messages are now **{status}**.", ephemeral=True)


@bot.tree.command(name="toggleleave", description="Enable or disable leave messages.")
@utils.has_manage_permissions()
async def toggle_leave(interaction: discord.Interaction) -> None:
    new_state = await database.toggle_leave(interaction.guild_id)
    await database.log_activity(
        interaction.guild_id, interaction.user.id, "leave.settings.update",
        field="enabled", old_value=str(not new_state), new_value=str(new_state),
    )
    status = "enabled ✅" if new_state else "disabled ❌"
    await interaction.response.send_message(f"Leave messages are now **{status}**.", ephemeral=True)


# ---------------------------------------------------------------------------
# /preview welcome | leave
# ---------------------------------------------------------------------------
preview_group = app_commands.Group(name="preview", description="Preview the welcome or leave message.")


@preview_group.command(name="welcome", description="Preview the current welcome message.")
@utils.has_manage_permissions()
async def preview_welcome(interaction: discord.Interaction) -> None:
    settings = await database.get_welcome_settings(interaction.guild_id)
    text = utils.format_message(settings["message"], interaction.user)

    if settings["useEmbed"]:
        embed = utils.build_embed(settings, text, is_welcome=True)
        await interaction.response.send_message(content="**Preview (embed style):**", embed=embed, ephemeral=True)
    else:
        await interaction.response.send_message(f"**Preview (text style):**\n{text}", ephemeral=True)


@preview_group.command(name="leave", description="Preview the current leave message.")
@utils.has_manage_permissions()
async def preview_leave(interaction: discord.Interaction) -> None:
    settings = await database.get_leave_settings(interaction.guild_id)
    text = utils.format_message(settings["message"], interaction.user)

    if settings["useEmbed"]:
        embed = utils.build_embed(settings, text, is_welcome=False)
        await interaction.response.send_message(content="**Preview (embed style):**", embed=embed, ephemeral=True)
    else:
        await interaction.response.send_message(f"**Preview (text style):**\n{text}", ephemeral=True)


bot.tree.add_command(preview_group)


# ---------------------------------------------------------------------------
# /test welcome | leave
# ---------------------------------------------------------------------------
test_group = app_commands.Group(name="test", description="Send a live test welcome or leave message.")


@test_group.command(name="welcome", description="Send a real test welcome message to the configured channel.")
@utils.has_manage_permissions()
async def test_welcome(interaction: discord.Interaction) -> None:
    settings = await database.get_welcome_settings(interaction.guild_id)
    channel = await utils.safe_get_channel(interaction.guild, settings.get("channelId"))

    if channel is None:
        await interaction.response.send_message(
            "⚠️ No valid welcome channel is set. Use `/setwelcomechannel` first.", ephemeral=True
        )
        return

    try:
        text = utils.format_message(settings["message"], interaction.user)
        allowed_mentions = utils.build_allowed_mentions(settings)
        if settings["useEmbed"]:
            embed = utils.build_embed(settings, text, is_welcome=True)
            await channel.send(embed=embed, allowed_mentions=allowed_mentions)
        else:
            await channel.send(text, allowed_mentions=allowed_mentions)
        await database.increment_welcome_sent(interaction.guild_id)
    except discord.Forbidden:
        await interaction.response.send_message(
            f"🚫 I don't have permission to send messages in {channel.mention}. "
            "Check that my role has **View Channel** and **Send Messages** "
            "permissions there (including any channel-specific overwrites).",
            ephemeral=True,
        )
        return
    except discord.HTTPException as error:
        await interaction.response.send_message(f"⚠️ Discord rejected the message: {error}", ephemeral=True)
        return

    await interaction.response.send_message(f"✅ Test welcome message sent to {channel.mention}.", ephemeral=True)


@test_group.command(name="leave", description="Send a real test leave message to the configured channel.")
@utils.has_manage_permissions()
async def test_leave(interaction: discord.Interaction) -> None:
    settings = await database.get_leave_settings(interaction.guild_id)
    channel = await utils.safe_get_channel(interaction.guild, settings.get("channelId"))

    if channel is None:
        await interaction.response.send_message(
            "⚠️ No valid leave channel is set. Use `/setleavechannel` first.", ephemeral=True
        )
        return

    try:
        text = utils.format_message(settings["message"], interaction.user)
        allowed_mentions = utils.build_allowed_mentions(settings)
        if settings["useEmbed"]:
            embed = utils.build_embed(settings, text, is_welcome=False)
            await channel.send(embed=embed, allowed_mentions=allowed_mentions)
        else:
            await channel.send(text, allowed_mentions=allowed_mentions)
        await database.increment_leave_sent(interaction.guild_id)
    except discord.Forbidden:
        await interaction.response.send_message(
            f"🚫 I don't have permission to send messages in {channel.mention}. "
            "Check that my role has **View Channel** and **Send Messages** "
            "permissions there (including any channel-specific overwrites).",
            ephemeral=True,
        )
        return
    except discord.HTTPException as error:
        await interaction.response.send_message(f"⚠️ Discord rejected the message: {error}", ephemeral=True)
        return

    await interaction.response.send_message(f"✅ Test leave message sent to {channel.mention}.", ephemeral=True)


bot.tree.add_command(test_group)


# ---------------------------------------------------------------------------
# /reset welcome | leave
# ---------------------------------------------------------------------------
reset_group = app_commands.Group(name="reset", description="Reset the welcome or leave message to default.")


@reset_group.command(name="welcome", description="Reset the welcome message to the default text.")
@utils.has_manage_permissions()
async def reset_welcome(interaction: discord.Interaction) -> None:
    await database.reset_welcome_message(interaction.guild_id)
    await database.log_activity(
        interaction.guild_id, interaction.user.id, "welcome.settings.reset",
        field="message", new_value=config.DEFAULT_WELCOME_MESSAGE,
    )
    await interaction.response.send_message("♻️ Welcome message reset to default.", ephemeral=True)


@reset_group.command(name="leave", description="Reset the leave message to the default text.")
@utils.has_manage_permissions()
async def reset_leave(interaction: discord.Interaction) -> None:
    await database.reset_leave_message(interaction.guild_id)
    await database.log_activity(
        interaction.guild_id, interaction.user.id, "leave.settings.reset",
        field="message", new_value=config.DEFAULT_LEAVE_MESSAGE,
    )
    await interaction.response.send_message("♻️ Leave message reset to default.", ephemeral=True)


bot.tree.add_command(reset_group)


# ---------------------------------------------------------------------------
# Entrypoint
# ---------------------------------------------------------------------------
def main() -> None:
    config.validate_config()
    config.logger.info("Starting AMRK Bot...")
    bot.run(config.DISCORD_TOKEN, log_handler=None)


if __name__ == "__main__":
    main()
