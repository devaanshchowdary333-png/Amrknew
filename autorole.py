"""
autorole.py
------------
Complete Auto-Role system: automatically assigns configured roles to
new members (humans and bots tracked separately), plus the slash
commands to manage that configuration.

This module follows the same pattern as the rest of the project: it
doesn't import `bot` directly (avoiding circular imports with
amrkbot.py). Instead, amrkbot.py calls `autorole.setup(bot)` once,
right after creating the Bot instance, which registers all the slash
commands defined here onto that instance's command tree.

The actual "assign roles on join" logic is exposed as
`handle_member_join(member)`, which amrkbot.py's existing
on_member_join handler calls alongside the welcome message logic.
"""

from __future__ import annotations

import discord
from discord import app_commands

import config
import database
import utils


async def handle_member_join(member: discord.Member) -> None:
    """
    Assign every configured auto-role that applies to this member
    (humans get 'human'-flagged roles, bots get 'bot'-flagged roles).

    Safety checks, per the requirements:
      - Skip entirely if auto-role is disabled.
      - Skip a role the bot can no longer see (deleted since configured).
      - Skip a role positioned at or above the bot's own top role -
        Discord would reject the API call anyway, but we check first
        so we can log a clear, specific warning instead of a raw
        Forbidden/HTTPException.
      - Skip a role the member already has (duplicate assignment).
      - Any single role failing (permissions, rate limit, etc.) never
        stops the others from being attempted.
    """
    try:
        settings = await database.get_autorole_settings(member.guild.id)
        if not settings["enabled"] or not settings["roles"]:
            return

        applies_to = "bot" if member.bot else "human"
        role_ids = [r["roleId"] for r in settings["roles"] if r["appliesTo"] == applies_to]
        if not role_ids:
            return

        bot_top_role = member.guild.me.top_role
        roles_to_add = []

        for role_id_str in role_ids:
            role = member.guild.get_role(int(role_id_str))
            if role is None:
                config.logger.warning(
                    "Auto-role %s no longer exists in guild %s; skipping.",
                    role_id_str, member.guild.id,
                )
                continue
            if role in member.roles:
                continue  # already has it - ignore duplicate assignment
            if role >= bot_top_role:
                config.logger.warning(
                    "Auto-role '%s' is higher than or equal to my top role in guild %s; skipping.",
                    role.name, member.guild.id,
                )
                continue
            roles_to_add.append(role)

        if not roles_to_add:
            return

        if not member.guild.me.guild_permissions.manage_roles:
            config.logger.warning(
                "Missing Manage Roles permission in guild %s; cannot apply auto-roles.",
                member.guild.id,
            )
            return

        await member.add_roles(*roles_to_add, reason="AMRK Bot: Auto-Role on join")

    except discord.Forbidden:
        config.logger.warning(
            "Missing permission to assign auto-role(s) in guild %s.", member.guild.id
        )
    except Exception as error:  # noqa: BLE001 - never crash the join event
        config.logger.error("Error assigning auto-role(s): %s", error)


def setup(bot) -> None:
    """Register all Auto-Role slash commands onto the given bot instance."""

    @bot.tree.command(name="setautorole", description="Add an auto-role assigned to new members.")
    @app_commands.describe(
        role="The role to automatically assign.",
        applies_to="Whether this role applies to human members, bots, or both.",
    )
    @app_commands.choices(
        applies_to=[
            app_commands.Choice(name="Humans only", value="human"),
            app_commands.Choice(name="Bots only", value="bot"),
            app_commands.Choice(name="Both humans and bots", value="both"),
        ]
    )
    @utils.has_manage_permissions()
    async def setautorole(
        interaction: discord.Interaction,
        role: discord.Role,
        applies_to: app_commands.Choice[str] = None,
    ) -> None:
        target = applies_to.value if applies_to else "human"

        # Validate up front so the person gets a clear reason instead of
        # a silent no-op the next time someone joins.
        if role >= interaction.guild.me.top_role:
            await interaction.response.send_message(
                f"🚫 I can't assign **{role.name}** because it's higher than or equal to "
                "my own highest role. Move my role above it in Server Settings > Roles.",
                ephemeral=True,
            )
            return
        if not interaction.guild.me.guild_permissions.manage_roles:
            await interaction.response.send_message(
                "🚫 I don't have the **Manage Roles** permission in this server.", ephemeral=True
            )
            return

        if target == "both":
            await database.add_autorole(interaction.guild_id, role.id, "human")
            await database.add_autorole(interaction.guild_id, role.id, "bot")
        else:
            await database.add_autorole(interaction.guild_id, role.id, target)

        await database.log_activity(
            interaction.guild_id, interaction.user.id, "autorole.settings.update",
            field="roles", new_value=f"+{role.id} ({target})",
        )
        await interaction.response.send_message(
            f"✅ **{role.name}** will now be auto-assigned to "
            f"{'humans and bots' if target == 'both' else target + 's'}.",
            ephemeral=True,
        )

    @bot.tree.command(name="removeautorole", description="Remove an auto-role.")
    @app_commands.describe(role="The role to stop auto-assigning.")
    @utils.has_manage_permissions()
    async def removeautorole(interaction: discord.Interaction, role: discord.Role) -> None:
        removed = await database.remove_autorole(interaction.guild_id, role.id)
        if removed == 0:
            await interaction.response.send_message(
                f"⚠️ **{role.name}** wasn't configured as an auto-role.", ephemeral=True
            )
            return

        await database.log_activity(
            interaction.guild_id, interaction.user.id, "autorole.settings.update",
            field="roles", old_value=str(role.id), new_value="removed",
        )
        await interaction.response.send_message(f"✅ Removed **{role.name}** from auto-roles.", ephemeral=True)

    @bot.tree.command(name="listautoroles", description="Display all configured auto-roles.")
    @utils.has_manage_permissions()
    async def listautoroles(interaction: discord.Interaction) -> None:
        settings = await database.get_autorole_settings(interaction.guild_id)

        if not settings["roles"]:
            await interaction.response.send_message(
                "No auto-roles are configured yet. Use `/setautorole` to add one.", ephemeral=True
            )
            return

        human_roles = [r for r in settings["roles"] if r["appliesTo"] == "human"]
        bot_roles = [r for r in settings["roles"] if r["appliesTo"] == "bot"]

        def format_roles(roles: list) -> str:
            lines = []
            for r in roles:
                role_obj = interaction.guild.get_role(int(r["roleId"]))
                if role_obj:
                    lines.append(f"• {role_obj.mention}")
                else:
                    lines.append(f"• `{r['roleId']}` (deleted)")
            return "\n".join(lines) if lines else "*None configured*"

        embed = discord.Embed(
            title="🎭 Configured Auto-Roles",
            color=config.EMBED_COLOR,
            description=f"Status: {'✅ Enabled' if settings['enabled'] else '❌ Disabled'}",
        )
        embed.add_field(name="For Humans", value=format_roles(human_roles), inline=True)
        embed.add_field(name="For Bots", value=format_roles(bot_roles), inline=True)
        embed.set_footer(text=config.BOT_FOOTER)
        await interaction.response.send_message(embed=embed, ephemeral=True)

    @bot.tree.command(name="toggleautorole", description="Enable or disable the Auto-Role system.")
    @utils.has_manage_permissions()
    async def toggleautorole(interaction: discord.Interaction) -> None:
        new_state = await database.toggle_autorole(interaction.guild_id)
        await database.log_activity(
            interaction.guild_id, interaction.user.id, "autorole.settings.update",
            field="enabled", old_value=str(not new_state), new_value=str(new_state),
        )
        status = "enabled ✅" if new_state else "disabled ❌"
        await interaction.response.send_message(f"Auto-Role system is now **{status}**.", ephemeral=True)

    @bot.tree.command(name="testautorole", description="Test the Auto-Role configuration.")
    @utils.has_manage_permissions()
    async def testautorole(interaction: discord.Interaction) -> None:
        """
        Dry-run validation: checks every configured role for hierarchy
        and permission issues (without assigning anything to a real
        member), so an admin can catch misconfiguration proactively.
        """
        settings = await database.get_autorole_settings(interaction.guild_id)

        if not settings["roles"]:
            await interaction.response.send_message(
                "⚠️ No auto-roles configured yet. Use `/setautorole` first.", ephemeral=True
            )
            return

        bot_top_role = interaction.guild.me.top_role
        has_manage_roles = interaction.guild.me.guild_permissions.manage_roles

        lines = []
        for r in settings["roles"]:
            role_obj = interaction.guild.get_role(int(r["roleId"]))
            label = f"{r['appliesTo']}"
            if role_obj is None:
                lines.append(f"❌ `{r['roleId']}` ({label}) — role no longer exists")
            elif role_obj >= bot_top_role:
                lines.append(f"❌ {role_obj.mention} ({label}) — higher than my top role")
            elif not has_manage_roles:
                lines.append(f"⚠️ {role_obj.mention} ({label}) — I lack Manage Roles permission")
            else:
                lines.append(f"✅ {role_obj.mention} ({label}) — ready to assign")

        embed = discord.Embed(
            title="🧪 Auto-Role Test Results",
            description="\n".join(lines),
            color=config.EMBED_COLOR if has_manage_roles else config.EMBED_COLOR_LEAVE,
        )
        embed.set_footer(text=config.BOT_FOOTER)
        await interaction.response.send_message(embed=embed, ephemeral=True)
