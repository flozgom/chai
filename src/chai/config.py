"""Client configuration. Defaults match ``docker-compose.yml`` so the example
and integration tests run with zero configuration."""

from __future__ import annotations

import os
from collections.abc import Mapping
from dataclasses import dataclass

from chai.errors import ConfigurationError


@dataclass(frozen=True)
class ClientConfig:
    host: str = "localhost"
    port: int = 8123
    username: str = "chai"
    password: str = "chai"
    database: str = "chai"
    secure: bool = False
    connect_timeout_s: float = 10.0
    query_timeout_s: float = 60.0

    @classmethod
    def from_env(cls, env: Mapping[str, str] | None = None) -> ClientConfig:
        """Build a config from ``CLICKHOUSE_*`` environment variables."""
        env = os.environ if env is None else env
        default = cls()
        try:
            port = int(env.get("CLICKHOUSE_PORT", default.port))
        except ValueError as exc:
            raise ConfigurationError(f"CLICKHOUSE_PORT must be an integer: {exc}") from exc
        return cls(
            host=env.get("CLICKHOUSE_HOST", default.host),
            port=port,
            username=env.get("CLICKHOUSE_USER", default.username),
            password=env.get("CLICKHOUSE_PASSWORD", default.password),
            database=env.get("CLICKHOUSE_DATABASE", default.database),
            secure=env.get("CLICKHOUSE_SECURE", "false").strip().lower() in {"1", "true", "yes"},
        )
