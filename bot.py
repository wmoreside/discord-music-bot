import asyncio
import logging
import os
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

# Incremented whenever /play or /stop is called to invalidate the current session.
# Tracks will only loop after stopping if the session has not changed.
session = 0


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


async def play_looped(
    voice: discord.VoiceClient,
    url: str,
    my_session: int,
    text_channel: discord.abc.Messageable | None = None,
) -> bool:
    def active():
        return my_session == session and voice.is_connected()

    loop = asyncio.get_running_loop()

    async def start(first_attempt: int) -> bool:
        for attempt in range(first_attempt, len(RETRY_DELAYS)):
            delay = RETRY_DELAYS[attempt]
            if delay:
                await asyncio.sleep(delay)
            if not active():
                return False
            try:
                stream_url = await asyncio.to_thread(get_stream_url, url)
            except Exception:
                # Extractor regressions can also raise ordinary Python exceptions.
                if not active():
                    return False
                logger.warning(
                    "yt-dlp %s lookup %d/%d failed",
                    ytdlp_version,
                    attempt + 1,
                    len(RETRY_DELAYS),
                    exc_info=True,
                )
                continue
            if not active():
                return False
            start_audio(stream_url, attempt)
            return True

        raise PlaybackError(
            "YouTube audio is unavailable after several attempts. "
            "Try another link or use /play again later.",
        )

    async def refresh(first_attempt: int):
        if not active():
            return
        try:
            await start(first_attempt)
        except PlaybackError as exc:
            if active() and text_channel is not None:
                try:
                    await text_channel.send(f"Playback stopped. {exc}")
                except discord.HTTPException:
                    logger.exception("Could not send the playback failure message")

    def start_audio(stream_url: str, attempt: int):
        def restart(source: StreamAudio, error: Exception | None):
            if not active():
                return
            failed = error is not None or not source.produced_audio
            if failed:
                logger.warning(
                    "Audio stream %d/%d failed: %s",
                    attempt + 1,
                    len(RETRY_DELAYS),
                    error or "no audio frames",
                )
            # Only a clean end after receiving audio resets the retry budget.
            asyncio.run_coroutine_threadsafe(
                refresh(attempt + 1 if failed else 0),
                loop,
            )

        source = None
        try:
            source = StreamAudio(
                stream_url,
                before_options=FFMPEG_BEFORE,
                options=FFMPEG_OPTIONS,
            )
            voice.play(source, after=partial(restart, source))
        except Exception as exc:
            if source is not None:
                source.cleanup()
            logger.exception("Could not start the voice player")
            raise PlaybackError(
                "The bot couldn't start its audio player. Check the bot logs.",
            ) from exc

    return await start(0)


@app_commands.describe(url="A YouTube link")
async def play(interaction: discord.Interaction, url: str):
    global session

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
    session += 1
    my_session = session
    await interaction.response.defer()
    if my_session != session:
        await interaction.followup.send("A newer playback command took over.")
        return

    voice = guild.voice_client
    if not isinstance(voice, discord.VoiceClient):
        voice = await channel.connect()
    elif voice.channel != channel:
        await voice.move_to(channel)

    if my_session != session:
        await interaction.followup.send("A newer playback command took over.")
        return
    if voice.is_playing():
        voice.stop()

    try:
        text_channel = interaction.channel
        started = await play_looped(
            voice,
            url,
            my_session,
            text_channel if isinstance(text_channel, discord.abc.Messageable) else None,
        )
    except PlaybackError as exc:
        await interaction.followup.send(str(exc))
        return

    await interaction.followup.send(
        f"Now playing: {url}" if started else "Playback request canceled.",
    )


async def stop(interaction: discord.Interaction):
    global session

    session += 1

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
