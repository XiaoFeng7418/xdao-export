"""Optional Windows desktop adapter. Importing the package never loads a renderer."""

import os


def probe_marker() -> str:
    """Only a valid diagnostic run may override the saved interface preference."""
    marker = os.environ.get("XDAO_DESKTOP_PROBE", "")
    return marker if len(marker) == 32 and marker.isascii() and marker.isalnum() else ""
