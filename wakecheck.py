#!/usr/bin/python3
"""One bounded check of the built-in ACP63 input. Audio stays in process memory."""

import array
from collections import Counter
import json
import os
from pathlib import Path
import resource
import select
import subprocess
import time

from gi.repository import Gio

# Derive the PCI parent from the ALSA card instead of using a laptop-specific slot.
card_name = Path("/proc/asound/acp63").resolve().name
PCI = (Path("/sys/class/sound") / card_name / "device").resolve().parent
PCM = Path("/proc/asound/acp63/pcm0c/sub0/status")
LED = Path("/sys/class/leds/platform::micmute/brightness")
USER_STATE = Path("/run/systemd/users") / str(os.getuid())
FRAMES = 38400  # 800 ms at 48 kHz, including a 300 ms settling interval
BPF = 8  # two little-endian 32-bit samples per frame


class Skip(Exception):
    pass


class Unavailable(Exception):
    pass


def read(path):
    return path.read_text().strip()


def pulse(kind):
    return json.loads(
        subprocess.check_output(
            ["/usr/bin/pactl", "-f", "json", "list", kind],
            text=True,
            stderr=subprocess.DEVNULL,
            timeout=1,
            env={**os.environ, "LC_ALL": "C"},
        )
    )


def permissions():
    if "STATE=active" not in read(USER_STATE).splitlines():
        raise Skip("user session inactive")
    if Gio.Settings.new("org.gnome.desktop.privacy").get_boolean("disable-microphone"):
        raise Skip("microphone disabled in privacy settings")
    if LED.exists() and read(LED) != "0":
        raise Skip("microphone mute indicator on")


def muted(src):
    return src["mute"] or not any(v["value"] > 0 for v in src["volume"].values())


def source():
    permissions()
    if (PCI / "driver").resolve(strict=True).name != "snd_pci_ps":
        raise Unavailable("unexpected microphone driver")
    matches = []
    for src in pulse("sources"):
        p = src["properties"]
        if (
            p.get("alsa.card_name") == "acp63"
            and p.get("alsa.device") == "0"
            and p.get("api.alsa.pcm.stream") == "capture"
            and p.get("device.bus_path") == f"pci-{PCI.name}-platform-acp_ps_mach"
        ):
            matches.append(src)
    if len(matches) != 1:
        raise Unavailable("built-in input unavailable")
    if muted(matches[0]):
        raise Skip("built-in mic muted or at zero volume")
    return matches[0]


def irq():
    path = Path("/sys/kernel/irq") / read(PCI / "irq")
    if read(path / "actions") != "ACP_PCI_IRQ":
        raise Unavailable("cannot identify microphone interrupt")
    return sum(map(int, read(path / "per_cpu_count").split(",")))


def position():
    fields = {
        k.strip(): v.strip()
        for k, sep, v in (line.partition(":") for line in read(PCM).splitlines())
        if sep
    }
    if fields.get("state") == "RUNNING":
        return fields["owner_pid"], fields["trigger_time"], int(fields["hw_ptr"])
    return None


def observe():
    # When an app owns the mic, check only progress counters. Never tap the app's audio.
    before, n = position(), irq()
    if not before:
        raise Unavailable("stream ended during check")
    time.sleep(0.45)
    after = position()
    if not after or after[:2] != before[:2]:
        raise Unavailable("stream changed during check")
    if after[2] > before[2] and irq() > n:
        return "PASS (in use, hardware frames and interrupts advancing)"
    raise Unavailable("active mic stream stalled")


def changing(data):
    # Ignore startup transients. Reject a fixed or nearly fixed signal even when
    # rare glitches introduce a handful of different samples on a stuck channel.
    samples = array.array("i", data[-24000 * BPF :])
    for ch in (0, 1):
        levels = Counter(samples[ch::2])
        if len(levels) < 5 or levels.most_common(1)[0][1] >= 23900:
            return False
    return True


def verify_route(src, pid):
    current = source()
    if current["index"] != src["index"] or current["name"] != src["name"]:
        raise Unavailable("input changed during test")
    outputs = pulse("source-outputs")
    own = [
        o for o in outputs if o["properties"].get("application.process.id") == str(pid)
    ]
    if len(own) != 1 or own[0]["source"] != src["index"]:
        raise Unavailable("test stream disconnected")
    if muted(own[0]):
        raise Skip("test stream muted")
    if len(outputs) != 1:
        raise Unavailable("another app started recording")


def capture(src):
    start_irq = irq()
    data = bytearray()
    args = [
        "/usr/bin/parec",
        "--device=" + src["name"],
        "--raw",
        "--format=s32le",
        "--channels=2",
        "--rate=48000",
        "--latency-msec=60",
        "--client-name=ThinkPad microphone check",
        "--stream-name=Post-wake check",
        "--property=node.dont-reconnect=true",
        "--property=node.dont-fallback=true",
    ]
    with subprocess.Popen(
        args, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL
    ) as stream:
        try:
            start = time.monotonic()
            route_at = start + 0.25
            while len(data) < FRAMES * BPF and time.monotonic() - start < 2.3:
                if time.monotonic() >= route_at:
                    verify_route(src, stream.pid)
                    route_at = time.monotonic() + 0.45
                if not select.select([stream.stdout], [], [], 0.1)[0]:
                    continue
                block = os.read(
                    stream.stdout.fileno(), min(32768, FRAMES * BPF - len(data))
                )
                if not block:
                    break
                data.extend(block)
            verify_route(src, stream.pid)
            delta = irq() - start_irq
        finally:
            stream.terminate()
            try:
                stream.wait(0.35)
            except subprocess.TimeoutExpired:
                stream.kill()
    if len(data) != FRAMES * BPF or delta <= 0:
        raise Unavailable(f"{len(data) // BPF} frames, {delta} interrupts")
    if not changing(data):
        raise Unavailable("flat signal on at least one channel")
    return f"PASS ({FRAMES} frames, both channels changing, {delta} interrupts)"


def check():
    src = source()
    # PipeWire can keep its PCM running for five seconds after the last
    # client disconnects. IDLE still permits a full check, including a retry.
    if src["state"] != "IDLE" and position():
        return observe()
    if pulse("source-outputs"):
        raise Skip("another application is using audio input")
    if src["state"] == "RUNNING" or (src["state"] != "IDLE" and read(PCM) != "closed"):
        raise Unavailable("microphone is busy or still resuming")
    return capture(src)


def main():
    resource.setrlimit(resource.RLIMIT_CORE, (0, 0))
    for attempt in range(2):
        try:
            print("Wake mic check:", check())
            return 0
        except Skip as e:
            print("Wake mic check: SKIPPED -", e)
            return 0
        except (
            Unavailable,
            OSError,
            ValueError,
            KeyError,
            subprocess.SubprocessError,
        ) as e:
            reason = str(e) if isinstance(e, Unavailable) else type(e).__name__
            if attempt == 0:
                print("Wake mic check: retrying -", reason)
                time.sleep(2.5)
            else:
                print("Wake mic check: FAILED -", reason)
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
