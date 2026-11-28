#!/usr/bin/env python3
"""Bench tests for a radio interface's receive audio and PTT.

Stop any running station first: it holds the interface's audio device.

  ./interface_test.py info             # the detected interface and its mixer
  ./interface_test.py meter            # live receive level (Ctrl-C to stop)
  ./interface_test.py rx               # record 5 s, report the level, save it
  ./interface_test.py rx --play plughw:CARD=Generic_1,DEV=0   # ... and play it back
  ./interface_test.py ptt              # key for 5 s, silent   (TRANSMITS)
  ./interface_test.py tone             # key for 5 s with 1 kHz (TRANSMITS)
  ./interface_test.py release          # force PTT released

ptt and tone ask first (--yes skips that). PTT is released when they end,
fail or are interrupted.
"""
import argparse
import os
import signal
import subprocess
import sys
import tempfile
import wave

import numpy as np

import ptt_play
import radio_stations

RATE = 48000
KEY_DELAY_S = 0.2
MAX_SECONDS = 50        # ptt_play gives up on aplay after 60 s
TONE_HZ = 1000.0
SILENT_DBFS = -50.0


def record(st, seconds, path):
    """Record the receive audio to path; returns (rms, peak) in dBFS."""
    subprocess.run(['arecord', '-q', '-D', st['rx_device'], '-f', 'S16_LE', '-r', str(RATE),
                    '-c', str(st['rx_channels']), '-d', str(seconds), path], check=True)
    with wave.open(path, 'rb') as r:
        x = np.frombuffer(r.readframes(r.getnframes()), '<i2').astype(float) / 32768
    x = x.reshape(-1, st['rx_channels']).mean(axis=1)
    return tuple(20 * np.log10(max(v, 1e-6)) for v in (x.std(), np.abs(x).max()))


def write_signal(path, seconds, level):
    """A mono WAV: a TONE_HZ tone at this peak level (0: silence)."""
    t = np.arange(int(seconds * RATE)) / RATE
    x = level * np.sin(2 * np.pi * TONE_HZ * t)
    with wave.open(path, 'wb') as w:
        w.setnchannels(1); w.setsampwidth(2); w.setframerate(RATE)
        w.writeframes((x * 32767).astype('<i2').tobytes())


def transmit(st, seconds, level):
    with tempfile.TemporaryDirectory() as tmp:
        path = os.path.join(tmp, 'tx.wav')
        write_signal(path, seconds, level)
        print(f"KEYED for {seconds:g} s - Ctrl-C releases early", flush=True)
        try:
            ptt_play.key_and_play(path, st['tx_device'], st['ptt_port'], st['ptt_line'], KEY_DELAY_S)
        finally:
            print("PTT released" if st['ptt_line'] != 'vox' else "audio stopped")


def _interrupt(signum, frame):
    raise KeyboardInterrupt     # so key_and_play's finally releases PTT


def main(argv=None):
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument('test', choices=('info', 'meter', 'rx', 'ptt', 'tone', 'release'))
    p.add_argument('--station', help='interface name (default: the only one attached)')
    p.add_argument('--seconds', type=int, default=5, help='for rx, ptt and tone (default 5)')
    p.add_argument('--level', type=float, default=0.5, help='tone peak level, 0-1 (default 0.5)')
    p.add_argument('--out', default='rx.wav', help='rx: where to save the recording (default rx.wav)')
    p.add_argument('--play', metavar='DEVICE', help='rx: also play the recording on this ALSA device')
    p.add_argument('--yes', action='store_true', help='do not ask before transmitting')
    args = p.parse_args(argv)
    if not 1 <= args.seconds <= MAX_SECONDS:
        p.error(f"--seconds must be from 1 to {MAX_SECONDS}")
    if not 0 < args.level <= 1:
        p.error("--level must be above 0 and at most 1")
    try:
        st = radio_stations.pick_local(args.station)
    except ValueError as exc:
        p.error(str(exc))
    for sig in (signal.SIGTERM, signal.SIGHUP):
        signal.signal(sig, _interrupt)

    print(radio_stations.describe(st))
    try:
        if args.test == 'info':
            card = st['rx_device'].split('CARD=')[-1].split(',')[0]
            subprocess.run(['amixer', '-c', card], check=True)
        elif args.test == 'meter':
            here = os.path.dirname(os.path.abspath(__file__))
            subprocess.run([sys.executable, os.path.join(here, 'level_meter.py'), st['name']], check=True)
        elif args.test == 'rx':
            print(f"recording {args.seconds} s ...", flush=True)
            rms, peak = record(st, args.seconds, args.out)
            print(f"rms {rms:.1f} dBFS, peak {peak:.1f} dBFS; saved {os.path.abspath(args.out)}")
            if rms < SILENT_DBFS:
                print("near silence: is the squelch open and receive audio wired to the interface?")
            if peak > -0.5:
                print("clipping: turn the level down")
            if args.play:
                subprocess.run(['aplay', '-q', '-D', args.play, args.out], check=True)
        elif args.test == 'release':
            if st['ptt_line'] == 'vox':
                p.error("a VOX interface has no PTT line to release")
            ptt_play.release(st['ptt_port'], st['ptt_line'])
            print("PTT released")
        else:
            if st['ptt_line'] != 'vox' and not st['ptt_port']:
                p.error("no PTT port detected")
            if not args.yes:
                try:
                    answer = input("This TRANSMITS (dummy load or clear frequency). Type 'yes': ")
                except EOFError:
                    answer = ''
                if answer.strip().lower() != 'yes':
                    print("not transmitting")
                    return 1
            transmit(st, args.seconds, args.level if args.test == 'tone' else 0.0)
    except KeyboardInterrupt:
        print("\nstopped")
        return 130
    except (OSError, subprocess.SubprocessError) as exc:
        print(f"error: {exc} (is a station still running?)", file=sys.stderr)
        return 1
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
