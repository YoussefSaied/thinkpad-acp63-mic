"""Restore the idle ACP63 pull-down only for a matching suspend on the same boot."""

import ctypes, json, mmap, os, re, signal, stat, struct, sys
from pathlib import Path

ROOT = Path("/run/thinkpad-acp63-preserve")
STATE = ROOT / "sleep.json"
SAFETY = Path("/var/lib/thinkpad-acp63-preserve")
DISARM = SAFETY / "disabled"
# This public copy is inert. A hardware-specific review is needed before
# pinning the local address, register window, guard owner and module builds.
ENABLE_HARDWARE = False
DESKTOP_UID = None
PCI_SLOT = None
BAR0_RANGE = None
PCI_MODULE = None
PDM_MODULE = None
PCI = Path("/sys/bus/pci/devices") / (PCI_SLOT or "unconfigured")
PCM = Path("/proc/asound/acp63/pcm0c/sub0")
STATS = Path("/sys/power/suspend_stats")
BOOT_ID = Path("/proc/sys/kernel/random/boot_id")
GROUP = f"/user.slice/user-{DESKTOP_UID}.slice/user@{DESKTOP_UID}.service/app.slice/acp63-mic-resume.service"
GOOD = 0x7FFF
PULL = 0x448  # ACP_PAD_PULLDOWN_CTRL at BAR0 + 0x1448, mapping begins at 0x1000


class Skip(Exception):
    pass


def need(value, reason):
    if not value:
        raise Skip(reason)


def read(path):
    return Path(path).read_text().strip()


def fields(path):
    return {
        k.strip(): v.strip()
        for k, sep, v in (s.partition(":") for s in read(path).splitlines())
        if sep
    }


def log(message):
    print("ACP63 preservation", message, flush=True)


def private_directory(path):
    info = path.lstat()
    need(
        stat.S_ISDIR(info.st_mode)
        and info.st_uid == 0
        and stat.S_IMODE(info.st_mode) == 0o700,
        "unsafe state directory " + str(path),
    )


def boot_id():
    boot = read(BOOT_ID)
    need(
        re.fullmatch("[0-9a-f]{8}(-[0-9a-f]{4}){3}-[0-9a-f]{12}", boot),
        "invalid boot ID",
    )
    return boot


def sync_safety():
    fd = os.open(SAFETY, os.O_RDONLY | os.O_CLOEXEC | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def disarm():
    # Persist a stop marker before the write. A failed readback, crash or
    # interruption must leave the helper disarmed even after a restart.
    with DISARM.open("xb") as f:
        os.fchmod(f.fileno(), 0o600)
        os.fsync(f.fileno())
    sync_safety()


def identity():
    need(ENABLE_HARDWARE is True, "hardware access disabled")
    need(isinstance(DESKTOP_UID, int) and DESKTOP_UID > 0, "missing desktop uid")
    need(
        re.fullmatch(r"[0-9a-f]{4}:[0-9a-f]{2}:[0-9a-f]{2}\.[0-7]", PCI_SLOT or ""),
        "missing PCI slot",
    )
    need(PCI_MODULE and PDM_MODULE, "missing module versions")
    need(isinstance(BAR0_RANGE, list) and len(BAR0_RANGE) == 2, "missing PCI window")
    need(
        os.geteuid() == 0 and os.uname().machine == "x86_64" and mmap.PAGESIZE == 4096,
        "unsupported environment",
    )
    need(os.uname().release == "7.2.15-76070215-generic", "kernel changed")
    need(
        read("/sys/class/dmi/id/product_name") == "21F8CTO1WW"
        and read("/sys/class/dmi/id/bios_version").startswith("R2EET51W "),
        "model or BIOS mismatch",
    )
    need(
        [
            read(PCI / p)
            for p in (
                "vendor",
                "device",
                "revision",
                "subsystem_vendor",
                "subsystem_device",
            )
        ]
        == ["0x1022", "0x15e2", "0x63", "0x17aa", "0x50d8"],
        "wrong PCI identity",
    )
    need(
        read(PCI / "resource").splitlines()[0].split()[:2] == BAR0_RANGE,
        "PCI resource changed",
    )
    need(
        (PCI / "driver").resolve(strict=True).name == "snd_pci_ps"
        and (PCI / "acp_ps_pdm_dma.0/driver").resolve(strict=True).name
        == "acp_ps_pdm_dma"
        and not list(PCI.glob("*sdw*")),
        "unexpected driver or SoundWire",
    )
    need(
        read(PCI / "driver/module/srcversion") == PCI_MODULE
        and read(PCI / "acp_ps_pdm_dma.0/driver/module/srcversion") == PDM_MODULE,
        "module changed",
    )
    need(
        (Path("/sys/class/sound") / PCM.parents[1].resolve().name / "device").resolve(
            strict=True
        )
        == (PCI / "acp_ps_mach").resolve(strict=True),
        "card changed",
    )
    need("[s2idle]" in read("/sys/power/mem_sleep"), "unexpected sleep mode")


def holder(phase):
    status = fields(PCM / "status")
    state = status.get("state", "closed")
    states = ("PREPARED", "SUSPENDED") if phase == "post" else ("PREPARED",)
    need(state in states, "PCM " + state)
    need(
        status.get("hw_ptr") == "0"
        and status.get("appl_ptr") == "0"
        and (phase == "post" or status.get("trigger_time") == "0.000000000"),
        "PCM has been active",
    )
    pid = int(status["owner_pid"])
    proc = Path("/proc") / str(pid)
    need(pid > 1 and proc.stat().st_uid == DESKTOP_UID, "wrong PCM owner")
    need(
        ("0::" + GROUP) in read(proc / "cgroup").splitlines(),
        "not the pre-sleep mic guard",
    )
    hw = fields(PCM / "hw_params")
    need(
        hw.get("format") == "S32_LE"
        and hw.get("channels") == "2"
        and hw.get("rate", "").startswith("48000 "),
        "other PCM configuration",
    )
    need(
        read(PCI / "power_state") == "D0"
        and read(PCI / "power/runtime_status") == "active"
        and read(PCI / "acp_ps_pdm_dma.0/power/runtime_status") == "active",
        "controller not active",
    )
    return [pid, read(proc / "stat").rsplit(")", 1)[1].split()[19]]


def sample(pins, pdm):
    def reg(page, i):
        return struct.unpack_from("<I", page, i)[0]

    # pin mode, keeper, power status, reset, enable, PDM, DMA, pull-down
    result = tuple(reg(pins, i) for i in (0x440, 0x454, 0x028, 0, 0x004))
    return result + (reg(pdm, 0xC04), reg(pdm, 0xC08), reg(pins, PULL))


def value(regs):
    need(
        regs[:7] == (10, 0, 0, 0, 1, 0, 0), "unexpected controller state " + repr(regs)
    )
    need(regs[7] in (0, GOOD), "unexpected pull-down " + hex(regs[7]))
    return regs[7]


def access(phase, owner, write=False):
    need(not write or phase == "post", "write outside resume")
    need(holder(phase) == owner, "PCM changed")
    flags = os.O_RDWR if write else os.O_RDONLY
    fd = os.open(PCI / "resource0", flags | os.O_CLOEXEC | os.O_SYNC | os.O_NOFOLLOW)
    try:
        prot = mmap.PROT_READ | (mmap.PROT_WRITE if write else 0)
        with (
            mmap.mmap(
                fd, 4096, flags=mmap.MAP_SHARED, prot=prot, offset=0x1000
            ) as pins,
            mmap.mmap(
                fd, 4096, flags=mmap.MAP_SHARED, prot=mmap.PROT_READ, offset=0x2000
            ) as pdm,
        ):
            need(holder(phase) == owner, "lost PCM owner")
            before = value(sample(pins, pdm))
            if not write or before == GOOD:
                return before
            need(
                not DISARM.exists() and holder("post") == owner,
                "disabled or owner changed",
            )
            need(value(sample(pins, pdm)) == 0, "register changed")
            # Disable further attempts on a failed readback or interrupted write.
            disarm()
            need(holder("post") == owner, "owner changed before write")
            need(value(sample(pins, pdm)) == 0, "controller changed before write")
            field = ctypes.c_uint32.from_buffer(pins, PULL)
            try:
                need(field.value == 0, "register changed at write")
                field.value = GOOD
                need(field.value == GOOD, "readback failed, disabled")
            finally:
                del field
            need(value(sample(pins, pdm)) == GOOD, "verification failed, disabled")
            DISARM.unlink()
            sync_safety()
            return GOOD
    finally:
        os.close(fd)


def run(phase):
    need(phase in ("pre", "post"), "unknown phase")
    identity()
    boot = boot_id()
    if phase == "pre":
        ROOT.mkdir(mode=0o700, exist_ok=True)
    private_directory(ROOT)
    private_directory(SAFETY)
    need(not os.path.lexists(ROOT / "disabled"), "previous trial disabled")
    if phase == "pre":
        STATE.unlink(missing_ok=True)
    prior = None
    if phase == "post":
        need(STATE.is_file(), "no saved value for this sleep")
        try:
            prior = json.loads(read(STATE))
        finally:
            STATE.unlink(missing_ok=True)
    need(not os.path.lexists(DISARM), "disabled pending manual review")
    inv = os.environ.get("INVOCATION_ID", "")
    need(re.fullmatch("[0-9a-f]{32}", inv), "invalid service invocation")
    owner = holder(phase)
    count = int(read(STATS / "success"))
    if phase == "pre":
        saved = access("pre", owner)
        need(
            saved == GOOD,
            "pre-sleep value " + hex(saved) + " was not the healthy reference",
        )
        with STATE.open("x") as f:
            json.dump(
                dict(boot=boot, inv=inv, owner=owner, count=count, saved=saved), f
            )
        log("saved 0x7fff before sleep, suspend count " + str(count))
        return
    need(
        phase == "post"
        and prior == dict(boot=boot, inv=inv, owner=owner, count=count - 1, saved=GOOD),
        "no matching completed sleep",
    )
    current = access("post", owner)
    if current == GOOD:
        log("still 0x7fff on wake, no write")
        return
    need(current == 0, "unexpected value")
    log("observed 0x0 after sleep, restoring saved 0x7fff")
    need(access("post", owner, write=True) == GOOD, "restore failed")
    log("verified 0x7fff on wake")


if __name__ == "__main__":
    os.umask(0o077)
    signal.alarm(2)
    try:
        need(sys.argv[1:] in (["pre"], ["post"]), "invalid command")
        run(sys.argv[1])
    except Exception as e:
        log("skipped " + str(e))
