"""Watch completion policy shared by desktop, phone and AniList sync."""


def playback_complete(position_ms: int, duration_ms: int) -> bool:
    """Require 90% for clips. Allow two minutes of credits on full episodes."""
    if duration_ms <= 0 or position_ms <= 0:
        return False
    return position_ms * 10 >= duration_ms * 9 or (
        duration_ms >= 10 * 60_000 and duration_ms - position_ms < 120_000
    )
