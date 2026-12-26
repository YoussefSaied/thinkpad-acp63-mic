#!/usr/bin/python3
"""Optionally disconnect Bluetooth audio, prepare the idle ACP63 PCM and check it on wake."""

import ctypes as C
import json
import os
from pathlib import Path
import signal
import struct
import subprocess
import time

import dbus
from dbus.mainloop.glib import DBusGMainLoop
from gi.repository import GLib

# Derive the PCI parent from the ALSA card instead of using a laptop-specific slot.
card_name = Path("/proc/asound/acp63").resolve().name
PCI = (Path("/sys/class/sound") / card_name / "device").resolve().parent
CARD = Path("/proc/asound/acp63")
PCM = CARD / "pcm0c/sub0"
LOGIN = "org.freedesktop.login1"
MANAGER = LOGIN + ".Manager"
LOGIN_PATH = "/org/freedesktop/login1"
IN_OPEN = 0x20
SND_PCM_STREAM_CAPTURE, SND_PCM_NONBLOCK = 1, 1
SND_PCM_FORMAT_S32_LE, SND_PCM_ACCESS_RW_INTERLEAVED = 10, 3
SND_PCM_STATE_PREPARED = 2
BLUEZ = "org.bluez"
BT_DEVICE = BLUEZ + ".Device1"
BT_WAIT_SECONDS = 2.0


def read(path):
    return path.read_text().strip()


def audio_accessory(props):
    """Match remote A2DP sinks, headsets and hands-free units. Exclude input devices."""
    major = int(props.get("Class", 0)) & 0x1F00
    icon = str(props.get("Icon", ""))
    services = {str(u).lower() for u in props.get("UUIDs", [])}

    def service(code):
        return "0000" + code + "-0000-1000-8000-00805f9b34fb" in services

    if (
        major in (0x100, 0x200, 0x500)
        or icon.startswith(("input-", "phone", "computer"))
        or service("1124")
        or service("1812")
    ):
        return False
    return (
        icon in ("audio-headset", "audio-headphones", "audio-speakers")
        or service("110b")
        or service("1108")
        or service("111e")
    )


def connected_audio(bus, owner, timeout):
    objects = bus.call_blocking(
        owner,
        "/",
        "org.freedesktop.DBus.ObjectManager",
        "GetManagedObjects",
        "",
        (),
        timeout=timeout,
    )
    return {
        path: p
        for path, obj in objects.items()
        if (p := obj.get(BT_DEVICE)) and p.get("Connected") and audio_accessory(p)
    }


def cards_released(names, timeout):
    cards = subprocess.check_output(
        ["/usr/bin/pactl", "list", "short", "cards"],
        text=True,
        timeout=timeout,
        stderr=subprocess.DEVNULL,
    )
    return not any(
        len(parts) > 1 and parts[1] in names
        for parts in (line.split() for line in cards.splitlines())
    )


def disconnect_audio(bus):
    """Run inside the existing logind delay lock, before the OS blocks the radio."""
    start = time.monotonic()
    deadline = start + BT_WAIT_SECONDS

    def timeout():
        remaining = deadline - time.monotonic()
        if remaining < 0.005:
            raise TimeoutError
        return min(0.35, remaining)

    # Do not start BlueZ if it is disabled, or follow a replacement daemon.
    owner = bus.call_blocking(
        "org.freedesktop.DBus",
        "/org/freedesktop/DBus",
        "org.freedesktop.DBus",
        "GetNameOwner",
        "s",
        (BLUEZ,),
        timeout=timeout(),
    )
    targets = connected_audio(bus, owner, timeout())
    if not targets:
        print("Before sleep: Bluetooth audio already disconnected (0 connected).")
        return
    print(
        "Before sleep: Bluetooth audio connected:",
        len(targets),
        "requesting disconnect.",
    )
    names = {
        "bluez_card." + str(p["Address"]).replace(":", "_") for p in targets.values()
    }
    # Send requests together. Check actual connections and desktop audio cards
    # instead of relying on Disconnect replies. No changes to pairing or radio power.
    for path in targets:
        bus.call_async(
            owner, path, BT_DEVICE, "Disconnect", "", (), None, None, timeout=timeout()
        )
    clear_since = None
    while True:
        current = connected_audio(bus, owner, timeout())
        if not current and cards_released(names, timeout()):
            if clear_since is None:
                clear_since = time.monotonic()
            elif time.monotonic() - clear_since >= 0.15:
                print(
                    "Before sleep: Bluetooth audio disconnected and cards released",
                    f"(0 connected, {round((time.monotonic() - start) * 1000)} ms).",
                )
                return
        else:
            clear_since = None
        time.sleep(min(0.08, timeout()))


def device():
    """Match the PCI device, driver and current ALSA card, including renumbering."""
    try:
        if [
            read(PCI / key)
            for key in (
                "vendor",
                "device",
                "revision",
                "subsystem_vendor",
                "subsystem_device",
            )
        ] != ["0x1022", "0x15e2", "0x63", "0x17aa", "0x50d8"]:
            return None
        card = CARD.resolve(strict=True).name
        path = Path("/sys/class/sound") / card
        if (
            (PCI / "driver").resolve(strict=True).name != "snd_pci_ps"
            or (path / "device").resolve(strict=True)
            != (PCI / "acp_ps_mach").resolve(strict=True)
            or read(path / "id") != "acp63"
        ):
            return None
        return "pcmC" + card.removeprefix("card") + "D0c"
    except OSError:
        return None


def status():
    return {
        key.strip(): val.strip()
        for key, _, val in (
            line.partition(":") for line in read(PCM / "status").splitlines()
        )
    }


def irq_count():
    irq = Path("/sys/kernel/irq") / read(PCI / "irq")
    if read(irq / "actions") != "ACP_PCI_IRQ":
        raise ValueError("Unexpected interrupt owner")
    return sum(map(int, read(irq / "per_cpu_count").split(",")))


alsa = C.CDLL("libasound.so.2")
alsa.snd_pcm_open.argtypes = [C.POINTER(C.c_void_p), C.c_char_p, C.c_int, C.c_int]
alsa.snd_pcm_set_params.argtypes = [
    C.c_void_p,
    C.c_int,
    C.c_int,
    C.c_uint,
    C.c_uint,
    C.c_int,
    C.c_uint,
]
alsa.snd_pcm_close.argtypes = alsa.snd_pcm_state.argtypes = [C.c_void_p]


def prepare():
    # acp63_pdm_resume restores DMA mappings only for an open PCM with a runtime.
    # Nonblocking, hardware only. Never take a device already owned by an app.
    if not device() or read(PCM / "status") != "closed":
        return None
    handle = C.c_void_p()
    rc = alsa.snd_pcm_open(
        C.byref(handle),
        b"hw:CARD=acp63,DEV=0",
        SND_PCM_STREAM_CAPTURE,
        SND_PCM_NONBLOCK,
    )
    if rc < 0:
        print("Skipped PCM open, ALSA status", rc)
        return None
    try:
        rc = alsa.snd_pcm_set_params(
            handle,
            SND_PCM_FORMAT_S32_LE,
            SND_PCM_ACCESS_RW_INTERLEAVED,
            2,
            48000,
            0,
            64000,
        )
        if rc < 0 or alsa.snd_pcm_state(handle) != SND_PCM_STATE_PREPARED:
            print("Skipped PCM setup, ALSA status", rc)
            return None
        result, handle = handle, None
        return result
    finally:
        if handle:
            alsa.snd_pcm_close(handle)


def pactl(*args):
    return subprocess.check_output(
        ["/usr/bin/pactl", *args],
        text=True,
        timeout=1.5,
        env={**os.environ, "LC_ALL": "C"},
    )


def active_source(snapshot):
    # Only operate on our own PipeWire server and this exact active, unmuted source.
    pid = int(snapshot["owner_pid"])
    process = Path("/proc") / str(pid)
    if process.stat().st_uid != os.getuid() or (process / "exe").resolve() != Path(
        "/usr/bin/pipewire"
    ):
        return None
    for source in json.loads(pactl("-f", "json", "list", "sources")):
        props = source["properties"]
        if (
            props.get("alsa.card_name") == "acp63"
            and props.get("alsa.device") == "0"
            and props.get("api.alsa.pcm.stream") == "capture"
            and props.get("device.bus_path") == f"pci-{PCI.name}-platform-acp_ps_mach"
            and source["state"] == "RUNNING"
            and not source["mute"]
            and any(v["value"] > 0 for v in source["volume"].values())
        ):
            return source["name"]
    return None


def stalled(before, now):
    old, n1 = before
    new, n2 = now
    keys = ("owner_pid", "trigger_time")
    return (
        n1 == n2
        and all(old.get(k) and old[k] == new.get(k) for k in keys)
        and all(
            s.get("state") == "RUNNING"
            and s.get("hw_ptr") == "0"
            and s.get("appl_ptr") == "0"
            for s in (old, new)
        )
    )


def restart_source(name):
    try:
        pactl("suspend-source", name, "1")
    finally:
        pactl("suspend-source", name, "0")


def notify_failure():
    try:
        bus = dbus.SessionBus()
        obj = bus.get_object(
            "org.freedesktop.Notifications",
            "/org/freedesktop/Notifications",
            introspect=False,
        )
        dbus.Interface(obj, "org.freedesktop.Notifications").Notify(
            "ThinkPad microphone",
            dbus.UInt32(0),
            "audio-input-microphone",
            "Check your built-in microphone",
            "The wake check could not confirm working audio. Test the mic before your next call. "
            "If it is still stuck, a restart has helped before.",
            dbus.Array([], signature="s"),
            dbus.Dictionary({"suppress-sound": dbus.Boolean(True)}, signature="sv"),
            dbus.Int32(-1),
            timeout=2,
        )
    except dbus.DBusException as e:
        print("Could not show microphone notification:", e.get_dbus_name())


class Guard:
    def __init__(self, manager, system_bus=None):
        self.manager = manager
        self.system_bus = system_bus
        self.lock = self.handle = None
        self.start = self.release_timer = self.check_timer = None
        self.rearm_timer = None
        self.pending = self.retried = False
        self.initial_irq = None
        self.probe_due = False
        self.probe = self.probe_timer = None

    def cancel_probe(self):
        self.probe_due = False
        if self.probe_timer is not None:
            GLib.source_remove(self.probe_timer)
            self.probe_timer = None
        if self.probe is not None:
            # Each checker has its own process group, including its parec client.
            # A fresh suspend must not leave a recording client across sleep.
            try:
                os.killpg(self.probe.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
            self.probe.wait()
            self.probe = None

    def launch_probe(self):
        self.probe_timer = None
        if self.start is not None:
            return False
        try:
            self.probe = subprocess.Popen(
                [
                    "/usr/bin/python3",
                    "-I",
                    "-B",
                    "-u",
                    str(Path(__file__).with_name("wakecheck.py")),
                ],
                stdin=subprocess.DEVNULL,
                start_new_session=True,
            )
            self.deadline = time.monotonic() + 14
            self.probe_timer = GLib.timeout_add(200, self.poll_probe)
        except OSError as e:
            print("Wake mic check: could not start", type(e).__name__)
            notify_failure()
        return False

    def poll_probe(self):
        rc = self.probe.poll()
        if rc is None and time.monotonic() < self.deadline:
            return True
        self.probe_timer = None
        if rc is None:
            self.cancel_probe()
            print("Wake mic check: timed out")
        else:
            self.probe = None
        if rc != 0:
            notify_failure()
        return False

    def cancel_rearm(self):
        if self.rearm_timer is not None:
            GLib.source_remove(self.rearm_timer)
            self.rearm_timer = None

    def defer_rearm(self):
        if self.rearm_timer is None:
            self.rearm_timer = GLib.timeout_add(2000, self.retry_arm)

    def retry_arm(self):
        self.rearm_timer = None
        if self.start is None:
            self.arm()
        return False

    def arm(self):
        self.cancel_rearm()
        if self.lock is not None:
            return
        try:
            self.lock = self.manager.Inhibit(
                "sleep",
                "ThinkPad microphone",
                "Disconnect Bluetooth audio and prepare the mic",
                "delay",
                timeout=2,
            ).take()
            # Never run during a still-pending sleep transaction. A delayed wake
            # signal and a successful timer rearm share a single check.
            if self.probe_due and self.start is None:
                self.probe_due = False
                self.probe_timer = GLib.timeout_add(2200, self.launch_probe)
        except dbus.DBusException as error:
            if error.get_dbus_name() == LOGIN + ".OperationInProgress":
                # Userspace can thaw before logind finishes the sleep transaction.
                # Keep monitoring the first capture while waiting to rearm.
                self.defer_rearm()
            else:
                print("Cannot arm, restarting:", error)
                loop.quit()
                raise

    def unlock(self):
        if self.lock is not None:
            os.close(self.lock)
            self.lock = None

    def cancel_check(self):
        if self.check_timer is not None:
            GLib.source_remove(self.check_timer)
            self.check_timer = None

    def release(self):
        if self.release_timer is not None:
            GLib.source_remove(self.release_timer)
            self.release_timer = None
        if self.handle:
            alsa.snd_pcm_close(self.handle)
            self.handle = None

    def shutdown(self):
        self.cancel_probe()
        self.cancel_rearm()
        self.cancel_check()
        self.release()
        self.unlock()

    def expire(self):
        # Monotonic time excludes time spent asleep. Bound device ownership
        # even if a wake signal is lost or a suspend operation is abandoned.
        self.release_timer = None
        if self.start is not None:
            # The release timer can fire before PrepareForSleep(false).
            # Release the PCM now, but give logind time to finish first.
            self.finish_cycle()
            self.defer_rearm()
        return False

    def finish_cycle(self):
        self.release()
        duration = (
            time.clock_gettime(time.CLOCK_BOOTTIME) - time.monotonic() - self.start
        )
        # If suspend was cancelled, there is no reason to activate the microphone.
        self.probe_due = duration > 0.02
        self.start = None
        self.retried = False
        self.pending = True
        try:
            self.initial_irq = irq_count()
        except (OSError, ValueError):
            self.initial_irq = None
        print(
            "Released PCM. Asleep for",
            round(max(0, duration), 1),
            "seconds.",
            "Wake mic check pending."
            if self.probe_due
            else "No actual sleep detected.",
        )
        self.schedule()

    def sleep(self, entering):
        if entering:
            try:
                if self.start is not None:
                    return
                self.cancel_probe()
                self.cancel_rearm()
                self.cancel_check()
                self.pending = False
                self.start = time.clock_gettime(time.CLOCK_BOOTTIME) - time.monotonic()
                self.release_timer = GLib.timeout_add(12000, self.expire)
                if (
                    os.getenv("DISCONNECT_BT_AUDIO") == "1"
                    and self.system_bus is not None
                    and self.lock is not None
                ):
                    try:
                        disconnect_audio(self.system_bus)
                    except Exception as error:
                        # Never skip mic preparation or prevent sleep on a Bluetooth failure.
                        reason = (
                            error.get_dbus_name()
                            if isinstance(error, dbus.DBusException)
                            else type(error).__name__
                        )
                        print(
                            "Before sleep: Bluetooth audio disconnect unconfirmed:",
                            reason,
                        )
                start = time.monotonic()
                self.handle = prepare()
                elapsed = round((time.monotonic() - start) * 1000)
                print(
                    "Before sleep:",
                    "PCM prepared" if self.handle else "busy or unavailable, skipped",
                    f"({elapsed} ms)",
                )
            except Exception as error:
                self.release()
                print("Preparation skipped:", error)
            finally:
                self.unlock()
        else:
            # A late notification must not clear a successful check or grant
            # a second retry for a stream already checked by the timer.
            if self.start is not None:
                self.finish_cycle()
            self.arm()

    def schedule(self):
        if self.pending and self.check_timer is None:
            self.check_timer = GLib.timeout_add(350, self.inspect)

    def inspect(self, before=None):
        self.check_timer = None
        if not self.pending or not device():
            return False
        try:
            current = status()
            if current.get("state") != "RUNNING":
                return False
            total = irq_count()
            if int(current["hw_ptr"]) > 0:
                self.pending = False
                delta = (
                    total - self.initial_irq
                    if self.initial_irq is not None
                    else "unknown"
                )
                print(
                    "Audio buffer advancing"
                    + (" after retry" if self.retried else "")
                    + f". Hardware position {current['hw_ptr']}, interrupts since wake {delta}."
                )
            elif before is None:
                self.check_timer = GLib.timeout_add(
                    1150, self.inspect, (current, total)
                )
            elif stalled(before, (current, total)):
                source = active_source(current)
                if source and stalled(before, (status(), irq_count())):
                    if self.retried:
                        self.pending = False
                        print(
                            "No progress after one restart. No further changes this wake."
                        )
                    else:
                        self.retried = True
                        print(
                            "No frames or interrupts. Restarting only the stalled ACP63 source."
                        )
                        restart_source(source)
                        self.schedule()
        except (KeyError, ValueError, OSError, subprocess.SubprocessError) as error:
            print("Check inconclusive:", error)
        return False

    def opened(self, fd, flags):
        # Observe device-open events, never the contents of the capture device.
        if flags & (GLib.IO_ERR | GLib.IO_HUP):
            loop.quit()
            return False
        try:
            buf = os.read(fd, 65536)
        except BlockingIOError:
            return True
        if self.pending:
            pos = 0
            while pos < len(buf):
                _, mask, _, size = struct.unpack_from("iIII", buf, pos)
                pos += 16
                name = os.fsdecode(buf[pos : pos + size].split(b"\0", 1)[0])
                pos += size
                if mask & IN_OPEN and name.endswith("D0c") and name == device():
                    self.schedule()
                    break
        return True


def watch(guard):
    libc = C.CDLL(None, use_errno=True)
    fd = libc.inotify_init1(os.O_NONBLOCK | os.O_CLOEXEC)
    if fd < 0 or libc.inotify_add_watch(fd, b"/dev/snd", IN_OPEN) < 0:
        raise OSError(C.get_errno(), "Cannot watch sound device opens")
    GLib.io_add_watch(
        fd, GLib.PRIORITY_DEFAULT, GLib.IO_IN | GLib.IO_ERR | GLib.IO_HUP, guard.opened
    )
    return fd


def main():
    global loop
    DBusGMainLoop(set_as_default=True)
    loop = GLib.MainLoop()
    bus = dbus.SystemBus()
    manager = dbus.Interface(bus.get_object(LOGIN, LOGIN_PATH), MANAGER)
    guard = Guard(manager, bus)
    fd = watch(guard)
    bus.add_signal_receiver(guard.sleep, "PrepareForSleep", MANAGER, LOGIN, LOGIN_PATH)
    bus.call_on_disconnection(lambda *_: loop.quit())
    bus.add_signal_receiver(
        lambda name, old, new: loop.quit() if old else None,
        "NameOwnerChanged",
        "org.freedesktop.DBus",
        "org.freedesktop.DBus",
        "/org/freedesktop/DBus",
        arg0=LOGIN,
    )
    try:
        guard.arm()
        print("Ready for sleep notifications.", os.uname().release, device())
        loop.run()
    finally:
        guard.shutdown()
        os.close(fd)
    return 1  # Restart on unexpected bus disconnect or logind replacement.


if __name__ == "__main__":
    raise SystemExit(main())
