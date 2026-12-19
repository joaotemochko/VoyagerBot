"""Camada de persistência leve com aiosqlite (uma única conexão aberta durante a vida do bot)."""

from __future__ import annotations

import logging
import os
from dataclasses import dataclass

import aiosqlite

log = logging.getLogger(__name__)

SCHEMA = """
CREATE TABLE IF NOT EXISTS guild_settings (
    guild_id  INTEGER PRIMARY KEY,
    volume    INTEGER,
    autoplay  INTEGER
);

CREATE TABLE IF NOT EXISTS playlists (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    guild_id   INTEGER NOT NULL,
    name       TEXT    NOT NULL COLLATE NOCASE,
    owner_id   INTEGER NOT NULL,
    created_at TEXT    NOT NULL DEFAULT (datetime('now')),
    UNIQUE (guild_id, name)
);

-- raw_data guarda o JSON da faixa devolvido pelo Lavalink: permite recriar a faixa
-- sem nenhuma nova busca (zero requisições extras ao tocar uma playlist salva).
CREATE TABLE IF NOT EXISTS playlist_tracks (
    playlist_id INTEGER NOT NULL REFERENCES playlists(id) ON DELETE CASCADE,
    position    INTEGER NOT NULL,
    title       TEXT    NOT NULL,
    uri         TEXT,
    raw_data    TEXT    NOT NULL,
    PRIMARY KEY (playlist_id, position)
);
"""


# Migrações incrementais (controladas por PRAGMA user_version). Só acrescente no fim da lista.
MIGRATIONS: list[str] = [
    "ALTER TABLE guild_settings ADD COLUMN dj_role_id INTEGER",  # v1: cargo DJ
]


class PlaylistExistsError(Exception):
    """Já existe uma playlist com esse nome no servidor."""


@dataclass(slots=True)
class GuildSettings:
    volume: int
    autoplay: bool
    dj_role_id: int | None = None


@dataclass(slots=True)
class PlaylistInfo:
    name: str
    owner_id: int
    track_count: int


@dataclass(slots=True)
class SavedTrack:
    title: str
    uri: str | None
    raw_data: str


class Database:
    def __init__(self, path: str) -> None:
        self.path = path
        self._conn: aiosqlite.Connection | None = None
        # Cache das preferências: checadas a cada clique de botão, então evitamos ir ao disco.
        # Ocupa poucos bytes por servidor.
        self._settings: dict[int, GuildSettings] = {}

    @property
    def conn(self) -> aiosqlite.Connection:
        if self._conn is None:
            raise RuntimeError("Banco de dados não conectado.")
        return self._conn

    async def connect(self) -> None:
        directory = os.path.dirname(self.path)
        if directory:
            os.makedirs(directory, exist_ok=True)
        self._conn = await aiosqlite.connect(self.path)
        # WAL: leituras não bloqueiam escritas e o arquivo sobrevive a quedas bruscas.
        await self._conn.execute("PRAGMA journal_mode=WAL")
        await self._conn.execute("PRAGMA foreign_keys=ON")
        await self._conn.executescript(SCHEMA)
        await self._migrate()
        await self._conn.commit()
        log.info("Banco SQLite pronto em %s", self.path)

    async def _migrate(self) -> None:
        async with self.conn.execute("PRAGMA user_version") as cur:
            (version,) = await cur.fetchone()  # type: ignore[misc]
        for number, sql in enumerate(MIGRATIONS[version:], start=version + 1):
            log.info("Aplicando migração %d do banco", number)
            await self.conn.execute(sql)
            await self.conn.execute(f"PRAGMA user_version = {number}")

    async def close(self) -> None:
        if self._conn is not None:
            await self._conn.close()
            self._conn = None

    # ------------------------------------------------------------------ preferências

    async def get_settings(self, guild_id: int, *, default_volume: int) -> GuildSettings:
        cached = self._settings.get(guild_id)
        if cached is not None:
            return cached
        async with self.conn.execute(
            "SELECT volume, autoplay, dj_role_id FROM guild_settings WHERE guild_id = ?", (guild_id,)
        ) as cur:
            row = await cur.fetchone()
        if row is None:
            settings = GuildSettings(volume=default_volume, autoplay=False)
        else:
            volume, autoplay, dj_role_id = row
            settings = GuildSettings(
                volume=default_volume if volume is None else volume,
                autoplay=bool(autoplay),
                dj_role_id=dj_role_id,
            )
        self._settings[guild_id] = settings
        return settings

    async def _upsert(self, guild_id: int, column: str, value: object) -> None:
        # `column` vem só do código abaixo (nunca do usuário), então a interpolação é segura.
        await self.conn.execute(
            f"INSERT INTO guild_settings (guild_id, {column}) VALUES (?, ?) "
            f"ON CONFLICT(guild_id) DO UPDATE SET {column} = excluded.{column}",
            (guild_id, value),
        )
        await self.conn.commit()
        self._settings.pop(guild_id, None)  # recarrega na próxima leitura

    async def set_volume(self, guild_id: int, volume: int) -> None:
        await self._upsert(guild_id, "volume", volume)

    async def set_autoplay(self, guild_id: int, enabled: bool) -> None:
        await self._upsert(guild_id, "autoplay", int(enabled))

    async def set_dj_role(self, guild_id: int, role_id: int | None) -> None:
        await self._upsert(guild_id, "dj_role_id", role_id)

    # ------------------------------------------------------------------ playlists

    async def create_playlist(
        self, guild_id: int, name: str, owner_id: int, tracks: list[SavedTrack]
    ) -> None:
        try:
            cur = await self.conn.execute(
                "INSERT INTO playlists (guild_id, name, owner_id) VALUES (?, ?, ?)",
                (guild_id, name, owner_id),
            )
        except aiosqlite.IntegrityError:
            raise PlaylistExistsError(name) from None

        playlist_id = cur.lastrowid
        await self.conn.executemany(
            "INSERT INTO playlist_tracks (playlist_id, position, title, uri, raw_data) VALUES (?, ?, ?, ?, ?)",
            [(playlist_id, i, t.title, t.uri, t.raw_data) for i, t in enumerate(tracks)],
        )
        await self.conn.commit()

    async def get_playlist_tracks(self, guild_id: int, name: str) -> list[SavedTrack] | None:
        """Retorna as faixas da playlist, ou None se ela não existir."""
        async with self.conn.execute(
            "SELECT id FROM playlists WHERE guild_id = ? AND name = ?", (guild_id, name)
        ) as cur:
            row = await cur.fetchone()
        if row is None:
            return None
        async with self.conn.execute(
            "SELECT title, uri, raw_data FROM playlist_tracks WHERE playlist_id = ? ORDER BY position",
            (row[0],),
        ) as cur:
            return [SavedTrack(*r) async for r in cur]

    async def get_playlist_owner(self, guild_id: int, name: str) -> int | None:
        async with self.conn.execute(
            "SELECT owner_id FROM playlists WHERE guild_id = ? AND name = ?", (guild_id, name)
        ) as cur:
            row = await cur.fetchone()
        return row[0] if row else None

    async def list_playlists(self, guild_id: int, limit: int = 25) -> list[PlaylistInfo]:
        async with self.conn.execute(
            """
            SELECT p.name, p.owner_id, COUNT(t.position)
            FROM playlists p LEFT JOIN playlist_tracks t ON t.playlist_id = p.id
            WHERE p.guild_id = ?
            GROUP BY p.id ORDER BY p.name LIMIT ?
            """,
            (guild_id, limit),
        ) as cur:
            return [PlaylistInfo(*r) async for r in cur]

    async def search_playlist_names(self, guild_id: int, prefix: str, limit: int = 25) -> list[str]:
        """Usado no autocomplete dos comandos de playlist."""
        escaped = prefix.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
        async with self.conn.execute(
            "SELECT name FROM playlists WHERE guild_id = ? AND name LIKE ? ESCAPE '\\' ORDER BY name LIMIT ?",
            (guild_id, f"{escaped}%", limit),
        ) as cur:
            return [r[0] async for r in cur]

    async def delete_playlist(self, guild_id: int, name: str) -> bool:
        cur = await self.conn.execute(
            "DELETE FROM playlists WHERE guild_id = ? AND name = ?", (guild_id, name)
        )
        await self.conn.commit()
        return cur.rowcount > 0
