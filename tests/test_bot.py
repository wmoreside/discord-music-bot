import asyncio
import unittest
from functools import partial
from unittest.mock import AsyncMock, Mock, call, create_autospec, patch

import discord
from yt_dlp.utils import DownloadError

import bot


def signal_replay(event, source, *, after):
    event.set()


class StreamResolutionTests(unittest.TestCase):
    @patch("bot.yt_dlp.YoutubeDL")
    def test_resolves_stream_without_downloading(self, youtube_dl):
        extractor = youtube_dl.return_value.__enter__.return_value
        extractor.extract_info.return_value = {"url": "media-url"}
        self.assertEqual(bot.get_stream_url("track"), "media-url")
        extractor.extract_info.assert_called_once_with("track", download=False)

    @patch("bot.yt_dlp.YoutubeDL")
    def test_missing_stream_raises_download_error(self, youtube_dl):
        extractor = youtube_dl.return_value.__enter__.return_value
        for info in (None, [], {}, {"url": None}, {"url": "  "}):
            with self.subTest(info=info):
                extractor.extract_info.return_value = info
                with self.assertRaises(DownloadError):
                    bot.get_stream_url("track")


class CommandTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.client = bot.MusicBot(123)
        self.guild = discord.Object(123)

        self.voice = Mock(spec=discord.VoiceClient)
        self.voice.is_connected.return_value = True
        self.voice.is_playing.return_value = False
        self.channel = Mock(spec=discord.VoiceChannel)
        self.channel.connect.return_value = self.voice
        self.voice.channel = self.channel
        self.interaction = create_autospec(discord.Interaction, instance=True)
        self.interaction.user = Mock(spec=discord.Member)
        self.interaction.user.voice.channel = self.channel
        self.interaction.guild.voice_client = self.voice
        self.interaction.channel = Mock(spec=discord.TextChannel)
        self.interaction.response = Mock(spec=discord.InteractionResponse)
        self.interaction.followup = Mock(spec=discord.Webhook)

        self.resolve = self.enter_patch("bot.get_stream_url", return_value="stream")
        self.audio = self.enter_patch("bot.StreamAudio")
        self.audio.return_value.produced_audio = True

    def enter_patch(self, target, **kwargs):
        patcher = patch(target, **kwargs)
        self.addCleanup(patcher.stop)
        return patcher.start()

    async def test_syncs_commands_to_configured_guild(self):
        for name, handler in (("play", bot.play), ("stop", bot.stop)):
            command = self.client.tree.get_command(name, guild=self.guild)
            if not isinstance(command, discord.app_commands.Command):
                self.fail(f"/{name} must be registered as a slash command")
            self.assertIs(command.callback, handler)
        self.assertEqual(self.client.tree.get_commands(), [])
        with patch.object(self.client.tree, "sync", new_callable=AsyncMock) as sync:
            await self.client.setup_hook()
            sync.assert_awaited_once_with(guild=self.guild)

    async def test_play_requires_voice_channel(self):
        self.interaction.user.voice = None
        await bot.play(self.interaction, "track")
        self.interaction.response.send_message.assert_awaited_once_with(
            "You need to be in a voice channel to use /play.",
            ephemeral=True,
        )
        self.resolve.assert_not_called()

    async def test_play_joins_channel_and_starts_audio(self):
        self.interaction.guild.voice_client = None
        await bot.play(self.interaction, "track")
        self.interaction.response.defer.assert_awaited_once()
        self.channel.connect.assert_awaited_once()
        self.resolve.assert_called_once_with("track")
        self.assertEqual(self.audio.call_args.args, ("stream",))
        self.assertIs(self.voice.play.call_args.args[0], self.audio.return_value)
        self.interaction.followup.send.assert_awaited_once_with("Now playing: track")

    async def test_new_play_moves_and_replaces_current_track(self):
        await bot.play(self.interaction, "first")
        restart_first = self.voice.play.call_args.kwargs["after"]
        self.voice.is_playing.return_value = True
        self.interaction.user.voice.channel = Mock(spec=discord.VoiceChannel)
        self.voice.stop.side_effect = partial(restart_first, None)
        with patch("bot.asyncio.run_coroutine_threadsafe") as schedule:
            await bot.play(self.interaction, "second")
            schedule.assert_not_called()
        self.voice.move_to.assert_awaited_once_with(self.interaction.user.voice.channel)
        self.voice.stop.assert_called_once()
        self.resolve.assert_called_with("second")
        self.assertEqual(self.voice.play.call_count, 2)

    async def test_loop_refreshes_the_stream_after_playback(self):
        replayed = asyncio.Event()
        self.resolve.side_effect = ["first-stream", "fresh-stream"]
        await bot.play(self.interaction, "track")
        restart = self.voice.play.call_args.kwargs["after"]
        self.voice.play.side_effect = partial(signal_replay, replayed)
        await asyncio.to_thread(restart, None)
        await asyncio.wait_for(replayed.wait(), timeout=3)
        self.resolve.assert_called_with("track")
        self.assertEqual(self.audio.call_args.args, ("fresh-stream",))

    async def finish_track(self, error=None):
        restart = self.voice.play.call_args.kwargs["after"]
        with patch("bot.asyncio.run_coroutine_threadsafe") as schedule:
            restart(error)
        refresh, _ = schedule.call_args.args
        await refresh

    async def stop_during_delay(self, delay):
        await bot.stop(self.interaction)

    async def replace_during_delay(self, delay):
        await bot.play(self.interaction, "new")

    async def test_loop_recovers_after_refresh_errors(self):
        await bot.play(self.interaction, "track")
        self.resolve.side_effect = [
            DownloadError("temporary"), DownloadError("temporary"), "fresh-stream",
        ]
        with patch("bot.asyncio.sleep") as sleep:
            await self.finish_track()
        self.assertEqual(sleep.await_args_list, [call(2), call(5)])
        self.assertEqual(self.voice.play.call_count, 2)
        self.assertEqual(self.audio.call_args.args, ("fresh-stream",))
        self.interaction.channel.send.assert_not_awaited()

    async def test_loop_reports_exhausted_retries_to_original_channel(self):
        await bot.play(self.interaction, "track")
        self.resolve.side_effect = DownloadError("unavailable")
        with patch("bot.asyncio.sleep") as sleep, self.assertLogs("bot", "WARNING"):
            await self.finish_track()
        self.assertEqual(sleep.await_args_list, [call(2), call(5), call(10)])
        self.assertEqual(self.resolve.call_count, 5)  # Initial play plus four refreshes.
        self.voice.play.assert_called_once()
        self.interaction.channel.send.assert_awaited_once()
        self.assertIn("Playback stopped", self.interaction.channel.send.await_args.args[0])
        self.interaction.followup.send.assert_awaited_once()  # Initial /play reply only.

    async def test_stop_during_backoff_abandons_refresh(self):
        await bot.play(self.interaction, "track")
        self.resolve.side_effect = DownloadError("temporary")

        with patch("bot.asyncio.sleep", side_effect=self.stop_during_delay):
            await self.finish_track()
        self.assertEqual(self.resolve.call_count, 2)
        self.voice.play.assert_called_once()
        self.interaction.channel.send.assert_not_awaited()

    async def test_replacement_during_backoff_abandons_old_track(self):
        await bot.play(self.interaction, "old")
        self.resolve.side_effect = [DownloadError("temporary"), "new-stream"]

        with patch("bot.asyncio.sleep", side_effect=self.replace_during_delay):
            await self.finish_track()
        self.assertEqual(self.resolve.call_args_list, [call("old"), call("old"), call("new")])
        self.assertEqual(self.voice.play.call_count, 2)
        self.assertEqual(self.audio.call_args.args, ("new-stream",))
        self.interaction.channel.send.assert_not_awaited()

    async def test_initial_lookup_recovers_from_unexpected_extractor_error(self):
        self.resolve.side_effect = [KeyError("formats"), "fresh-stream"]
        with patch("bot.asyncio.sleep") as sleep, self.assertLogs("bot", "WARNING"):
            await bot.play(self.interaction, "track")
        sleep.assert_awaited_once_with(2)
        self.assertEqual(self.audio.call_args.args, ("fresh-stream",))
        self.interaction.followup.send.assert_awaited_once_with("Now playing: track")

    async def test_exhausted_initial_lookup_reports_failure(self):
        self.resolve.side_effect = DownloadError("internal details")
        with patch("bot.asyncio.sleep") as sleep, self.assertLogs("bot", "WARNING"):
            await bot.play(self.interaction, "track")
        self.assertEqual(sleep.await_args_list, [call(2), call(5), call(10)])
        self.assertEqual(self.resolve.call_count, 4)
        self.voice.play.assert_not_called()
        self.interaction.followup.send.assert_awaited_once()
        message = self.interaction.followup.send.await_args.args[0]
        self.assertIn("use /play again later", message)
        self.assertNotIn("internal details", message)

    async def test_lookup_and_playback_failures_share_retry_budget(self):
        self.resolve.side_effect = [DownloadError("temporary"), "stream", "stream", "stream"]
        with patch("bot.asyncio.sleep") as sleep, self.assertLogs("bot", "WARNING"):
            await bot.play(self.interaction, "track")
            await self.finish_track(RuntimeError("HTTP 403"))
            self.audio.return_value.produced_audio = False
            await self.finish_track()
            await self.finish_track()
        self.assertEqual(sleep.await_args_list, [call(2), call(5), call(10)])
        self.assertEqual(self.resolve.call_count, 4)
        self.interaction.channel.send.assert_awaited_once()

    async def test_clean_completion_resets_retry_budget(self):
        await bot.play(self.interaction, "track")
        with patch("bot.asyncio.sleep") as sleep, self.assertLogs("bot", "WARNING"):
            await self.finish_track(RuntimeError("stream failed"))
            await self.finish_track()
            await self.finish_track(RuntimeError("stream failed"))
        self.assertEqual(sleep.await_args_list, [call(2), call(2)])
        self.interaction.channel.send.assert_not_awaited()

    async def test_stop_during_initial_retry_prevents_now_playing(self):
        self.resolve.side_effect = DownloadError("temporary")

        with patch("bot.asyncio.sleep", side_effect=self.stop_during_delay), self.assertLogs("bot", "WARNING"):
            await bot.play(self.interaction, "track")
        self.resolve.assert_called_once_with("track")
        self.voice.play.assert_not_called()
        self.interaction.followup.send.assert_awaited_once_with("Playback request canceled.")

    async def test_voice_start_failure_cleans_up_source(self):
        self.voice.play.side_effect = discord.ClientException("couldn't start")
        with self.assertLogs("bot", "ERROR"):
            await bot.play(self.interaction, "track")
        self.audio.return_value.cleanup.assert_called_once()
        self.interaction.followup.send.assert_awaited_once()
        self.assertIn("audio player", self.interaction.followup.send.await_args.args[0])

    async def test_stop_disconnects_and_prevents_restart(self):
        await bot.play(self.interaction, "track")
        restart = self.voice.play.call_args.kwargs["after"]
        self.voice.stop.side_effect = partial(restart, None)
        with patch("bot.asyncio.run_coroutine_threadsafe") as schedule:
            await bot.stop(self.interaction)
            schedule.assert_not_called()
        self.voice.stop.assert_called_once()
        self.voice.disconnect.assert_awaited_once()
        self.interaction.response.send_message.assert_awaited_once_with("Bye!")

    async def test_stop_when_idle(self):
        self.interaction.guild.voice_client = None
        await bot.stop(self.interaction)
        self.interaction.response.send_message.assert_awaited_once_with(
            "Nothing is playing.",
            ephemeral=True,
        )
