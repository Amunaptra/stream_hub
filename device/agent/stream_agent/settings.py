from __future__ import annotations

import os
import json
from dataclasses import dataclass
from pathlib import Path


@dataclass(frozen=True)
class Settings:
    data_dir: Path
    runtime_dir: Path
    install_root: Path = Path("/opt/stream-hub-device")
    update_service: str = "stream-hub-update.service"
    player_service: str = "stream-player.service"
    agent_port: int = 8787
    hub_url: str | None = None
    heartbeat_interval_seconds: float = 10.0
    stream_health_interval_seconds: float = 300.0
    discovery_timeout_seconds: float = 3.0

    @classmethod
    def from_env(cls) -> "Settings":
        data_dir = Path(os.environ.get("STREAM_HUB_DATA_DIR", "/etc/stream-hub"))
        saved_hub_url = None
        try:
            saved_hub_url = json.loads(
                (data_dir / "hub.json").read_text(encoding="utf-8")
            ).get("hub_url")
        except (OSError, ValueError, AttributeError):
            pass
        return cls(
            data_dir=data_dir,
            runtime_dir=Path(os.environ.get("STREAM_HUB_RUNTIME_DIR", "/run/stream-hub")),
            install_root=Path(
                os.environ.get("STREAM_HUB_INSTALL_ROOT", "/opt/stream-hub-device")
            ),
            player_service=os.environ.get("STREAM_HUB_PLAYER_SERVICE", "stream-player.service"),
            agent_port=int(os.environ.get("STREAM_HUB_AGENT_PORT", "8787")),
            hub_url=saved_hub_url or os.environ.get("STREAM_HUB_URL") or None,
            heartbeat_interval_seconds=float(
                os.environ.get("STREAM_HUB_HEARTBEAT_INTERVAL", "10")
            ),
            stream_health_interval_seconds=float(
                os.environ.get("STREAM_HUB_STREAM_HEALTH_INTERVAL", "300")
            ),
            discovery_timeout_seconds=float(
                os.environ.get("STREAM_HUB_DISCOVERY_TIMEOUT", "3")
            ),
        )

    @property
    def identity_file(self) -> Path:
        return self.data_dir / "device.json"

    @property
    def playlist_file(self) -> Path:
        return self.data_dir / "playlist.json"

    @property
    def player_state_file(self) -> Path:
        return self.runtime_dir / "player-state.json"

    @property
    def command_results_file(self) -> Path:
        return self.data_dir / "command-results.json"

    @property
    def hub_config_file(self) -> Path:
        return self.data_dir / "hub.json"

    @property
    def update_dir(self) -> Path:
        """Where the agent leaves a downloaded package for the root updater."""
        return self.data_dir / "update"

    @property
    def update_result_file(self) -> Path:
        """Written by the root updater; the agent can only read it."""
        return self.install_root / "update" / "result.json"
