"""Configuração do VoyagerBot lida de variáveis de ambiente (arquivo .env no Docker)."""

from __future__ import annotations

import os
from dataclasses import dataclass


def _int_env(name: str, default: int, *, minimum: int = 0) -> int:
    """Lê um inteiro do ambiente, com mensagem de erro clara se o valor for inválido."""
    raw = os.getenv(name)
    if raw is None or raw.strip() == "":
        return default
    try:
        value = int(raw)
    except ValueError:
        raise SystemExit(f"[config] {name} deve ser um número inteiro (recebido: {raw!r}).") from None
    if value < minimum:
        raise SystemExit(f"[config] {name} deve ser >= {minimum} (recebido: {value}).")
    return value


@dataclass(frozen=True, slots=True)
class Config:
    token: str
    lavalink_uri: str
    lavalink_password: str
    idle_timeout: int  # segundos sem tocar nada até desconectar
    empty_timeout: int  # segundos com o canal de voz vazio até desconectar
    default_volume: int
    max_queue_size: int
    max_playlist_size: int
    db_path: str
    search_sources: tuple[str, ...]  # tentadas em ordem nas buscas por nome (fallback automático)
    guild_id: int | None  # se definido, sincroniza os comandos só nesse servidor (instantâneo, bom p/ testes)
    log_level: str

    @classmethod
    def from_env(cls) -> Config:
        token = os.getenv("DISCORD_TOKEN", "").strip()
        if not token:
            raise SystemExit("[config] DISCORD_TOKEN não definido. Copie .env.example para .env e preencha.")

        password = os.getenv("LAVALINK_PASSWORD", "").strip()
        if not password:
            raise SystemExit("[config] LAVALINK_PASSWORD não definido.")

        guild_raw = os.getenv("GUILD_ID", "").strip()

        return cls(
            token=token,
            lavalink_uri=os.getenv("LAVALINK_URI", "http://localhost:2333").rstrip("/"),
            lavalink_password=password,
            idle_timeout=_int_env("IDLE_TIMEOUT", 180, minimum=10),
            empty_timeout=_int_env("EMPTY_TIMEOUT", 60, minimum=5),
            default_volume=min(_int_env("DEFAULT_VOLUME", 60), 150),
            max_queue_size=_int_env("MAX_QUEUE_SIZE", 500, minimum=1),
            max_playlist_size=_int_env("MAX_PLAYLIST_SIZE", 200, minimum=1),
            db_path=os.getenv("DB_PATH", "data/voyager.db"),
            search_sources=tuple(
                s.strip().removesuffix(":")
                for s in os.getenv("SEARCH_SOURCES", "ytmsearch,scsearch").split(",")
                if s.strip()
            )
            or ("ytmsearch",),
            guild_id=int(guild_raw) if guild_raw.isdigit() else None,
            log_level=os.getenv("LOG_LEVEL", "INFO").upper(),
        )
