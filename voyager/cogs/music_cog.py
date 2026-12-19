"""
Cog de música do VoyagerBot: comandos, painel, Auto-DJ, playlists e desconexão automática.

Lembrete de arquitetura: este processo NUNCA toca áudio. Ele só manda comandos ao Lavalink,
que faz busca, decodificação, transcodificação e envio do áudio ao Discord.

Permissões (detalhes em voyager/permissions.py):
  - todos: /play, /queue, /nowplaying, /playlist tocar|listar|salvar
  - quem pediu a música atual (ou DJ): pausar/retomar, /seek, pular sem votação
  - quem pediu a música (ou DJ): /remove dessa música
  - demais: votam para pular (maioria do canal)
  - só DJ: /stop, /loop, /volume, /autoplay, /move, /clear, /previous, embaralhar
"""

from __future__ import annotations

import asyncio
import itertools
import json
import logging
from typing import TYPE_CHECKING, Literal

import discord
import wavelink
from discord import app_commands
from discord.ext import commands

from voyager.database import GuildSettings, PlaylistExistsError, SavedTrack
from voyager.permissions import is_dj, owns_current, votes_needed
from voyager.player import (
    LOOP_BY_NAME,
    LOOP_CYCLE,
    LOOP_LABELS,
    MusicError,
    MusicPlayer,
    fmt_duration,
    parse_time,
    requester_id,
    track_label,
)
from voyager.ui import COLOR_IDLE, COLOR_PLAYING, PlayerControls, build_nowplaying_embed, build_panel_embed

if TYPE_CHECKING:
    from voyager.main import VoyagerBot

log = logging.getLogger(__name__)

AUTODJ_BATCH = 10  # recomendações guardadas por vez (uma busca a cada ~10 músicas)
AUTODJ_MIN_MS = 30_000  # ignora vinhetas/intros
AUTODJ_MAX_MS = 15 * 60_000  # ignora mixes de horas
MAX_FAIL_STREAK = 3  # falhas seguidas antes de parar o Auto-DJ (ex.: YouTube bloqueado)

DJ_ONLY = "🔒 Só DJs podem fazer isso (cargo **DJ** ou permissão **Gerenciar Servidor**)."


class Music(commands.Cog):
    """Comandos de música."""

    playlist = app_commands.Group(name="playlist", description="Playlists salvas do servidor", guild_only=True)

    def __init__(self, bot: VoyagerBot) -> None:
        self.bot = bot
        self.cfg = bot.config
        self.db = bot.db
        self._previous_tree_error = None

    async def cog_load(self) -> None:
        # Registra a View persistente (os botões dos painéis antigos voltam a funcionar).
        self.bot.add_view(PlayerControls(self))
        # Tratador único de erros para todos os Slash Commands (evita respostas duplicadas).
        self._previous_tree_error = self.bot.tree.on_error
        self.bot.tree.on_error = self.on_app_command_error

    async def cog_unload(self) -> None:
        if self._previous_tree_error is not None:
            self.bot.tree.on_error = self._previous_tree_error

    # ================================================================== erros

    async def report_error(self, interaction: discord.Interaction, error: Exception) -> None:
        """Envia uma mensagem de erro (privada) ao usuário e registra no log o que for inesperado."""
        if isinstance(error, app_commands.CommandInvokeError):
            error = error.original

        if isinstance(error, MusicError):
            message = f"⚠️ {error}"
        elif isinstance(error, app_commands.NoPrivateMessage):
            message = "⚠️ Este comando só funciona dentro de um servidor."
        elif isinstance(error, app_commands.MissingPermissions):
            message = "🔒 Você não tem permissão para usar este comando."
        elif isinstance(error, app_commands.CommandOnCooldown):
            message = f"⏳ Calma! Tente de novo em {error.retry_after:.0f}s."
        elif isinstance(error, (wavelink.InvalidNodeException, wavelink.NodeException)):
            message = "🔌 O servidor de áudio (Lavalink) está indisponível. Tente novamente em instantes."
            log.warning("Lavalink indisponível: %s", error)
        elif isinstance(error, wavelink.LavalinkException):
            message = "🔌 O servidor de áudio recusou a operação. Tente novamente."
            log.warning("Erro do Lavalink: %s", error)
        else:
            message = "❌ Ocorreu um erro inesperado. Os detalhes foram registrados no log."
            log.error("Erro inesperado em interação", exc_info=error)

        try:
            if interaction.response.is_done():
                await interaction.followup.send(message, ephemeral=True)
            else:
                await interaction.response.send_message(message, ephemeral=True)
        except discord.HTTPException:
            pass  # interação expirou ou canal inacessível: nada a fazer

    async def on_app_command_error(
        self, interaction: discord.Interaction, error: app_commands.AppCommandError
    ) -> None:
        await self.report_error(interaction, error)

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        # Executado antes de todo Slash Command deste Cog: bloqueia uso em DM.
        if interaction.guild is None:
            raise app_commands.NoPrivateMessage()
        return True

    # ================================================================== voz / player / permissões

    async def settings(self, guild_id: int) -> GuildSettings:
        return await self.db.get_settings(guild_id, default_volume=self.cfg.default_volume)

    async def require_dj(self, member: discord.Member, player: MusicPlayer | None) -> None:
        settings = await self.settings(member.guild.id)
        if not is_dj(member, player, settings.dj_role_id):
            raise MusicError(DJ_ONLY)

    async def require_dj_or_owner(self, member: discord.Member, player: MusicPlayer) -> None:
        if owns_current(member, player):
            return
        settings = await self.settings(member.guild.id)
        if not is_dj(member, player, settings.dj_role_id):
            raise MusicError("🔒 Só quem pediu esta música ou um DJ pode fazer isso.")

    async def get_player(
        self, interaction: discord.Interaction, *, connect: bool = False
    ) -> tuple[MusicPlayer, discord.Member]:
        """
        Valida o canal de voz do usuário e retorna (player, membro).
        Com connect=True, entra no canal do usuário se o bot ainda não estiver conectado.
        Lança MusicError com mensagem amigável em qualquer situação inválida.
        """
        guild = interaction.guild
        member = interaction.user
        if guild is None or not isinstance(member, discord.Member):
            raise MusicError("Este comando só funciona dentro de um servidor.")

        voice = member.voice
        if voice is None or voice.channel is None:
            raise MusicError("Você precisa estar em um canal de voz.")

        player = guild.voice_client
        if player is None:
            if not connect:
                raise MusicError("Não estou tocando nada no momento.")
            return await self._connect(interaction, voice.channel), member

        if not isinstance(player, MusicPlayer):
            raise MusicError("Estado de voz inconsistente. Use `/stop` e tente de novo.")
        if player.channel != voice.channel:
            raise MusicError(f"Você precisa estar no mesmo canal que eu: {player.channel.mention}.")
        return player, member

    async def _connect(
        self, interaction: discord.Interaction, channel: discord.VoiceChannel | discord.StageChannel
    ) -> MusicPlayer:
        assert interaction.guild is not None
        perms = channel.permissions_for(interaction.guild.me)
        if not (perms.connect and perms.speak):
            raise MusicError(f"Não tenho permissão para entrar e falar em {channel.mention}.")

        try:
            player = await channel.connect(cls=MusicPlayer, self_deaf=True, timeout=20)
        except (asyncio.TimeoutError, wavelink.ChannelTimeoutException):
            raise MusicError("Tempo esgotado ao conectar no canal de voz. Tente novamente.") from None

        player.text_channel = interaction.channel  # type: ignore[assignment]
        player.inactive_timeout = self.cfg.idle_timeout
        # O wavelink só avança a fila e cuida do loop; recomendações são do nosso Auto-DJ.
        player.autoplay = wavelink.AutoPlayMode.partial

        settings = await self.settings(interaction.guild.id)
        player.autodj = settings.autoplay
        await player.set_volume(settings.volume)
        return player

    async def teardown(self, player: MusicPlayer, reason: str) -> None:
        """Encerra tudo: limpa a fila, finaliza o painel e sai do canal (libera recursos no Lavalink)."""
        if player.closing:
            return
        player.closing = True

        if player.empty_task and player.empty_task is not asyncio.current_task():
            player.empty_task.cancel()
        player.empty_task = None

        player.queue.clear()
        player.autodj_pool.clear()
        await self._close_panel(player, reason)
        try:
            await player.disconnect()
        except Exception:  # noqa: BLE001 — se a desconexão falhar, o Lavalink limpa o player sozinho
            log.warning("Falha ao desconectar o player de %s", player.guild, exc_info=True)

    # ================================================================== painel

    async def send_new_panel(self, player: MusicPlayer) -> None:
        """
        Reenvia o painel a cada nova faixa: apaga o anterior e manda um novo, para que ele
        fique sempre no fim do canal (visível), sem precisar de intents de mensagens.
        """
        if player.text_channel is None:
            return
        async with player.panel_lock:
            old, player.panel = player.panel, None
            if old is not None:
                try:
                    await old.delete()
                except discord.HTTPException:
                    pass
            try:
                player.panel = await player.text_channel.send(
                    embed=build_panel_embed(player), view=PlayerControls(self, paused=player.paused)
                )
            except discord.Forbidden:
                log.warning("Sem permissão para enviar o painel em %s", player.text_channel)
            except discord.HTTPException:
                log.warning("Falha ao enviar o painel", exc_info=True)

    async def refresh_panel(self, player: MusicPlayer, interaction: discord.Interaction | None = None) -> None:
        """Atualiza o painel atual no lugar (após pausar, mudar loop, volume etc.)."""
        embed = build_panel_embed(player)
        view = PlayerControls(self, paused=player.paused)

        # Clique num botão do próprio painel: editamos a mensagem como resposta (1 única chamada à API).
        if (
            interaction is not None
            and not interaction.response.is_done()
            and interaction.message is not None
            and player.panel is not None
            and interaction.message.id == player.panel.id
        ):
            await interaction.response.edit_message(embed=embed, view=view)
            return

        if interaction is not None and not interaction.response.is_done():
            await interaction.response.defer()

        async with player.panel_lock:
            if player.panel is None:
                return
            try:
                await player.panel.edit(embed=embed, view=view)
            except discord.NotFound:
                player.panel = None  # alguém apagou o painel; um novo será enviado na próxima faixa
            except discord.HTTPException:
                log.warning("Falha ao atualizar o painel", exc_info=True)

    async def _close_panel(self, player: MusicPlayer, reason: str) -> None:
        async with player.panel_lock:
            panel, player.panel = player.panel, None
            if panel is None:
                return
            try:
                await panel.edit(embed=discord.Embed(description=reason, color=COLOR_IDLE), view=None)
            except discord.HTTPException:
                pass

    async def _notify(self, player: MusicPlayer, text: str, *, delete_after: float | None = 20) -> None:
        if player.text_channel is None:
            return
        try:
            await player.text_channel.send(text, delete_after=delete_after)
        except discord.HTTPException:
            pass

    # ================================================================== ações (comandos + botões)

    async def set_paused(self, member: discord.Member, player: MusicPlayer, value: bool) -> None:
        if player.current is None:
            raise MusicError("Não há nada tocando.")
        if player.paused == value:
            raise MusicError("A música já está pausada." if value else "A música não está pausada.")
        await self.require_dj_or_owner(member, player)
        await player.pause(value)

    async def toggle_pause(self, member: discord.Member, player: MusicPlayer) -> None:
        await self.set_paused(member, player, not player.paused)

    async def skip_or_vote(self, member: discord.Member, player: MusicPlayer) -> tuple[bool, str]:
        """DJ ou quem pediu a música pula na hora; os demais registram um voto. Retorna (pulou, mensagem)."""
        track = player.current
        if track is None:
            raise MusicError("Não há nada tocando.")
        label = track_label(track)

        settings = await self.settings(member.guild.id)
        if owns_current(member, player) or is_dj(member, player, settings.dj_role_id):
            await player.skip(force=True)
            return True, f"⏭️ Pulada: **{label}**"

        present = {m.id for m in player.humans_in_channel()}
        player.skip_votes &= present  # descarta votos de quem já saiu do canal
        if member.id in player.skip_votes:
            raise MusicError("Você já votou para pular esta música.")
        player.skip_votes.add(member.id)

        votes, needed = len(player.skip_votes), votes_needed(player)
        if votes >= needed:
            await player.skip(force=True)
            return True, f"⏭️ Votação aprovada ({votes}/{needed}). Pulada: **{label}**"
        return False, (
            f"🗳️ {member.mention} votou para pular **{label}** ({votes}/{needed}). "
            "Use `/skip` ou o botão ⏭️ para votar também."
        )

    async def set_loop(self, member: discord.Member, player: MusicPlayer, mode: wavelink.QueueMode | None) -> None:
        await self.require_dj(member, player)
        if mode is None:  # alterna para o próximo modo
            mode = LOOP_CYCLE[(LOOP_CYCLE.index(player.queue.mode) + 1) % len(LOOP_CYCLE)]
        player.queue.mode = mode

    async def shuffle_queue(self, member: discord.Member, player: MusicPlayer) -> None:
        await self.require_dj(member, player)
        if len(player.queue) < 2:
            raise MusicError("A fila precisa ter pelo menos 2 músicas para embaralhar.")
        player.queue.shuffle()

    # ================================================================== busca

    async def _safe_search(self, query: str, source: str | None = None) -> list[wavelink.Playable]:
        """Busca que nunca lança exceção (usada pelo Auto-DJ). Playlists viram lista de faixas."""
        try:
            result = await wavelink.Playable.search(query, source=source)
        except (wavelink.LavalinkLoadException, wavelink.LavalinkException, wavelink.NodeException) as exc:
            log.debug("Busca %r (%s) falhou: %s", query, source, exc)
            return []
        if isinstance(result, wavelink.Playlist):
            return list(result.tracks)
        return list(result or [])

    async def search(self, query: str) -> wavelink.Search:
        """
        Links são carregados diretamente (YouTube, Spotify, SoundCloud...).
        Buscas por nome tentam as fontes de SEARCH_SOURCES em ordem: se o YouTube estiver
        bloqueando a VPS, a busca cai automaticamente para a próxima (SoundCloud por padrão).
        """
        if query.startswith(("http://", "https://")):
            try:
                return await wavelink.Playable.search(query)
            except wavelink.LavalinkLoadException as exc:
                raise MusicError(f"Não consegui carregar esse link: {exc.error}") from None

        last_error: wavelink.LavalinkLoadException | None = None
        for source in self.cfg.search_sources:
            try:
                result = await wavelink.Playable.search(query, source=source)
            except wavelink.LavalinkLoadException as exc:
                log.warning("Fonte %s falhou para %r: %s", source, query, exc.error)
                last_error = exc
                continue
            if result:
                return result
        if last_error is not None:
            raise MusicError("Todas as fontes de busca falharam agora. Tente um link direto ou aguarde um pouco.")
        return []

    async def _start_if_idle(self, player: MusicPlayer) -> None:
        if not player.playing and player.current is None and not player.queue.is_empty:
            await player.play(player.queue.get())

    def _queue_room(self, player: MusicPlayer) -> int:
        room = self.cfg.max_queue_size - len(player.queue)
        if room <= 0:
            raise MusicError(f"A fila está cheia ({self.cfg.max_queue_size} músicas).")
        return room

    # ================================================================== Auto-DJ

    async def _recommend(self, player: MusicPlayer, seed: wavelink.Playable) -> list[wavelink.Playable]:
        """
        Recomendações a partir de qualquer fonte:
          1. acha a faixa no YouTube (se ela já não for de lá);
          2. carrega o "mix" automático do YouTube Music para ela (lista RD<id>);
          3. se o YouTube falhar, usa outras faixas do mesmo artista no SoundCloud.
        """
        yt_id = seed.identifier if seed.source == "youtube" else None
        if yt_id is None:
            found = await self._safe_search(f"{seed.author} - {seed.title}", "ytmsearch")
            yt_id = next((t.identifier for t in found if t.source == "youtube"), None)

        candidates: list[wavelink.Playable] = []
        if yt_id:
            candidates = await self._safe_search(f"https://music.youtube.com/watch?v={yt_id}&list=RD{yt_id}")
        if not candidates:
            candidates = await self._safe_search(seed.author, "scsearch")

        fresh = [
            t
            for t in candidates
            if not t.is_stream
            and AUTODJ_MIN_MS <= t.length <= AUTODJ_MAX_MS
            and t.identifier != seed.identifier
            and not player.was_recent(t)
        ]
        return fresh[:AUTODJ_BATCH]

    @staticmethod
    def _pop_fresh(player: MusicPlayer) -> wavelink.Playable | None:
        while player.autodj_pool:
            track = player.autodj_pool.pop(0)
            if not player.was_recent(track):
                return track
        return None

    async def _autodj_next(self, player: MusicPlayer, seed: wavelink.Playable) -> None:
        async with player.autodj_lock:
            track = self._pop_fresh(player)
            if track is None:
                player.autodj_pool = await self._recommend(player, seed)
                track = self._pop_fresh(player)

            # Enquanto buscávamos, alguém pode ter usado /play ou parado o bot.
            if player.closing or player.current is not None or not player.queue.is_empty:
                if track is not None:
                    player.autodj_pool.insert(0, track)
                return

            if track is None:
                await self.refresh_panel(player)
                await self._notify(player, "🤖 O Auto-DJ não encontrou músicas relacionadas. Use `/play` para continuar.")
                return

            track.extras = {"autodj": True}
            await player.play(track)

    # ================================================================== eventos do wavelink

    @commands.Cog.listener()
    async def on_wavelink_track_start(self, payload: wavelink.TrackStartEventPayload) -> None:
        player = payload.player
        if not isinstance(player, MusicPlayer) or player.closing:
            return
        player.skip_votes.clear()
        player.remember(payload.track)
        await self.send_new_panel(player)

    @commands.Cog.listener()
    async def on_wavelink_track_end(self, payload: wavelink.TrackEndEventPayload) -> None:
        player = payload.player
        if not isinstance(player, MusicPlayer) or player.closing or payload.reason == "replaced":
            return

        player.fail_streak = player.fail_streak + 1 if payload.reason == "loadFailed" else 0
        if player.fail_streak >= MAX_FAIL_STREAK:
            player.fail_streak = 0
            await self.refresh_panel(player)
            await self._notify(player, "⚠️ Várias músicas seguidas falharam ao carregar. Parei por segurança.")
            return

        # Com fila ou loop, quem avança é o wavelink (AutoPlayMode.partial); o painel vem no track_start.
        if not player.queue.is_empty or player.queue.mode is not wavelink.QueueMode.normal:
            return
        if player.autodj:
            await self._autodj_next(player, payload.track)
        else:
            await self.refresh_panel(player)  # painel passa a mostrar "Nada tocando"

    @commands.Cog.listener()
    async def on_wavelink_track_exception(self, payload: wavelink.TrackExceptionEventPayload) -> None:
        log.warning("Erro ao tocar %s: %s", payload.track.title, payload.exception)
        player = payload.player
        if isinstance(player, MusicPlayer):
            title = discord.utils.escape_markdown(payload.track.title)
            await self._notify(player, f"⚠️ Não consegui tocar **{title}**. Pulando...", delete_after=15)

    @commands.Cog.listener()
    async def on_wavelink_inactive_player(self, player: wavelink.Player) -> None:
        """Disparado pelo wavelink após `idle_timeout` segundos sem tocar nada."""
        if isinstance(player, MusicPlayer):
            minutes = max(1, self.cfg.idle_timeout // 60)
            await self.teardown(player, f"💤 Desconectado após {minutes} min sem tocar nada.")
        else:
            await player.disconnect()

    # ================================================================== canal de voz vazio

    @commands.Cog.listener()
    async def on_voice_state_update(
        self, member: discord.Member, before: discord.VoiceState, after: discord.VoiceState
    ) -> None:
        player = member.guild.voice_client
        if not isinstance(player, MusicPlayer) or player.closing:
            return

        bot_user = self.bot.user
        if bot_user is not None and member.id == bot_user.id:
            if after.channel is None:
                # Alguém desconectou o bot manualmente: o wavelink já destrói o player; só limpamos o painel.
                player.closing = True
                if player.empty_task:
                    player.empty_task.cancel()
                await self._close_panel(player, "👋 Fui desconectado do canal de voz.")
                return
            channel = after.channel  # bot foi movido de canal
        else:
            channel = player.channel
            if channel not in (before.channel, after.channel):
                return  # evento de outro canal

        if channel is None:
            return

        if any(not m.bot for m in channel.members):
            if player.empty_task:
                player.empty_task.cancel()
                player.empty_task = None
        elif player.empty_task is None or player.empty_task.done():
            player.empty_task = asyncio.create_task(self._empty_countdown(player))

    async def _empty_countdown(self, player: MusicPlayer) -> None:
        try:
            await asyncio.sleep(self.cfg.empty_timeout)
        except asyncio.CancelledError:
            return
        channel = player.channel
        if channel is not None and not any(not m.bot for m in channel.members):
            await self.teardown(player, "👋 O canal de voz ficou vazio, então saí para economizar recursos.")

    # ================================================================== comandos: reprodução

    @app_commands.command(name="play", description="Toca uma música ou playlist (nome ou link)")
    @app_commands.describe(busca="Nome da música ou link (YouTube, Spotify, SoundCloud, Bandcamp...)")
    @app_commands.checks.cooldown(1, 2.0, key=lambda i: i.user.id)
    async def play(self, interaction: discord.Interaction, busca: str) -> None:
        await interaction.response.defer()  # a busca pode passar dos 3s que o Discord permite
        player, member = await self.get_player(interaction, connect=True)
        player.text_channel = interaction.channel  # type: ignore[assignment]

        results = await self.search(busca)
        if not results:
            raise MusicError("Nenhum resultado encontrado para essa busca.")
        room = self._queue_room(player)

        if isinstance(results, wavelink.Playlist):
            tracks = results.tracks[:room]
            for t in tracks:
                t.extras = {"requester_id": member.id}
            added = player.queue.put(tracks)
            message = f"📃 Playlist **{discord.utils.escape_markdown(results.name)}**: {added} músicas adicionadas."
            if len(results.tracks) > added:
                message += f" ({len(results.tracks) - added} ignoradas: fila cheia)"
        else:
            track = results[0]
            track.extras = {"requester_id": member.id}
            player.queue.put(track)
            message = f"🎵 Adicionada à fila: **{track_label(track)}** `{fmt_duration(track.length)}`"

        await self._start_if_idle(player)
        await interaction.followup.send(message, suppress_embeds=True)

    @app_commands.command(name="pause", description="Pausa a música atual")
    async def pause(self, interaction: discord.Interaction) -> None:
        player, member = await self.get_player(interaction)
        await self.set_paused(member, player, True)
        await interaction.response.send_message("⏸️ Pausado.")
        await self.refresh_panel(player)

    @app_commands.command(name="resume", description="Retoma a música pausada")
    async def resume(self, interaction: discord.Interaction) -> None:
        player, member = await self.get_player(interaction)
        await self.set_paused(member, player, False)
        await interaction.response.send_message("▶️ Retomado.")
        await self.refresh_panel(player)

    @app_commands.command(name="skip", description="Pula a música (ou vota para pular, se você não for DJ)")
    async def skip(self, interaction: discord.Interaction) -> None:
        player, member = await self.get_player(interaction)
        _, message = await self.skip_or_vote(member, player)
        await interaction.response.send_message(message, suppress_embeds=True)

    @app_commands.command(name="previous", description="Volta para a música anterior")
    async def previous(self, interaction: discord.Interaction) -> None:
        player, member = await self.get_player(interaction)
        await self.require_dj(member, player)

        history = player.queue.history
        # play() coloca cada faixa tocada no histórico, então o último item é a faixa atual.
        offset = 2 if player.current is not None else 1
        if history is None or len(history) < offset:
            raise MusicError("Não há música anterior no histórico.")

        previous = history[-offset]
        for _ in range(offset):
            history.delete(len(history) - 1)
        if player.current is not None:
            player.queue.put_at(0, player.current)  # a atual volta para o topo da fila

        player.queue.loaded = previous  # mantém o loop de faixa coerente
        await player.play(previous)
        await interaction.response.send_message(f"⏮️ Voltando para **{track_label(previous)}**", suppress_embeds=True)

    @app_commands.command(name="seek", description="Pula para um ponto da música (ex.: 1:30 ou 90)")
    @app_commands.describe(posicao="Tempo em segundos ou mm:ss")
    async def seek(self, interaction: discord.Interaction, posicao: str) -> None:
        player, member = await self.get_player(interaction)
        track = player.current
        if track is None:
            raise MusicError("Não há nada tocando.")
        await self.require_dj_or_owner(member, player)
        if track.is_stream or not track.is_seekable:
            raise MusicError("Não dá para avançar/voltar nesta faixa.")
        ms = parse_time(posicao)
        if ms >= track.length:
            raise MusicError(f"A música tem só {fmt_duration(track.length)}.")
        await player.seek(ms)
        await interaction.response.send_message(f"⏩ Indo para `{fmt_duration(ms)}`.")

    @app_commands.command(name="stop", description="Para a música, limpa a fila e sai do canal")
    async def stop(self, interaction: discord.Interaction) -> None:
        player, member = await self.get_player(interaction)
        await self.require_dj(member, player)
        await interaction.response.send_message("⏹️ Parado. Até a próxima!")
        await self.teardown(player, f"⏹️ Reprodução encerrada por {member.mention}.")

    @app_commands.command(name="nowplaying", description="Mostra a música atual com o progresso")
    async def nowplaying(self, interaction: discord.Interaction) -> None:
        player = interaction.guild.voice_client if interaction.guild else None
        if not isinstance(player, MusicPlayer) or player.current is None:
            raise MusicError("Não há nada tocando.")
        await interaction.response.send_message(embed=build_nowplaying_embed(player))

    # ================================================================== comandos: fila

    @app_commands.command(name="queue", description="Mostra a fila de reprodução")
    @app_commands.describe(pagina="Página da fila (10 músicas por página)")
    async def queue(self, interaction: discord.Interaction, pagina: app_commands.Range[int, 1] = 1) -> None:
        player = interaction.guild.voice_client if interaction.guild else None
        if not isinstance(player, MusicPlayer) or (player.current is None and player.queue.is_empty):
            raise MusicError("A fila está vazia.")

        per_page = 10
        total = len(player.queue)
        pages = max(1, -(-total // per_page))  # divisão com arredondamento para cima
        pagina = min(pagina, pages)
        start = (pagina - 1) * per_page

        embed = discord.Embed(title="📜 Fila de reprodução", color=COLOR_PLAYING)
        if player.current:
            embed.add_field(name="Tocando agora", value=track_label(player.current), inline=False)

        lines = [
            f"`{i}.` {track_label(t, max_len=60)} `{fmt_duration(t.length)}`"
            + (f" — <@{requester_id(t)}>" if requester_id(t) else "")
            for i, t in enumerate(itertools.islice(player.queue, start, start + per_page), start=start + 1)
        ]
        if not lines and player.autodj:
            lines = ["🤖 Fila vazia: o Auto-DJ escolhe a próxima."]
        embed.add_field(name="A seguir", value="\n".join(lines) or "Nada na fila.", inline=False)

        total_ms = sum(t.length for t in player.queue if not t.is_stream)
        embed.set_footer(
            text=f"Página {pagina}/{pages} • {total} músicas • {fmt_duration(total_ms)} no total • "
            f"Loop: {LOOP_LABELS[player.queue.mode]}"
        )
        await interaction.response.send_message(embed=embed)

    @app_commands.command(name="remove", description="Remove uma música da fila pela posição")
    @app_commands.describe(posicao="Posição na fila (veja em /queue)")
    async def remove(self, interaction: discord.Interaction, posicao: app_commands.Range[int, 1]) -> None:
        player, member = await self.get_player(interaction)
        if posicao > len(player.queue):
            raise MusicError(f"A fila só tem {len(player.queue)} música(s).")
        track = player.queue[posicao - 1]
        if requester_id(track) != member.id:
            await self.require_dj(member, player)  # remover música de outra pessoa exige DJ
        player.queue.delete(posicao - 1)
        await interaction.response.send_message(f"🗑️ Removida: **{track_label(track)}**", suppress_embeds=True)
        await self.refresh_panel(player)

    @app_commands.command(name="move", description="Move uma música para outra posição da fila")
    @app_commands.describe(de="Posição atual", para="Nova posição")
    async def move(
        self, interaction: discord.Interaction, de: app_commands.Range[int, 1], para: app_commands.Range[int, 1]
    ) -> None:
        player, member = await self.get_player(interaction)
        await self.require_dj(member, player)
        size = len(player.queue)
        if de > size or para > size:
            raise MusicError(f"A fila só tem {size} música(s).")
        track = player.queue[de - 1]
        player.queue.delete(de - 1)
        player.queue.put_at(para - 1, track)
        await interaction.response.send_message(
            f"↕️ **{track_label(track)}** movida para a posição {para}.", suppress_embeds=True
        )
        await self.refresh_panel(player)

    @app_commands.command(name="clear", description="Limpa a fila (a música atual continua)")
    async def clear(self, interaction: discord.Interaction) -> None:
        player, member = await self.get_player(interaction)
        await self.require_dj(member, player)
        count = len(player.queue)
        player.queue.clear()
        await interaction.response.send_message(f"🧹 Fila limpa ({count} músicas removidas).")
        await self.refresh_panel(player)

    @app_commands.command(name="loop", description="Define o modo de repetição")
    @app_commands.describe(modo="desligado, faixa (repete a atual) ou fila (repete tudo). Vazio = alterna.")
    async def loop(
        self, interaction: discord.Interaction, modo: Literal["desligado", "faixa", "fila"] | None = None
    ) -> None:
        player, member = await self.get_player(interaction)
        await self.set_loop(member, player, LOOP_BY_NAME[modo] if modo else None)
        await interaction.response.send_message(f"🔁 Loop: **{LOOP_LABELS[player.queue.mode]}**")
        await self.refresh_panel(player)

    @app_commands.command(name="volume", description="Ajusta o volume (0 a 150). Fica salvo para o servidor.")
    @app_commands.describe(nivel="Volume de 0 a 150 (100 = original)")
    async def volume(self, interaction: discord.Interaction, nivel: app_commands.Range[int, 0, 150]) -> None:
        player, member = await self.get_player(interaction)
        await self.require_dj(member, player)
        await player.set_volume(nivel)
        await self.db.set_volume(member.guild.id, nivel)
        await interaction.response.send_message(f"🔊 Volume ajustado para **{nivel}%**.")
        await self.refresh_panel(player)

    @app_commands.command(name="autoplay", description="Liga/desliga o Auto-DJ (toca músicas relacionadas quando a fila acaba)")
    @app_commands.describe(ativo="True para ligar, False para desligar")
    async def autoplay(self, interaction: discord.Interaction, ativo: bool) -> None:
        assert interaction.guild is not None and isinstance(interaction.user, discord.Member)
        player = interaction.guild.voice_client
        if isinstance(player, MusicPlayer):
            player, member = await self.get_player(interaction)  # exige estar no mesmo canal
            await self.require_dj(member, player)
            player.autodj = ativo
            if not ativo:
                player.autodj_pool.clear()
        else:
            await self.require_dj(interaction.user, None)

        await self.db.set_autoplay(interaction.guild.id, ativo)
        status = "ligado 🤖" if ativo else "desligado"
        await interaction.response.send_message(f"Auto-DJ **{status}** (preferência salva para este servidor).")

        if isinstance(player, MusicPlayer):
            # Ligou com o bot parado no fim da fila: já começa a recomendar a partir da última música.
            history = player.queue.history
            if ativo and player.current is None and player.queue.is_empty and history:
                await self._autodj_next(player, history[-1])
            else:
                await self.refresh_panel(player)

    # ================================================================== playlists (SQLite)

    async def _playlist_autocomplete(
        self, interaction: discord.Interaction, current: str
    ) -> list[app_commands.Choice[str]]:
        if interaction.guild_id is None:
            return []
        names = await self.db.search_playlist_names(interaction.guild_id, current.strip())
        return [app_commands.Choice(name=n, value=n) for n in names]

    @playlist.command(name="salvar", description="Salva a música atual + a fila como uma playlist do servidor")
    @app_commands.describe(nome="Nome da playlist (até 50 caracteres)")
    async def playlist_save(self, interaction: discord.Interaction, nome: app_commands.Range[str, 1, 50]) -> None:
        assert interaction.guild is not None
        nome = nome.strip()
        if not nome:
            raise MusicError("Dê um nome válido para a playlist.")

        player = interaction.guild.voice_client
        if not isinstance(player, MusicPlayer):
            raise MusicError("Não há nada tocando para salvar. Monte uma fila com `/play` primeiro.")

        tracks = ([player.current] if player.current else []) + list(player.queue)
        if not tracks:
            raise MusicError("A fila está vazia.")
        tracks = tracks[: self.cfg.max_playlist_size]

        # raw_data é o JSON da faixa vindo do Lavalink: permite recriá-la depois sem nova busca.
        saved = [
            SavedTrack(title=t.title, uri=t.uri, raw_data=json.dumps(t.raw_data, separators=(",", ":")))
            for t in tracks
        ]
        try:
            await self.db.create_playlist(interaction.guild.id, nome, interaction.user.id, saved)
        except PlaylistExistsError:
            raise MusicError(
                f"Já existe uma playlist chamada **{nome}**. Escolha outro nome ou exclua a antiga."
            ) from None

        await interaction.response.send_message(
            f"💾 Playlist **{discord.utils.escape_markdown(nome)}** salva com {len(saved)} músicas."
        )

    @playlist.command(name="tocar", description="Adiciona uma playlist salva à fila")
    @app_commands.describe(nome="Nome da playlist")
    @app_commands.autocomplete(nome=_playlist_autocomplete)
    async def playlist_play(self, interaction: discord.Interaction, nome: str) -> None:
        assert interaction.guild is not None
        await interaction.response.defer()

        saved = await self.db.get_playlist_tracks(interaction.guild.id, nome.strip())
        if saved is None:
            raise MusicError(f"Playlist **{nome}** não encontrada. Veja as disponíveis com `/playlist listar`.")
        if not saved:
            raise MusicError("Essa playlist está vazia.")

        player, member = await self.get_player(interaction, connect=True)
        player.text_channel = interaction.channel  # type: ignore[assignment]
        room = self._queue_room(player)

        # Recria as faixas direto do JSON salvo: nenhuma busca nova no YouTube/Lavalink.
        tracks: list[wavelink.Playable] = []
        broken = 0
        for item in saved[:room]:
            try:
                track = wavelink.Playable(json.loads(item.raw_data))
            except (ValueError, KeyError, TypeError):
                broken += 1
                continue
            track.extras = {"requester_id": member.id}
            tracks.append(track)

        if not tracks:
            raise MusicError("Não consegui ler nenhuma música dessa playlist (dados corrompidos).")

        added = player.queue.put(tracks)
        await self._start_if_idle(player)

        message = f"📃 Playlist **{discord.utils.escape_markdown(nome)}**: {added} músicas adicionadas à fila."
        if broken:
            message += f" ({broken} com erro foram ignoradas)"
        if len(saved) > room:
            message += f" ({len(saved) - room} ignoradas: fila cheia)"
        await interaction.followup.send(message)

    @playlist.command(name="listar", description="Lista as playlists salvas neste servidor")
    async def playlist_list(self, interaction: discord.Interaction) -> None:
        assert interaction.guild is not None
        playlists = await self.db.list_playlists(interaction.guild.id)
        if not playlists:
            raise MusicError("Nenhuma playlist salva ainda. Use `/playlist salvar`.")

        lines = [
            f"• **{discord.utils.escape_markdown(p.name)}** — {p.track_count} músicas (por <@{p.owner_id}>)"
            for p in playlists
        ]
        embed = discord.Embed(title="💾 Playlists do servidor", description="\n".join(lines), color=COLOR_PLAYING)
        embed.set_footer(text="Toque uma com /playlist tocar")
        await interaction.response.send_message(embed=embed)

    @playlist.command(name="excluir", description="Exclui uma playlist (criador ou quem tem 'Gerenciar Servidor')")
    @app_commands.describe(nome="Nome da playlist")
    @app_commands.autocomplete(nome=_playlist_autocomplete)
    async def playlist_delete(self, interaction: discord.Interaction, nome: str) -> None:
        assert interaction.guild is not None and isinstance(interaction.user, discord.Member)
        nome = nome.strip()
        owner = await self.db.get_playlist_owner(interaction.guild.id, nome)
        if owner is None:
            raise MusicError(f"Playlist **{nome}** não encontrada.")
        if owner != interaction.user.id and not interaction.user.guild_permissions.manage_guild:
            raise MusicError("Só quem criou a playlist ou quem tem a permissão **Gerenciar Servidor** pode excluí-la.")

        await self.db.delete_playlist(interaction.guild.id, nome)
        await interaction.response.send_message(f"🗑️ Playlist **{discord.utils.escape_markdown(nome)}** excluída.")


async def setup(bot: VoyagerBot) -> None:
    await bot.add_cog(Music(bot))
