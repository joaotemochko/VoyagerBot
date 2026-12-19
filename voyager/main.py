"""
Ponto de entrada do VoyagerBot.

Execute com:  python -m voyager.main

Decisões para economizar memória:
- Intents mínimos (apenas guilds + voice_states): nada de conteúdo de mensagens nem lista de membros.
- Cache de mensagens desligado (max_messages=None) e sem "chunking" de membros na inicialização.
- Cache de buscas do wavelink desligado (cache_capacity=None).
- Todo o áudio é processado pelo Lavalink; o processo Python só envia comandos.
"""

from __future__ import annotations

import asyncio
import logging
import signal

import discord
import wavelink
from discord.ext import commands

from voyager.config import Config
from voyager.database import Database

log = logging.getLogger("voyager")

EXTENSIONS = ("voyager.cogs.music_cog", "voyager.cogs.config_cog")


class VoyagerBot(commands.Bot):
    def __init__(self, config: Config) -> None:
        intents = discord.Intents.none()
        intents.guilds = True  # canais, cargos e permissões
        intents.voice_states = True  # saber quem está em qual canal de voz (obrigatório para música)

        super().__init__(
            # Só usamos Slash Commands; o prefixo por menção existe porque commands.Bot exige um.
            command_prefix=commands.when_mentioned,
            intents=intents,
            help_command=None,
            max_messages=None,  # sem cache de mensagens
            chunk_guilds_at_startup=False,  # não baixa a lista de membros dos servidores
            member_cache_flags=discord.MemberCacheFlags.from_intents(intents),  # cacheia só quem está em voz
            activity=discord.Activity(type=discord.ActivityType.listening, name="/play"),
            # Nenhuma mensagem do bot notifica ninguém: um título de música com "@everyone"
            # não marca o servidor inteiro. Menções continuam aparecendo como texto.
            allowed_mentions=discord.AllowedMentions.none(),
        )
        self.config = config
        self.db = Database(config.db_path)

    async def setup_hook(self) -> None:
        # Encerramento gracioso no `docker stop` (SIGTERM). Não existe no Windows, por isso o try.
        loop = asyncio.get_running_loop()
        for sig in (signal.SIGTERM, signal.SIGINT):
            try:
                loop.add_signal_handler(sig, lambda: asyncio.create_task(self.close()))
            except (NotImplementedError, RuntimeError):
                pass

        await self.db.connect()

        # Conexão com o Lavalink. retries=None => tenta para sempre, com backoff, até o
        # Lavalink subir (ele demora alguns segundos a mais que o bot para iniciar).
        node = wavelink.Node(
            uri=self.config.lavalink_uri,
            password=self.config.lavalink_password,
            retries=None,
            inactive_player_timeout=self.config.idle_timeout,
            # O wavelink tem um detector de "canal vazio" baseado em fim de faixas; usamos o
            # nosso, baseado em tempo (ver music_cog), por isso desligamos o dele.
            inactive_channel_tokens=None,
        )
        log.info("Conectando ao Lavalink em %s ...", self.config.lavalink_uri)
        await wavelink.Pool.connect(nodes=[node], client=self, cache_capacity=None)

        for ext in EXTENSIONS:
            await self.load_extension(ext)

        await self._sync_commands()

    async def _sync_commands(self) -> None:
        try:
            if self.config.guild_id:
                # Sincronização num único servidor: aparece na hora (ideal para desenvolvimento).
                guild = discord.Object(id=self.config.guild_id)
                self.tree.copy_global_to(guild=guild)
                synced = await self.tree.sync(guild=guild)
                log.info("%d comandos sincronizados no servidor %s.", len(synced), self.config.guild_id)
            else:
                synced = await self.tree.sync()
                log.info("%d comandos sincronizados globalmente.", len(synced))
        except discord.HTTPException:
            log.exception("Falha ao sincronizar os Slash Commands com o Discord.")

    async def on_ready(self) -> None:
        assert self.user is not None
        log.info("Logado como %s (id=%s) em %d servidor(es).", self.user, self.user.id, len(self.guilds))

    async def on_wavelink_node_ready(self, payload: wavelink.NodeReadyEventPayload) -> None:
        log.info(
            "Lavalink pronto: node=%s, sessão retomada=%s", payload.node.identifier, payload.resumed
        )

    async def close(self) -> None:
        log.info("Encerrando o VoyagerBot...")
        # Desconecta dos canais de voz antes de fechar, para não deixar o bot "fantasma" nos canais.
        for vc in list(self.voice_clients):
            try:
                await vc.disconnect(force=True)
            except Exception:  # noqa: BLE001 — no encerramento, falhas aqui não importam
                pass
        await self.db.close()
        await super().close()


def main() -> None:
    config = Config.from_env()
    discord.utils.setup_logging(level=getattr(logging, config.log_level, logging.INFO))

    bot = VoyagerBot(config)
    # log_handler=None porque o logging já foi configurado acima.
    bot.run(config.token, log_handler=None)


if __name__ == "__main__":
    main()
