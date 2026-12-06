"""Live Windows PC audio streamer for the Cierra XIAO ESP32-S3 UDP receiver."""

import argparse
import math
import socket
import sys
import threading
import time
import wave

import numpy as np
import pyaudiowpatch as pyaudio

TARGET_RATE = 24000
TARGET_CHANNELS = 2
CHUNK_BYTES = 960  # 240 stereo 16-bit frames = 10 ms per UDP packet
DISCOVER_REQ = b"CIERRA_DISCOVER"
DISCOVER_ACK = b"CIERRA_S3_AUDIO"


def get_broadcast_targets() -> list[str]:
    """Return local subnet /24 broadcast (if detectable) plus global broadcast."""
    targets = []
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
            s.connect(("8.8.8.8", 80))
            local_ip = s.getsockname()[0]
        parts = local_ip.split(".")
        if len(parts) == 4:
            targets.append(f"{parts[0]}.{parts[1]}.{parts[2]}.255")
    except OSError:
        pass
    if "255.255.255.255" not in targets:
        targets.append("255.255.255.255")
    return targets


def discover_esp32(port: int = 4444, timeout: float = 3.0) -> str | None:
    """Broadcast CIERRA_DISCOVER on UDP and return the ESP32-S3 IP if found."""
    targets = get_broadcast_targets()
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
        sock.settimeout(0.25)

        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            for bcast in targets:
                try:
                    sock.sendto(DISCOVER_REQ, (bcast, port))
                except OSError:
                    pass

            try:
                data, addr = sock.recvfrom(64)
                if data == DISCOVER_ACK:
                    return addr[0]
            except socket.timeout:
                continue
            except OSError:
                break
    return None


def to_stereo_f32(samples_f32: np.ndarray, src_channels: int) -> np.ndarray:
    """Reshape interleaved float32 samples into (N, 2) stereo float32."""
    frames = samples_f32.reshape(-1, src_channels)
    if src_channels == 1:
        return np.repeat(frames, 2, axis=1)
    return frames[:, :2]


class ResamplerState:
    """Stateful resampler to avoid odd-frame drops during 48 kHz -> 24 kHz decimation."""

    def __init__(self, src_rate: int, src_channels: int) -> None:
        self.src_rate = src_rate
        self.src_channels = src_channels
        self.carry: np.ndarray | None = None

    def process(self, data_f32: np.ndarray, gain: float) -> tuple[bytes, float, float]:
        """Convert float32 interleaved samples to 24 kHz stereo int16 PCM bytes and L/R peaks."""
        if data_f32.size == 0:
            return b"", 0.0, 0.0

        stereo = to_stereo_f32(data_f32, self.src_channels)
        if self.src_rate == 48000:
            if self.carry is not None:
                stereo = np.vstack((self.carry, stereo))
                self.carry = None
            if len(stereo) & 1:
                self.carry = stereo[-1:, :].copy()
                stereo = stereo[:-1]
            if len(stereo) == 0:
                return b"", 0.0, 0.0
            out = 0.5 * (stereo[0::2] + stereo[1::2])
        elif self.src_rate == TARGET_RATE:
            out = stereo
        else:
            src_len = len(stereo)
            dst_len = max(1, int(round(src_len * TARGET_RATE / self.src_rate)))
            x_old = np.linspace(0.0, 1.0, num=src_len, endpoint=False)
            x_new = np.linspace(0.0, 1.0, num=dst_len, endpoint=False)
            ch0 = np.interp(x_new, x_old, stereo[:, 0])
            ch1 = np.interp(x_new, x_old, stereo[:, 1])
            out = np.column_stack((ch0, ch1))

        scaled = np.clip(out * gain, -1.0, 1.0)
        peak_l = float(np.max(np.abs(scaled[:, 0]))) if len(scaled) else 0.0
        peak_r = float(np.max(np.abs(scaled[:, 1]))) if len(scaled) else 0.0
        pcm_i16 = (scaled * 32767.0).astype("<i2")
        return pcm_i16.tobytes(), peak_l, peak_r


def send_pcm_chunks(
    sock: socket.socket, addr: tuple[str, int], pcm_bytes: bytes, chunk_bytes: int = CHUNK_BYTES
) -> int:
    """Send 4-byte-aligned PCM bytes in UDP packets up to chunk_bytes; return packet count."""
    usable = len(pcm_bytes) & ~3
    sent = 0
    for offset in range(0, usable, chunk_bytes):
        sock.sendto(pcm_bytes[offset : offset + chunk_bytes], addr)
        sent += 1
    return sent


def format_vu(peak: float, width: int = 10) -> str:
    """Format a compact ASCII/Unicode VU bar for a 0.0..1.0 peak level."""
    filled = min(width, max(0, int(round(peak * width))))
    return "#" * filled + "-" * (width - filled)


def list_loopback_devices() -> None:
    """Print all available Windows WASAPI loopback devices."""
    p = pyaudio.PyAudio()
    try:
        try:
            default_lb = p.get_default_wasapi_loopback()
            default_idx = default_lb["index"]
        except Exception:
            default_idx = -1

        print("Dispozitive WASAPI Loopback disponibile:")
        found = False
        for dev in p.get_loopback_device_info_generator():
            found = True
            mark = " [DEFAULT]" if dev["index"] == default_idx else ""
            print(
                f"  [{dev['index']}] {dev['name']} "
                f"(canale={dev['maxInputChannels']}, rate={int(dev['defaultSampleRate'])} Hz){mark}"
            )
        if not found:
            print("  (Nu s-au găsit dispozitive WASAPI loopback.)")
    finally:
        p.terminate()


def resolve_target_ip(args: argparse.Namespace) -> str:
    """Return user-specified IP or auto-discover the ESP32-S3 on the local network."""
    if args.ip:
        return args.ip
    print(f"Caut ESP32-S3 pe Wi-Fi (UDP port {args.port})...", flush=True)
    ip = discover_esp32(port=args.port, timeout=3.5)
    if not ip:
        print(
            "Nu am găsit ESP32-S3 automat. Verifică Wi-Fi-ul (aceeași rețea cu PC-ul) "
            "sau specifică manual: python tools/pc_audio_streamer.py --ip <IP_ESP32>",
            file=sys.stderr,
        )
        sys.exit(1)
    print(f"Găsit Cierra ESP32-S3 la {ip}:{args.port}")
    return ip


def run_test_melody(ip: str, port: int, gain: float) -> None:
    """Stream a repeating stereo test melody (L 440 Hz -> R 554 Hz -> Both chord) via UDP."""
    addr = (ip, port)
    chunk_frames = CHUNK_BYTES // 4
    dt = chunk_frames / TARGET_RATE
    sequence = [
        ("Stânga 440 Hz", [(440.0, 1.0, 0.0)], 0.55),
        ("Pauză", [], 0.12),
        ("Dreapta 554 Hz", [(554.37, 0.0, 1.0)], 0.55),
        ("Pauză", [], 0.12),
        ("Stereo Acord Do major", [(261.63, 0.45, 0.45), (329.63, 0.45, 0.45), (392.00, 0.45, 0.45)], 0.85),
        ("Pauză", [], 0.35),
    ]

    print(f"Redau melodie de test stereo spre {ip}:{port} (Ctrl+C pentru oprire)...")
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
        next_tick = time.perf_counter()
        try:
            while True:
                for label, voices, dur in sequence:
                    total_frames = int(TARGET_RATE * dur)
                    t_idx = np.arange(total_frames, dtype=np.float64)
                    stereo = np.zeros((total_frames, 2), dtype=np.float32)
                    for freq, gl, gr in voices:
                        wave_f = np.sin(2.0 * math.pi * freq * t_idx / TARGET_RATE).astype(np.float32)
                        stereo[:, 0] += wave_f * gl
                        stereo[:, 1] += wave_f * gr

                    # Smooth 10 ms fade-in / fade-out envelope to prevent clicks
                    fade = min(240, total_frames // 4)
                    if fade > 0 and voices:
                        env = np.ones(total_frames, dtype=np.float32)
                        ramp = np.linspace(0.0, 1.0, fade, dtype=np.float32)
                        env[:fade] = ramp
                        env[-fade:] = ramp[::-1]
                        stereo *= env[:, None]

                    pcm_all = (np.clip(stereo * gain, -1.0, 1.0) * 32767.0).astype("<i2").tobytes()
                    print(f"\r[TEST UDP] {label:<24} -> {ip}:{port}", end="", flush=True)

                    for off in range(0, len(pcm_all), CHUNK_BYTES):
                        sock.sendto(pcm_all[off : off + CHUNK_BYTES], addr)
                        next_tick += dt
                        sleep_s = next_tick - time.perf_counter()
                        if sleep_s > 0:
                            time.sleep(sleep_s)
                        elif sleep_s < -0.1:
                            next_tick = time.perf_counter()
        except KeyboardInterrupt:
            print("\nOprit.")


def run_wav_stream(ip: str, port: int, wav_path: str, gain: float) -> None:
    """Stream a local PCM WAV file in real-time over UDP."""
    with wave.open(wav_path, "rb") as wf:
        channels = wf.getnchannels()
        sampwidth = wf.getsampwidth()
        framerate = wf.getframerate()
        nframes = wf.getnframes()
        raw = wf.readframes(nframes)

    if sampwidth == 1:
        f32 = (np.frombuffer(raw, dtype=np.uint8).astype(np.float32) - 128.0) / 128.0
    elif sampwidth == 2:
        f32 = np.frombuffer(raw, dtype="<i2").astype(np.float32) / 32768.0
    elif sampwidth == 4:
        f32 = np.frombuffer(raw, dtype="<i4").astype(np.float32) / 2147483648.0
    else:
        raise ValueError(f"Format WAV nesuportat (sampwidth={sampwidth} bytes).")

    resampler = ResamplerState(framerate, channels)
    pcm_bytes, _, _ = resampler.process(f32, gain)

    addr = (ip, port)
    chunk_frames = CHUNK_BYTES // 4
    dt = chunk_frames / TARGET_RATE
    print(f"Redau {wav_path} ({framerate} Hz, {channels} ch -> 24000 Hz stereo) spre {ip}:{port}...")

    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
        next_tick = time.perf_counter()
        try:
            for off in range(0, len(pcm_bytes) & ~3, CHUNK_BYTES):
                sock.sendto(pcm_bytes[off : off + CHUNK_BYTES], addr)
                next_tick += dt
                sleep_s = next_tick - time.perf_counter()
                if sleep_s > 0:
                    time.sleep(sleep_s)
        except KeyboardInterrupt:
            print("\nOprit.")
            return
    print("\nRedare WAV finalizată.")


def run_live_loopback(ip: str, port: int, gain: float, device_index: int | None) -> None:
    """Capture live Windows system audio via WASAPI loopback and stream over UDP."""
    p = pyaudio.PyAudio()
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    addr = (ip, port)
    lock = threading.Lock()
    stats = {"pkts": 0, "last_cb": 0.0, "peak_l": 0.0, "peak_r": 0.0}

    try:
        dev = (
            p.get_device_info_by_index(device_index)
            if device_index is not None
            else p.get_default_wasapi_loopback()
        )
        src_rate = int(dev["defaultSampleRate"])
        src_channels = int(dev["maxInputChannels"])
        frames_per_buffer = max(240, src_rate // 100)  # ~10 ms callbacks
        resampler = ResamplerState(src_rate, src_channels)

        def on_audio(in_data, frame_count, time_info, status_flags):
            f32 = np.frombuffer(in_data, dtype=np.float32)
            pcm, pk_l, pk_r = resampler.process(f32, gain)
            sent = send_pcm_chunks(sock, addr, pcm) if pcm else 0
            now = time.monotonic()
            with lock:
                stats["pkts"] += sent
                stats["last_cb"] = now
                stats["peak_l"] = max(stats["peak_l"] * 0.6, pk_l)
                stats["peak_r"] = max(stats["peak_r"] * 0.6, pk_r)
            return (None, pyaudio.paContinue)

        print(f"Captură audio PC: {dev['name']} ({src_rate} Hz, {src_channels} ch)")
        print(f"Trimit spre {ip}:{port} | gain={gain:.2f} (Ctrl+C pentru oprire)")

        stream = p.open(
            format=pyaudio.paFloat32,
            channels=src_channels,
            rate=src_rate,
            input=True,
            input_device_index=dev["index"],
            frames_per_buffer=frames_per_buffer,
            stream_callback=on_audio,
        )
        stream.start_stream()

        last_t = time.monotonic()
        last_pkts = 0
        try:
            while stream.is_active():
                time.sleep(0.15)
                now = time.monotonic()
                dt = max(1e-3, now - last_t)
                with lock:
                    pkts = stats["pkts"]
                    last_cb = stats["last_cb"]
                    pk_l = stats["peak_l"]
                    pk_r = stats["peak_r"]
                    if now - last_cb > 0.35:
                        stats["peak_l"] = 0.0
                        stats["peak_r"] = 0.0
                rate_pkts = (pkts - last_pkts) / dt
                last_t = now
                last_pkts = pkts

                if now - last_cb > 0.5:
                    line = "[WAITING] Redă orice sunet pe PC (YouTube / Spotify / Windows)..."
                else:
                    line = (
                        f"[STREAM] {ip}:{port} | {src_rate}->24000Hz | "
                        f"L:[{format_vu(pk_l)}] R:[{format_vu(pk_r)}] | {rate_pkts:5.1f} pkt/s"
                    )
                print(f"\r{line:<82}", end="", flush=True)
        except KeyboardInterrupt:
            print("\nOprit.")
        finally:
            stream.stop_stream()
            stream.close()
    finally:
        sock.close()
        p.terminate()


def main() -> None:
    parser = argparse.ArgumentParser(description="Cierra PC Audio -> ESP32-S3 UDP Streamer")
    parser.add_argument("--ip", help="IP-ul ESP32-S3 (dacă lipsește, îl caută automat pe Wi-Fi)")
    parser.add_argument("--port", type=int, default=4444, help="Port UDP (implicit: 4444)")
    parser.add_argument("--gain", type=float, default=1.0, help="Multiplicator volum PC (ex. 0.5 sau 1.2)")
    parser.add_argument("--device", type=int, help="Index dispozitiv WASAPI loopback (vezi --list)")
    parser.add_argument("--list", action="store_true", help="Listează dispozitivele loopback disponibile")
    parser.add_argument("--test", action="store_true", help="Redă o melodie de test stereo spre ESP32")
    parser.add_argument("--wav", help="Redă un fișier WAV local spre ESP32")
    args = parser.parse_args()

    if args.list:
        list_loopback_devices()
        return

    ip = resolve_target_ip(args)
    if args.test:
        run_test_melody(ip, args.port, args.gain)
    elif args.wav:
        run_wav_stream(ip, args.port, args.wav, args.gain)
    else:
        run_live_loopback(ip, args.port, args.gain, args.device)


if __name__ == "__main__":
    main()
