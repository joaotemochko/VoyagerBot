"""
Regras de permissão (cargo DJ).

Quem é DJ:
  1. Quem tem a permissão "Gerenciar Servidor";
  2. Quem está sozinho com o bot no canal de voz;
  3. Quem tem o cargo DJ: o configurado com /config dj ou, se nenhum foi configurado,
     um cargo chamado "DJ".
  Se o servidor não tem cargo DJ nenhum, TODOS contam como DJ ("modo aberto"): o bot já
  funciona sem configuração em servidores pequenos, e as restrições ligam sozinhas quando
  um cargo DJ é criado.

Quem não é DJ pode: tocar músicas, ver a fila, pausar/retomar, avançar e pular a música que
ele mesmo pediu, remover da fila as músicas dele e votar para pular as dos outros.
"""

from __future__ import annotations

import discord

from voyager.player import MusicPlayer, requester_id


def resolve_dj_role(guild: discord.Guild, configured_id: int | None) -> discord.Role | None:
    if configured_id:
        role = guild.get_role(configured_id)
        if role is not None:
            return role
    return discord.utils.find(lambda r: r.name.lower() == "dj", guild.roles)


def is_dj(member: discord.Member, player: MusicPlayer | None, configured_role_id: int | None) -> bool:
    if member.guild_permissions.manage_guild:
        return True
    if player is not None:
        humans = player.humans_in_channel()
        if len(humans) == 1 and humans[0].id == member.id:
            return True
    role = resolve_dj_role(member.guild, configured_role_id)
    if role is None:
        return True  # modo aberto: servidor sem cargo DJ
    return member.get_role(role.id) is not None


def owns_current(member: discord.Member, player: MusicPlayer) -> bool:
    return requester_id(player.current) == member.id


def votes_needed(player: MusicPlayer) -> int:
    """Maioria simples das pessoas (não bots) no canal."""
    return len(player.humans_in_channel()) // 2 + 1
