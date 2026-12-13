import asyncio
import json
import os
import re
import time
from collections import defaultdict, deque
from typing import Dict, List, Optional

import discord
from discord import app_commands
from discord.ext import commands

# Dependencias opcionales para música / IA según el entorno (Termux / Bot-Hosting / PC)
try:
    import yt_dlp  # type: ignore
    HAS_YTDLP = True
except ImportError:
    HAS_YTDLP = False

try:
    import nacl  # type: ignore
    HAS_NACL = True
except ImportError:
    HAS_NACL = False

try:
    from openai import AsyncOpenAI  # type: ignore
    HAS_OPENAI = True
except ImportError:
    HAS_OPENAI = False


# ==============================================================================
# CONFIGURACIÓN Y PERSISTENCIA
# ==============================================================================
DATA_FILE = "bot_config_v2_7.json"

DEFAULT_GUILD_CONFIG = {
    "welcome_channel_id": None,
    "leave_channel_id": None,
    "welcome_message": "Bienvenido/a {mention} a **{server}**! Ahora somos **{member_count}** miembros.",
    "leave_message": "**{user}** ({user_tag}) ha salido de **{server}**. Ahora somos **{member_count}** miembros.",
    "embed_color": 0x5865F2,
    "automod": {
        "enabled": True,
        "anti_invites": True,
        "anti_links": False,
        "anti_spam_msgs": 5,
        "anti_spam_seconds": 6,
        "anti_mentions": 5,
        "banned_words": [],
        "punishment": "delete_warn",  # delete | timeout | delete_warn | delete_timeout
        "timeout_minutes": 10,
        "log_channel_id": None,
    },
    "antinuke_whitelist": [],
    "ticket_category_id": None,
    "ticket_log_channel_id": None,
}


def load_data() -> dict:
    if not os.path.exists(DATA_FILE):
        return {"guilds": {}, "warns": {}}
    try:
        with open(DATA_FILE, "r", encoding="utf-8") as f:
            data = json.load(f)
            data.setdefault("guilds", {})
            data.setdefault("warns", {})
            return data
    except Exception:
        return {"guilds": {}, "warns": {}}


def save_data(data: dict) -> None:
    tmp = f"{DATA_FILE}.tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(data, f, indent=2, ensure_ascii=False)
    os.replace(tmp, DATA_FILE)


DB = load_data()


def get_guild_cfg(guild_id: int) -> dict:
    gid = str(guild_id)
    if gid not in DB["guilds"]:
        DB["guilds"][gid] = json.loads(json.dumps(DEFAULT_GUILD_CONFIG))
        save_data(DB)
    else:
        # Asegurar llaves nuevas si el archivo viene de versión anterior
        cfg = DB["guilds"][gid]
        for k, v in DEFAULT_GUILD_CONFIG.items():
            if k not in cfg:
                cfg[k] = json.loads(json.dumps(v))
        for ak, av in DEFAULT_GUILD_CONFIG["automod"].items():
            if ak not in cfg["automod"]:
                cfg["automod"][ak] = av
    return DB["guilds"][gid]


def add_warn(guild_id: int, user_id: int, reason: str) -> int:
    gid = str(guild_id)
    uid = str(user_id)
    DB["warns"].setdefault(gid, {}).setdefault(uid, []).append(
        {"reason": reason, "ts": int(time.time())}
    )
    save_data(DB)
    return len(DB["warns"][gid][uid])


# ==============================================================================
# INTENTS Y BOT
# ==============================================================================
intents = discord.Intents.default()
intents.message_content = True
intents.members = True
intents.guilds = True
intents.voice_states = True


class LeagueBot(commands.Bot):
    def __init__(self):
        super().__init__(command_prefix="!", intents=intents)
        self.spam_tracker: Dict[tuple, deque] = defaultdict(lambda: deque(maxlen=20))
        self.ai_history: Dict[int, List[dict]] = defaultdict(list)

    async def setup_hook(self):
        await self.tree.sync()
        print(f"Comandos sincronizados para {self.user}")


bot = LeagueBot()


def has_mod_perms(member: discord.Member) -> bool:
    perms = member.guild_permissions
    return perms.administrator or perms.manage_guild or perms.moderate_members


# ==============================================================================
# 1. MÓDULO AUTO-MOD
# ==============================================================================
INVITE_REGEX = re.compile(
    r"(https?://)?(www\.)?(discord\.(gg|io|me|li)|discordapp\.com/invite)/[a-zA-Z0-9-]+",
    re.IGNORECASE,
)
URL_REGEX = re.compile(r"https?://\S+", re.IGNORECASE)


async def apply_automod_punishment(message: discord.Message, reason: str, cfg: dict):
    am = cfg["automod"]
    punishment = am.get("punishment", "delete_warn")
    member = message.author
    if not isinstance(member, discord.Member):
        return

    deleted = False
    if "delete" in punishment or punishment == "delete":
        try:
            await message.delete()
            deleted = True
        except discord.Forbidden:
            pass

    actions_taken = []
    if deleted:
        actions_taken.append("Mensaje eliminado")

    if "warn" in punishment:
        total_warns = add_warn(message.guild.id, member.id, f"[AutoMod] {reason}")
        actions_taken.append(f"Warn #{total_warns}")

    if "timeout" in punishment:
        mins = int(am.get("timeout_minutes", 10))
        try:
            until = discord.utils.utcnow() + discord.timedelta(minutes=mins)
            await member.timeout(until, reason=f"AutoMod: {reason}")
            actions_taken.append(f"Aislamiento {mins}m")
        except discord.Forbidden:
            actions_taken.append("Sin permiso para aislar")

    # Aviso breve en canal que se borra solo
    try:
        aviso = await message.channel.send(
            f"{member.mention} ⚠️ Mensaje bloqueado por **AutoMod**: *{reason}* ({', '.join(actions_taken) or 'revisado'})."
        )
        await asyncio.sleep(5)
        await aviso.delete()
    except Exception:
        pass

    # Log de AutoMod si está configurado
    log_id = am.get("log_channel_id")
    if log_id:
        log_ch = message.guild.get_channel(int(log_id))
        if isinstance(log_ch, discord.TextChannel):
            embed = discord.Embed(
                title="🛡️ AutoMod — Acción ejecutada",
                color=discord.Color.orange(),
                timestamp=discord.utils.utcnow(),
            )
            embed.add_field(name="Usuario", value=f"{member.mention} (`{member.id}`)", inline=True)
            embed.add_field(name="Canal", value=message.channel.mention, inline=True)
            embed.add_field(name="Motivo", value=reason, inline=False)
            embed.add_field(name="Acciones", value=", ".join(actions_taken) or "Ninguna", inline=False)
            if message.content:
                embed.add_field(name="Contenido", value=message.content[:1000], inline=False)
            try:
                await log_ch.send(embed=embed)
            except Exception:
                pass


async def check_automod(message: discord.Message) -> bool:
    """Devuelve True si el mensaje fue interceptado por AutoMod."""
    if not message.guild or message.author.bot:
        return False
    if not isinstance(message.author, discord.Member):
        return False
    if has_mod_perms(message.author):
        return False

    cfg = get_guild_cfg(message.guild.id)
    am = cfg["automod"]
    if not am.get("enabled", True):
        return False

    content = message.content or ""
    lower = content.lower()

    # 1. Anti-invitaciones Discord
    if am.get("anti_invites", True) and INVITE_REGEX.search(content):
        await apply_automod_punishment(message, "Invitación de Discord no permitida", cfg)
        return True

    # 2. Anti-enlaces externos
    if am.get("anti_links", False) and URL_REGEX.search(content):
        await apply_automod_punishment(message, "Enlaces no permitidos", cfg)
        return True

    # 3. Palabras prohibidas
    banned_words = [w.strip().lower() for w in am.get("banned_words", []) if w.strip()]
    for bw in banned_words:
        if bw in lower:
            await apply_automod_punishment(message, f"Palabra prohibida detectada (`{bw}`)", cfg)
            return True

    # 4. Anti-menciones masivas
    mention_limit = int(am.get("anti_mentions", 5))
    total_mentions = len(message.mentions) + len(message.role_mentions) + (
        1 if message.mention_everyone else 0
    )
    if mention_limit > 0 and total_mentions >= mention_limit:
        await apply_automod_punishment(
            message, f"Menciones masivas ({total_mentions}/{mention_limit})", cfg
        )
        return True

    # 5. Anti-spam por velocidad
    spam_limit = int(am.get("anti_spam_msgs", 5))
    spam_window = float(am.get("anti_spam_seconds", 6))
    if spam_limit > 0:
        key = (message.guild.id, message.author.id)
        now = time.monotonic()
        dq = bot.spam_tracker[key]
        dq.append(now)
        while dq and (now - dq[0]) > spam_window:
            dq.popleft()
        if len(dq) >= spam_limit:
            dq.clear()
            await apply_automod_punishment(
                message, f"Spam detectado ({spam_limit} mensajes en {spam_window:.0f}s)", cfg
            )
            return True

    return False


automod_group = app_commands.Group(
    name="automod",
    description="Configura la moderación automática del servidor",
    default_permissions=discord.Permissions(manage_guild=True),
)


@automod_group.command(name="estado", description="Muestra la configuración actual de AutoMod")
async def automod_estado(interaction: discord.Interaction):
    cfg = get_guild_cfg(interaction.guild.id)
    am = cfg["automod"]
    embed = discord.Embed(
        title="🛡️ Estado de AutoMod",
        color=cfg.get("embed_color", 0x5865F2),
    )
    embed.add_field(name="Activo", value="✅ Sí" if am["enabled"] else "❌ No", inline=True)
    embed.add_field(name="Anti-Invitaciones", value="✅" if am["anti_invites"] else "❌", inline=True)
    embed.add_field(name="Anti-Enlaces", value="✅" if am["anti_links"] else "❌", inline=True)
    embed.add_field(
        name="Anti-Spam",
        value=f"{am['anti_spam_msgs']} msgs / {am['anti_spam_seconds']}s",
        inline=True,
    )
    embed.add_field(name="Anti-Menciones", value=f"≥ {am['anti_mentions']}", inline=True)
    embed.add_field(name="Sanción", value=f"`{am['punishment']}` ({am['timeout_minutes']}m)", inline=True)
    words = ", ".join(am["banned_words"]) if am["banned_words"] else "Ninguna"
    embed.add_field(name="Palabras prohibidas", value=words[:1024], inline=False)
    await interaction.response.send_message(embed=embed, ephemeral=True)


@automod_group.command(name="config", description="Ajusta reglas y sanciones de AutoMod")
@app_commands.describe(
    activo="Activar o desactivar AutoMod",
    anti_invitaciones="Bloquear enlaces de invitación a servidores de Discord",
    anti_enlaces="Bloquear cualquier enlace http/https",
    spam_mensajes="Cantidad de mensajes en el intervalo para activar anti-spam",
    spam_segundos="Ventana de tiempo en segundos para anti-spam",
    max_menciones="Cantidad de menciones para considerar mención masiva",
    sancion="Acción al infringir una regla",
    minutos_aislamiento="Duración del timeout en minutos",
    canal_logs="Canal donde registrar acciones de AutoMod",
)
@app_commands.choices(
    sancion=[
        app_commands.Choice(name="Solo borrar mensaje", value="delete"),
        app_commands.Choice(name="Borrar + Warn", value="delete_warn"),
        app_commands.Choice(name="Borrar + Timeout", value="delete_timeout"),
        app_commands.Choice(name="Borrar + Warn + Timeout", value="delete_warn_timeout"),
    ]
)
async def automod_config(
    interaction: discord.Interaction,
    activo: Optional[bool] = None,
    anti_invitaciones: Optional[bool] = None,
    anti_enlaces: Optional[bool] = None,
    spam_mensajes: Optional[int] = None,
    spam_segundos: Optional[int] = None,
    max_menciones: Optional[int] = None,
    sancion: Optional[str] = None,
    minutos_aislamiento: Optional[int] = None,
    canal_logs: Optional[discord.TextChannel] = None,
):
    cfg = get_guild_cfg(interaction.guild.id)
    am = cfg["automod"]
    if activo is not None:
        am["enabled"] = activo
    if anti_invitaciones is not None:
        am["anti_invites"] = anti_invitaciones
    if anti_enlaces is not None:
        am["anti_links"] = anti_enlaces
    if spam_mensajes is not None:
        am["anti_spam_msgs"] = max(2, spam_mensajes)
    if spam_segundos is not None:
        am["anti_spam_seconds"] = max(1, spam_segundos)
    if max_menciones is not None:
        am["anti_mentions"] = max(2, max_menciones)
    if sancion is not None:
        am["punishment"] = sancion
    if minutos_aislamiento is not None:
        am["timeout_minutes"] = max(1, min(40320, minutos_aislamiento))
    if canal_logs is not None:
        am["log_channel_id"] = canal_logs.id

    save_data(DB)
    await interaction.response.send_message("✅ Configuración de **AutoMod** guardada.", ephemeral=True)


@automod_group.command(name="palabras", description="Agrega o quita palabras prohibidas")
@app_commands.describe(accion="Agregar o quitar palabra", palabra="Palabra o frase a filtrar")
@app_commands.choices(
    accion=[
        app_commands.Choice(name="Agregar", value="add"),
        app_commands.Choice(name="Quitar", value="remove"),
    ]
)
async def automod_palabras(interaction: discord.Interaction, accion: str, palabra: str):
    cfg = get_guild_cfg(interaction.guild.id)
    words = cfg["automod"]["banned_words"]
    clean = palabra.strip().lower()
    if not clean:
        await interaction.response.send_message("⚠️ Escribe una palabra válida.", ephemeral=True)
        return

    if accion == "add":
        if clean not in words:
            words.append(clean)
            save_data(DB)
        await interaction.response.send_message(f"✅ Palabra `{clean}` añadida a la lista negra.", ephemeral=True)
    else:
        if clean in words:
            words.remove(clean)
            save_data(DB)
        await interaction.response.send_message(f"🗑️ Palabra `{clean}` eliminada de la lista negra.", ephemeral=True)


bot.tree.add_command(automod_group)


# ==============================================================================
# 2. MÓDULO WELCOMES & EXITS (BIENVENIDAS Y SALIDAS)
# ==============================================================================
def format_welcome_leave_text(template: str, member: discord.Member) -> str:
    guild = member.guild
    return (
        template.replace("{mention}", member.mention)
        .replace("{user}", member.display_name)
        .replace("{user_tag}", str(member))
        .replace("{server}", guild.name)
        .replace("{member_count}", str(guild.member_count or 0))
    )


@bot.event
async def on_member_join(member: discord.Member):
    cfg = get_guild_cfg(member.guild.id)
    ch_id = cfg.get("welcome_channel_id")
    if not ch_id:
        return
    channel = member.guild.get_channel(int(ch_id))
    if not isinstance(channel, discord.TextChannel):
        return

    desc = format_welcome_leave_text(
        cfg.get("welcome_message", DEFAULT_GUILD_CONFIG["welcome_message"]), member
    )
    embed = discord.Embed(
        title=f"👋 ¡Bienvenido/a a {member.guild.name}!",
        description=desc,
        color=discord.Color.green(),
        timestamp=discord.utils.utcnow(),
    )
    embed.set_thumbnail(url=member.display_avatar.url)
    embed.set_footer(text=f"ID: {member.id} • Miembro #{member.guild.member_count}")
    try:
        await channel.send(content=member.mention, embed=embed)
    except Exception:
        pass


@bot.event
async def on_member_remove(member: discord.Member):
    cfg = get_guild_cfg(member.guild.id)
    ch_id = cfg.get("leave_channel_id")
    if not ch_id:
        return
    channel = member.guild.get_channel(int(ch_id))
    if not isinstance(channel, discord.TextChannel):
        return

    desc = format_welcome_leave_text(
        cfg.get("leave_message", DEFAULT_GUILD_CONFIG["leave_message"]), member
    )
    embed = discord.Embed(
        title="📤 Hasta pronto",
        description=desc,
        color=discord.Color.red(),
        timestamp=discord.utils.utcnow(),
    )
    embed.set_thumbnail(url=member.display_avatar.url)
    embed.set_footer(text=f"ID: {member.id} • Quedan {member.guild.member_count} miembros")
    try:
        await channel.send(embed=embed)
    except Exception:
        pass


bienvenidas_group = app_commands.Group(
    name="bienvenidas",
    description="Configura los mensajes de bienvenida y despedida",
    default_permissions=discord.Permissions(manage_guild=True),
)


@bienvenidas_group.command(
    name="configurar",
    description="Configura canales y textos de bienvenida/salida. Variables: {mention}, {user}, {server}, {member_count}",
)
@app_commands.describe(
    canal_bienvenida="Canal público de bienvenidas",
    canal_salida="Canal público de salidas",
    mensaje_bienvenida="Texto personalizado de bienvenida",
    mensaje_salida="Texto personalizado de salida",
)
async def bienvenidas_configurar(
    interaction: discord.Interaction,
    canal_bienvenida: Optional[discord.TextChannel] = None,
    canal_salida: Optional[discord.TextChannel] = None,
    mensaje_bienvenida: Optional[str] = None,
    mensaje_salida: Optional[str] = None,
):
    cfg = get_guild_cfg(interaction.guild.id)
    if canal_bienvenida is not None:
        cfg["welcome_channel_id"] = canal_bienvenida.id
    if canal_salida is not None:
        cfg["leave_channel_id"] = canal_salida.id
    if mensaje_bienvenida is not None:
        cfg["welcome_message"] = mensaje_bienvenida
    if mensaje_salida is not None:
        cfg["leave_message"] = mensaje_salida
    save_data(DB)
    await interaction.response.send_message(
        "✅ Configuración de **Bienvenidas y Salidas** actualizada.", ephemeral=True
    )


@bienvenidas_group.command(name="probar", description="Simula el mensaje de bienvenida con tu usuario")
async def bienvenidas_probar(interaction: discord.Interaction):
    assert isinstance(interaction.user, discord.Member)
    await on_member_join(interaction.user)
    await interaction.response.send_message("✅ Prueba de bienvenida enviada.", ephemeral=True)


bot.tree.add_command(bienvenidas_group)


# ==============================================================================
# 3. MÓDULO EMBEDDING (CREADOR DE EMBEDS)
# ==============================================================================
class EmbedCreatorModal(discord.ui.Modal, title="✨ Creador de Embed"):
    titulo = discord.ui.TextInput(
        label="Título",
        placeholder="Ej. ¡Temporada 1 Iniciada!",
        required=False,
        max_length=256,
    )
    descripcion = discord.ui.TextInput(
        label="Descripción",
        style=discord.TextStyle.paragraph,
        placeholder="Escribe el cuerpo del mensaje aquí...",
        required=True,
        max_length=4000,
    )
    color_hex = discord.ui.TextInput(
        label="Color HEX (opcional)",
        placeholder="Ej. #5865F2 o #00FF88",
        required=False,
        max_length=10,
    )
    imagen_url = discord.ui.TextInput(
        label="URL de imagen grande (opcional)",
        placeholder="https://...",
        required=False,
        max_length=500,
    )
    pie_pagina = discord.ui.TextInput(
        label="Pie de página / Footer (opcional)",
        placeholder="Ej. Liga Competitiva • Staff",
        required=False,
        max_length=200,
    )

    def __init__(self, target_channel: discord.TextChannel, default_color: int):
        super().__init__()
        self.target_channel = target_channel
        self.default_color = default_color

    async def on_submit(self, interaction: discord.Interaction):
        color_val = self.default_color
        raw_color = (self.color_hex.value or "").strip().lstrip("#")
        if raw_color:
            try:
                color_val = int(raw_color, 16)
            except ValueError:
                await interaction.response.send_message(
                    "⚠️ Color HEX inválido. Usa un formato como `#5865F2`.", ephemeral=True
                )
                return

        embed = discord.Embed(
            title=self.titulo.value.strip() or None,
            description=self.descripcion.value,
            color=color_val,
            timestamp=discord.utils.utcnow(),
        )
        img = (self.imagen_url.value or "").strip()
        if img.startswith(("http://", "https://")):
            embed.set_image(url=img)
        if (self.pie_pagina.value or "").strip():
            embed.set_footer(text=self.pie_pagina.value.strip())

        await self.target_channel.send(embed=embed)
        await interaction.response.send_message(
            f"✅ Embed enviado en {self.target_channel.mention}.", ephemeral=True
        )


@bot.tree.command(name="embed", description="Abre un formulario visual para enviar un Embed personalizado")
@app_commands.describe(canal="Canal donde se publicará el embed (por defecto el actual)")
@app_commands.default_permissions(manage_messages=True)
async def embed_command(
    interaction: discord.Interaction, canal: Optional[discord.TextChannel] = None
):
    target = canal or interaction.channel
    if not isinstance(target, discord.TextChannel):
        await interaction.response.send_message("⚠️ Selecciona un canal de texto válido.", ephemeral=True)
        return
    cfg = get_guild_cfg(interaction.guild.id)
    await interaction.response.send_modal(
        EmbedCreatorModal(target, cfg.get("embed_color", 0x5865F2))
    )


# ==============================================================================
# 4. MÓDULO DE MÚSICA (VOICE + YT-DLP + FFMPEG)
# ==============================================================================
YTDL_OPTS = {
    "format": "bestaudio/best",
    "noplaylist": True,
    "quiet": True,
    "no_warnings": True,
    "default_search": "ytsearch",
    "source_address": "0.0.0.0",
}

FFMPEG_BEFORE_OPTS = "-reconnect 1 -reconnect_streamed 1 -reconnect_delay_max 5"
FFMPEG_OPTS = "-vn"


class MusicPlayer:
    def __init__(self, guild: discord.Guild):
        self.guild = guild
        self.queue: List[dict] = []
        self.current: Optional[dict] = None
        self.volume: float = 0.5

    def is_ready(self) -> tuple[bool, str]:
        if not HAS_NACL:
            return False, "Falta `PyNaCl` (`pip install PyNaCl`) para audio de voz en Discord."
        if not HAS_YTDLP:
            return False, "Falta `yt-dlp` (`pip install yt-dlp`) para buscar y extraer audio."
        return True, ""


music_players: Dict[int, MusicPlayer] = {}


def get_player(guild: discord.Guild) -> MusicPlayer:
    if guild.id not in music_players:
        music_players[guild.id] = MusicPlayer(guild)
    return music_players[guild.id]


async def extract_track(query: str) -> Optional[dict]:
    loop = asyncio.get_running_loop()

    def _run():
        with yt_dlp.YoutubeDL(YTDL_OPTS) as ydl:
            info = ydl.extract_info(query, download=False)
            if "entries" in info and info["entries"]:
                info = info["entries"][0]
            if not info:
                return None
            return {
                "title": info.get("title", "Audio desconocido"),
                "url": info.get("url"),
                "webpage_url": info.get("webpage_url", query),
                "duration": info.get("duration"),
            }

    return await loop.run_in_executor(None, _run)


async def play_next_in_queue(guild: discord.Guild, text_channel: Optional[discord.abc.Messageable]):
    player = get_player(guild)
    vc = guild.voice_client
    if not vc or not isinstance(vc, discord.VoiceClient):
        player.current = None
        return

    if not player.queue:
        player.current = None
        return

    track = player.queue.pop(0)
    player.current = track

    def _after(error: Optional[Exception]):
        if error:
            print(f"[Música] Error en reproducción: {error}")
        fut = asyncio.run_coroutine_threadsafe(
            play_next_in_queue(guild, text_channel), bot.loop
        )
        try:
            fut.result(timeout=5)
        except Exception:
            pass

    source = discord.FFmpegPCMAudio(
        track["url"],
        before_options=FFMPEG_BEFORE_OPTS,
        options=FFMPEG_OPTS,
    )
    transformed = discord.PCMVolumeTransformer(source, volume=player.volume)
    vc.play(transformed, after=_after)

    if text_channel:
        embed = discord.Embed(
            title="🎶 Reproduciendo ahora",
            description=f"**[{track['title']}]({track['webpage_url']})**",
            color=discord.Color.blurple(),
        )
        try:
            await text_channel.send(embed=embed)
        except Exception:
            pass


@bot.tree.command(name="play", description="Reproduce una canción por nombre o enlace en tu canal de voz")
@app_commands.describe(busqueda="Nombre de la canción o URL")
async def play_command(interaction: discord.Interaction, busqueda: str):
    assert isinstance(interaction.user, discord.Member)
    player = get_player(interaction.guild)
    ok, msg = player.is_ready()
    if not ok:
        await interaction.response.send_message(f"⚠️ {msg}", ephemeral=True)
        return

    if not interaction.user.voice or not interaction.user.voice.channel:
        await interaction.response.send_message(
            "⚠️ Primero únete a un canal de voz.", ephemeral=True
        )
        return

    await interaction.response.defer()
    voice_channel = interaction.user.voice.channel

    vc = interaction.guild.voice_client
    if not vc:
        vc = await voice_channel.connect()
    elif vc.channel != voice_channel:
        await vc.move_to(voice_channel)

    track = await extract_track(busqueda)
    if not track or not track.get("url"):
        await interaction.followup.send("❌ No pude encontrar audio para esa búsqueda.")
        return

    player.queue.append(track)
    if not vc.is_playing() and not vc.is_paused():
        await play_next_in_queue(interaction.guild, interaction.channel)
        await interaction.followup.send(f"▶️ Iniciando: **{track['title']}**")
    else:
        await interaction.followup.send(
            f"➕ Añadida a la cola (#{len(player.queue)}): **{track['title']}**"
        )


@bot.tree.command(name="skip", description="Salta la canción actual")
async def skip_command(interaction: discord.Interaction):
    vc = interaction.guild.voice_client
    if vc and (vc.is_playing() or vc.is_paused()):
        vc.stop()
        await interaction.response.send_message("⏭️ Canción saltada.")
    else:
        await interaction.response.send_message("⚠️ No hay ninguna canción reproduciéndose.", ephemeral=True)


@bot.tree.command(name="pause", description="Pausa o reanuda la reproducción")
async def pause_command(interaction: discord.Interaction):
    vc = interaction.guild.voice_client
    if not vc:
        await interaction.response.send_message("⚠️ No estoy conectado a ningún canal de voz.", ephemeral=True)
        return
    if vc.is_playing():
        vc.pause()
        await interaction.response.send_message("⏸️ Música pausada.")
    elif vc.is_paused():
        vc.resume()
        await interaction.response.send_message("▶️ Música reanudada.")
    else:
        await interaction.response.send_message("⚠️ Nada reproduciéndose ahora.", ephemeral=True)


@bot.tree.command(name="stop", description="Detiene la música, limpia la cola y desconecta el bot")
async def stop_command(interaction: discord.Interaction):
    player = get_player(interaction.guild)
    player.queue.clear()
    player.current = None
    vc = interaction.guild.voice_client
    if vc:
        await vc.disconnect()
    await interaction.response.send_message("⏹️ Música detenida y desconectado.")


@bot.tree.command(name="queue", description="Muestra la canción actual y la cola de música")
async def queue_command(interaction: discord.Interaction):
    player = get_player(interaction.guild)
    embed = discord.Embed(title="🎵 Cola de música", color=discord.Color.purple())
    if player.current:
        embed.add_field(
            name="Reproduciendo ahora",
            value=f"[{player.current['title']}]({player.current['webpage_url']})",
            inline=False,
        )
    else:
        embed.add_field(name="Reproduciendo ahora", value="Nada", inline=False)

    if player.queue:
        lines = [f"`{i+1}.` {t['title']}" for i, t in enumerate(player.queue[:15])]
        embed.add_field(name=f"Siguientes ({len(player.queue)})", value="\n".join(lines), inline=False)
    else:
        embed.add_field(name="Siguientes", value="Cola vacía", inline=False)

    await interaction.response.send_message(embed=embed)


@bot.tree.command(name="volume", description="Ajusta el volumen de reproducción (1 a 100)")
@app_commands.describe(nivel="Porcentaje de volumen (1-100)")
async def volume_command(interaction: discord.Interaction, nivel: int):
    if not 1 <= nivel <= 100:
        await interaction.response.send_message("⚠️ El volumen debe estar entre 1 y 100.", ephemeral=True)
        return
    player = get_player(interaction.guild)
    player.volume = nivel / 100.0
    vc = interaction.guild.voice_client
    if vc and isinstance(vc.source, discord.PCMVolumeTransformer):
        vc.source.volume = player.volume
    await interaction.response.send_message(f"🔊 Volumen ajustado a **{nivel}%**.")


# ==============================================================================
# 5. EVENTO PRINCIPAL DE MENSAJES (AUTOMOD + RESPUESTAS BÁSICAS)
# ==============================================================================
@bot.event
async def on_message(message: discord.Message):
    if message.author.bot or not message.guild:
        return

    blocked = await check_automod(message)
    if blocked:
        return

    await bot.process_commands(message)


@bot.event
async def on_ready():
    print(f"Conectado como {bot.user} (ID: {bot.user.id})")


if __name__ == "__main__":
    token = os.getenv("DISCORD_TOKEN", "").strip()
    if not token:
        print("ERROR: Configura la variable de entorno DISCORD_TOKEN antes de ejecutar.")
    else:
        bot.run(token)
