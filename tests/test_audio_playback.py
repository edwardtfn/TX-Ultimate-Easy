"""Test Cases: Mixer routing, bypass validation, and audio alignment regression tests.

Verifies that touch clicks, RTTTL, announcements, and media all route through mixer_speaker_embedded
with clean 4-byte-aligned 16-bit mono output on ESPHome 2026.11.0+ (esphome/esphome#20806), and that
FINAL_VALIDATE_SCHEMA warns on ESPHome < 2026.11.0 and rejects direct speaker_embedded bypasses.
"""
import asyncio
import http.server
import importlib.util
import logging
import math
import os
import re
import socketserver
import struct
import subprocess
import threading
import time
import wave
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional, Tuple

import esphome.config_validation as cv
import esphome.final_validate as fv
from esphome.core import ID
import pytest
from aioesphomeapi import MediaPlayerCommand

from tests.builder import (
    REPO_DIR,
    build_and_pad_firmware,
    ensure_efuse_bin,
    find_esphome_binary,
    find_qemu_binary,
)
from tests.qemu_harness import QemuHarness

AUDIO_TEST_CONFIG = "test_audio_playback.yaml"
AUDIO_FLASH_NAME = "qemu_flash_audio.bin"
AUDIO_LOG_PORT = 4452
AUDIO_TOUCH_PORT = 4453
AUDIO_API_PORT = 6060
TEST_TONE_HZ = 1000.0


def _load_expected_short_click_samples() -> List[int]:
    """Parse short_click_sound_data from TX-Ultimate-Easy-ESPHome_hw_speaker.yaml as int16 PCM."""
    hw_speaker_yaml = os.path.join(REPO_DIR, "ESPHome", "TX-Ultimate-Easy-ESPHome_hw_speaker.yaml")
    with open(hw_speaker_yaml, "r", encoding="utf-8") as f:
        text = f.read()
    m = re.search(r"short_click_sound_data:\s*\[([^\]]+)\]", text, re.DOTALL)
    if not m:
        raise RuntimeError("Could not find short_click_sound_data in TX-Ultimate-Easy-ESPHome_hw_speaker.yaml")
    raw_bytes = bytes(int(tok, 16) for tok in re.findall(r"0x[0-9A-Fa-f]{2}", m.group(1)))
    return list(struct.unpack(f"<{len(raw_bytes) // 2}h", raw_bytes))


EXPECTED_SHORT_CLICK = _load_expected_short_click_samples()


def _load_tx_component_module():
    """Load components/tx_ultimate_easy/__init__.py directly for validator unit tests."""
    init_path = os.path.join(REPO_DIR, "components", "tx_ultimate_easy", "__init__.py")
    spec = importlib.util.spec_from_file_location("tx_ultimate_easy_init_test", init_path)
    if spec is None or spec.loader is None:
        raise RuntimeError(f"Could not load module spec from {init_path}")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _write_sine_wav(path: str, sample_rate: int, freq: float = TEST_TONE_HZ,
                    amp: int = 16000, duration_s: float = 1.0) -> None:
    nframes = int(sample_rate * duration_s)
    two_pi_f_sr = 2.0 * math.pi * freq / sample_rate
    samples = [int(round(amp * math.sin(two_pi_f_sr * i))) for i in range(nframes)]
    with wave.open(path, "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(sample_rate)
        wf.writeframes(struct.pack(f"<{nframes}h", *samples))


class _ThreadedHTTPServer(socketserver.ThreadingMixIn, http.server.HTTPServer):
    daemon_threads = True
    allow_reuse_address = True


def _make_audio_http_handler(audio_dir: str):
    class _AudioHTTPHandler(http.server.BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: Any) -> None:
            pass

        def do_GET(self) -> None:
            # Look the name up among the generated files, so the requested path never reaches the file system
            files = {f"/{name}": os.path.join(audio_dir, name) for name in os.listdir(audio_dir)}
            fpath = files.get(self.path.split("?", 1)[0])
            if fpath is None:
                self.send_response(404)
                self.end_headers()
                return
            with open(fpath, "rb") as f:
                data = f.read()
            self.send_response(200)
            self.send_header("Content-Type", "audio/wav")
            self.send_header("Content-Length", str(len(data)))
            self.send_header("Connection", "close")
            self.end_headers()
            try:
                self.wfile.write(data)
            except BrokenPipeError:
                pass

    return _AudioHTTPHandler


def _parse_kv(payload: str) -> Dict[str, str]:
    out: Dict[str, str] = {}
    for item in payload.split(","):
        if "=" in item:
            k, v = item.split("=", 1)
            out[k.strip()] = v.strip()
    return out


@dataclass
class _AudioCapture:
    cfg: Dict[str, int] = field(default_factory=dict)
    align_events: List[Dict[str, int]] = field(default_factory=list)
    desc_events: List[Dict[str, int]] = field(default_factory=list)
    end_events: List[Dict[str, int]] = field(default_factory=list)
    pcm_chunks: List[Tuple[int, bytes]] = field(default_factory=list)


class _AudioQemuHarness(QemuHarness):
    """QemuHarness subclass capturing structured @@AUDIO*@@ telemetry without truncation."""

    def __init__(self, *args: Any, **kwargs: Any):
        self._line_buf = ""
        self._telemetry_lock = threading.Lock()
        self.latest_cfg: Dict[str, int] = {}
        self.events: List[Tuple[str, Dict[str, Any]]] = []
        self.total_descs_seen = 0
        self.total_ends_seen = 0
        super().__init__(*args, **kwargs)

    def _process_complete_line(self, line: str) -> None:
        m = re.search(r"@@(AUDIOCFG|AUDIOALIGN|AUDIODESC|AUDIOPCM|AUDIOEND):([^@]+)@@", line.strip())
        if not m:
            return
        kind, kv = m.group(1), _parse_kv(m.group(2))
        with self._telemetry_lock:
            if kind == "AUDIOCFG":
                cfg = {k: int(v) for k, v in kv.items()}
                self.latest_cfg = cfg
                self.events.append((kind, cfg))
            elif kind == "AUDIOPCM":
                try:
                    pcm = bytes.fromhex(kv.get("hex", ""))
                except ValueError:
                    pcm = b""
                self.events.append((kind, {"idx": int(kv.get("idx", "0")), "pcm": pcm}))
            else:
                parsed = {k: int(v) for k, v in kv.items()}
                if kind == "AUDIODESC":
                    self.total_descs_seen += 1
                elif kind == "AUDIOEND":
                    self.total_ends_seen += 1
                self.events.append((kind, parsed))

    def _log_reader_loop(self):
        self.log_sock.settimeout(0.5)
        while self._reader_running:
            try:
                chunk = self.log_sock.recv(4096)
                if not chunk:
                    break
                text = chunk.decode("utf-8", errors="ignore")
                self._line_buf += text
                while "\n" in self._line_buf:
                    line, self._line_buf = self._line_buf.split("\n", 1)
                    self._process_complete_line(line)
                with self._log_lock:
                    self._log_buffer += text
                    if len(self._log_buffer) > 262144:
                        drop = len(self._log_buffer) - 131072
                        self._log_buffer = self._log_buffer[drop:]
                        self._last_drain_idx = max(0, self._last_drain_idx - drop)
            except OSError as e:
                if "timed out" in str(e).lower():
                    continue
                break

    def snapshot_cursor(self) -> Tuple[int, int, int]:
        with self._telemetry_lock:
            return len(self.events), self.total_descs_seen, self.total_ends_seen

    def wait_for_end(self, cursor: Tuple[int, int, int], timeout: float = 5.0) -> bool:
        _, _, prev_ends = cursor
        deadline = time.time() + timeout
        while time.time() < deadline:
            if self.snapshot_cursor()[2] > prev_ends:
                return True
            time.sleep(0.05)
        return False

    def collect_since(self, cursor: Tuple[int, int, int]) -> _AudioCapture:
        cap = _AudioCapture()
        with self._telemetry_lock:
            cap.cfg = dict(self.latest_cfg)
            for kind, data in self.events[cursor[0]:]:
                if kind == "AUDIOCFG":
                    cap.cfg = dict(data)
                elif kind == "AUDIOALIGN":
                    cap.align_events.append(data)
                elif kind == "AUDIODESC":
                    cap.desc_events.append(data)
                elif kind == "AUDIOEND":
                    cap.end_events.append(data)
                elif kind == "AUDIOPCM":
                    cap.pcm_chunks.append((data["idx"], data["pcm"]))
        return cap


def _reconstruct_pcm_with_gaps(pcm_chunks: List[Tuple[int, bytes]]) -> bytes:
    """Reassemble PCM descriptors by index, filling interior silent descriptor gaps with zeros."""
    ordered = sorted(pcm_chunks, key=lambda x: x[0])
    if not ordered:
        return b""
    out = bytearray()
    prev_idx = ordered[0][0]
    for idx, chunk in ordered:
        if idx > prev_idx + 1:
            out.extend(b"\x00" * ((idx - prev_idx - 1) * len(chunk)))
        out.extend(chunk)
        prev_idx = idx
    return bytes(out)


def _longest_contiguous_pcm(pcm_chunks: List[Tuple[int, bytes]]) -> Tuple[bytes, int]:
    """Return (longest_contiguous_bytes, total_gap_descriptors) without stitching across gaps."""
    ordered = sorted(pcm_chunks, key=lambda x: x[0])
    if not ordered:
        return b"", 0
    total_gap_descs = 0
    best_run = bytearray()
    cur_run = bytearray(ordered[0][1])
    prev_idx = ordered[0][0]
    for idx, chunk in ordered[1:]:
        if idx > prev_idx + 1:
            total_gap_descs += idx - prev_idx - 1
            if len(cur_run) > len(best_run):
                best_run = cur_run
            cur_run = bytearray(chunk)
        else:
            cur_run.extend(chunk)
        prev_idx = idx
    if len(cur_run) > len(best_run):
        best_run = cur_run
    return bytes(best_run), total_gap_descs


def _trim_silence(samples: List[int]) -> List[int]:
    nz_indices = [i for i, v in enumerate(samples) if v != 0]
    return samples[nz_indices[0]:nz_indices[-1] + 1] if nz_indices else []


def _longest_nonsilent_run(samples: List[int], zero_run_threshold: int = 16) -> Tuple[List[int], int]:
    """Split on interior runs of >= zero_run_threshold zeros and return (longest_segment, interior_zero_samples)."""
    trimmed = _trim_silence(samples)
    if not trimmed:
        return [], 0
    best_seg: List[int] = []
    cur_seg: List[int] = []
    interior_zero_samples = 0
    i = 0
    n = len(trimmed)
    while i < n:
        if trimmed[i] == 0:
            j = i
            while j < n and trimmed[j] == 0:
                j += 1
            if j - i >= zero_run_threshold:
                interior_zero_samples += j - i
                if len(cur_seg) > len(best_seg):
                    best_seg = cur_seg
                cur_seg = []
            else:
                cur_seg.extend(trimmed[i:j])
            i = j
        else:
            cur_seg.append(trimmed[i])
            i += 1
    if len(cur_seg) > len(best_seg):
        best_seg = cur_seg
    return best_seg, interior_zero_samples


def _fit_sine_snr(samples: List[int], sample_rate: int, freq: float = TEST_TONE_HZ) -> float:
    if len(samples) < 32:
        return -99.0
    w = 2.0 * math.pi * freq / sample_rate
    sum_cc = sum_ss = sum_cs = sum_yc = sum_ys = 0.0
    for i, y in enumerate(samples):
        c, s = math.cos(w * i), math.sin(w * i)
        sum_cc += c * c
        sum_ss += s * s
        sum_cs += c * s
        sum_yc += y * c
        sum_ys += y * s
    det = sum_cc * sum_ss - sum_cs * sum_cs
    if abs(det) < 1e-9:
        return -99.0
    a = (sum_ss * sum_yc - sum_cs * sum_ys) / det
    b = (sum_cc * sum_ys - sum_cs * sum_yc) / det
    sig_pow = err_pow = 0.0
    for i, y in enumerate(samples):
        est = a * math.cos(w * i) + b * math.sin(w * i)
        sig_pow += est * est
        err_pow += (y - est) ** 2
    if sig_pow < 1.0:
        return -99.0
    return 99.0 if err_pow < 1e-6 else 10.0 * math.log10(sig_pow / err_pow)


def _find_dominant_freq(samples: List[int], sample_rate: int) -> float:
    n = min(len(samples), 1024)
    if n < 64:
        return 0.0

    def mag_at(freq: float) -> float:
        w = 2.0 * math.pi * freq / sample_rate
        return math.hypot(
            sum(samples[i] * math.cos(w * i) for i in range(n)),
            -sum(samples[i] * math.sin(w * i) for i in range(n)),
        )

    best_f = max((float(f) for f in range(250, 4050, 50)), key=mag_at)
    return max((float(f) for f in range(int(max(100, best_f - 50)), int(best_f + 55), 5)), key=mag_at)


def _assert_audio_alignment_clean(cap: _AudioCapture, label: str,
                                  max_reversals: Optional[int] = 0) -> List[int]:
    """Assert 16-bit mono 4-byte-aligned I2S output with zero alignment faults."""
    assert cap.cfg.get("mode") == 1, f"Expected mono I2S mode=1 (ESPHome 2026.11.0+ fix), got cfg={cap.cfg}"
    assert cap.cfg.get("bits") == 16, f"Expected 16-bit I2S output for {label}, got cfg={cap.cfg}"
    assert cap.cfg.get("rate") == 16000, f"Expected 16 kHz I2S output for {label}, got cfg={cap.cfg}"
    assert not cap.align_events, f"Unexpected I2S alignment faults for {label}: {cap.align_events[:5]}"

    raw_bytes = _reconstruct_pcm_with_gaps(cap.pcm_chunks)
    n_samples = len(raw_bytes) // 2
    assert n_samples > 0, f"No PCM samples captured for {label}"

    samples = list(struct.unpack(f"<{n_samples}h", raw_bytes[:n_samples * 2]))
    assert all(d.get("odd_w", 0) == 0 and d.get("unaligned_w", 0) == 0 for d in cap.desc_events), (
        f"Descriptor alignment fault for {label}"
    )
    if max_reversals is not None:
        total_reversals = sum(d.get("rev", 0) for d in cap.desc_events)
        assert total_reversals <= max_reversals, (
            f"Sample pair reversals detected for {label}: {total_reversals} > {max_reversals}"
        )
    return samples


def _play_and_assert_clean(harness: _AudioQemuHarness, mp_key: int, url: str,
                           announcement: bool, volume: float = 1.0,
                           min_snr_db: float = 45.0,
                           expected_duration_s: float = 1.0,
                           max_interior_silent_descs: int = 3) -> None:
    async def _send_cmd(**kwargs: Any) -> None:
        harness.api_client.media_player_command(mp_key, **kwargs)

    asyncio.run_coroutine_threadsafe(_send_cmd(volume=volume), harness._api_loop).result(timeout=10.0)
    time.sleep(0.5)  # Gap >= 150 ms so the mock starts a fresh capture epoch.

    cursor = harness.snapshot_cursor()
    asyncio.run_coroutine_threadsafe(
        _send_cmd(media_url=url, announcement=announcement), harness._api_loop
    ).result(timeout=10.0)

    t0 = time.time()
    last_desc = cursor[1]
    last_activity = t0
    saw_audio = False
    while time.time() - t0 < 15.0:
        cur_desc = harness.snapshot_cursor()[1]
        if cur_desc > last_desc:
            last_desc = cur_desc
            last_activity = time.time()
            saw_audio = True
        elif saw_audio and (time.time() - last_activity) >= 1.5:
            break
        time.sleep(0.1)

    asyncio.run_coroutine_threadsafe(
        _send_cmd(command=MediaPlayerCommand.STOP, announcement=announcement), harness._api_loop
    ).result(timeout=10.0)
    time.sleep(0.4)

    cap = harness.collect_since(cursor)
    samples = _assert_audio_alignment_clean(cap, url, max_reversals=0)
    assert len(samples) >= 320, f"Too few PCM samples captured for {url}: {len(samples)}"

    sr = cap.cfg.get("rate", 16000)
    frames_per_desc = cap.cfg.get("frames", 160)
    assert cap.end_events, f"Expected AUDIOEND event for {url}, got none (descs={len(cap.desc_events)})"
    first_desc = min(e["first"] for e in cap.end_events)
    last_desc = max(e["last"] for e in cap.end_events)
    total_active_descs = sum(e.get("active", 0) for e in cap.end_events)
    interior_silent_descs = (last_desc - first_desc + 1) - total_active_descs
    assert interior_silent_descs <= max_interior_silent_descs, (
        f"Excessive interior silence dropouts for {url}: {interior_silent_descs} silent descriptors"
    )
    played_frames = total_active_descs * frames_per_desc
    expected_frames = int(sr * expected_duration_s)
    assert played_frames >= int(expected_frames * 0.65), (
        f"Clip truncated for {url}: played_frames={played_frames} < 65% of expected={expected_frames}"
    )

    # Check dropouts explicitly above and fit the sine on the longest unstitched non-silent run
    # so a single 10 ms QEMU scheduling underrun cannot flake CI.
    contig_bytes, pcm_gap_descs = _longest_contiguous_pcm(cap.pcm_chunks)
    assert pcm_gap_descs <= max_interior_silent_descs, (
        f"Excessive PCM capture gaps for {url}: {pcm_gap_descs} silent descriptors"
    )
    n_contig_samples = len(contig_bytes) // 2
    contig_samples = list(struct.unpack(f"<{n_contig_samples}h", contig_bytes[:n_contig_samples * 2]))
    steady_run, interior_zero_samples = _longest_nonsilent_run(contig_samples)
    assert interior_zero_samples <= max_interior_silent_descs * frames_per_desc, (
        f"Excessive interior silence padding for {url}: {interior_zero_samples} zero samples"
    )
    assert len(steady_run) >= 1600, f"Longest contiguous audio run too short for {url}: {len(steady_run)} samples"

    nz_indices = [i for i, v in enumerate(steady_run) if abs(v) > 50]
    # Skip the initial ~32 ms resampler filter ramp before fitting a constant-amplitude sine.
    lead_skip = 512 if len(nz_indices) > 800 else 32
    core = steady_run[nz_indices[0] + lead_skip:nz_indices[-1] - 32] if len(nz_indices) > 200 else steady_run
    dom_freq = _find_dominant_freq(core, sr)
    snr_db = _fit_sine_snr(core, sr, TEST_TONE_HZ)
    assert abs(dom_freq - TEST_TONE_HZ) <= 20.0, f"Unexpected dominant freq for {url}: {dom_freq} Hz"
    assert snr_db >= min_snr_db, f"Corrupted audio for {url}: SNR={snr_db:.1f} dB < {min_snr_db:.1f} dB"


@pytest.fixture(scope="module")
def audio_env(tmp_path_factory):
    """Module-scoped QEMU audio test environment with a local HTTP WAV server."""
    audio_dir = str(tmp_path_factory.mktemp("audio_media"))
    _write_sine_wav(os.path.join(audio_dir, "sine_48k_mono.wav"), 48000, duration_s=1.0)

    flash_bin = build_and_pad_firmware(AUDIO_TEST_CONFIG, AUDIO_FLASH_NAME)
    efuse_bin = ensure_efuse_bin()
    qemu_bin = find_qemu_binary()

    server = _ThreadedHTTPServer(("127.0.0.1", 0), _make_audio_http_handler(audio_dir))
    try:
        port = server.server_address[1]
        threading.Thread(target=server.serve_forever, daemon=True).start()
        harness = _AudioQemuHarness(
            log_port=AUDIO_LOG_PORT,
            touch_port=AUDIO_TOUCH_PORT,
            api_port=AUDIO_API_PORT,
            qemu_bin=qemu_bin,
            flash_bin=flash_bin,
            efuse_bin=efuse_bin,
            auto_start_qemu=True,
        )
        try:
            async def _discover():
                entities, services = await harness.api_client.list_entities_services()
                mp_key = next((e.key for e in entities if e.object_id == "media_player" or "Media Player" in e.name), None)
                if mp_key is None:
                    raise RuntimeError("mp_media_player entity not found")
                rtttl_svc = next((s for s in services if s.name == "rtttl_play"), None)
                if rtttl_svc is None:
                    raise RuntimeError("rtttl_play service not found")
                return mp_key, rtttl_svc

            mp_key, rtttl_svc = asyncio.run_coroutine_threadsafe(_discover(), harness._api_loop).result(timeout=10.0)
            time.sleep(2.5)  # Allow sync_initial_volume to settle.
            yield harness, mp_key, rtttl_svc, f"http://10.0.2.2:{port}"
        finally:
            harness.close()
    finally:
        server.shutdown()
        server.server_close()


def test_tc_au01_touch_click_before_and_after_media(audio_env):
    """TC-AU01: Touch clicks enabled before media and triggered after announcements keep exact mono framing."""
    harness, mp_key, _, base_url = audio_env

    async def _set_full_vol() -> None:
        harness.api_client.media_player_command(mp_key, volume=1.0)

    asyncio.run_coroutine_threadsafe(_set_full_vol(), harness._api_loop).result(timeout=10.0)
    time.sleep(0.2)
    harness.set_select("Touch - Speaker feedback", "On press")
    time.sleep(0.5)

    try:
        cursor_before = harness.snapshot_cursor()
        harness.tap(gang=1)
        assert harness.wait_for_end(cursor_before, timeout=3.0), "Timed out waiting for pre-media click AUDIOEND"
        cap_before = harness.collect_since(cursor_before)
        samples_before = _assert_audio_alignment_clean(cap_before, "click_before_media", max_reversals=None)
        assert _trim_silence(samples_before) == EXPECTED_SHORT_CLICK, (
            "Pre-media touch click samples did not match short_click_sound_data"
        )

        _play_and_assert_clean(harness, mp_key, f"{base_url}/sine_48k_mono.wav", announcement=True, volume=1.0)

        time.sleep(0.5)
        cursor_after = harness.snapshot_cursor()
        harness.tap(gang=1)
        assert harness.wait_for_end(cursor_after, timeout=3.0), "Timed out waiting for post-media click AUDIOEND"
        cap_after = harness.collect_since(cursor_after)
        samples_after = _assert_audio_alignment_clean(cap_after, "click_after_media", max_reversals=None)
        assert _trim_silence(samples_after) == EXPECTED_SHORT_CLICK, (
            "Post-media touch click samples did not match short_click_sound_data"
        )
    finally:
        harness.set_select("Touch - Speaker feedback", "Disabled")
        time.sleep(0.5)


def test_tc_au02_rtttl_and_media_clean_playback(audio_env):
    """TC-AU02: RTTTL plays cleanly while speaker_embedded stays active, followed by clean media playback."""
    harness, mp_key, rtttl_svc, base_url = audio_env

    time.sleep(0.5)
    cursor = harness.snapshot_cursor()
    asyncio.run_coroutine_threadsafe(
        harness.api_client.execute_service(rtttl_svc, {"tone": "beep:d=8,o=5,b=120:a"}),
        harness._api_loop,
    ).result(timeout=10.0)

    assert harness.wait_for_end(cursor, timeout=5.0), "Timed out waiting for RTTTL AUDIOEND"
    cap = harness.collect_since(cursor)
    # RTTTL note edges step abruptly to 0 and can trigger 1-2 boundary reversals during volume ramping.
    samples = _assert_audio_alignment_clean(cap, "rtttl_play", max_reversals=4)
    sr = cap.cfg.get("rate", 16000)
    played_frames = sum(e.get("active", 0) for e in cap.end_events) * cap.cfg.get("frames", 160)
    assert played_frames >= 3000, f"RTTTL playback too short: played_frames={played_frames}"

    nz_run, _ = _longest_nonsilent_run(samples)
    # Skip the initial ~32 ms while speaker volume ramps from 1.0 to RTTTL gain (0.6).
    core = nz_run[512:-32] if len(nz_run) > 800 else nz_run[32:-32]
    dom_freq = _find_dominant_freq(core, sr)
    snr_db = _fit_sine_snr(core, sr, 880.0)
    assert abs(dom_freq - 880.0) <= 25.0, f"Unexpected RTTTL dominant freq for A5: {dom_freq} Hz"
    assert snr_db >= 35.0, f"Corrupted RTTTL tone for A5: SNR={snr_db:.1f} dB < 35.0 dB"

    _play_and_assert_clean(harness, mp_key, f"{base_url}/sine_48k_mono.wav", announcement=False, volume=1.0)


def test_tc_au03_mixer_bypass_and_version_validation(monkeypatch, caplog):
    """TC-AU03: FINAL_VALIDATE_SCHEMA warns on ESPHome < 2026.11.0 and rejects direct speaker_embedded bypasses."""
    mod = _load_tx_component_module()

    class _FakeFullConfig:
        def __init__(self, data: Dict[str, Any]):
            self._data = data

        def get(self) -> Dict[str, Any]:
            return self._data

    def _spk_decl():
        return ID("speaker_embedded", is_declaration=True)

    def _spk_ref():
        return ID("speaker_embedded", is_declaration=False)

    def _valid_mixer_config() -> Dict[str, Any]:
        return {
            "speaker": [
                {"id": _spk_decl(), "platform": "i2s_audio"},
                {
                    "id": ID("mixer_speaker_embedded", is_declaration=True),
                    "platform": "mixer",
                    "output_speaker": _spk_ref(),
                    "source_speakers": [{"id": ID("click_speaker_embedded", is_declaration=True), "output_speaker": _spk_ref()}],
                },
                {
                    "id": ID("announcement_spk_resampling_input", is_declaration=True),
                    "platform": "resampler",
                    "output_speaker": ID("announcement_speaker_embedded", is_declaration=False),
                },
            ],
            "rtttl": [{"id": ID("rtttl_speaker", is_declaration=True), "speaker": ID("rtttl_speaker_embedded", is_declaration=False)}],
            "media_player": [
                {
                    "id": ID("mp_media_player", is_declaration=True),
                    "media_pipeline": {"speaker": ID("media_spk_resampling_input", is_declaration=False)},
                    "announcement_pipeline": {"speaker": ID("announcement_spk_resampling_input", is_declaration=False)},
                }
            ],
            "script": [
                {
                    "id": ID("speaker_play_click_audio", is_declaration=True),
                    "then": [{"speaker.play": {"id": ID("click_speaker_embedded", is_declaration=False), "data": [1, 2]}}],
                },
                {
                    "id": ID("user_volume_control", is_declaration=True),
                    "then": [{"speaker.volume_set": {"id": _spk_ref(), "volume": 0.5}}],
                },
            ],
        }

    monkeypatch.setattr(mod, "ESPHOME_VERSION", "2026.11.3")
    monkeypatch.setattr(fv, "full_config", _FakeFullConfig(_valid_mixer_config()))
    with caplog.at_level(logging.WARNING):
        mod._validate_audio_mixer_routing({})
    assert not [r for r in caplog.records if "2026.11.0" in r.message]

    caplog.clear()
    monkeypatch.setattr(mod, "ESPHOME_VERSION", "2026.9.0")
    with caplog.at_level(logging.WARNING):
        mod._validate_audio_mixer_routing({})
    assert any("2026.11.0" in r.message for r in caplog.records)

    monkeypatch.setattr(mod, "ESPHOME_VERSION", "2026.11.3")
    for mutate, match in [
        (lambda c: c["rtttl"][0].__setitem__("speaker", _spk_ref()), "rtttl"),
        (
            lambda c: c["script"].append(
                {"id": ID("user_beep", is_declaration=True), "then": [{"speaker.play": {"id": _spk_ref(), "data": [0, 0]}}]}
            ),
            r"Direct reference\(s\) to 'speaker_embedded'",
        ),
        (lambda c: c["media_player"][0]["media_pipeline"].__setitem__("speaker", _spk_ref()), "media_pipeline"),
        (lambda c: c["speaker"][2].__setitem__("output_speaker", _spk_ref()), "resampler|speaker\\[2\\]"),
        (lambda c: c.__setitem__("voice_assistant", {"speaker": _spk_ref()}), "voice_assistant"),
        (
            lambda c: c["script"].append(
                {
                    "id": ID("user_check_playing", is_declaration=True),
                    "then": [{"if": {"condition": {"speaker.is_playing": _spk_ref()}, "then": []}}],
                }
            ),
            "speaker.is_playing",
        ),
    ]:
        bad = _valid_mixer_config()
        mutate(bad)
        monkeypatch.setattr(fv, "full_config", _FakeFullConfig(bad))
        with pytest.raises(cv.Invalid, match=match):
            mod._validate_audio_mixer_routing({})

    caplog.clear()
    monkeypatch.setattr(mod, "ESPHOME_VERSION", "2026.9.0")
    standalone = {
        "speaker": [{"id": _spk_decl(), "platform": "i2s_audio"}],
        "rtttl": [{"id": ID("rtttl_speaker", is_declaration=True), "speaker": _spk_ref()}],
        "script": [{"id": ID("speaker_play_click_audio", is_declaration=True), "then": [{"speaker.play": {"id": _spk_ref()}}]}],
    }
    monkeypatch.setattr(fv, "full_config", _FakeFullConfig(standalone))
    with caplog.at_level(logging.WARNING):
        mod._validate_audio_mixer_routing({})
    assert not caplog.records


def test_tc_au04_esphome_config_rejects_direct_speaker_embedded(tmp_path):
    """TC-AU04: Real `esphome config` rejects YAMLs that bypass mixer_speaker_embedded."""
    esphome_exe = find_esphome_binary()
    abs_components = os.path.join(REPO_DIR, "components").replace("\\", "/")
    abs_esphome = os.path.join(REPO_DIR, "ESPHome").replace("\\", "/")
    base_yaml = (
        "---\n"
        "esphome:\n  name: tx-mixer-guard-test\n  friendly_name: TX Mixer Guard Test\n"
        "esp32:\n  board: esp32dev\n  framework:\n    type: esp-idf\n"
        "substitutions:\n  name: tx-mixer-guard-test\n  friendly_name: TX Mixer Guard Test\n"
        "  device_format: EU\n  gang_count: 3\n  touch_uart_rx_pin: GPIO3\n  touch_uart_tx_pin: GPIO1\n"
        f"external_components:\n  - source:\n      type: local\n      path: {abs_components}\n"
        "    components:\n      - tx_ultimate_easy\n"
        "wifi: !remove\nethernet:\n  type: OPENETH\npackages:\n"
        f"  core: !include {abs_esphome}/TX-Ultimate-Easy-ESPHome_core.yaml\n"
        f"  media_player: !include {abs_esphome}/TX-Ultimate-Easy-ESPHome_media_player.yaml\n"
    )

    def _run_config(name: str, extra: str) -> subprocess.CompletedProcess:
        cfg_path = tmp_path / name
        cfg_path.write_text(base_yaml + extra, encoding="utf-8")
        # nosemgrep: python.lang.security.audit.dangerous-subprocess-use-audit
        return subprocess.run(
            [esphome_exe, "config", str(cfg_path)],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            shell=False,
            encoding="utf-8",
            errors="replace",
            timeout=60,
        )

    ok_res = _run_config(
        "valid_mixer_route.yaml",
        "script:\n  - id: user_valid_click\n    then:\n      - speaker.play:\n          id: click_speaker_embedded\n          data: [0x00, 0x00]\n",
    )
    assert ok_res.returncode == 0, f"Positive control YAML failed unexpectedly:\n{ok_res.stdout}"

    bad_play_res = _run_config(
        "bad_direct_play.yaml",
        "script:\n  - id: user_bad_direct_play\n    then:\n      - speaker.play:\n          id: speaker_embedded\n          data: [0x00, 0x00]\n",
    )
    assert bad_play_res.returncode != 0, "Expected esphome config to fail for direct speaker.play on speaker_embedded"
    assert "Direct reference(s) to 'speaker_embedded'" in bad_play_res.stdout, bad_play_res.stdout
    assert "speaker.play" in bad_play_res.stdout, bad_play_res.stdout

    bad_rtttl_res = _run_config(
        "bad_direct_rtttl.yaml",
        "rtttl:\n  - id: !extend rtttl_speaker\n    speaker: speaker_embedded\n",
    )
    assert bad_rtttl_res.returncode != 0, "Expected esphome config to fail for direct rtttl on speaker_embedded"
    assert "rtttl" in bad_rtttl_res.stdout, bad_rtttl_res.stdout
    assert "speaker_embedded" in bad_rtttl_res.stdout, bad_rtttl_res.stdout
