"""Run from the repo root: python -m unittest discover -s tests -v."""
import io
import os
import subprocess
import unittest
import wave
from contextlib import contextmanager, nullcontext
from unittest.mock import patch

from fastapi.testclient import TestClient

import app


@contextmanager
def audio_file(samples):
    # A seekable WAV fixture with exact duration, without Python binary packages.
    data = io.BytesIO()
    with wave.open(data, "wb") as track:
        track.setnchannels(1)
        track.setsampwidth(2)
        track.setframerate(48000)
        track.writeframes(b"\0\0" * samples)
    fd = os.memfd_create("test-audio")
    try:
        os.write(fd, data.getvalue())
        yield f"/proc/{os.getpid()}/fd/{fd}"
    finally:
        os.close(fd)


@contextmanager
def video_file():
    fd = os.memfd_create("test-video")
    path = f"/proc/{os.getpid()}/fd/{fd}"
    try:
        subprocess.run(
            ["ffmpeg", "-v", "error", "-f", "lavfi", "-i",
             "color=navy:s=160x90:r=30:d=1", "-threads", "1",
             "-c:v", "libx264", "-f", "mp4", "-y", path],
            check=True, timeout=15,
        )
        yield path
    finally:
        os.close(fd)


class MuxDurationTests(unittest.TestCase):
    def test_equal_source_durations_pass(self):
        with video_file() as video, audio_file(48000) as audio:
            report = app.mux_input_duration_report(video, audio)
        self.assertTrue(report["qcPassed"], report)
        self.assertEqual(report["inputAvDiffSec"], 0)

    def test_100_ms_is_inclusive(self):
        with video_file() as video, audio_file(52800) as audio:
            report = app.mux_input_duration_report(video, audio)
        self.assertTrue(report["qcPassed"], report)

    def test_long_and_short_narration_are_rejected(self):
        with video_file() as video:
            for samples in (28800, 67200):
                with self.subTest(samples=samples), audio_file(samples) as audio:
                    report = app.mux_input_duration_report(video, audio)
                    self.assertFalse(report["qcPassed"])
                    self.assertEqual(report["reason"], "source_av_duration_mismatch")
                    self.assertAlmostEqual(report["inputAvDiffSec"], 0.4, places=5)

    def test_missing_stream_cannot_use_container_duration(self):
        with video_file() as video:
            report = app.mux_input_duration_report(video, video)
        self.assertFalse(report["qcPassed"])
        self.assertEqual(report["reason"], "unknown_source_stream_duration")
        self.assertIsNone(report["audioInputDurationSec"])

    def test_http_strict_mode_stops_before_ffmpeg(self):
        # Mock only writes and the manifest report; use the actual HTTP/form entry point.
        files = {"video": ("video.mp4", b"video"), "audio": ("voice.mp3", b"audio")}
        report = {"qcPassed": False, "reason": "source_av_duration_mismatch"}
        with patch.object(app.tempfile, "TemporaryDirectory", return_value=nullcontext("/dummy")), \
                patch.object(app, "open", side_effect=lambda *a, **k: io.BytesIO(), create=True), \
                patch.object(app, "mux_input_duration_report", return_value=report) as gate, \
                patch.object(app.subprocess, "run") as process:
            response = TestClient(app.app).post(
                "/mux-video-audio", files=files, data={"strict_duration": "true"}
            )
        self.assertEqual(response.status_code, 422)
        self.assertIs(response.json()["qcPassed"], False)
        gate.assert_called_once()
        process.assert_not_called()

    def test_http_default_keeps_existing_mux_behavior(self):
        files = {"video": ("video.mp4", b"video"), "audio": ("voice.mp3", b"audio")}
        outcome = subprocess.CompletedProcess(args=[], returncode=1, stderr="test sentinel")
        with patch.object(app.tempfile, "TemporaryDirectory", return_value=nullcontext("/dummy")), \
                patch.object(app, "open", side_effect=lambda *a, **k: io.BytesIO(), create=True), \
                patch.object(app, "mux_input_duration_report") as gate, \
                patch.object(app.subprocess, "run", return_value=outcome) as process:
            response = TestClient(app.app).post("/mux-video-audio", files=files)
        self.assertEqual(response.status_code, 500)
        self.assertEqual(response.json()["ffmpeg_error"], "test sentinel")
        gate.assert_not_called()
        self.assertEqual(process.call_args.args[0][0], "ffmpeg")
