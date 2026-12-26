# ThinkPad ACP6.3 microphone after sleep

On a ThinkPad T14s Gen 4 (AMD), the built-in microphone sometimes stopped working after suspend. The value of `ACP_PAD_PULLDOWN_CTRL` changed from `0x7fff` to `0x0` across sleep. Restoring the saved value on wake helped on this machine. The underlying cause is still unclear.

**Hardware access in [restore.py](restore.py) is disabled.** This is an experiment on one model. Writing directly to a live audio controller can freeze the computer or cause data loss. Machine-specific settings are omitted. The systemd files are examples for reading the sequence.

## Run the simulation

As a regular user with Python 3.10 or newer on Linux, run

```sh
python3 -I -B -S simulate.py
```

The simulator uses temporary files as the register window and suspend counters. It covers a matching resume, an unchanged register, unexpected values, a reboot, changed capture ownership and interrupted writes. It does not use the microphone or change power settings.

## What the workaround does

1. Before suspend, [guard.py](guard.py) prepares the idle capture device. The privileged helper checks the model, BIOS, kernel, PCI device, drivers and capture owner before saving a healthy value.
2. On wake, the helper requires the same boot, sleep invocation and capture owner, plus exactly one completed suspend. It skips a register already at `0x7fff` and rejects unexpected values.
3. Only a verified zero can trigger a write. A persistent disable flag is set first and cleared after successful readback. An interrupted or failed write leaves further attempts disabled.
4. The session guard can restart a stalled input. [wakecheck.py](wakecheck.py) checks the built-in mic with up to 800 ms of audio held in memory. The check skips muted or busy inputs. Bluetooth audio disconnection is optional and off by default.

The simulation tests the restore logic. It cannot establish that a hardware write is safe or that the workaround applies to another laptop.
