#!/usr/bin/env python3
"""Key a radio's PTT (a serial line, or a CM108 sound chip's GPIO pin),
play a WAV through its audio interface, release PTT. Standalone (stdlib + pyserial) so radio_link_test.py
can copy it to a remote station and run it there.

  ptt_play.py --wav tx.wav --device hw:AllInOneCable,0 --ptt-port /dev/ttyACM0 --ptt-line dtr
  ptt_play.py --wav tx.wav --device plughw:Device,0 --ptt-port /dev/hidraw0 --ptt-line cm108

THIS TRANSMITS. PTT is always released, even on error or Ctrl-C.
"""
import argparse
import atexit
import math
import os
import struct
import subprocess
import tempfile
import time
import wave

VOX_PREROLL_S = 0.3        # silence doesn't trigger VOX - a radio with no PTT
VOX_PREROLL_HZ = 1000.0    # line needs real audio energy before the burst's
VOX_PREROLL_AMPLITUDE = 0.5  # own lead-in (silence) to have any chance of being keyed in time.
                            # 0.6 keyed VOX reliably but was reported
                            # intrusive on the far station's speaker; 0.4
                            # was quiet enough to stop keying VOX at all
                            # (messages silently never made it to the air).
                            # Splitting the difference - still needs an
                            # on-air check both ways (quiet enough, keys
                            # every time).

CM108_PTT_GPIO = 3          # the pin CM108-style interfaces (TOADs, ...) wire to PTT

# CM108 ports keyed right now. Closing a serial port drops its lines, but a
# GPIO pin stays set after the process is gone unless something clears it.
_cm108_keyed = set()


def _cm108_set(port, keyed):
    """Set or clear the PTT GPIO through the chip's hidraw device: report
    number, then the HID output report (mode, GPIO values, GPIO direction
    mask, unused)."""
    bit = 1 << (CM108_PTT_GPIO - 1)
    report = bytes([0, 0, bit if keyed else 0, bit, 0])
    if keyed:
        _cm108_keyed.add(port)      # first, so an interrupted write is still released
    fd = os.open(port, os.O_WRONLY)
    try:
        if os.write(fd, report) != len(report):
            raise OSError(f"short write to {port}")
    finally:
        os.close(fd)
    if not keyed:
        _cm108_keyed.discard(port)


def release_all():
    """Release every CM108 PTT this process still has keyed - for exit
    paths that skip key_and_play()'s own release."""
    for port in list(_cm108_keyed):
        try:
            _cm108_set(port, False)
        except OSError as exc:
            print(f"warning: could not release PTT on {port}: {exc}")


atexit.register(release_all)


def _vox_preroll_wav(src_path, out_path, seconds=VOX_PREROLL_S, hz=VOX_PREROLL_HZ,
                     amplitude=VOX_PREROLL_AMPLITUDE):
    """out_path: src_path's audio with a short tone prepended, so a VOX
    radio is already keyed by the time the real (modulated) audio starts -
    the WAV's own lead-in is silence, which a VOX circuit never keys on."""
    with wave.open(src_path, 'rb') as r:
        channels, sampwidth, framerate = r.getnchannels(), r.getsampwidth(), r.getframerate()
        frames = r.readframes(r.getnframes())
    n = int(seconds * framerate)
    peak = amplitude * (2 ** (8 * sampwidth - 1) - 1)
    ramp = max(1, min(n // 4, int(0.02 * framerate)))
    tone = bytearray()
    for i in range(n):
        level = peak * min(i / ramp, (n - i) / ramp, 1.0)
        sample = struct.pack('<h', int(level * math.sin(2 * math.pi * hz * i / framerate)))
        tone += sample * channels
    with wave.open(out_path, 'wb') as w:
        w.setnchannels(channels); w.setsampwidth(sampwidth); w.setframerate(framerate)
        w.writeframes(bytes(tone) + frames)


def release(ptt_port, ptt_line):
    """Force PTT released, independent of any key_and_play() in progress -
    for a radio stuck keyed because its USB device dropped mid-transmission,
    so the normal release in key_and_play's finally never reached the
    hardware. No-op for ptt_line == 'vox' (no line to release) or without a
    ptt_port. Raises if the port can't be opened (e.g. the radio is still
    unplugged)."""
    if ptt_line == 'vox' or not ptt_port:
        return
    if ptt_line == 'cm108':
        _cm108_set(ptt_port, False)
        return
    import serial
    ptt = serial.Serial(ptt_port, 9600, dsrdtr=False, rtscts=False)
    try:
        ptt.dtr = False
        ptt.rts = False
    finally:
        ptt.close()


def _run_aplay(cmd, abort=None, timeout=60, poll_s=0.05):
    """Like subprocess.run(cmd, check=True, timeout=timeout), but polls
    abort (a threading.Event) while aplay runs and kills it early if set -
    for cancelling a transmission already in progress. An abort ends the
    call quietly (the caller releases PTT normally either way); a real
    aplay failure still raises CalledProcessError."""
    proc = subprocess.Popen(cmd)
    try:
        deadline = time.monotonic() + timeout
        while proc.poll() is None:
            if abort is not None and abort.is_set():
                proc.terminate()
                proc.wait(timeout=5)
                return
            if time.monotonic() > deadline:
                proc.kill()
                raise subprocess.TimeoutExpired(cmd, timeout)
            time.sleep(poll_s)
    finally:
        if proc.poll() is None:
            proc.kill()
    if proc.returncode:
        raise subprocess.CalledProcessError(proc.returncode, cmd)


def key_and_play(wav, device, ptt_port, ptt_line, key_delay=0.2, abort=None):
    """abort: a threading.Event: if set while the audio is playing, stop
    it early and release PTT right away instead of waiting for the rest -
    for cancelling a transmission already in progress."""
    if ptt_line == 'vox':
        # No PTT line to drive - the radio keys and releases itself off the
        # audio (a SignaLink-style interface: no serial port, no CM108-style
        # GPIO on its HID endpoint either). Give it a tone to key on first.
        with tempfile.TemporaryDirectory() as tmp:
            preroll_wav = os.path.join(tmp, 'vox_preroll.wav')
            _vox_preroll_wav(wav, preroll_wav)
            _run_aplay(['aplay', '-q', '-D', device, preroll_wav], abort)
        return
    if ptt_line == 'cm108':
        try:
            _cm108_set(ptt_port, True)
            time.sleep(key_delay)
            _run_aplay(['aplay', '-q', '-D', device, wav], abort)
            time.sleep(0.1)
        finally:
            _cm108_set(ptt_port, False)
        return
    import serial
    ptt = serial.Serial(ptt_port, 9600, dsrdtr=False, rtscts=False)
    ptt.dtr = False
    ptt.rts = False
    try:
        setattr(ptt, ptt_line, True)
        time.sleep(key_delay)
        _run_aplay(['aplay', '-q', '-D', device, wav], abort)
        time.sleep(0.1)
    finally:
        ptt.dtr = False
        ptt.rts = False
        ptt.close()


def main():
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument('--wav', required=True)
    p.add_argument('--device', required=True, help='ALSA playback device')
    p.add_argument('--ptt-port', help='not needed with --ptt-line vox')
    p.add_argument('--ptt-line', choices=('dtr', 'rts', 'cm108', 'vox'), required=True)
    p.add_argument('--key-delay', type=float, default=0.2, help='seconds between PTT and audio')
    a = p.parse_args()
    key_and_play(a.wav, a.device, a.ptt_port, a.ptt_line, a.key_delay)


if __name__ == '__main__':
    main()
