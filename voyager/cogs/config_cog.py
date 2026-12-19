"""Configurações do servidor (/config). Visível por padrão só para quem tem 'Gerenciar Servidor'."""

from __future__ import annotations

from typing import TYPE_CHECKING

import discord
from discord import app_commands
from discord.ext import commands

from voyager.permissions import resolve_dj_role

if TYPE_CHECKING:
    from voyager.main import VoyagerBot


class ServerConfig(commands.Cog):
    config = app_commands.Group(
        name="config",
        description="Configurações do VoyagerBot neste servidor",
        guild_only=True,
        # O dono do servidor pode liberar para outros cargos em Configurações > Integrações.
        default_permissions=discord.Permissions(manage_guild=True),
    )

    def __init__(self, bot: VoyagerBot) -> None:
        self.bot = bot

    @config.command(name="dj", description="Define o cargo DJ (deixe vazio para remover)")
    @app_commands.describe(cargo="Cargo que poderá pular, parar e mexer na fila sem votação")
    async def set_dj(self, interaction: discord.Interaction, cargo: discord.Role | None = None) -> None:
        assert interaction.guild is not None
        if cargo is not None and (cargo.is_default() or cargo.managed):
            await interaction.response.send_message(
                "⚠️ Escolha um cargo comum (não @everyone nem cargo de bot/integração).", ephemeral=True
            )
            return

        await self.bot.db.set_dj_role(interaction.guild.id, cargo.id if cargo else None)
        if cargo:
            text = f"🎧 Cargo DJ definido: {cargo.mention}."
        else:
            fallback = resolve_dj_role(interaction.guild, None)
            text = "🎧 Cargo DJ removido. " + (
                f"Vou usar o cargo chamado {fallback.mention}."
                if fallback
                else "Sem cargo DJ no servidor, todos podem controlar a música (modo aberto)."
            )
        await interaction.response.send_message(text, ephemeral=True)

    @config.command(name="ver", description="Mostra as configurações atuais")
    async def show(self, interaction: discord.Interaction) -> None:
        assert interaction.guild is not None
        cfg = self.bot.config
        settings = await self.bot.db.get_settings(interaction.guild.id, default_volume=cfg.default_volume)
        role = resolve_dj_role(interaction.guild, settings.dj_role_id)

        embed = discord.Embed(title="⚙️ Configurações do VoyagerBot", color=discord.Color.blurple())
        embed.add_field(
            name="Cargo DJ",
            value=role.mention if role else "Nenhum (modo aberto: todos controlam)",
            inline=False,
        )
        embed.add_field(name="Volume padrão", value=f"{settings.volume}%")
        embed.add_field(name="Auto-DJ", value="Ligado" if settings.autoplay else "Desligado")
        embed.add_field(
            name="Desconexão automática",
            value=f"{cfg.idle_timeout}s sem tocar • {cfg.empty_timeout}s com o canal vazio",
            inline=False,
        )
        embed.add_field(name="Fontes de busca", value=" → ".join(cfg.search_sources), inline=False)
        await interaction.response.send_message(embed=embed, ephemeral=True)


async def setup(bot: VoyagerBot) -> None:
    await bot.add_cog(ServerConfig(bot))
