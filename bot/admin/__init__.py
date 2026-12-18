"""Admin chat package: transport, command service, polling router, texts.

Set ``bot.admin.transport`` in config.yaml to ``telegram`` or ``bale``.
"""

from bot.admin.router import (
    CommandParseError,
    build_command_request,
    handle_admin_update,
    parse_admin_command,
    poll_admin_updates,
)
from bot.admin.service import CommandResult, apply_admin_command
from bot.admin.transport import (
    admin_base_url,
    admin_transport_summary,
    build_admin_client,
    send_admin_text,
)

__all__ = [
    "CommandParseError",
    "CommandResult",
    "admin_base_url",
    "admin_transport_summary",
    "apply_admin_command",
    "build_admin_client",
    "build_command_request",
    "handle_admin_update",
    "parse_admin_command",
    "poll_admin_updates",
    "send_admin_text",
]
