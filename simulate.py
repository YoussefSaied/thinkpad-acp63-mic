"""Exercise the actual helper against a synthetic BAR and fake power counters."""

from pathlib import Path
import importlib.util, os, struct, tempfile, io, contextlib, stat
from unittest.mock import patch

spec = importlib.util.spec_from_file_location(
    "testsubject", Path(__file__).with_name("restore.py")
)
r = importlib.util.module_from_spec(spec)
spec.loader.exec_module(r)
if not __debug__ or os.getuid() == 0:
    raise SystemExit("Run as a regular user with assertions enabled.")
assert not r.ENABLE_HARDWARE
try:
    r.identity()
except r.Skip as exc:
    assert str(exc) == "hardware access disabled"
else:
    raise AssertionError("Unexpected live configuration")
initial = "a2345678-bbbb-cccc-dddd-0123456789ab"
later = "b2345678-bbbb-cccc-dddd-0123456789ab"
owner = [42, "123"]


def fill(bar, i, v):
    with bar.open("r+b") as f:
        f.seek(i)
        f.write(struct.pack("<I", v))


def rejected(phase):
    try:
        r.run(phase)
    except (r.Skip, OSError, ValueError):
        return
    raise AssertionError("accepted " + phase)


def test(path, mode):
    r.ROOT = path / "runtime"
    r.STATE = r.ROOT / "sleep.json"
    r.SAFETY = path / "persistent"
    r.SAFETY.mkdir(mode=0o700)
    r.DISARM = r.SAFETY / "disabled"
    r.BOOT_ID = path / "boot"
    r.BOOT_ID.write_text(initial)
    r.PCI = path
    r.STATS = path
    r.identity = lambda: None
    r.holder = lambda phase, pid=None: owner
    bar = path / "resource0"
    bar.write_bytes(b"\0" * 0x3000)
    fill(bar, 0x1440, 10)
    fill(bar, 0x1004, 1)
    fill(bar, 0x1448, 0x7FFF)
    (path / "success").write_text("0")
    os.environ["INVOCATION_ID"] = "1" * 32
    if mode == "bad_before":
        fill(bar, 0x1448, 0)
    if mode == "different_before":
        fill(bar, 0x1448, 0x7000)
    if mode == "bad_boot":
        r.BOOT_ID.write_text("")
    if mode == "bad_perms":
        r.SAFETY.chmod(0o755)
    if mode == "symlink":
        r.ROOT.symlink_to(r.SAFETY)
    if mode == "old_disabled":
        r.ROOT.mkdir(mode=0o700)
        (r.ROOT / "disabled").touch()
    before = bar.read_bytes()
    if mode in (
        "bad_before",
        "different_before",
        "bad_boot",
        "bad_perms",
        "symlink",
        "old_disabled",
    ):
        rejected("pre")
        assert not r.STATE.exists() and before == bar.read_bytes()
        rejected("post")
        assert before == bar.read_bytes()
        return
    r.run("pre")
    assert r.STATE.is_file() and before == bar.read_bytes()
    assert stat.S_IMODE(r.ROOT.stat().st_mode) == 0o700
    if mode != "cancel":
        (path / "success").write_text("1")
    if mode == "jump":
        (path / "success").write_text("2")
    if mode == "changed_owner":
        r.holder = lambda phase, pid=None: [50, "999"]
    if mode == "stale":
        os.environ["INVOCATION_ID"] = "2" * 32
    if mode == "wrong_boot":
        r.BOOT_ID.write_text(later)
    if mode == "damaged":
        r.STATE.write_text("bad")
    fill(bar, 0x1448, 0x7FFF if mode == "retained" else 0)
    for name, offset, val in [
        ("other", 0x1448, 0x88),
        ("pin", 0x1440, 4),
        ("keeper", 0x1454, 1),
        ("dma", 0x2C08, 3),
        ("pdm", 0x2C04, 1),
        ("reset", 0x1000, 1),
        ("power", 0x1028, 2),
    ]:
        if mode == name:
            fill(bar, offset, val)
    if mode == "disarm":
        r.DISARM.touch()
    if mode == "missing":
        r.STATE.unlink()
    if mode == "interrupted":
        r.holder = lambda phase, pid=None: [50, "999"] if r.DISARM.exists() else owner
    before = bytearray(bar.read_bytes())
    if mode in ("restore", "retained"):
        r.run("post")
    elif mode == "sync_failed":
        with patch.object(r, "sync_safety", side_effect=OSError("sync failed")):
            rejected("post")
    elif mode == "readback_failed":

        class FailedField:
            value = property(lambda self: 0, lambda self, v: None)

        with patch.object(r.ctypes, "c_uint32") as field:
            field.from_buffer.return_value = FailedField()
            rejected("post")
    else:
        rejected("post")
    if mode == "restore":
        struct.pack_into("<I", before, 0x1448, 0x7FFF)
    assert bar.read_bytes() == before, mode
    assert not r.STATE.exists()
    rejected("post")
    assert bar.read_bytes() == before
    stopped = mode in ("interrupted", "disarm", "sync_failed", "readback_failed")
    assert r.DISARM.exists() == stopped, mode
    if stopped or mode == "restore":
        r.ROOT.rmdir()
        r.BOOT_ID.write_text(later)
        r.holder = lambda phase, pid=None: owner
        fill(bar, 0x1448, 0x7FFF)
        if stopped:
            rejected("pre")
            assert not r.STATE.exists()
        else:
            r.run("pre")
            assert later in r.STATE.read_text()
            (path / "success").write_text("2")
            fill(bar, 0x1448, 0)
            r.run("post")
            assert bar.read_bytes() == before and not r.DISARM.exists()


modes = [
    "restore",
    "retained",
    "bad_before",
    "different_before",
    "cancel",
    "jump",
    "changed_owner",
    "stale",
    "other",
    "pin",
    "keeper",
    "dma",
    "pdm",
    "reset",
    "power",
    "disarm",
    "missing",
    "wrong_boot",
    "damaged",
    "bad_boot",
    "bad_perms",
    "symlink",
    "old_disabled",
    "interrupted",
    "sync_failed",
    "readback_failed",
]
# Directories owned by the current unprivileged test user stand in for root.
original = Path.lstat


def as_root(path):
    st = original(path)
    return os.stat_result([st.st_mode, st.st_ino, st.st_dev, st.st_nlink, 0, *st[5:]])


with patch.object(Path, "lstat", as_root):
    for mode in modes:
        with (
            tempfile.TemporaryDirectory() as tmp,
            contextlib.redirect_stdout(io.StringIO()),
        ):
            test(Path(tmp), mode)
print("PASS simulated sleep, reboot and failure scenarios:", len(modes))
