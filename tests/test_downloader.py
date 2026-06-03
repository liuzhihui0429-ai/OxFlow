"""Tests for download engine module."""

import pytest
from unittest.mock import Mock, patch

from core.downloader import DownloadEngine


class FakeResponse:
    def __init__(
        self, status_code=200, headers=None, url="https://example.com/file.zip", chunks=None
    ):
        self.status_code = status_code
        self.headers = headers or {}
        self.url = url
        self._chunks = chunks or [b"hello"]

    def close(self):
        pass

    def raise_for_status(self):
        if self.status_code >= 400 and self.status_code != 416:
            raise RuntimeError(f"HTTP {self.status_code}")

    def iter_content(self, chunk_size=1):
        yield from self._chunks

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        self.close()
        return False


class TestDownloadEngine:
    """Test suite for DownloadEngine class."""

    def test_engine_initialization(self):
        """Test that download engine initializes correctly."""
        engine = DownloadEngine(
            max_retries=5, concurrent_fragments=2, proxy="http://127.0.0.1:7890"
        )

        assert engine.max_retries == 5
        assert engine.concurrent_fragments == 2
        assert engine._get_proxies() == {
            "http": "http://127.0.0.1:7890",
            "https": "http://127.0.0.1:7890",
        }

    def test_ffmpeg_detection(self):
        """Test FFmpeg binary detection."""
        with patch("core.downloader.shutil.which", return_value="/usr/local/bin/ffmpeg"):
            engine = DownloadEngine()

        assert engine.ffmpeg_path == "/usr/local/bin"
        assert engine.has_ffmpeg()

    def test_url_type_detection(self, sample_url):
        """Test detection of URL types (video vs direct file)."""
        response = FakeResponse(
            headers={
                "content-type": "application/zip",
                "content-length": "1024",
                "content-disposition": "attachment; filename*=UTF-8''OxFlow%202.1.2.zip",
            },
            url=sample_url["direct_file"],
        )

        with patch("core.downloader.requests.head", return_value=response):
            info = DownloadEngine().get_info(sample_url["direct_file"])

        assert info["is_direct"] is True
        assert info["title"] == "OxFlow 2.1.2.zip"
        assert info["filesize"] == 1024
        assert info["ext"] == "zip"

    def test_video_download_info_uses_ytdlp(self, sample_url):
        """Test extracting video information without downloading."""
        expected = {"title": "Sample video"}

        with patch("core.downloader.yt_dlp.YoutubeDL") as ydl_cls:
            ydl = ydl_cls.return_value.__enter__.return_value
            ydl.extract_info.return_value = expected
            info = DownloadEngine().get_info(sample_url["youtube"])

        assert info == {"title": "Sample video", "is_direct": False}
        ydl.extract_info.assert_called_once_with(sample_url["youtube"], download=False)

    def test_proxy_configuration(self):
        """Test proxy settings."""
        engine = DownloadEngine(proxy="socks5://127.0.0.1:1080")

        assert engine._get_proxies()["https"] == "socks5://127.0.0.1:1080"

    def test_error_handling_invalid_url(self):
        """Test error handling for invalid URLs."""
        with pytest.raises(ValueError):
            DownloadEngine().get_info("ftp://example.com/file.zip")

    def test_download_cancellation(self):
        """Test download cancellation."""
        engine = DownloadEngine()
        engine.cancel()

        assert engine._is_cancelled is True

    def test_progress_callback(self):
        """Test progress callback mechanism."""
        callback = Mock()
        engine = DownloadEngine(progress_callback=callback)

        engine._on_progress({"_percent_str": "10%"})

        callback.assert_called_once_with({"_percent_str": "10%"})

    def test_direct_resume_restarts_when_server_ignores_range(self, tmp_path):
        """Direct downloads should not append a full 200 response to a partial file."""
        partial = tmp_path / "file.bin"
        partial.write_bytes(b"partial")
        engine = DownloadEngine(log_callback=lambda _: None)
        response = FakeResponse(
            status_code=200,
            headers={"content-length": "5"},
            chunks=[b"fresh"],
        )

        with patch("core.downloader.requests.get", return_value=response):
            engine._download_direct(
                "https://example.com/file.bin",
                {"title": "file.bin", "outtmpl": str(tmp_path / "%(title)s.%(ext)s")},
            )

        assert partial.read_bytes() == b"fresh"

    def test_retryable_error_detection(self):
        """Test retryable network error classification."""
        assert DownloadEngine._is_retryable_error("HTTP 429 Too Many Requests")
        assert not DownloadEngine._is_retryable_error("HTTP 404 Not Found")
