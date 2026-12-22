import asyncio
import gc
import logging
import os
import random
import shlex
import time
from collections import deque

import discord
from discord.ext import commands

from bot_access import owner_only, send_private
from music_backend import (
    TrackUnavailable,
    DEFAULT_USER_AGENT,
    cache_stats,
    cleanup_all,
    cleanup_stale_audio_files,
    clone_info,
    extract_spotify_metadata,
    get_yt_dlp_auth_config,
    parse_cookies_for_ffmpeg,
    resolve_track_info,
    resolved_track_url,
    search_and_download,
    track_label,
    warmup_extractors,
)

logger = logging.getLogger("discordbot.music")
AUTO_DISCONNECT_WHEN_EMPTY = os.getenv("AUTO_DISCONNECT_WHEN_EMPTY", "true").strip().lower() in ("1", "true", "yes", "on")
AUTO_DISCONNECT_EMPTY_DELAY = int(os.getenv("AUTO_DISCONNECT_EMPTY_DELAY", "60"))
_STARTUP_WARMUP_YOUTUBE = os.getenv("MUSIC_WARMUP_YOUTUBE", "").strip().lower() in ("1", "true", "yes", "on")
_STARTUP_WARMUP_DELAY = int(os.getenv("MUSIC_WARMUP_DELAY", "2"))
_PREFETCH_DELAY_SECONDS = float(os.getenv("MUSIC_PREFETCH_DELAY", "2"))
_CLEANUP_ON_START = os.getenv("MUSIC_CLEANUP_ON_START", "false").strip().lower() in ("1", "true", "yes", "on")
_FAST_START_STREAMING = os.getenv("MUSIC_FAST_START_STREAMING", "false").strip().lower() in ("1", "true", "yes", "on")
_PREFETCH_ENABLED = os.getenv("MUSIC_PREFETCH_ENABLED", "false").strip().lower() in ("1", "true", "yes", "on")
_MUSIC_SEARCH_TIMEOUT = int(os.getenv("MUSIC_SEARCH_TIMEOUT", "60")) # seconds

class MusicCheckFailure(commands.CheckFailure):
    """Only intentionally user-facing check messages may be posted in chat."""

    def __init__(self, message: str):
        self.public_message = message
        super().__init__(message)


def _track_error_message(error: Exception) -> str:
    # Extractor and Discord exceptions can contain URLs, paths and diagnostics.
    if isinstance(error, TimeoutError):
        return "⏳ Loading took too long. Try again or use a direct link."
    if isinstance(error, TrackUnavailable):
        return "🎵 I couldn't play that track. Try another title or link."
    return "⚠️ I couldn't load that track. Please try again later."


def in_playback_channel(member, voice_client) -> bool:
    voice = getattr(member, "voice", None)
    return bool(voice and voice.channel and (voice_client is None or voice.channel == voice_client.channel))

# ── Views ───────────────────────────────────────────────────────────────────

class MusicControlView(discord.ui.View):
    def __init__(self, bot, guild_id):
        super().__init__(timeout=None)
        self.bot = bot
        self.guild_id = guild_id

    def get_music_cog(self):
        return self.bot.get_cog("Music")

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        voice_client = interaction.guild.voice_client if interaction.guild else None
        if voice_client and in_playback_channel(interaction.user, voice_client):
            return True
        await interaction.response.send_message("❌ Join my voice channel to use these controls.", ephemeral=True)
        return False

    async def _replay(self, interaction, *, previous):
        await interaction.response.defer()
        message = await self.get_music_cog()._replay_current(
            interaction.guild, interaction.channel, previous=previous,
        )
        if message:
            await interaction.followup.send(message, ephemeral=True)

    @discord.ui.button(emoji="⏮️", style=discord.ButtonStyle.secondary)
    async def previous_button(self, interaction: discord.Interaction, button: discord.ui.Button):
        await self._replay(interaction, previous=True)

    @discord.ui.button(emoji="🔄", label="Restart", row=1)
    async def restart_button(self, interaction: discord.Interaction, button: discord.ui.Button):
        await self._replay(interaction, previous=False)

    @discord.ui.button(emoji="📋", label="Queue", row=1)
    async def queue_button(self, interaction: discord.Interaction, button: discord.ui.Button):
        embed = self.get_music_cog()._queue_embed(self.guild_id)
        await interaction.response.send_message(embed=embed, ephemeral=True)

    @discord.ui.button(emoji="⏯️", style=discord.ButtonStyle.primary)
    async def play_pause_button(self, interaction: discord.Interaction, button: discord.ui.Button):
        vc = interaction.guild.voice_client
        if not vc:
            return await interaction.response.send_message("❌ Not connected to voice.", ephemeral=True)
        
        if vc.is_playing():
            vc.pause()
            await interaction.response.send_message("⏸️ Paused.", ephemeral=True)
        elif vc.is_paused():
            vc.resume()
            await interaction.response.send_message("▶️ Resumed.", ephemeral=True)
        else:
            await interaction.response.send_message("❌ Nothing is playing.", ephemeral=True)

    @discord.ui.button(emoji="⏭️", style=discord.ButtonStyle.secondary)
    async def skip_button(self, interaction: discord.Interaction, button: discord.ui.Button):
        vc = interaction.guild.voice_client
        if vc and (vc.is_playing() or vc.is_paused()):
            vc.stop()
            await interaction.response.send_message("⏭️ Skipped.", ephemeral=True)
        else:
            await interaction.response.send_message("❌ Nothing to skip.", ephemeral=True)

    @discord.ui.button(emoji="🔀", style=discord.ButtonStyle.secondary)
    async def shuffle_button(self, interaction: discord.Interaction, button: discord.ui.Button):
        st = self.get_music_cog().state(self.guild_id)
        if len(st.queue) < 2:
            return await interaction.response.send_message("❌ Not enough songs to shuffle.", ephemeral=True)
        
        temp_list = list(st.queue)
        random.shuffle(temp_list)
        self.get_music_cog()._replace_queue(self.guild_id, temp_list)
        await interaction.response.send_message("🔀 Shuffled.", ephemeral=True)

    @discord.ui.button(emoji="🔁", style=discord.ButtonStyle.secondary)
    async def loop_button(self, interaction: discord.Interaction, button: discord.ui.Button):
        st = self.get_music_cog().state(self.guild_id)
        valid_modes = ["off", "song", "queue"]
        idx = (valid_modes.index(st.loop_mode) + 1) % len(valid_modes)
        st.loop_mode = valid_modes[idx]
        
        emoji = {"off": "➡️", "song": "🔂", "queue": "🔁"}
        await interaction.response.send_message(f"{emoji[st.loop_mode]} Loop: **{st.loop_mode}**", ephemeral=True)


# ── Per-guild state ────────────────────────────────────────────────────────────

class PlayProgress:
    """Update one message without blocking extraction or delaying cached playback."""

    def __init__(self, channel, query: str):
        self.channel = channel
        self.message = None
        self.finished = asyncio.Event()
        self.title = None
        self.task = asyncio.create_task(self._show(query))

    def candidate(self, title: str):
        self.title = title

    async def _show(self, query: str):
        previous = None
        try:
            while not self.finished.is_set():
                try:
                    await asyncio.wait_for(self.finished.wait(), timeout=0.8)
                    return
                except asyncio.TimeoutError:
                    pass
                label = "🎧 Preparing audio" if self.title or query.startswith(("http://", "https://")) else "🔎 Searching"
                display = self.title or ("your link" if query.startswith(("http://", "https://")) else query)
                title = discord.utils.escape_markdown(display[:160])
                text = f"{label} — **{title}**"
                if text == previous:
                    continue
                if self.message is None:
                    self.message = await self.channel.send(text, allowed_mentions=discord.AllowedMentions.none())
                else:
                    await self.message.edit(content=text, allowed_mentions=discord.AllowedMentions.none())
                previous = text
        except discord.HTTPException:
            logger.debug("Could not display music progress", exc_info=True)

    async def finish(self, **kwargs):
        self.finished.set()
        await self.task
        if self.message is not None:
            try:
                if kwargs:
                    return await self.message.edit(**kwargs)
                else:
                    await self.message.delete()
                return
            except discord.HTTPException:
                logger.debug("Music progress message unavailable", exc_info=True)
        if kwargs:
            return await self.channel.send(**kwargs)


class GuildState:
    def __init__(self):
        self.queue: deque[dict] = deque()
        self.recent: deque[dict] = deque(maxlen=10)
        self.navigation: deque[dict] = deque(maxlen=10)
        self.player_message: discord.Message | None = None
        self.player_view: MusicControlView | None = None
        self.current_title: str | None = None
        self.current_file: str | None = None
        self.volume: float = 0.5
        self.is_loading: bool = False
        self.load_generation: int = 0
        self.loop_mode: str = "off"
        self.current_info: dict | None = None
        self.advance_lock = asyncio.Lock()
        self.prefetch_task: asyncio.Task | None = None
        self.prefetch_track: dict | None = None
        self.last_voice_channel_id: int | None = None
        self.last_text_channel_id: int | None = None
        self.playback_started_at: float | None = None
        self.expected_disconnect_until: float = 0.0
        self.recovery_lock = asyncio.Lock()
        self.connection_lock = asyncio.Lock()
        self.empty_disconnect_task: asyncio.Task | None = None
        self.stream_fallback_track_id: str | None = None


# ── Cog ───────────────────────────────────────────────────────────────────────

class Music(commands.Cog):
    def __init__(self, bot):
        self.bot = bot
        self._states: dict[int, GuildState] = {}
        self._warmup_task: asyncio.Task | None = None
        self._cleanup_task: asyncio.Task | None = None
        self._voice_watchdog_task: asyncio.Task | None = None

    def state(self, guild_id: int) -> GuildState:
        if guild_id not in self._states:
            self._states[guild_id] = GuildState()
        return self._states[guild_id]

    async def cog_load(self):
        if _CLEANUP_ON_START:
            await asyncio.to_thread(cleanup_all)
        else:
            await asyncio.to_thread(cleanup_stale_audio_files)
        self._warmup_task = asyncio.create_task(self._warmup_extractors())
        self._cleanup_task = asyncio.create_task(self._periodic_cleanup())
        self._voice_watchdog_task = asyncio.create_task(self._voice_watchdog())

    def cog_unload(self):
        if self._warmup_task and not self._warmup_task.done():
            self._warmup_task.cancel()
        if self._cleanup_task and not self._cleanup_task.done():
            self._cleanup_task.cancel()
        if self._voice_watchdog_task and not self._voice_watchdog_task.done():
            self._voice_watchdog_task.cancel()
        for st in self._states.values():
            if st.prefetch_task and not st.prefetch_task.done():
                st.prefetch_task.cancel()
            if st.empty_disconnect_task and not st.empty_disconnect_task.done():
                st.empty_disconnect_task.cancel()

    async def _periodic_cleanup(self):
        """Periodically remove old audio files to save disk space."""
        try:
            while True:
                await asyncio.sleep(60)
                try:
                    protected = {st.current_file for st in self._states.values()}
                    protected.update(st.queue[0].get("_audio_path") for st in self._states.values() if st.queue)
                    await asyncio.to_thread(cleanup_stale_audio_files, protected=protected)
                except OSError:
                    logger.warning("Could not prune the audio cache", exc_info=True)
        except asyncio.CancelledError:
            pass

    async def _warmup_extractors(self):
        try:
            await warmup_extractors(
                warmup_youtube=_STARTUP_WARMUP_YOUTUBE,
                delay_seconds=_STARTUP_WARMUP_DELAY,
            )
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logger.warning("Music warmup failed: %s", exc)

    def _mark_expected_disconnect(self, st: GuildState, *, seconds: float = 15.0):
        st.expected_disconnect_until = time.monotonic() + seconds

    def _remember_context(self, ctx: commands.Context):
        st = self.state(ctx.guild.id)
        st.last_text_channel_id = ctx.channel.id
        author_voice = getattr(ctx.author, "voice", None)
        if author_voice and author_voice.channel:
            st.last_voice_channel_id = author_voice.channel.id

    def _get_text_channel(self, guild: discord.Guild, st: GuildState):
        if st.last_text_channel_id is None:
            return None
        return guild.get_channel(st.last_text_channel_id)

    def _non_bot_voice_user_ids(self, voice_channel) -> list[int]:
        """Return IDs of all non-bot users currently in the voice channel."""
        return [member.id for member in voice_channel.members if not member.bot]

    def _cancel_empty_disconnect(self, st: GuildState):
        if st.empty_disconnect_task and not st.empty_disconnect_task.done():
            st.empty_disconnect_task.cancel()
        st.empty_disconnect_task = None

    def _cancel_prefetch(self, st: GuildState):
        if st.prefetch_task and not st.prefetch_task.done():
            st.prefetch_task.cancel()
        st.prefetch_task = None
        st.prefetch_track = None

    @staticmethod
    def _retire_player(st: GuildState):
        if st.player_view is not None:
            st.player_view.stop()
            st.player_view = None
        if st.player_message is not None:
            # Discord schedules delayed deletion without blocking the audio transition.
            asyncio.create_task(st.player_message.delete(delay=1))
            st.player_message = None

    def _reset_playback_state(self, st: GuildState, *, clear_queue: bool = False):
        self._retire_player(st)
        if clear_queue:
            st.queue.clear()
        st.current_title = None
        st.current_info = None
        st.current_file = None
        st.is_loading = False
        st.load_generation += 1  # invalidate any in-flight !play load
        st.playback_started_at = None
        st.stream_fallback_track_id = None
        self._cancel_prefetch(st)

    @staticmethod
    def _track_query(info: dict) -> str | None:
        return resolved_track_url(info) or info.get("original_url") or info.get("title")

    async def _resolve_track_audio(
        self,
        info: dict,
        *,
        allow_stream_fallback: bool,
    ) -> tuple[dict, str]:
        audio_path = info.get("_audio_path")
        if audio_path and (audio_path.startswith("http") or os.path.exists(audio_path)):
            return info, audio_path

        query = self._track_query(info)
        if not query:
            raise RuntimeError("Track is missing a playable URL or title.")

        try:
            resolved_info, audio_path = await search_and_download(query, download=True)
        except Exception:
            if not allow_stream_fallback:
                raise
            logger.warning("Download failed for track, falling back to stream query=%r", query, exc_info=True)
            resolved_info, audio_path = await search_and_download(query, download=False)

        if info.get("id") and resolved_info.get("id") != info["id"]:
            raise RuntimeError("The selected track could not be loaded.")
        resolved_info["original_url"] = info.get("original_url", query)
        resolved_info["_audio_path"] = audio_path
        return resolved_info, audio_path

    def _schedule_empty_disconnect(self, guild: discord.Guild):
        st = self.state(guild.id)
        if st.empty_disconnect_task and not st.empty_disconnect_task.done():
            return
        st.empty_disconnect_task = self.bot.loop.create_task(self._empty_disconnect_watch(guild.id))

    async def _connect_to_voice_channel(
        self, guild: discord.Guild, voice_channel: discord.VoiceChannel, *, allow_move: bool = True
    ) -> bool:
        st = self.state(guild.id)
        async with st.connection_lock:
            vc = guild.voice_client
            try:
                if vc:
                    if vc.channel != voice_channel and not allow_move:
                        return False
                    if vc.is_connected():
                        if vc.channel == voice_channel:
                            return True
                        logger.info(
                            "Moving voice client guild=%s from=%s to=%s",
                            guild.id,
                            vc.channel,
                            voice_channel,
                        )
                        await vc.move_to(voice_channel)
                        return True

                    logger.warning("Found ghost or reconnecting voice client in guild=%s; cleaning it up", guild.id)
                    self._mark_expected_disconnect(st)
                    await vc.disconnect(force=True)
                    
                    # Wait for cleanup to reflect in guild.voice_client
                    for _ in range(20):
                        if guild.voice_client is None:
                            break
                        await asyncio.sleep(0.1)
                    
                    # Small extra buffer for gateway state to settle and avoid race with new CONNECT
                    await asyncio.sleep(0.5)

                logger.info("Connecting voice client guild=%s channel=%s", guild.id, voice_channel)
                # Setting reconnect=True is fine if we ensured a clean slate
                await voice_channel.connect(timeout=60.0, reconnect=True)
                st.last_voice_channel_id = voice_channel.id
                return True
            except Exception as exc:
                logger.exception("Voice connection failed guild=%s channel=%s: %s", guild.id, voice_channel, exc)
                return False

    def _create_audio_source(self, guild_id: int, audio_path: str, volume: float, *, seek_seconds: int = 0):
        # Tuned for high-latency cross-Pacific connections (GCP US → Asia Discord)
        st = self.state(guild_id)
        is_url = audio_path.startswith("http")

        # Base FFmpeg input options
        before_options = [
            "-nostdin",
            # Increase probe size & analysis duration so FFmpeg doesn't stall
            # on stream detection — speeds up playback start on high-RTT links
            "-probesize", "1M",
            "-analyzeduration", "500k",
        ]

        if is_url:
            before_options.extend([
                "-thread_queue_size", "16384",
                # NOTE: -reconnect flags intentionally removed. With them, ffmpeg
                # retries a dead stream forever, so discord.py's synchronous
                # FFmpegPCMAudio.read() blocks the asyncio event loop indefinitely
                # (voice heartbeat stalls, receive buffers pile up -> OOM kill).
                # Without them, ffmpeg exits on a failed stream, read() returns
                # empty, and the queue advances cleanly.
                # NOTE: no -buffer_size here — that flag is not an http/https input
                # option (it only exists for RTP/UDP). Passing it makes ffmpeg abort
                # with "Option buffer_size not found" and exit code 8, which kills
                # every streamed track outright.
            ])
            auth_cfg = get_yt_dlp_auth_config()
            cookiefile = auth_cfg.get("cookiefile")
            user_agent = os.getenv("USER_AGENT") or DEFAULT_USER_AGENT

            headers = [
                f"User-Agent: {user_agent}",
                "Referer: https://www.youtube.com/",
                "Origin: https://www.youtube.com",
            ]
            cookie_str = parse_cookies_for_ffmpeg(cookiefile)
            if cookie_str:
                headers.append(f"Cookie: {cookie_str}")

            header_str = "\r\n".join(headers) + "\r\n"
            before_options.extend(["-headers", header_str])

        # Note: -re is intentionally NOT used for local files.
        # On high-latency links (cross-Pacific GCP → Asia Discord), -re reads at
        # "real-time rate" which causes buffer starvation and audible stutter.
        # FFmpeg paces output naturally through the Opus encoder timing.

        if seek_seconds > 0:
            before_options.extend(["-ss", str(seek_seconds)])

        # Output options:
        # -vn           : discard video, audio only
        # -loglevel     : suppress verbose FFmpeg output
        # -threads 1    : limit CPU usage on shared/free-tier VMs (e.g. GCP e2-micro)
        # Volume is applied using the volume filter.
        ffmpeg_options = f"-vn -loglevel warning -threads 1 -af volume={volume}"

        logger.debug("Creating audio source path=%s before_options=%r", audio_path, before_options)

        before_options_str = (
            " ".join(shlex.quote(arg) for arg in before_options)
            if isinstance(before_options, list)
            else before_options
        )

        try:
            return discord.FFmpegOpusAudio(
                audio_path,
                before_options=before_options_str,
                options=ffmpeg_options,
                # 64kbps: optimal balance for high-latency cross-Pacific links and 
                # low-power VMs. Still high quality but much more stable.
                bitrate=64,
            )
        except Exception as exc:
            logger.warning("FFmpegOpusAudio failed for path=%s; falling back to PCMAudio: %s", audio_path, exc)
            return discord.FFmpegPCMAudio(
                audio_path,
                before_options=before_options_str,
                options=ffmpeg_options,
            )

    async def _start_playback(
        self,
        guild: discord.Guild,
        info: dict,
        *,
        audio_path: str,
        announce_channel=None,
        progress: PlayProgress | None = None,
        announce_text: str | None = None,
        announce_embed: discord.Embed | None = None,
        seek_seconds: int = 0,
        my_gen: int | None = None,
    ):
        st = self.state(guild.id)
        vc = guild.voice_client
        if not vc or not vc.is_connected():
            raise RuntimeError("Voice client is not connected.")

        # Every playback owns a generation. The after-callback checks it so a
        # superseded player cannot advance the queue over the track that
        # replaced it (the voice-recovery cascade that OOM-killed the 1GB VM).
        if my_gen is None:
            my_gen = st.load_generation + 1
            st.load_generation = my_gen

        source = self._create_audio_source(guild.id, audio_path, st.volume, seek_seconds=seek_seconds)
        title = info.get("title", "Unknown")

        st.current_info = info
        st.current_file = audio_path
        st.current_title = title
        st.is_loading = False
        st.playback_started_at = time.monotonic() - max(seek_seconds, 0)

        log_path = "<stream-url>" if audio_path.startswith("http") else audio_path
        logger.info(
            "Starting playback guild=%s track=%s path=%s seek=%ss volume=%.2f",
            guild.id,
            track_label(info),
            log_path,
            seek_seconds,
            st.volume,
        )
        # Tie the after-callback to this player's generation. When a later
        # _start_playback replaces this player, discord.py still fires this
        # (stale) callback; without the guard it would call _advance() and
        # skip the newly-started track.
        vc.play(source, after=self._make_after_callback(guild.id, my_gen))
        # Only remember successful starts. Never retain full extractor responses
        # or expiring audio URLs in history. Retries and repeats share an entry.
        entry = {key: info[key] for key in ("id", "title", "webpage_url", "duration", "thumbnail", "extractor_key") if key in info}
        if not audio_path.startswith("http"):
            entry["_audio_path"] = audio_path
        for history in (st.recent, st.navigation):
            if history and self._track_query(history[0]) == self._track_query(entry):
                history.popleft()
            history.appendleft(entry)
        if _PREFETCH_ENABLED and not _FAST_START_STREAMING:
            self._schedule_prefetch(guild.id)
            if audio_path.startswith("http"):
                self._schedule_current_track_download(guild.id)

        self._retire_player(st)
        if announce_channel and (announce_embed or announce_text):
            view = MusicControlView(self.bot, guild.id)
            try:
                send = progress.finish if progress else announce_channel.send
                message = await send(content=announce_text, embed=announce_embed, view=view)
                if st.load_generation == my_gen:
                    st.player_message = message
                    st.player_view = view
                else:
                    view.stop()
                    await message.delete(delay=1)
            except discord.HTTPException:
                view.stop()
                logger.warning("Could not announce playback guild=%s", guild.id, exc_info=True)

    async def _recover_voice_connection(self, guild_id: int, *, reason: str):
        guild = self.bot.get_guild(guild_id)
        if guild is None:
            return

        st = self.state(guild_id)
        async with st.recovery_lock:
            vc = guild.voice_client
            if vc and vc.is_connected() and (vc.is_playing() or vc.is_paused()):
                return

            # Hold advance_lock for the whole recovery so _advance_async cannot
            # start the next queued track while we resume the current one. Without
            # this, a track ending (after-callback -> _advance) races a voice drop
            # and both call _start_playback, spawning two full ffmpeg processes for
            # one transition. On a 1GB VM that duplication is what tips it into
            # an OOM kill.
            async with st.advance_lock:
                return await self._recover_voice_connection_locked(guild, st, reason=reason)

    async def _recover_voice_connection_locked(self, guild: discord.Guild, st: GuildState, *, reason: str):
        """Resume playback after a voice drop. Caller must hold advance_lock."""
        guild_id = guild.id
        vc = guild.voice_client

        if not st.current_info and not st.queue:
            return

        if st.last_voice_channel_id is None:
            logger.warning("Cannot recover voice guild=%s: no saved voice channel", guild_id)
            return

        voice_channel = guild.get_channel(st.last_voice_channel_id)
        if not isinstance(voice_channel, discord.VoiceChannel):
            logger.warning(
                "Cannot recover voice guild=%s: channel_id=%s not found",
                guild_id,
                st.last_voice_channel_id,
            )
            return

        logger.warning(
            "Attempting voice recovery guild=%s reason=%s current_track=%s queue_len=%s",
            guild_id,
            reason,
            track_label(st.current_info),
            len(st.queue),
        )
        if not await self._connect_to_voice_channel(guild, voice_channel):
            return

        text_channel = self._get_text_channel(guild, st)
        if st.current_info and st.current_file and (st.current_file.startswith("http") or os.path.exists(st.current_file)):
            seek_seconds = 0
            if st.playback_started_at is not None:
                seek_seconds = max(0, int(time.monotonic() - st.playback_started_at - 2))
            try:
                await self._start_playback(
                    guild,
                    clone_info(st.current_info),
                    audio_path=st.current_file,
                    announce_channel=text_channel,
                    announce_text="⚠️ Voice connection dropped. Reconnected and resumed the current track.",
                    seek_seconds=seek_seconds,
                )
                return
            except Exception as exc:
                logger.exception(
                    "Failed to resume current track guild=%s track=%s: %s",
                    guild_id,
                    track_label(st.current_info),
                    exc,
                )

        if st.queue:
            next_info = st.queue.popleft()
            try:
                await self._play_track_for_guild(
                    guild,
                    next_info,
                    text_channel=text_channel,
                    ensure_voice=False,
                    status_message="⚠️ Voice connection dropped. Reconnected and continuing with the queue.",
                    auto_advance_on_error=False,
                )
            except Exception as exc:
                logger.exception(
                    "Failed to continue queue after reconnect guild=%s next_track=%s: %s",
                    guild_id,
                    track_label(next_info),
                    exc,
                )

    async def _voice_watchdog(self):
        try:
            while True:
                await asyncio.sleep(30)
                for guild_id, st in list(self._states.items()):
                    if time.monotonic() < st.expected_disconnect_until:
                        continue
                    if not st.current_info:
                        continue
                    guild = self.bot.get_guild(guild_id)
                    if guild is None:
                        continue
                    vc = guild.voice_client
                    if vc is None or not vc.is_connected():
                        await self._recover_voice_connection(
                            guild_id,
                            reason="watchdog detected disconnected voice client",
                        )
        except asyncio.CancelledError:
            pass

    async def _empty_disconnect_watch(self, guild_id: int):
        st = self.state(guild_id)
        try:
            guild = self.bot.get_guild(guild_id)
            if guild is None:
                return
            vc = guild.voice_client
            if not vc or not vc.is_connected():
                return

            non_bot_ids = self._non_bot_voice_user_ids(vc.channel)
            if non_bot_ids:
                logger.info(
                    "Skipping empty-channel timer guild=%s channel=%s non_bot_ids=%s",
                    guild_id,
                    vc.channel,
                    non_bot_ids,
                )
                return

            logger.warning(
                "Voice channel became empty guild=%s channel=%s waiting=%ss current_track=%s queue_len=%s",
                guild_id,
                vc.channel,
                AUTO_DISCONNECT_EMPTY_DELAY,
                track_label(st.current_info),
                len(st.queue),
            )

            await asyncio.sleep(AUTO_DISCONNECT_EMPTY_DELAY)

            # Re-fetch everything after the wait — the bot may have moved channels
            # or new users may have joined during AUTO_DISCONNECT_EMPTY_DELAY
            guild = self.bot.get_guild(guild_id)
            if guild is None:
                return
            vc = guild.voice_client
            if not vc or not vc.is_connected():
                return

            non_bot_ids = self._non_bot_voice_user_ids(vc.channel)
            if non_bot_ids:
                logger.info(
                    "Keeping voice connection guild=%s channel=%s non_bot_ids_after_wait=%s",
                    guild_id,
                    vc.channel,
                    non_bot_ids,
                )
                return

            self._mark_expected_disconnect(st)
            logger.warning(
                "Disconnecting because voice channel stayed empty guild=%s channel=%s delay=%ss",
                guild_id,
                vc.channel,
                AUTO_DISCONNECT_EMPTY_DELAY,
            )
            self._reset_playback_state(st, clear_queue=True)
            await vc.disconnect()
            gc.collect()
        except asyncio.CancelledError:
            logger.info("Cancelled empty-channel timer guild=%s", guild_id)
        finally:
            if st.empty_disconnect_task is asyncio.current_task():
                st.empty_disconnect_task = None

    async def cog_check(self, ctx: commands.Context) -> bool:
        """Restrict playback commands to one text channel per guild."""
        if ctx.command.name == "cache":
            # Owner check is on the command; diagnostics also work by DM.
            return True
        if ctx.guild is None:
            raise commands.NoPrivateMessage()

        # Default to 'music-bot' if not specified in environment
        music_channel_name = os.getenv("MUSIC_TEXT_CHANNEL", "music-bot")

        if not isinstance(ctx.channel, discord.TextChannel) or ctx.channel.name != music_channel_name:
            raise MusicCheckFailure(f"❌ Music commands can only be used in the #{music_channel_name} channel.")

        if ctx.command.name not in {"queue", "nowplaying", "history"} and not in_playback_channel(ctx.author, ctx.voice_client):
            raise MusicCheckFailure("❌ Join my voice channel to control playback." if ctx.voice_client else "❌ Join a voice channel first.")
        return True

    # ── internal playback ────────────────────────────────────────────────────

    async def _ensure_voice(self, ctx: commands.Context) -> bool:
        """Connect/move to the author's voice channel. Returns False on failure."""
        self._remember_context(ctx)
        try:
            if not ctx.author.voice:
                await ctx.send("\u274c Join a voice channel first.", delete_after=15)
                return False

            connected = await self._connect_to_voice_channel(ctx.guild, ctx.author.voice.channel, allow_move=False)
            if not connected:
                await ctx.send("\u274c Voice connection failed.", delete_after=15)
            return connected
        except Exception as exc:
            logger.exception("Voice connection failed guild=%s", ctx.guild.id)
            if isinstance(exc, discord.Forbidden):
                await ctx.send("🔒 Check my Connect and Speak permissions in that voice channel.", delete_after=15)
            else:
                await ctx.send("⚠️ I couldn't join voice. Please try again.", delete_after=15)
            return False

    async def _play_track_for_guild(
        self,
        guild: discord.Guild,
        info: dict,
        *,
        text_channel=None,
        ensure_voice: bool = True,
        status_message: str | None = None,
        progress: PlayProgress | None = None,
        auto_advance_on_error: bool = True,
    ):
        """Start playing a track. Uses cached file or fast stream URL.

        auto_advance_on_error=False is used when the caller already holds
        advance_lock (recovery path) — calling _advance() there would just queue
        an _advance_async that blocks on the same lock until we return.
        """
        st = self.state(guild.id)

        if ensure_voice:
            voice_channel = guild.get_channel(st.last_voice_channel_id) if st.last_voice_channel_id else None
            if not isinstance(voice_channel, discord.VoiceChannel):
                if text_channel:
                    await text_channel.send("\u274c Join a voice channel first.", delete_after=15)
                return
            if not await self._connect_to_voice_channel(guild, voice_channel):
                if text_channel:
                    await text_channel.send("\u274c Voice connection failed.", delete_after=15)
                return

        st.is_loading = True
        st.current_info = info
        title = info.get('title', 'Unknown')
        my_gen = st.load_generation + 1
        st.load_generation = my_gen
        selected_track = info if info.get("id") else None

        def remember_selected_track(found_info):
            nonlocal selected_track
            if selected_track is None and my_gen == st.load_generation:
                selected_track = found_info

        try:
            # Use local file if available, otherwise resolve a stream/file for playback.
            audio_path = info.get('_audio_path')
            if not audio_path or (not audio_path.startswith("http") and not os.path.exists(audio_path)):
                try:
                    query = self._track_query(info)
                    try:
                        info, audio_path = await asyncio.wait_for(
                            search_and_download(query, download=not _FAST_START_STREAMING, on_track_found=remember_selected_track),
                            timeout=45.0
                        )
                    except Exception as e:
                        if selected_track:
                            query = resolved_track_url(selected_track)
                            if not query:
                                raise
                        if not _FAST_START_STREAMING:
                            logger.warning("Download failed for track, falling back to stream: %s", e)
                            info, audio_path = await asyncio.wait_for(
                                search_and_download(query, download=False),
                                timeout=45.0
                            )
                        else:
                            logger.warning("Fast-start stream failed for track, falling back to download: %s", e)
                            info, audio_path = await asyncio.wait_for(
                                search_and_download(query, download=True, on_track_found=remember_selected_track),
                                timeout=_MUSIC_SEARCH_TIMEOUT
                            )

                    if selected_track and info.get("id") != selected_track.get("id"):
                        raise RuntimeError("The selected track could not be loaded.")
                    title = info.get('title', title)
                except Exception as e:
                    if my_gen != st.load_generation:
                        return
                    logger.warning("Queued track load failed guild=%s: %s", guild.id, e)
                    message = _track_error_message(e)
                    if text_channel:
                        await text_channel.send(message, delete_after=15)
                    self._advance(guild.id)
                    return

            # If skip/!play superseded this queued-track load, do not start playback.
            # Note: skip()/_advance already manage is_loading for the new load, so
            # do NOT clear it here (that would clobber a newer in-flight load).
            if my_gen != st.load_generation:
                logger.info("Queued track load superseded guild=%s (gen %d != %d); discarding", guild.id, my_gen, st.load_generation)
                return

            if guild.voice_client:
                loop_status = f" (Loop: {st.loop_mode})" if st.loop_mode != "off" else ""

                embed = discord.Embed(
                    title="\u25b6\ufe0f Now Playing",
                    description=f"**[{title}]({info.get('webpage_url', '')})**{loop_status}",
                    color=discord.Color.green()
                )
                if info.get('thumbnail'):
                    embed.set_thumbnail(url=info['thumbnail'])

                duration = info.get("duration")
                if duration:
                    minutes, seconds = divmod(int(duration), 60)
                    embed.add_field(name="Duration", value=f"{minutes}:{seconds:02d}")
                embed.add_field(name="Volume", value=f"{st.volume:.0%}")

                await self._start_playback(
                    guild,
                    info,
                    audio_path=audio_path,
                    announce_channel=text_channel,
                    announce_text=status_message,
                    progress=progress,
                    announce_embed=embed,
                    my_gen=my_gen,
                )
            else:
                st.current_title = None
                if auto_advance_on_error:
                    self._advance(guild.id)
        except Exception as exc:
            if my_gen != st.load_generation:
                return
            logger.exception("Playback failed guild=%s", guild.id)
            message = "⚠️ I couldn't start playback. Please try again."
            if text_channel:
                await text_channel.send(message, delete_after=15)
            st.current_title = None
            if auto_advance_on_error:
                self._advance(guild.id)
        finally:
            # Only clear the loading flag if this load is still the active one;
            # a superseded load must not clobber a newer load's is_loading state.
            if st.load_generation == my_gen:
                st.is_loading = False

    def _schedule_prefetch(self, guild_ref):
        guild_id = guild_ref.guild.id if hasattr(guild_ref, "guild") else guild_ref
        st = self.state(guild_id)
        if st.prefetch_task and not st.prefetch_task.done():
            return
        st.prefetch_task = self.bot.loop.create_task(self._prefetch_next(guild_id))

    def _schedule_current_track_download(self, guild_id: int):
        st = self.state(guild_id)
        if st.is_loading:
            return
        self.bot.loop.create_task(self._download_current_track(guild_id))

    async def _download_current_track(self, guild_id: int):
        """Download the current stream track in the background for stability and recovery."""
        st = self.state(guild_id)
        await asyncio.sleep(_PREFETCH_DELAY_SECONDS)

        info = st.current_info
        current_file = st.current_file
        if not info or not current_file or not current_file.startswith("http"):
            return

        query = self._track_query(info)
        if not query:
            return

        try:
            resolved_info, path = await asyncio.wait_for(
                search_and_download(query, download=True),
                timeout=45.0
            )
        except Exception as exc:
            logger.debug("Background download failed guild=%s track=%s: %s", guild_id, track_label(info), exc)
            return

        if st.current_info and st.current_info.get("id") == info.get("id") and st.current_file == current_file:
            st.current_info.update(resolved_info)
            st.current_info["_audio_path"] = path
            st.current_file = path
            logger.info("Upgraded current track to local file guild=%s track=%s", guild_id, track_label(resolved_info))

    async def _prefetch_next(self, guild_id: int):
        """Pre-download audio for the next track while current plays."""
        st = self.state(guild_id)
        current_task = asyncio.current_task()
        try:
            # Short configurable delay so prefetch starts soon without competing with track startup.
            await asyncio.sleep(_PREFETCH_DELAY_SECONDS)

            if not st.queue:
                return
            next_track = st.queue[0]
            st.prefetch_track = next_track
            try:
                query = self._track_query(next_track)
                if query:
                    info, path = await asyncio.wait_for(
                        self._resolve_track_audio(next_track, allow_stream_fallback=False),
                        timeout=45.0
                    )
                    if st.queue and st.queue[0] is next_track:
                        st.queue[0].update(info)
                        st.queue[0]["_audio_path"] = path
                        logger.info("Prefetched next track guild=%s track=%s", guild_id, track_label(info))
            except Exception as e:
                logger.warning("Prefetch failed guild=%s track=%s: %s", guild_id, track_label(next_track), e)
        finally:
            if st.prefetch_task is current_task:
                st.prefetch_task = None
                st.prefetch_track = None

    def _make_after_callback(self, guild_id: int, my_gen: int):
        def _after(error):
            # Discord.py runs this on the ffmpeg reader thread, so it only reads
            # the int and schedules the real work on the event loop.
            asyncio.run_coroutine_threadsafe(
                self._handle_after(guild_id, error, my_gen), self.bot.loop
            )
        return _after

    async def _handle_after(self, guild_id: int, error, my_gen: int):
        guild = self.bot.get_guild(guild_id)
        vc = guild.voice_client if guild else None
        st = self.state(guild_id)

        # If the generation moved on, this player was replaced (e.g. voice
        # recovery resumed the track, or !skip started the next one). Its
        # callback is stale — advancing here would skip the live track and
        # spawn a competing ffmpeg process.
        if my_gen != st.load_generation:
            logger.info(
                "Ignoring stale playback callback guild=%s (gen %d != %d)",
                guild_id, my_gen, st.load_generation,
            )
            gc.collect()
            return

        if error:
            logger.warning("Voice playback error guild=%s: %s", guild_id, error)
        else:
            logger.info("Playback finished guild=%s", guild_id)
        gc.collect() # Reclaim memory from the finished stream

        if error and (vc is None or not vc.is_connected()):
            await self._recover_voice_connection(guild_id, reason=f"playback error: {error}")
            return
        played_for = time.monotonic() - st.playback_started_at if st.playback_started_at else None
        current_id = st.current_info.get("id") if st.current_info else None
        if (
            _FAST_START_STREAMING
            and st.current_info
            and st.current_file
            and st.current_file.startswith("http")
            and current_id
            and st.stream_fallback_track_id != current_id
            and (error is not None or played_for is None or played_for < 15)
        ):
            st.stream_fallback_track_id = current_id
            current_info = st.current_info
            query = resolved_track_url(current_info)
            text_channel = self._get_text_channel(guild, st) if guild else None
            logger.warning(
                "Stream ended too quickly guild=%s track=%s played_for=%s error=%s; retrying as download",
                guild_id,
                track_label(st.current_info),
                f"{played_for:.2f}s" if played_for is not None else "unknown",
                error,
            )
            if text_channel:
                await text_channel.send("⚠️ Stream failed; retrying with downloaded audio.", delete_after=15)
            try:
                if not query:
                    raise RuntimeError("The selected track has no video URL.")
                info, audio_path = await search_and_download(query, download=True)
                if my_gen != st.load_generation:
                    return
                if info.get("id") != current_id:
                    raise RuntimeError("The selected track could not be downloaded.")
                info["original_url"] = current_info.get("original_url") or query
                info["_audio_path"] = audio_path
                
                embed = discord.Embed(
                    title="\u25b6\ufe0f Now Playing (Retried)",
                    description=f"**[{info.get('title', 'Unknown')}]({info.get('webpage_url', '')})**",
                    color=discord.Color.green()
                )
                if info.get('thumbnail'):
                    embed.set_thumbnail(url=info['thumbnail'])

                await self._start_playback(
                    guild,
                    info,
                    audio_path=audio_path,
                    announce_channel=text_channel,
                    announce_embed=embed,
                )
                return
            except Exception as exc:
                if my_gen != st.load_generation:
                    return
                logger.warning("Downloaded fallback failed guild=%s track=%s: %s", guild_id, track_label(st.current_info), exc)
                if text_channel:
                    await text_channel.send("⚠️ I couldn't resume that track.", delete_after=15)

        self._advance(guild_id)

    def _advance(self, guild_id: int):
        """Called when a track ends \u2014 pops the next item from the queue."""
        asyncio.run_coroutine_threadsafe(self._advance_async(guild_id), self.bot.loop)

    async def _advance_async(self, guild_id: int):
        st = self.state(guild_id)
        async with st.advance_lock:
            next_info = None
            if st.loop_mode == "song" and st.current_info:
                next_info = clone_info(st.current_info)
                # Preserve audio path for looped song
                if st.current_file:
                    next_info['_audio_path'] = st.current_file
            else:
                if st.loop_mode == "queue" and st.current_info:
                    queued = clone_info(st.current_info)
                    if st.current_file:
                        queued['_audio_path'] = st.current_file
                    st.queue.append(queued)
                if st.queue:
                    next_info = st.queue.popleft()
                else:
                    self._reset_playback_state(st)

        if next_info:
            # search_and_download shares in-flight work by query. Cancelling
            # its owner here would also cancel playback waiting on that result.
            if st.prefetch_track is next_info:
                # Hand off ownership: subsequent queue edits must not cancel it.
                st.prefetch_task = None
                st.prefetch_track = None
            else:
                self._cancel_prefetch(st)
            guild = self.bot.get_guild(guild_id)
            if guild is not None:
                await self._play_track_for_guild(
                    guild,
                    next_info,
                    text_channel=self._get_text_channel(guild, st),
                )

    # ── commands ─────────────────────────────────────────────────────────────

    @staticmethod
    async def _queue_entry(query: str) -> dict:
        # Prefetch resolves the title and downloads in a single pass. Keep the
        # original query so an early skip can join that same in-flight request.
        if not _PREFETCH_ENABLED or _FAST_START_STREAMING:
            try:
                info = await asyncio.wait_for(resolve_track_info(query), timeout=20)
                info["original_url"] = query
                return info
            except Exception as exc:
                logger.warning("Queue metadata resolve failed: %s", exc)
        return {"title": query, "original_url": query}

    @commands.command()
    async def join(self, ctx):
        """Join your voice channel."""
        await self._ensure_voice(ctx)

    @commands.command(aliases=['p'])
    async def play(self, ctx, *, query: str):
        """Play a song or add it to the queue."""
        if ctx.voice_client is None and not ctx.author.voice:
            await ctx.send("\u274c Join a voice channel first.", delete_after=15)
            return

        st = self.state(ctx.guild.id)
        self._remember_context(ctx)
        logger.info("Play command guild=%s user=%s query=%r", ctx.guild.id, ctx.author.id, query)

        async with ctx.typing():
            vc = ctx.voice_client
            is_busy = st.is_loading or (vc and (vc.is_playing() or vc.is_paused()))
            if is_busy or (vc and st.queue):
                playlist_tracks = None
                if "open.spotify.com" in query and ("/playlist/" in query or "/album/" in query):
                    playlist_tracks = await extract_spotify_metadata(query)

                if isinstance(playlist_tracks, list) and playlist_tracks:
                    for track_query in playlist_tracks[:50]:
                        st.queue.append({
                            'title': track_query,
                            'original_url': track_query,
                        })
                    await ctx.send(f"\U0001f4cb Added **{len(playlist_tracks[:50])}** tracks from Spotify.", delete_after=15)
                else:
                    queued_info = await self._queue_entry(query)
                    st.queue.append(queued_info)
                    
                    pos = len(st.queue)
                    title = queued_info.get("title", query)
                    url = queued_info.get("webpage_url")
                    embed = discord.Embed(
                        title="\U0001f4cb Added to Queue",
                        description=f"**[{title}]({url})**" if url else discord.utils.escape_markdown(title),
                        color=discord.Color.blue()
                    )
                    if queued_info.get('thumbnail'):
                        embed.set_thumbnail(url=queued_info['thumbnail'])
                    embed.add_field(name="Position", value=f"#{pos}", inline=True)
                    if queued_info.get('duration'):
                        m, s = divmod(int(queued_info['duration']), 60)
                        embed.add_field(name="Duration", value=f"{m:d}:{s:02d}", inline=True)
                    await ctx.send(embed=embed, delete_after=15)

                # Re-check live state instead of trusting the snapshot from the
                # top of this block: resolve_track_info() above can take ~15s, and
                # the current track may have been skipped/ended meanwhile. With the
                # stale value we would skip _advance() and leave the freshly
                # queued song sitting there forever.
                vc = ctx.voice_client
                still_busy = st.is_loading or (vc and (vc.is_playing() or vc.is_paused()))
                if not still_busy:
                    logger.info("Queue branch starting playback immediately guild=%s (nothing playing)", ctx.guild.id)
                    self._advance(ctx.guild.id)
                elif _PREFETCH_ENABLED and not _FAST_START_STREAMING:
                    self._schedule_prefetch(ctx)
                return

            # Mark as loading from the START (not after search) so that a second !play or !skip
            # during the ~10s search doesn't race a parallel search or lose track of the pending load.
            my_gen = st.load_generation + 1
            st.load_generation = my_gen
            st.is_loading = True
            voice_start = time.perf_counter()
            voice_task = asyncio.create_task(self._ensure_voice(ctx))
            progress = PlayProgress(ctx.channel, query)
            try:
                s_start = time.perf_counter()

                # Check if it's a Spotify playlist/album for lazy loading
                playlist_tracks = None
                if "open.spotify.com" in query and ("/playlist/" in query or "/album/" in query):
                    playlist_tracks = await extract_spotify_metadata(query)

                playlist = playlist_tracks[:50] if isinstance(playlist_tracks, list) else []
                lookup_query = playlist[0] if playlist else query
                s_dl = time.perf_counter()
                try:
                    info, audio_path = await asyncio.wait_for(
                        search_and_download(lookup_query, download=not _FAST_START_STREAMING, on_candidate=progress.candidate),
                        timeout=_MUSIC_SEARCH_TIMEOUT,
                    )
                except asyncio.TimeoutError:
                    raise TimeoutError(f"Search timed out after {_MUSIC_SEARCH_TIMEOUT} seconds.")
                except Exception:
                    if not _FAST_START_STREAMING:
                        raise
                    logger.warning("Fast-start stream failed, retrying with download query=%r", lookup_query, exc_info=True)
                    info, audio_path = await asyncio.wait_for(
                        search_and_download(lookup_query, download=True),
                        timeout=45.0,
                    )
                logger.info(
                    "Search+%s guild=%s took %.2fs",
                    "download" if not _FAST_START_STREAMING else "stream",
                    ctx.guild.id,
                    time.perf_counter() - s_dl,
                )
                info["original_url"] = lookup_query
                info["_audio_path"] = audio_path

                voice_ok = await voice_task
                logger.info(
                    "Play command prepare guild=%s took %.2fs voice_wait_done=%s voice_elapsed_at_await=%.2fs",
                    ctx.guild.id,
                    time.perf_counter() - s_start,
                    voice_task.done(),
                    time.perf_counter() - voice_start,
                )

                # If a skip or another play superseded this load (bumped the generation),
                # discard this result instead of playing/queueing a stale track.
                # skip()/!stop already manage is_loading for any replacement load,
                # so do NOT clear it here (that would clobber a newer load).
                if my_gen != st.load_generation:
                    logger.info("Play load superseded guild=%s query=%r (gen %d != %d); discarding", ctx.guild.id, query, my_gen, st.load_generation)
                    return

                # Release the search-phase loading flag so the busy re-check below
                # reflects real playback (this fresh result should play immediately).
                st.is_loading = False

                # Re-check busy status after potentially slow resolution to avoid race conditions
                vc = ctx.voice_client
                is_busy_now = vc and (vc.is_playing() or vc.is_paused() or st.is_loading)
                
                if not voice_ok:
                    return

                queue_first_track = is_busy_now or bool(st.queue)
                if queue_first_track:
                    st.queue.append(info)
                st.queue.extend({"title": title, "original_url": title} for title in playlist[1:])
                added_msg = f"📋 Added **{len(playlist)}** tracks from Spotify." if playlist else None

                if queue_first_track:
                    if added_msg:
                        await ctx.send(added_msg, delete_after=15)
                    else:
                        pos = len(st.queue)
                        embed = discord.Embed(
                            title="\U0001f4cb Added to Queue",
                            description=f"**[{info.get('title')}]({info.get('webpage_url', '')})**",
                            color=discord.Color.blue()
                        )
                        if info.get('thumbnail'):
                            embed.set_thumbnail(url=info['thumbnail'])
                        embed.add_field(name="Position", value=f"#{pos}", inline=True)
                        if info.get('duration'):
                            m, s = divmod(int(info['duration']), 60)
                            embed.add_field(name="Duration", value=f"{m:d}:{s:02d}", inline=True)
                        await ctx.send(embed=embed, delete_after=15)
                    
                    if not is_busy_now:
                        self._advance(ctx.guild.id)
                    else:
                        self._schedule_prefetch(ctx)
                else:
                    await self._play_track_for_guild(
                        ctx.guild, info, text_channel=ctx.channel, ensure_voice=False, progress=progress,
                    )
                    if added_msg:
                        await ctx.send(added_msg, delete_after=15)

            except Exception as e:
                if not voice_task.done():
                    voice_task.cancel()
                if st.load_generation != my_gen:
                    return
                st.is_loading = False
                if not isinstance(e, TrackUnavailable):
                    logger.exception("Error loading track guild=%s query=%r: %s", ctx.guild.id, query, e)
                message = _track_error_message(e)
                await progress.finish(content=message, allowed_mentions=discord.AllowedMentions.none(), delete_after=15)
            finally:
                if not progress.finished.is_set():
                    await progress.finish()

    @commands.command(aliases=['pn'])
    async def playnext(self, ctx, *, query: str):
        """Add a song to the top of the queue so it plays next."""
        if ctx.voice_client is None and not ctx.author.voice:
            await ctx.send("\u274c Join a voice channel first.", delete_after=15)
            return

        st = self.state(ctx.guild.id)
        self._remember_context(ctx)
        
        try:
            if "open.spotify.com" in query and ("/playlist/" in query or "/album/" in query):
                playlist_tracks = await extract_spotify_metadata(query)
                if isinstance(playlist_tracks, list) and playlist_tracks:
                    query = playlist_tracks[0]

            queued_info = await self._queue_entry(query)

            vc = ctx.voice_client
            if vc and (vc.is_playing() or vc.is_paused() or st.is_loading):
                self._cancel_prefetch(st)
                st.queue.appendleft(queued_info)
                await ctx.send(f"\u23ed\ufe0f **Play Next**: Added to top of queue: **{queued_info.get('title', query)}**", allowed_mentions=discord.AllowedMentions.none(), delete_after=15)
                if _PREFETCH_ENABLED and not _FAST_START_STREAMING:
                    self._schedule_prefetch(ctx)
            else:
                # If nothing is playing, just use regular play logic
                await self.play(ctx, query=self._track_query(queued_info) or query)
                
        except Exception as e:
            logger.exception("Error in playnext guild=%s", ctx.guild.id)
            await ctx.send(_track_error_message(e), delete_after=15)

    async def _replay_current(self, guild, channel, *, previous: bool):
        st = self.state(guild.id)
        vc = guild.voice_client
        if st.is_loading or not vc or not (vc.is_playing() or vc.is_paused()) or not st.navigation:
            return "Nothing is playing right now."
        if previous and len(st.navigation) < 2:
            return "There isn't an earlier song yet."

        generation = st.load_generation
        target = clone_info(st.navigation[1 if previous else 0])
        try:
            # Keep listening to the current song if the previous file was evicted.
            info, path = await asyncio.wait_for(
                self._resolve_track_audio(target, allow_stream_fallback=False), timeout=_MUSIC_SEARCH_TIMEOUT,
            )
        except Exception as exc:
            logger.warning("Replay failed guild=%s: %s", guild.id, exc)
            return _track_error_message(exc)
        if (st.load_generation != generation or guild.voice_client is not vc
                or not (vc.is_playing() or vc.is_paused())):
            return "Playback changed while I was preparing that song."

        if previous:
            st.queue.appendleft(clone_info(st.navigation.popleft()))
            self._cancel_prefetch(st)
        # Invalidate the stopped player's callback before it can consume the queue.
        st.load_generation += 1
        vc.stop()
        info["_audio_path"] = path
        await self._play_track_for_guild(guild, info, text_channel=channel, ensure_voice=False)

    @commands.command(aliases=["prev"])
    async def previous(self, ctx):
        """Play the previous track, keeping the interrupted song next."""
        message = await self._replay_current(ctx.guild, ctx.channel, previous=True)
        if message:
            await ctx.send(message, delete_after=15)

    @commands.command()
    async def restart(self, ctx):
        """Start the current song over without changing the queue."""
        message = await self._replay_current(ctx.guild, ctx.channel, previous=False)
        if message:
            await ctx.send(message, delete_after=15)

    @commands.command(aliases=["recent"])
    async def history(self, ctx):
        """Show the last ten songs played on this server since startup."""
        recent = self.state(ctx.guild.id).recent
        if not recent:
            return await ctx.send("No songs played since startup yet.", delete_after=15)
        lines = [f"`{i}.` {discord.utils.escape_markdown(track.get('title', 'Unknown')[:120])}"
                 for i, track in enumerate(recent, 1)]
        embed = discord.Embed(title="Recently played", description="\n".join(lines), color=discord.Color.blue())
        embed.set_footer(text="Newest first • Use !replay 2 to request song #2")
        await ctx.send(embed=embed)

    @commands.command()
    async def replay(self, ctx, index: int):
        """Request a song by its number in !history."""
        recent = self.state(ctx.guild.id).recent
        if not 1 <= index <= len(recent):
            return await ctx.send("Pick a song number from `!history`.", delete_after=15)
        await self.play(ctx, query=self._track_query(recent[index - 1]))

    def _replace_queue(self, guild_id, tracks):
        st = self.state(guild_id)
        old_head = st.queue[0] if st.queue else None
        st.queue = deque(tracks)
        if not st.queue or st.queue[0] is not old_head:
            self._cancel_prefetch(st)
            if st.queue and _PREFETCH_ENABLED and not _FAST_START_STREAMING:
                self._schedule_prefetch(guild_id)

    @commands.command()
    async def move(self, ctx, position: int, destination: int):
        """Move a queued song to another position, e.g. !move 3 1."""
        tracks = list(self.state(ctx.guild.id).queue)
        if not (1 <= position <= len(tracks) and 1 <= destination <= len(tracks)):
            return await ctx.send("Use two valid queue positions, e.g. `!move 3 1`. See `!q`.", delete_after=15)
        tracks.insert(destination - 1, tracks.pop(position - 1))
        self._replace_queue(ctx.guild.id, tracks)
        await ctx.send(f"Moved song #{position} to #{destination}.", delete_after=15)

    @commands.command()
    async def skip(self, ctx, count: int = 1):
        """Skip the current song or multiple songs."""
        st = self.state(ctx.guild.id)
        if not ctx.voice_client:
            return await ctx.send("\u274c Not connected to voice.", delete_after=15)

        if count < 1:
            return await ctx.send("\u274c Skip count must be at least 1.", delete_after=15)

        if ctx.voice_client.is_playing() or ctx.voice_client.is_paused() or st.is_loading:
            # If skipping more than 1, remove the extras from the queue first
            if count > 1:
                skipped_from_queue = 0
                for _ in range(count - 1):
                    if st.queue:
                        st.queue.popleft()
                        skipped_from_queue += 1
                
                # If we were loading, stop loading the current one as well
                if st.is_loading:
                    st.is_loading = False
                    st.load_generation += 1  # invalidate any in-flight !play load
                
                await ctx.send(f"\u23ed\ufe0f Skipped **{skipped_from_queue + 1}** tracks.", delete_after=15)
            else:
                # Single skip during a pending load must also invalidate it,
                # otherwise the in-flight !play resolves and plays a stale track.
                if st.is_loading:
                    st.is_loading = False
                    st.load_generation += 1
                await ctx.send("\u23ed\ufe0f Skipped.", delete_after=15)

            # Stop current playback (this triggers _advance via the 'after' callback)
            original_loop = st.loop_mode
            if st.loop_mode == "song":
                st.loop_mode = "off"
            
            if ctx.voice_client.is_playing() or ctx.voice_client.is_paused():
                ctx.voice_client.stop()
            else:
                # If it was just loading, we manually advance
                self._advance(ctx.guild.id)

            if original_loop == "song":
                await asyncio.sleep(0.5)
                st.loop_mode = "song"
        elif st.queue:
            # Handle case where nothing is playing but there's a queue
            skipped = 0
            for _ in range(count):
                if st.queue:
                    st.queue.popleft()
                    skipped += 1
            await ctx.send(f"\u23ed\ufe0f Skipped **{skipped}** tracks from queue.", delete_after=15)
            self._advance(ctx.guild.id)
        else:
            await ctx.send("\u274c Nothing is playing and the queue is empty.", delete_after=15)

    @commands.command()
    async def loop(self, ctx, mode: str = None):
        """Change loop mode: off, song, queue."""
        st = self.state(ctx.guild.id)
        valid_modes = ["off", "song", "queue"]
        if mode is None:
            idx = (valid_modes.index(st.loop_mode) + 1) % len(valid_modes)
            st.loop_mode = valid_modes[idx]
        elif mode.lower() in valid_modes:
            st.loop_mode = mode.lower()
        else:
            return await ctx.send(f"\u274c Invalid mode. Use: `!loop <off|song|queue>`", delete_after=15)
        emoji = {"off": "\u27a1\ufe0f", "song": "\U0001f502", "queue": "\U0001f501"}
        await ctx.send(f"{emoji[st.loop_mode]} Loop mode set to: **{st.loop_mode}**", delete_after=15)

    @commands.command()
    async def shuffle(self, ctx):
        """Shuffle the current queue."""
        st = self.state(ctx.guild.id)
        if len(st.queue) < 2:
            return await ctx.send("\u274c Not enough songs in queue to shuffle.", delete_after=15)
        temp_list = list(st.queue)
        random.shuffle(temp_list)
        self._replace_queue(ctx.guild.id, temp_list)
        await ctx.send("\U0001f500 Queue shuffled.", delete_after=15)

    @commands.command(aliases=['cl'])
    async def clear(self, ctx):
        """Clear the entire queue."""
        st = self.state(ctx.guild.id)
        st.queue.clear()
        self._cancel_prefetch(st)
        await ctx.send("\U0001f5d1\ufe0f Queue cleared.", delete_after=15)

    @commands.command(aliases=['rm'])
    async def remove(self, ctx, index: int):
        """Remove a song from the queue by its index."""
        st = self.state(ctx.guild.id)
        if index < 1 or index > len(st.queue):
            return await ctx.send(f"\u274c Invalid index. Use `!q` to see song numbers.", delete_after=15)
        temp_list = list(st.queue)
        removed = temp_list.pop(index - 1)
        self._replace_queue(ctx.guild.id, temp_list)
        title = discord.utils.escape_markdown(removed.get("title", "Unknown")[:160])
        await ctx.send(f"Removed: **{title}**", allowed_mentions=discord.AllowedMentions.none(), delete_after=15)

    @commands.command()
    async def pause(self, ctx):
        """Pause playback."""
        if ctx.voice_client and ctx.voice_client.is_playing():
            ctx.voice_client.pause()
            await ctx.send("\u23f8\ufe0f Paused.", delete_after=15)
        else:
            await ctx.send("\u274c Nothing is playing.", delete_after=15)

    @commands.command()
    async def resume(self, ctx):
        """Resume paused playback."""
        if ctx.voice_client and ctx.voice_client.is_paused():
            ctx.voice_client.resume()
            await ctx.send("\u25b6\ufe0f Resumed.", delete_after=15)
        else:
            await ctx.send("\u274c Not paused.", delete_after=15)

    @commands.command()
    async def stop(self, ctx):
        """Stop playback, clear the queue, and leave."""
        st = self.state(ctx.guild.id)
        self._mark_expected_disconnect(st)
        self._reset_playback_state(st, clear_queue=True)
        if ctx.voice_client:
            await ctx.voice_client.disconnect()
        gc.collect()
        await ctx.send("\u23f9\ufe0f Stopped and left the channel.", delete_after=15)

    @commands.command(aliases=['q'])
    async def queue(self, ctx):
        """Show the current queue."""
        await ctx.send(embed=self._queue_embed(ctx.guild.id))

    def _queue_embed(self, guild_id):
        st = self.state(guild_id)
        embed = discord.Embed(title="\U0001f4cb Current Music Queue", color=discord.Color.blue())
        
        if st.is_loading:
            embed.description = "\u23f3 **Loading next song...**"
        elif st.current_title:
            loop_status = f" (Loop: {st.loop_mode})" if st.loop_mode != "off" else ""
            embed.description = f"\u25b6\ufe0f **Now playing:** [{st.current_title}]({st.current_info.get('webpage_url', '')}){loop_status}"
            if st.current_info and st.current_info.get('thumbnail'):
                embed.set_thumbnail(url=st.current_info['thumbnail'])

        queue_list = []
        for i, info in enumerate(list(st.queue)[:10], 1):
            title = discord.utils.escape_markdown(info.get("title", "Unknown"))[:90]
            url = info.get("webpage_url")
            if url and len(url) <= 96:
                title = f"[{title}]({url})"
            queue_list.append(f"`{i}.` {title}")
        embed.add_field(name="Up Next", value="\n".join(queue_list[:5]) or "Queue is empty.", inline=False)
        if len(queue_list) > 5:
            embed.add_field(name="Then", value="\n".join(queue_list[5:]), inline=False)

        if len(st.queue) > 10:
            embed.set_footer(text=f"Total songs in queue: {len(st.queue)} | ... and {len(st.queue) - 10} more")
        else:
            embed.set_footer(text=f"Total songs in queue: {len(st.queue)}")

        return embed

    @commands.command(aliases=['vol'])
    async def volume(self, ctx, level: int):
        """Set volume from 1 to 100."""
        if not 1 <= level <= 100:
            return await ctx.send("\u274c Volume must be between 1 and 100.", delete_after=15)
        st = self.state(ctx.guild.id)
        st.volume = level / 100
        
        if ctx.voice_client and ctx.voice_client.is_playing():
             await ctx.send(f"\u2705 Volume set to **{level}%** (will apply to the next song).", delete_after=15)
        else:
             await ctx.send(f"\u2705 Volume set to **{level}%**", delete_after=15)

    @commands.command()
    @commands.check(owner_only)
    @commands.cooldown(1, 5, commands.BucketType.user)
    async def cache(self, ctx):
        """Show shared music storage and cache lookup statistics."""
        try:
            stats = await asyncio.to_thread(cache_stats)
        except Exception:
            logger.exception("Could not read music cache statistics")
            await ctx.send("⚠️ Cache statistics are unavailable. Please try again later.", delete_after=15)
            return

        hits, misses = stats["hits"], stats["misses"]
        total = hits + misses
        rate = f"{hits / total:.1%}" if total else "No lookups yet"
        used, limit = stats["bytes"], stats["limit"]
        embed = discord.Embed(title="💾 Music cache", color=discord.Color.blue())
        embed.add_field(name="Cached tracks", value=f"{stats['songs']:,}")
        embed.add_field(name="Audio storage", value=f"{used / 1024**2:,.1f} / {limit / 1024**2:,.0f} MiB ({used / limit:.1%})")
        embed.add_field(name="Idle expiry", value=f"{stats['days']} days")
        embed.add_field(name="Hit rate", value=rate)
        embed.add_field(name="Lookups", value=f"{hits:,} hits · {misses:,} misses")
        embed.add_field(name="Files evicted", value=f"{stats['evictions']:,}")
        embed.set_footer(text="Bot-wide totals since tracking began • Includes prefetch lookups")
        await send_private(ctx, embed=embed)

    @commands.command(aliases=['np'])
    async def nowplaying(self, ctx):
        """Show the currently playing song."""
        st = self.state(ctx.guild.id)
        if st.is_loading:
            return await ctx.send("\u23f3 Loading next song...", delete_after=15)
        
        if not st.current_title:
            return await ctx.send("\u274c Nothing is playing.", delete_after=15)

        info = st.current_info or {}
        embed = discord.Embed(
            title="\u25b6\ufe0f Now Playing",
            description=f"**[{st.current_title}]({info.get('webpage_url', '')})**",
            color=discord.Color.green()
        )
        
        if info.get('thumbnail'):
            embed.set_thumbnail(url=info['thumbnail'])
            
        uploader = info.get('uploader')
        if uploader:
            embed.add_field(name="Uploader", value=uploader, inline=True)
            
        duration = info.get('duration')
        if duration:
            # Format duration
            m, s = divmod(int(duration), 60)
            h, m = divmod(m, 60)
            duration_str = f"{h:d}:{m:02d}:{s:02d}" if h > 0 else f"{m:d}:{s:02d}"
            
            # Progress bar
            if st.playback_started_at:
                elapsed = int(time.monotonic() - st.playback_started_at)
                em, es = divmod(elapsed, 60)
                eh, em = divmod(em, 60)
                elapsed_str = f"{eh:d}:{em:02d}:{es:02d}" if eh > 0 else f"{em:d}:{es:02d}"
                
                progress = min(1.0, elapsed / duration)
                bar_len = 20
                filled_len = int(bar_len * progress)
                bar = "\u25ac" * filled_len + "🔘" + "\u25ac" * (bar_len - filled_len)
                
                embed.add_field(name="Duration", value=f"`{elapsed_str} / {duration_str}`\n{bar}", inline=False)
            else:
                embed.add_field(name="Duration", value=duration_str, inline=True)
        
        embed.set_footer(text=f"Requested by: {ctx.author.display_name}", icon_url=ctx.author.display_avatar.url)
        
        await ctx.send(embed=embed)

    @commands.Cog.listener()
    async def on_voice_state_update(self, member, before, after):
        if member == self.bot.user:
            st = self.state(member.guild.id)
            before_channel = getattr(before.channel, "name", None)
            after_channel = getattr(after.channel, "name", None)
            logger.info(
                "Bot voice state changed guild=%s before=%s after=%s",
                member.guild.id,
                before_channel,
                after_channel,
            )
            if after.channel is not None:
                st.last_voice_channel_id = after.channel.id
            elif (
                before.channel is not None
                and time.monotonic() >= st.expected_disconnect_until
                and (st.current_info or st.queue)
            ):
                self.bot.loop.create_task(
                    self._recover_voice_connection(
                        member.guild.id,
                        reason="voice_state_update detected unexpected disconnect",
                    )
                )
            return

        if not AUTO_DISCONNECT_WHEN_EMPTY:
            return
        vc = member.guild.voice_client
        if not vc or not vc.is_connected():
            return
        current_channel_id = vc.channel.id
        before_id = getattr(before.channel, "id", None)
        after_id = getattr(after.channel, "id", None)
        if before_id != current_channel_id and after_id != current_channel_id:
            return

        # Give Discord's gateway cache a moment to settle before we count
        # users. Without this, a member moving between voice channels briefly
        # appears as "left" and falsely triggers the empty-channel timer.
        await asyncio.sleep(1.5)

        # Re-fetch the voice client after the settle delay — the bot may have
        # moved or disconnected legitimately in the meantime.
        vc = member.guild.voice_client
        if not vc or not vc.is_connected():
            return

        st = self.state(member.guild.id)
        non_bot_ids = self._non_bot_voice_user_ids(vc.channel)
        if non_bot_ids:
            logger.info(
                "Voice channel still occupied guild=%s channel=%s non_bot_ids=%s trigger_member=%s",
                member.guild.id,
                vc.channel,
                non_bot_ids,
                member.id,
            )
            # Someone is here — cancel any pending empty-disconnect timer
            self._cancel_empty_disconnect(st)
            return

        self._schedule_empty_disconnect(member.guild)


async def setup(bot):
    await bot.add_cog(Music(bot))
