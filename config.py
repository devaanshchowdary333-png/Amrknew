"""
config.py
---------
Central configuration for AMRK Bot.

Loads environment variables and defines constants shared across the
project. The bot now reads/writes the same PostgreSQL database as the
AMRK Dashboard (see /amrk-dashboard), so settings changed on either
side are instantly visible on the other.
"""

import os
import logging
from dotenv import load_dotenv

load_dotenv()

# ---------------------------------------------------------------------------
# Discord bot token
# ---------------------------------------------------------------------------
DISCORD_TOKEN = os.getenv("DISCORD_TOKEN")

# Optional: sync slash commands to one guild instantly during development.
TEST_GUILD_ID = os.getenv("TEST_GUILD_ID")

# ---------------------------------------------------------------------------
# Database (local SQLite file - no external service needed)
# ---------------------------------------------------------------------------
# Path to the SQLite database file. Defaults to "amrkbot.db" in the same
# folder as the bot. Override via .env if you want it stored elsewhere.
SQLITE_DB_PATH = os.getenv("SQLITE_DB_PATH", "amrkbot.db")

# ---------------------------------------------------------------------------
# Branding / cosmetic constants
# ---------------------------------------------------------------------------
EMBED_COLOR = 0x2ECC71
EMBED_COLOR_LEAVE = 0xE74C3C
BOT_FOOTER = "AMRK Bot • Welcome & Leave System"

# ---------------------------------------------------------------------------
# Default messages (must match the dashboard's defaults exactly - see
# amrk-dashboard/backend/src/routes/settings.ts)
# ---------------------------------------------------------------------------
DEFAULT_WELCOME_MESSAGE = (
    "🎉 Welcome {user} to **{server}**!\n"
    "You are member **#{servercount}**.\n"
    "We're happy to have you here!"
)

DEFAULT_LEAVE_MESSAGE = (
    "👋 Thank you **{username}** for being part of **{server}**.\n"
    "We wish you all the best!"
)

# ---------------------------------------------------------------------------
# Logging setup
# ---------------------------------------------------------------------------
def setup_logging() -> logging.Logger:
    logging.basicConfig(
        level=logging.INFO,
        format="[%(asctime)s] [%(levelname)s] %(name)s: %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
    )
    return logging.getLogger("amrkbot")


logger = setup_logging()


def validate_config() -> None:
    """Raise a clear error early if required configuration is missing."""
    if not DISCORD_TOKEN:
        raise RuntimeError(
            "DISCORD_TOKEN is missing. Please set it inside your .env file."
        )
