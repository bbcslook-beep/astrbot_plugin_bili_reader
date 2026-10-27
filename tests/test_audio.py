"""Offline audio lifecycle tests: no Bilibili requests or cloud STT calls."""

import asyncio
import sys
import tempfile
import unittest
import wave
from dataclasses import replace
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from astrbot_plugin_bili_reader.audio import AudioTranscriber
from astrbot_plugin_bili_reader.models import ReaderError, VideoInfo


class Client:
    def __init__(self):
        self.calls = []

    async def download_audio(self, info, destination, max_bytes):
        self.calls.append((info, destination, max_bytes))
        destination.write_bytes(b"offline audio placeholder")


def write_pcm(path, seconds):
    with wave.open(str(path), "wb") as stream:
        stream.setnchannels(1)
        stream.setsampwidth(2)
        stream.setframerate(16000)
        stream.writeframes(b"\0" * (int(seconds * 16000) * 2))


class AudioTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.root = Path(self.temporary.name)
        self.client = Client()
        self.calls = []

        async def stt(path, umo):
            self.assertTrue(path.is_file())
            self.calls.append((path, umo))
            return f"第{len(self.calls)}段内容"

        self.transcriber = AudioTranscriber(self.root, self.client, stt)
        self.info = VideoInfo("BV1xx411c7mD", 170001, 456, 2, "测试", "作者", 40, pages=3)
        self.ffmpeg_patch = patch(
            "astrbot_plugin_bili_reader.audio.shutil.which", return_value="offline-ffmpeg"
        )
        self.ffmpeg_patch.start()

    async def asyncTearDown(self):
        await self.transcriber.aclose()
        self.ffmpeg_patch.stop()
        self.temporary.cleanup()

    def assert_clean(self):
        temporary = self.root / "audio_tmp"
        self.assertFalse(temporary.exists() and list(temporary.iterdir()))

    def slicing(self, durations=(30, 10)):
        async def run(command, timeout):
            output = Path(command[-1])
            self.assertEqual(command[command.index("-ac") + 1], "1")
            self.assertEqual(command[command.index("-ar") + 1], "16000")
            for index, duration in enumerate(durations):
                write_pcm(output.parent / f"chunk-{index:04d}.wav", duration)

        return run

    async def test_current_page_sliced_with_times_and_cleanup(self):
        self.transcriber._run_ffmpeg = self.slicing()
        result = await self.transcriber.transcribe(self.info, {"chunk_seconds": 30}, "qq:group:123")
        self.assertEqual([(part.start, part.end) for part in result.segments], [(0, 30), (30, 40)])
        self.assertEqual(result.text, "第1段内容\n第2段内容")
        self.assertTrue(result.complete)
        self.assertIs(self.client.calls[0][0], self.info)
        self.assertEqual(self.client.calls[0][0].cid, 456)
        self.assertEqual([umo for _, umo in self.calls], ["qq:group:123", "qq:group:123"])
        self.assert_clean()

    async def test_stt_error_does_not_return_first_chunk_as_complete(self):
        self.transcriber._run_ffmpeg = self.slicing()
        count = 0

        async def failing(path, umo):
            nonlocal count
            count += 1
            if count == 2:
                raise RuntimeError("provider failed")
            return "首段已经识别"

        self.transcriber.stt_callback = failing
        with self.assertRaises(ReaderError) as raised:
            await self.transcriber.transcribe(self.info, {"chunk_seconds": 30})
        self.assertEqual(raised.exception.code, "stt_failed")
        self.assert_clean()

    async def test_truncated_or_wrong_audio_is_rejected_before_any_cloud_upload(self):
        cases = [
            (600, (30, 30)),
            (40, (30, 1)),
            (40, (30, 20)),
        ]
        for expected_duration, chunks in cases:
            with self.subTest(expected_duration=expected_duration, chunks=chunks):
                self.transcriber._run_ffmpeg = self.slicing(chunks)
                info = replace(self.info, duration=expected_duration)
                with self.assertRaises(ReaderError) as raised:
                    await self.transcriber.transcribe(info, {"chunk_seconds": 30})
                self.assertEqual(raised.exception.code, "incomplete_audio")
                self.assertEqual(self.calls, [])
                self.assert_clean()

    async def test_minor_container_rounding_is_tolerated(self):
        self.transcriber._run_ffmpeg = self.slicing((30, 9.8))
        result = await self.transcriber.transcribe(self.info, {"chunk_seconds": 30})
        self.assertTrue(result.complete)
        self.assertAlmostEqual(result.segments[-1].end, 39.8, places=2)
        self.assertEqual(len(self.calls), 2)
        self.assert_clean()

    async def test_cancel_during_stt_cleans_all_downloads(self):
        self.transcriber._run_ffmpeg = self.slicing()
        started = asyncio.Event()

        async def waiting(path, umo):
            started.set()
            await asyncio.Future()

        self.transcriber.stt_callback = waiting
        task = asyncio.create_task(self.transcriber.transcribe(self.info, {"chunk_seconds": 30}))
        await asyncio.wait_for(started.wait(), 5)
        task.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await task
        self.assert_clean()

    async def test_missing_ffmpeg_is_explicit_and_does_not_download(self):
        with patch("astrbot_plugin_bili_reader.audio.shutil.which", return_value=None):
            with self.assertRaises(ReaderError) as raised:
                await self.transcriber.transcribe(self.info, {})
        self.assertEqual(raised.exception.code, "ffmpeg_missing")
        self.assertEqual(self.client.calls, [])

    async def test_empty_or_bad_stt_results_fail(self):
        self.transcriber._run_ffmpeg = self.slicing()
        for value, code in [("  ", "asr_empty"), (None, "stt_invalid_result")]:

            async def stt(path, umo, value=value):
                return value

            self.transcriber.stt_callback = stt
            with self.assertRaises(ReaderError) as raised:
                await self.transcriber.transcribe(self.info, {"chunk_seconds": 30})
            self.assertEqual(raised.exception.code, code)
            self.assert_clean()

    async def test_stt_timeout_and_unsupported_backend(self):
        self.transcriber._run_ffmpeg = self.slicing()

        async def timeout(path, umo):
            raise TimeoutError()

        self.transcriber.stt_callback = timeout
        with self.assertRaises(ReaderError) as raised:
            await self.transcriber.transcribe(self.info, {"chunk_seconds": 30})
        self.assertEqual(raised.exception.code, "stt_timeout")
        with self.assertRaises(ReaderError) as raised:
            await self.transcriber.transcribe(self.info, {"asr_backend": "local_whisper"})
        self.assertEqual(raised.exception.code, "unsupported_asr_backend")
        self.assert_clean()

    async def test_ffmpeg_timeout_kills_child(self):
        with self.assertRaises(ReaderError) as raised:
            await self.transcriber._run_ffmpeg(
                [sys.executable, "-c", "import time; time.sleep(60)"], timeout=0.05
            )
        self.assertEqual(raised.exception.code, "ffmpeg_timeout")
        self.assertEqual(self.transcriber._processes, set())

    async def test_cancel_ffmpeg_kills_real_child(self):
        task = asyncio.create_task(
            self.transcriber._run_ffmpeg(
                [sys.executable, "-c", "import time; time.sleep(60)"], timeout=60
            )
        )
        for _ in range(100):
            if self.transcriber._processes:
                break
            await asyncio.sleep(0.01)
        processes = tuple(self.transcriber._processes)
        self.assertTrue(processes)
        task.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await task
        self.assertTrue(all(process.returncode is not None for process in processes))
        self.assertEqual(self.transcriber._processes, set())

    async def test_separate_runs_have_separate_paths(self):
        self.transcriber._run_ffmpeg = self.slicing()
        await self.transcriber.transcribe(self.info, {"chunk_seconds": 30})
        await self.transcriber.transcribe(self.info, {"chunk_seconds": 30})
        self.assertNotEqual(self.client.calls[0][1], self.client.calls[1][1])
        self.assert_clean()

    async def test_oversized_download_and_corrupt_chunks_fail(self):
        async def oversized(info, destination, max_bytes):
            with destination.open("wb") as stream:
                stream.truncate(max_bytes + 1)

        self.client.download_audio = oversized
        with self.assertRaises(ReaderError) as raised:
            await self.transcriber.transcribe(self.info, {"max_audio_mb": 1})
        self.assertEqual(raised.exception.code, "audio_too_large")
        self.assert_clean()
        self.client.download_audio = Client().download_audio

        async def corrupt(command, timeout):
            Path(command[-1]).parent.joinpath("chunk-0000.wav").write_bytes(b"not a wav file")

        self.transcriber._run_ffmpeg = corrupt
        with self.assertRaises(ReaderError) as raised:
            await self.transcriber.transcribe(self.info, {})
        self.assertEqual(raised.exception.code, "invalid_audio_chunk")
        self.assert_clean()


if __name__ == "__main__":
    unittest.main()
