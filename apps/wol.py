import json
import logging
import os
import re
import socket
from pathlib import Path

import discord
from discord import app_commands

log = logging.getLogger(__name__)

# Configuration
MAX_DEVICES = 5
WOL_BROADCAST = "255.255.255.255"
WOL_PORT = 9
# /data in the container, mounted from ./data by compose
DATA_FILE = Path(__file__).resolve().parent.parent / "data" / "wol.json"

# Registered devices: normalized name -> MAC address
_devices: dict[str, str] = {}


def _load() -> dict[str, str]:
    try:
        data = json.loads(DATA_FILE.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {}
    except (OSError, ValueError):
        log.exception("could not read %s", DATA_FILE)
        return {}

    if not isinstance(data, dict):
        log.error("%s is not a JSON object", DATA_FILE)
        return {}

    return data


def _save(devices: dict[str, str]) -> bool:
    tmp = DATA_FILE.with_suffix(".tmp")

    try:
        DATA_FILE.parent.mkdir(parents=True, exist_ok=True)
        tmp.write_text(json.dumps(devices, ensure_ascii=False, indent=2), encoding="utf-8")
        os.replace(tmp, DATA_FILE)
    except OSError:
        log.exception("could not save %s", DATA_FILE)
        return False

    return True


def _normalize_name(name: str) -> str | None:
    name = name.strip()

    if not name or len(name) > 32:
        return None

    return name


def _normalize_mac(addr: str) -> str | None:
    addr = addr.strip().replace("-", "").replace(":", "")

    if not re.fullmatch(r"[0-9a-fA-F]{12}", addr):
        return None

    return ":".join(
        addr[i:i + 2] for i in range(0, 12, 2)
    ).upper()


def _add_device(name: str, addr: str) -> tuple[bool, str]:
    name = _normalize_name(name)

    if name is None:
        return False, "Invalid name. Use 1-32 characters."

    mac = _normalize_mac(addr)

    if mac is None:
        return False, "Invalid MAC address."

    key = name.casefold()

    # Existing entries can always be overwritten.
    if key not in _devices and len(_devices) >= MAX_DEVICES:
        return False, f"Device limit reached ({MAX_DEVICES})."

    if not _save({**_devices, key: mac}):
        return False, "Failed to save the device."

    _devices[key] = mac

    return True, f"Registered `{name}` → `{mac}`"


def _remove_device(name: str) -> tuple[bool, str]:
    name = name.strip()
    key = name.casefold()

    if key not in _devices:
        return False, f"`{name}` is not registered."

    if not _save({k: v for k, v in _devices.items() if k != key}):
        return False, "Failed to save the change."

    del _devices[key]

    return True, f"Removed `{name}`."


def _list_devices() -> str:
    if not _devices:
        return "No devices registered."

    lines = [f"Devices ({len(_devices)}/{MAX_DEVICES}):"]
    lines += [f"`{name}` → `{mac}`" for name, mac in sorted(_devices.items())]

    return "\n".join(lines)


def _send_wol(mac: str) -> None:
    mac_bytes = bytes.fromhex(mac.replace(":", ""))
    packet = b"\xff" * 6 + mac_bytes * 16

    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
        sock.sendto(packet, (WOL_BROADCAST, WOL_PORT))


def _wake_device(name: str) -> tuple[bool, str]:
    name = name.strip()

    if not name:
        return False, "Device name cannot be empty."

    key = name.casefold()
    mac = _devices.get(key)

    if mac is None:
        return False, f"`{name}` is not registered."

    try:
        _send_wol(mac)
    except OSError:
        return False, f"Failed to send WoL packet to `{name}`."

    return True, f"WoL packet sent to `{name}` (`{mac}`)."

async def _handle_command_error(
    interaction: discord.Interaction,
    error: app_commands.AppCommandError,
) -> None:
    if isinstance(error, app_commands.CheckFailure):
        message = "You don't have permission to use this command."
    else:
        logging.error(
            "WOL command failed",
            exc_info=(type(error), error, error.__traceback__),
        )
        message = "An error occurred while executing the command."

    if interaction.response.is_done():
        await interaction.followup.send(message, ephemeral=True)
    else:
        await interaction.response.send_message(message,ephemeral=True)


def register_commands(tree: app_commands.CommandTree, wol_role_id: int) -> None:
    _devices.update(_load())

    @tree.command(name="wol_add", description="Register a device")
    @app_commands.checks.has_role(wol_role_id)
    @app_commands.describe(
        name="Device name",
        addr="MAC address",
    )
    async def add(
        interaction: discord.Interaction,
        name: str,
        addr: str,
    ):
        _, message = _add_device(name, addr)

        await interaction.response.send_message(
            message,
            ephemeral=True,
        )

    @add.error
    async def add_error(
        interaction: discord.Interaction,
        error: app_commands.AppCommandError,
    ):
        await _handle_command_error(interaction, error)

    @tree.command(name="wol_wake", description="Wake a registered device")
    @app_commands.checks.has_role(wol_role_id)
    @app_commands.describe(name="Device name")
    async def wake(
        interaction: discord.Interaction,
        name: str,
    ):
        _, message = _wake_device(name)

        await interaction.response.send_message(
            message,
            ephemeral=True,
        )

    @wake.error
    async def wake_error(
        interaction: discord.Interaction,
        error: app_commands.AppCommandError,
    ):
        await _handle_command_error(interaction, error)

    @tree.command(name="wol_list", description="List registered devices")
    @app_commands.checks.has_role(wol_role_id)
    async def list_(interaction: discord.Interaction):
        await interaction.response.send_message(
            _list_devices(),
            ephemeral=True,
        )

    @list_.error
    async def list_error(
        interaction: discord.Interaction,
        error: app_commands.AppCommandError,
    ):
        await _handle_command_error(interaction, error)

    @tree.command(name="wol_remove", description="Remove a registered device")
    @app_commands.checks.has_role(wol_role_id)
    @app_commands.describe(name="Device name")
    async def remove(
        interaction: discord.Interaction,
        name: str,
    ):
        _, message = _remove_device(name)

        await interaction.response.send_message(
            message,
            ephemeral=True,
        )

    @remove.error
    async def remove_error(
        interaction: discord.Interaction,
        error: app_commands.AppCommandError,
    ):
        await _handle_command_error(interaction, error)