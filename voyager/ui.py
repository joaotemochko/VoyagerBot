"""Embeds e botões (painel de controle persistente)."""

from __future__ import annotations

from typing import TYPE_CHECKING

import discord

from voyager.player import (
    LOOP_LABELS,
    MusicPlayer,
    fmt_duration,
    is_autodj,
    progress_bar,
    requester_id,
    track_label,
)

if TYPE_CHECKING:
    from voyager.cogs.music_cog import Music

COLOR_PLAYING = discord.Color.from_rgb(88, 101, 242)
COLOR_IDLE = discord.Color.dark_grey()


def _next_up(player: MusicPlayer) -> str | None:
    if not player.queue.is_empty:
        return player.queue.peek(0).title
    if player.autodj and player.autodj_pool:
        return f"{player.autodj_pool[0].title} (Auto-DJ)"
    return None


def build_panel_embed(player: MusicPlayer) -> discord.Embed:
    track = player.current
    if track is None:
        embed = discord.Embed(
            title="⏹️ Nada tocando",
            description="A fila acabou. Use `/play` para adicionar músicas.",
            color=COLOR_IDLE,
        )
        embed.set_footer(text=f"Auto-DJ: {'ligado' if player.autodj else 'desligado'}")
        return embed

    embed = discord.Embed(
        title="⏸️ Pausado" if player.paused else "🎶 Tocando agora",
        description=f"**{track_label(track, max_len=200)}**\n{discord.utils.escape_markdown(track.author)}",
        color=COLOR_IDLE if player.paused else COLOR_PLAYING,
    )
    if track.artwork:
        embed.set_thumbnail(url=track.artwork)

    embed.add_field(name="Duração", value="🔴 Ao vivo" if track.is_stream else fmt_duration(track.length))
    embed.add_field(name="Volume", value=f"{player.volume}%")
    embed.add_field(name="Loop", value=LOOP_LABELS[player.queue.mode])
    embed.add_field(name="Auto-DJ", value="Ligado" if player.autodj else "Desligado")
    embed.add_field(name="Na fila", value=str(len(player.queue)))

    req = requester_id(track)
    if is_autodj(track):
        embed.add_field(name="Pedida por", value="🤖 Auto-DJ")
    elif req:
        embed.add_field(name="Pedida por", value=f"<@{req}>")  # menção em embed não notifica ninguém

    nxt = _next_up(player)
    if nxt:
        embed.set_footer(text=f"A seguir: {nxt[:100]}")
    return embed


def build_nowplaying_embed(player: MusicPlayer) -> discord.Embed:
    track = player.current
    assert track is not None
    embed = build_panel_embed(player)
    if track.is_stream:
        embed.add_field(name="Progresso", value="🔴 Transmissão ao vivo", inline=False)
    else:
        pos = player.position
        embed.add_field(
            name="Progresso",
            value=f"`{fmt_duration(pos)}` {progress_bar(pos, track.length)} `{fmt_duration(track.length)}`",
            inline=False,
        )
    return embed


class PlayerControls(discord.ui.View):
    """
    Botões do painel. É uma View PERSISTENTE: timeout=None + custom_id fixo em cada botão,
    registrada com bot.add_view() no cog_load. Assim os botões continuam respondendo mesmo
    depois que o bot reinicia (o Discord envia o custom_id e o discord.py encontra o callback).

    Os callbacks só repassam para o Cog, onde ficam as regras de permissão (iguais às dos comandos).
    """

    def __init__(self, cog: Music, *, paused: bool = False) -> None:
        super().__init__(timeout=None)
        self.cog = cog
        self.pause_resume.label = "Retomar" if paused else "Pausar"
        self.pause_resume.emoji = "▶️" if paused else "⏸️"
        self.pause_resume.style = discord.ButtonStyle.success if paused else discord.ButtonStyle.secondary

    async def on_error(self, interaction: discord.Interaction, error: Exception, item: discord.ui.Item) -> None:
        await self.cog.report_error(interaction, error)

    @discord.ui.button(label="Pausar", emoji="⏸️", style=discord.ButtonStyle.secondary, custom_id="voyager:pause")
    async def pause_resume(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        player, member = await self.cog.get_player(interaction)
        await self.cog.toggle_pause(member, player)
        await self.cog.refresh_panel(player, interaction)

    @discord.ui.button(label="Pular", emoji="⏭️", style=discord.ButtonStyle.primary, custom_id="voyager:skip")
    async def skip(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        player, member = await self.cog.get_player(interaction)
        skipped, message = await self.cog.skip_or_vote(member, player)
        # Pulou de fato: o painel novo chega pelo evento de início de faixa. Voto: avisa o canal.
        if skipped:
            await interaction.response.defer()
        else:
            await interaction.response.send_message(message, suppress_embeds=True)

    @discord.ui.button(label="Loop", emoji="🔁", style=discord.ButtonStyle.secondary, custom_id="voyager:loop")
    async def loop(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        player, member = await self.cog.get_player(interaction)
        await self.cog.set_loop(member, player, None)
        await self.cog.refresh_panel(player, interaction)

    @discord.ui.button(label="Embaralhar", emoji="🔀", style=discord.ButtonStyle.secondary, custom_id="voyager:shuffle")
    async def shuffle(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        player, member = await self.cog.get_player(interaction)
        await self.cog.shuffle_queue(member, player)
        await self.cog.refresh_panel(player, interaction)

    @discord.ui.button(label="Parar", emoji="⏹️", style=discord.ButtonStyle.danger, custom_id="voyager:stop")
    async def stop(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        player, member = await self.cog.get_player(interaction)
        await self.cog.require_dj(member, player)
        await interaction.response.defer()
        await self.cog.teardown(player, f"⏹️ Reprodução encerrada por {member.mention}.")
