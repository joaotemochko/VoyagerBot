"""Player customizado, erros e utilidades de formatação compartilhadas pelos cogs."""

from __future__ import annotations

import asyncio
import re
from collections import deque

import discord
import wavelink

LOOP_LABELS: dict[wavelink.QueueMode, str] = {
    wavelink.QueueMode.normal: "Desligado",
    wavelink.QueueMode.loop: "Faixa atual",
    wavelink.QueueMode.loop_all: "Fila inteira",
}
LOOP_CYCLE = [wavelink.QueueMode.normal, wavelink.QueueMode.loop, wavelink.QueueMode.loop_all]
LOOP_BY_NAME = {
    "desligado": wavelink.QueueMode.normal,
    "faixa": wavelink.QueueMode.loop,
    "fila": wavelink.QueueMode.loop_all,
}


class MusicError(Exception):
    """Erro "esperado", cuja mensagem é mostrada ao usuário tal como está."""


class MusicPlayer(wavelink.Player):
    """
    Player do wavelink + estado do bot por servidor.

    O "autoplay" nativo do wavelink fica sempre em AutoPlayMode.partial (só avança a fila e
    respeita o loop). O Auto-DJ é nosso (ver music_cog), porque o do wavelink só gera
    recomendações a partir de faixas do YouTube e ignora Spotify/SoundCloud.
    """

    def __init__(self, *args, **kwargs) -> None:
        super().__init__(*args, **kwargs)
        self.text_channel: discord.abc.Messageable | None = None  # onde o painel é exibido
        self.panel: discord.Message | None = None  # mensagem atual do painel
        self.panel_lock = asyncio.Lock()  # evita painéis duplicados em eventos simultâneos
        self.empty_task: asyncio.Task[None] | None = None  # contagem regressiva de canal vazio
        self.closing = False  # True enquanto o bot está saindo do canal

        self.skip_votes: set[int] = set()  # IDs de quem votou para pular a faixa atual
        self.fail_streak = 0  # faixas seguidas que falharam ao carregar

        self.autodj = False
        self.autodj_pool: list[wavelink.Playable] = []  # recomendações já buscadas, ainda não tocadas
        self.autodj_lock = asyncio.Lock()
        self.recent: deque[str] = deque(maxlen=60)  # chaves das últimas faixas (evita repetição no Auto-DJ)

    def remember(self, track: wavelink.Playable) -> None:
        self.recent.extend(track_keys(track))

    def was_recent(self, track: wavelink.Playable) -> bool:
        return any(k in self.recent for k in track_keys(track))

    def humans_in_channel(self) -> list[discord.Member]:
        channel = self.channel
        return [m for m in channel.members if not m.bot] if channel else []


# ---------------------------------------------------------------------------------- utilidades

_NOISE = re.compile(r"[\(\[][^\)\]]*[\)\]]")  # remove "(Official Video)", "[Lyrics]" etc.


def track_keys(track: wavelink.Playable) -> tuple[str, str]:
    """Duas chaves por faixa: o ID na fonte e "artista|título normalizado" (pega reuploads)."""
    title = _NOISE.sub("", track.title).lower()
    title = re.sub(r"\W+", " ", title).strip()
    return f"id:{track.identifier}", f"t:{track.author.lower().strip()}|{title}"


def fmt_duration(ms: int) -> str:
    seconds = max(0, ms) // 1000
    hours, rem = divmod(seconds, 3600)
    minutes, secs = divmod(rem, 60)
    return f"{hours}:{minutes:02d}:{secs:02d}" if hours else f"{minutes}:{secs:02d}"


def parse_time(text: str) -> int:
    """Converte "90", "1:30" ou "1:02:03" em milissegundos. Lança MusicError se inválido."""
    parts = text.strip().split(":")
    if not 1 <= len(parts) <= 3 or not all(p.isdigit() for p in parts):
        raise MusicError("Formato de tempo inválido. Use segundos (`90`) ou `mm:ss` (`1:30`).")
    seconds = 0
    for p in parts:
        seconds = seconds * 60 + int(p)
    return seconds * 1000


def progress_bar(position: int, length: int, width: int = 18) -> str:
    if length <= 0:
        return "🔘" + "▬" * (width - 1)
    filled = min(width - 1, int(width * position / length))
    return "▬" * filled + "🔘" + "▬" * (width - filled - 1)


def track_label(track: wavelink.Playable, *, max_len: int = 80) -> str:
    """Título em Markdown seguro, com link quando houver, cortado para caber em embeds."""
    title = track.title if len(track.title) <= max_len else track.title[: max_len - 1] + "…"
    title = discord.utils.escape_markdown(title).replace("[", "⁅").replace("]", "⁆")
    return f"[{title}]({track.uri})" if track.uri else title


def requester_id(track: wavelink.Playable | None) -> int | None:
    return dict(track.extras).get("requester_id") if track else None


def is_autodj(track: wavelink.Playable | None) -> bool:
    return bool(track and dict(track.extras).get("autodj"))
