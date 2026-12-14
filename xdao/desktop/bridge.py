"""Small, explicitly exposed desktop operations. No GUI imports or network activity."""

from __future__ import annotations

from ..sites import resolve_thread_ref


def identify(value: str) -> dict | None:
    """Resolve only a station and numeric ID. Never echo an input URL to the document."""
    if not isinstance(value, str) or len(value) > 2048:
        return None
    try:
        ref = resolve_thread_ref(value)
    except ValueError:  # Some Unicode digits pass isdigit() but not int().
        return None
    if not ref:
        return None
    return {"site": ref.site, "id": str(ref.thread_id)}
