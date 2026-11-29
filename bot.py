import asyncio
import logging
import os
from collections.abc import Callable
from functools import partial

import discord
import yt_dlp
from discord import app_commands
from dotenv import load_dotenv
from yt_dlp.utils import DownloadError
from yt_dlp.version import __version__ as ytdlp_version

FFMPEG_BEFORE = (
    "-rw_timeout 15000000 -reconnect 1 -reconnect_streamed 1 -reconnect_delay_max 5"
)
FFMPEG_OPTIONS = "-vn"
RETRY_DELAYS = (0, 2, 5, 10)
logger = logging.getLogger(__name__)

YTDL_OPTIONS = {
    "format": "bestaudio/best",
    "noplaylist": True,
    "quiet": True,
    "no_warnings": True,
    "socket_timeout": 15,
    "extractor_retries": 0,
}

# A new playback ID invalidates callbacks and pending work from earlier commands.
current_playback_id = 0


class MusicBot(discord.Client):
    def __init__(self, guild_id: int):
        super().__init__(intents=discord.Intents.default())
        self.command_guild = discord.Object(guild_id)
        self.tree = app_commands.CommandTree(self)
        self.tree.command(
            description="Play a song from a YouTube link",
            guild=self.command_guild,
        )(play)
        self.tree.command(
            description="Stop playing and disconnect",
            guild=self.command_guild,
        )(stop)

    async def setup_hook(self):
        await self.tree.sync(guild=self.command_guild)


def get_stream_url(url: str) -> str:
    with yt_dlp.YoutubeDL(YTDL_OPTIONS) as ydl:  # type: ignore
        info = ydl.extract_info(url, download=False)

    stream_url = info.get("url") if isinstance(info, dict) else None

    if not isinstance(stream_url, str) or not stream_url.strip():
        raise DownloadError("No playable audio stream found.")

    return stream_url


class StreamAudio(discord.FFmpegPCMAudio):
    produced_audio = False

    def read(self) -> bytes:
        frame = super().read()
        if frame:
            self.produced_audio = True
        return frame


class PlaybackError(Exception):
    """A playback failure with a message suitable for Discord."""


def start_voice_player(
    voice: discord.VoiceClient,
    stream_url: str,
    on_finished: Callable[[StreamAudio, Exception | None], None],
) -> None:
    source = None
    try:
        source = StreamAudio(
            stream_url,
            before_options=FFMPEG_BEFORE,
            options=FFMPEG_OPTIONS,
        )
        voice.play(source, after=partial(on_finished, source))
    except Exception as exc:
        if source is not None:
            source.cleanup()
        logger.exception("Could not start the voice player")
        raise PlaybackError(
            "The bot couldn't start its audio player. Check the bot logs.",
        ) from exc


class PlaybackSession:
    def __init__(
        self,
        voice: discord.VoiceClient,
        url: str,
        playback_id: int,
        text_channel: discord.abc.Messageable | None,
    ):
        self.voice = voice
        self.url = url
        self.playback_id = playback_id
        self.text_channel = text_channel
        self.loop = asyncio.get_running_loop()

    def is_active(self) -> bool:
        return self.playback_id == current_playback_id and self.voice.is_connected()

    async def start(self, first_attempt: int = 0) -> bool:
        for attempt in range(first_attempt, len(RETRY_DELAYS)):
            delay = RETRY_DELAYS[attempt]
            if delay:
                await asyncio.sleep(delay)
            if not self.is_active():
                return False
            try:
                stream_url = await asyncio.to_thread(get_stream_url, self.url)
            except Exception:
                # Extractor regressions can also raise ordinary Python exceptions.
                if not self.is_active():
                    return False
                logger.warning(
                    "yt-dlp %s lookup %d/%d failed",
                    ytdlp_version,
                    attempt + 1,
                    len(RETRY_DELAYS),
                    exc_info=True,
                )
                continue
            if not self.is_active():
                return False
            start_voice_player(
                self.voice,
                stream_url,
                partial(self.on_playback_finished, attempt),
            )
            return True

        raise PlaybackError(
            "YouTube audio is unavailable after several attempts. "
            "Try another link or use /play again later.",
        )

    def on_playback_finished(
        self,
        attempt: int,
        source: StreamAudio,
        error: Exception | None,
    ) -> None:
        if not self.is_active():
            return
        failed = error is not None or not source.produced_audio
        if failed:
            logger.warning(
                "Audio stream %d/%d failed: %s",
                attempt + 1,
                len(RETRY_DELAYS),
                error or "no audio frames",
            )
        # Discord calls this on the audio thread. Resume on the bot's event loop.
        next_attempt = attempt + 1 if failed else 0
        asyncio.run_coroutine_threadsafe(self.refresh(next_attempt), self.loop)

    async def refresh(self, first_attempt: int) -> None:
        if not self.is_active():
            return
        try:
            await self.start(first_attempt)
        except PlaybackError as exc:
            if self.is_active() and self.text_channel is not None:
                try:
                    await self.text_channel.send(f"Playback stopped. {exc}")
                except discord.HTTPException:
                    logger.exception("Could not send the playback failure message")


async def play_looped(
    voice: discord.VoiceClient,
    url: str,
    playback_id: int,
    text_channel: discord.abc.Messageable | None = None,
) -> bool:
    session = PlaybackSession(voice, url, playback_id, text_channel)
    return await session.start()


async def connect_or_move(
    guild: discord.Guild,
    channel: discord.VoiceChannel | discord.StageChannel,
) -> discord.VoiceClient:
    voice = guild.voice_client
    if not isinstance(voice, discord.VoiceClient):
        return await channel.connect()
    if voice.channel != channel:
        await voice.move_to(channel)
    return voice


@app_commands.describe(url="A YouTube link")
async def play(interaction: discord.Interaction, url: str):
    global current_playback_id

    user = interaction.user
    if not isinstance(user, discord.Member):
        return

    guild = interaction.guild
    if guild is None:
        return

    channel = user.voice.channel if user.voice else None
    if channel is None:
        await interaction.response.send_message(
            "You need to be in a voice channel to use /play.",
            ephemeral=True,
        )
        return

    # Resolving the URL can take a few seconds, so acknowledge early.
    current_playback_id += 1
    playback_id = current_playback_id
    await interaction.response.defer()
    if playback_id != current_playback_id:
        await interaction.followup.send("A newer /play command took over.")
        return

    voice = await connect_or_move(guild, channel)
    if playback_id != current_playback_id:
        await interaction.followup.send("A newer /play command took over.")
        return

    if voice.is_playing():
        voice.stop()

    try:
        text_channel = interaction.channel
        started = await play_looped(
            voice,
            url,
            playback_id,
            text_channel if isinstance(text_channel, discord.abc.Messageable) else None,
        )
    except PlaybackError as exc:
        await interaction.followup.send(str(exc))
        return

    await interaction.followup.send(
        f"Now playing: {url}" if started else "Playback request canceled.",
    )


async def stop(interaction: discord.Interaction):
    global current_playback_id

    current_playback_id += 1

    guild = interaction.guild
    voice = None if guild is None else guild.voice_client
    if not isinstance(voice, discord.VoiceClient):
        await interaction.response.send_message("Nothing is playing.", ephemeral=True)
        return

    voice.stop()
    await voice.disconnect()
    await interaction.response.send_message("Bye!")


if __name__ == "__main__":
    load_dotenv()
    client = MusicBot(int(os.environ["GUILD_ID"]))
    client.run(os.environ["DISCORD_TOKEN"])
