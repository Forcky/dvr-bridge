import asyncio
import shutil
import subprocess
from datetime import datetime

import httpx
import pytest

from dvrbridge.config import Settings
from dvrbridge.dvr import DvrClient
from dvrbridge.main import create_app
from dvrbridge.playback import (
    NotImplementedPlayback, PlaybackNotImplemented, PlaybackProvider,
    VideoFrame, detect_video_codec, ffmpeg_remux_args, prime, remux_to_fmp4,
)


class StubG2R:
    running = True

    async def start(self): ...
    async def stop(self): ...


@pytest.fixture
async def client(fake_dvr):
    s = Settings(auth_mode="none", dvr_host="dvr.test", dvr_user="tester", dvr_password="s3cret-pw", secret_key="k" * 32, poll_interval=3600)
    dvr = DvrClient("dvr.test", "tester", "s3cret-pw", transport=fake_dvr.transport(), min_relogin_interval=0)
    app = create_app(s, dvr=dvr, go2rtc=StubG2R())
    async with app.router.lifespan_context(app):
        await asyncio.sleep(0.05)
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://gw") as c:
            yield c


async def test_healthz_has_no_dvr_details(client):
    r = await client.get("/healthz")
    assert r.status_code == 200 and r.text.strip() == "ok"


async def test_metrics_endpoint(client):
    await asyncio.sleep(0.2)  # let the monitor's first poll finish
    r = await client.get("/metrics")
    assert r.status_code == 200 and r.headers["content-type"].startswith("text/plain")
    assert "dvr_up 1" in r.text and "s3cret-pw" not in r.text


async def test_recordings_api(client, fake_dvr):
    r = await client.get("/api/recordings", params={"date": "2026-11-22"})
    assert r.status_code == 200
    doc = r.json()
    assert len(doc["channels"]) == 8 and doc["channels"][0]["name"] == "Channel 1"
    ch1 = doc["channels"][0]["clips"]
    assert [c["start"] for c in ch1][0] == "2026-11-22T14:04:47" and ch1[0]["duration_s"] == 36
    n = len(fake_dvr.calls)
    await client.get("/api/recordings", params={"date": "2026-11-22"})
    assert len(fake_dvr.calls) == n  # cached: light on the DVR


async def test_recordings_bad_date(client):
    assert (await client.get("/api/recordings", params={"date": "nope"})).status_code == 422


async def test_pages_served(client):
    for p in ("/", "/recordings", "/camera/3", "/static/mse.js"):
        assert (await client.get(p)).status_code == 200


async def test_provider_protocol():
    p = NotImplementedPlayback()
    assert isinstance(p, PlaybackProvider)
    with pytest.raises(PlaybackNotImplemented):
        await p.open_session(1, datetime(2026, 1, 1), datetime(2026, 1, 1, 0, 1))


@pytest.mark.skipif(shutil.which("ffmpeg") is None, reason="ffmpeg not installed")
async def test_remux_h264_to_fragmented_mp4():
    raw = subprocess.run(
        ["ffmpeg", "-loglevel", "error", "-f", "lavfi", "-i", "testsrc=size=320x240:rate=15", "-t", "2",
         "-c:v", "libx264", "-f", "h264", "pipe:1"], capture_output=True, check=True).stdout
    assert raw.startswith(b"\x00\x00\x00\x01")

    async def source():
        for i in range(0, len(raw), 4096):
            yield raw[i:i + 4096]

    out = b"".join([c async for c in remux_to_fmp4(source())])
    assert out[4:8] == b"ftyp" and b"moov" in out and b"moof" in out


# --- H.265 support: codec sniffing, prime() reporting it, and the HEVC remux ---

def sc(*nals: bytes) -> bytes:
    """Annex-B stream: each NAL prefixed with a 4-byte start code."""
    return b"".join(b"\x00\x00\x00\x01" + n for n in nals)


def test_detect_video_codec_h264_sps():
    assert detect_video_codec(sc(b"\x67\x64\x00\x1f\xac", b"\x68\xee", b"\x65" + bytes(40))) == "h264"


def test_detect_video_codec_hevc_param_sets():
    # VPS (0x40), SPS (0x42), PPS (0x44); second byte 0x01 => temporal_id_plus1 = 1
    assert detect_video_codec(sc(b"\x40\x01\x0c", b"\x42\x01\x01", b"\x44\x01\xc0", b"\x26\x01")) == "hevc"


def test_detect_video_codec_h264_slice_is_not_mistaken_for_hevc_vps():
    # 0x41 reads as HEVC NAL type 32 (VPS), but the next byte's temporal-id is 0 => not HEVC.
    assert detect_video_codec(sc(b"\x41" + bytes(40))) == "h264"
    assert detect_video_codec(sc(b"\x65" + bytes(40), b"\x41" + bytes(40))) == "h264"


def test_detect_video_codec_defaults_to_h264():
    assert detect_video_codec(b"") == "h264"
    assert detect_video_codec(b"\x00\x00\x00\x01") == "h264"


def test_ffmpeg_remux_args_selects_demuxer():
    assert "-f" in ffmpeg_remux_args(codec="h264")
    a264 = ffmpeg_remux_args(15.0, "h264")
    a265 = ffmpeg_remux_args(15.0, "hevc")
    assert a264[a264.index("-f") + 1] == "h264"
    assert a265[a265.index("-f") + 1] == "hevc"


class _FakeSession:
    def __init__(self, units, fps=15.0):
        self.units, self.fps, self.closed = units, fps, False

    async def frames(self):
        for i, u in enumerate(self.units):
            yield VideoFrame(1_000_000 + int(i * 1_000_000 / self.fps), u)

    async def aclose(self):
        self.closed = True


async def _drain(src):
    return b"".join([c async for c in src])


async def test_prime_reports_h264():
    sess = _FakeSession([sc(b"\x67\x64\x00\x1f"), *(sc(b"\x41" + bytes(20)) for _ in range(5))])
    fps, codec, src = await prime(sess)
    assert codec == "h264"
    await _drain(src)
    assert sess.closed


async def test_prime_reports_hevc():
    sess = _FakeSession([sc(b"\x40\x01\x0c", b"\x42\x01\x01", b"\x44\x01\xc0", b"\x26\x01" + bytes(20)),
                         *(sc(b"\x02\x01" + bytes(20)) for _ in range(5))])
    fps, codec, src = await prime(sess)
    assert codec == "hevc"
    await _drain(src)
    assert sess.closed


def _encode_raw(codec_args, fmt):
    try:
        return subprocess.run(
            ["ffmpeg", "-loglevel", "error", "-f", "lavfi", "-i", "testsrc=size=320x240:rate=15",
             "-t", "2", *codec_args, "-f", fmt, "pipe:1"],
            capture_output=True, check=True).stdout
    except (subprocess.CalledProcessError, FileNotFoundError):
        return b""


@pytest.mark.skipif(shutil.which("ffmpeg") is None, reason="ffmpeg not installed")
async def test_remux_hevc_to_fragmented_mp4():
    raw = _encode_raw(["-c:v", "libx265", "-x265-params", "log-level=none"], "hevc")
    if not raw:
        pytest.skip("ffmpeg has no libx265 encoder")
    assert detect_video_codec(raw) == "hevc"

    async def source():
        for i in range(0, len(raw), 4096):
            yield raw[i:i + 4096]

    out = b"".join([c async for c in remux_to_fmp4(source(), 15.0, "hevc")])
    assert out[4:8] == b"ftyp" and b"moov" in out and b"moof" in out
