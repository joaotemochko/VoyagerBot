# VoyagerBot

Bot de música para Discord feito para gastar pouca memória (cabe numa VPS gratuita de 512 MB a 1 GB).
Usa Python 3.12, discord.py (Slash Commands), wavelink 3 e Lavalink v4. Todo o áudio é processado pelo Lavalink.

## Estrutura

```
VoyagerBot/
├── voyager/
│   ├── main.py            # ponto de entrada: intents mínimos, conexão com Lavalink, sync dos comandos
│   ├── config.py          # leitura das variáveis de ambiente
│   ├── database.py        # aiosqlite: playlists, preferências (com cache) e migrações
│   ├── player.py          # MusicPlayer (estado por servidor) e utilidades
│   ├── permissions.py     # regras do cargo DJ e da votação
│   ├── ui.py              # embeds e botões do painel
│   └── cogs/
│       ├── music_cog.py   # comandos, Auto-DJ, playlists, desconexão automática
│       └── config_cog.py  # /config (cargo DJ)
├── lavalink/
│   └── application.yml    # configuração do Lavalink v4 (plugins YouTube + LavaSrc)
├── Dockerfile             # imagem do bot (python:3.12-slim, usuário sem root)
├── docker-compose.yml     # Lavalink + bot com limites de memória
├── requirements.txt
└── .env.example
```

## Como subir

1. Crie o bot no [Discord Developer Portal](https://discord.com/developers/applications) e copie o token.
   Nenhum *privileged intent* é necessário.
2. Convide o bot com os escopos `bot` e `applications.commands` e as permissões: Ver canais, Enviar mensagens,
   Inserir links, Conectar e Falar.
3. Na VPS:
   ```bash
   cp .env.example .env      # preencha DISCORD_TOKEN e LAVALINK_PASSWORD
   docker compose up -d --build
   docker compose logs -f bot
   ```
   Na primeira inicialização o Lavalink baixa o plugin do YouTube. O bot fica tentando conectar
   até o Lavalink terminar de subir (cerca de 10 a 30 s).

### VPS de 512 MB

Troque os valores marcados com `512MB` no `docker-compose.yml` e crie swap no host:

```bash
sudo fallocate -l 1G /swapfile && sudo chmod 600 /swapfile && sudo mkswap /swapfile && sudo swapon /swapfile
echo '/swapfile none swap sw 0 0' | sudo tee -a /etc/fstab
```

## Comandos

| Comando | O que faz | Quem pode |
|---|---|---|
| `/play busca` | Toca pelo nome ou link (YouTube, Spotify, SoundCloud, Bandcamp, Twitch, Vimeo) | Todos |
| `/queue [pagina]` `/nowplaying` | Fila e música atual com barra de progresso | Todos |
| `/pause` `/resume` `/seek posicao` | Pausar, retomar, ir para um ponto da música (`1:30`) | DJ ou quem pediu a música |
| `/skip` | Pula na hora (DJ ou quem pediu); os demais votam (maioria do canal) | Todos |
| `/remove posicao` | Remove da fila | Quem pediu a música, ou DJ |
| `/previous` `/move` `/clear` | Música anterior, reordenar, limpar a fila | DJ |
| `/stop` `/loop` `/volume` `/autoplay` | Parar, repetir, volume e Auto-DJ (volume e Auto-DJ ficam salvos) | DJ |
| `/playlist salvar/tocar/listar` | Playlists do servidor (SQLite) | Todos |
| `/playlist excluir` | Apaga uma playlist | Quem criou, ou Gerenciar Servidor |
| `/config dj [cargo]` `/config ver` | Define o cargo DJ e mostra as configurações | Gerenciar Servidor |

### Quem é DJ

- Quem tem a permissão **Gerenciar Servidor**;
- quem tem o cargo definido em `/config dj` ou, se nenhum foi definido, um cargo chamado **DJ**;
- quem está **sozinho** com o bot no canal de voz.

Se o servidor não tem cargo DJ nenhum, todos contam como DJ (modo aberto). Assim o bot funciona sem
configuração em servidores pequenos, e as restrições passam a valer assim que um cargo DJ é criado.

### Painel, Auto-DJ e desconexão

- O painel com botões (Pausar/Retomar, Pular/Votar, Loop, Embaralhar, Parar) é reenviado a cada faixa e
  continua funcionando depois que o bot reinicia. Os botões seguem as mesmas regras de DJ dos comandos.
- O **Auto-DJ** funciona com qualquer fonte: acha a música no YouTube e usa o mix automático do YouTube Music.
  Se o YouTube falhar, ele usa outras músicas do mesmo artista no SoundCloud. Também evita repetir as últimas
  ~30 músicas.
- Buscas por nome tentam as fontes de `SEARCH_SOURCES` em ordem (padrão: YouTube Music, depois SoundCloud).
- O bot sai do canal sozinho depois de `IDLE_TIMEOUT` segundos sem tocar nada, ou de `EMPTY_TIMEOUT` segundos
  com o canal vazio.

## Spotify (opcional)

1. Crie um app em <https://developer.spotify.com/dashboard> e copie o **Client ID** e o **Client Secret**.
2. No `.env`, coloque `SPOTIFY_ENABLED=true` e as duas credenciais.
3. `docker compose up -d` (o Lavalink reinicia com o Spotify ligado).

O Spotify não transmite áudio para bots. O plugin LavaSrc lê o link e toca a mesma faixa achada no YouTube
(pelo código ISRC ou pelo nome) ou, se não encontrar, no SoundCloud. Deezer e Apple Music ficam desligados:
tocar direto do Deezer exige uma chave que contorna a proteção dele, e o Apple Music exige uma conta paga de
desenvolvedor.

## Rodar sem Docker (desenvolvimento)

Precisa de um Lavalink rodando em `localhost:2333` e das variáveis do `.env` exportadas no terminal.

```bash
python -m venv .venv && .venv/bin/pip install -r requirements.txt
python -m voyager.main
```

## Se o YouTube parar de funcionar

O YouTube muda com frequência e às vezes bloqueia servidores. Atualize a versão do `youtube-plugin` no
`application.yml` e, se precisar, configure OAuth ou poToken seguindo o
[README do youtube-source](https://github.com/lavalink-devs/youtube-source). Buscas pelo SoundCloud continuam
funcionando enquanto isso, por exemplo com links diretos do SoundCloud.
