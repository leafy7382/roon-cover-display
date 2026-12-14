"""Core domain models for playback state and device discovery."""

from __future__ import annotations

from dataclasses import dataclass
from enum import StrEnum


class PlaybackState(StrEnum):
    """Normalized playback state reported by a Roon zone."""

    PLAYING = "playing"
    PAUSED = "paused"
    LOADING = "loading"
    STOPPED = "stopped"
    UNKNOWN = "unknown"

    @classmethod
    def from_roon(cls, value: str | None) -> PlaybackState:
        """Convert a raw Roon state string into a PlaybackState."""
        if not value:
            return cls.UNKNOWN
        normalized = value.strip().lower()
        try:
            return cls(normalized)
        except ValueError:
            return cls.UNKNOWN


@dataclass(frozen=True, slots=True)
class TrackInfo:
    """Normalized track metadata for display rendering."""

    title: str
    artist: str = ""
    album: str = ""
    image_key: str | None = None
    length_seconds: int | None = None


@dataclass(frozen=True, slots=True)
class VisualFrameKey:
    """Deduplication key capturing all fields that affect rendered pixels."""

    zone_name: str
    state: PlaybackState
    title: str
    artist: str
    album: str
    image_key: str | None


@dataclass(frozen=True, slots=True)
class ZoneSnapshot:
    """Point-in-time playback snapshot for a single Roon zone."""

    zone_id: str
    zone_name: str
    state: PlaybackState
    track: TrackInfo | None = None
    seek_position: int | None = None

    def visual_key(self) -> VisualFrameKey:
        """Return a hashable key representing the visual appearance of this snapshot."""
        track = self.track
        return VisualFrameKey(
            zone_name=self.zone_name,
            state=self.state,
            title=track.title if track else "",
            artist=track.artist if track else "",
            album=track.album if track else "",
            image_key=track.image_key if track else None,
        )


@dataclass(frozen=True, slots=True)
class DiscoveredChromecast:
    """Information about a Chromecast discovered on the local network."""

    friendly_name: str
    model_name: str
    host: str
    port: int
    uuid: str


@dataclass(frozen=True, slots=True)
class DiscoveredRoonCore:
    """Information about a Roon Core discovered on the local network."""

    host: str
    port: int
    core_id: str | None = None
    display_name: str | None = None
