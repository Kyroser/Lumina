"""Dashboard command files: validation and processing."""

from bot.commands.processor import (
    ALLOWED_ACTIONS,
    ProcessedCommand,
    process_commands,
    validate_command_file,
)

__all__ = ["ALLOWED_ACTIONS", "ProcessedCommand", "process_commands", "validate_command_file"]
