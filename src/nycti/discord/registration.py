from __future__ import annotations

from typing import Any

from nycti.discord.actions import register_action_commands
from nycti.discord.channels import register_channel_commands
from nycti.discord.config import register_config_commands
from nycti.discord.core import register_core_commands
from nycti.discord.emojis import register_emoji_commands
from nycti.discord.help import register_help_command
from nycti.discord.logs import register_logs_command
from nycti.discord.memory import register_memory_commands
from nycti.discord.nicknames import register_nickname_commands
from nycti.discord.reminders import register_reminder_commands
from nycti.discord.testing import register_testing_commands

# Registration order is the slash-command sync order.
COMMAND_REGISTRARS = (
    register_help_command,
    register_action_commands,
    register_core_commands,
    register_reminder_commands,
    register_config_commands,
    register_testing_commands,
    register_memory_commands,
    register_logs_command,
    register_channel_commands,
    register_nickname_commands,
    register_emoji_commands,
)


def register_bot_commands(bot: Any, *, guild: Any = None) -> None:
    for register in COMMAND_REGISTRARS:
        register(bot, guild=guild)
