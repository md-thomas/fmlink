"""
Tests for fmlink_radio.BurstDetector: finding bursts in a stream of
audio as a radio's receive path hands it over.
"""
import unittest
from unittest import mock

import numpy as np

import fmlink_audio as audio
import fmlink_fec as fec
import fmlink_link as link
import fmlink_radio as radio
import ptt_play
import radio_stations
from modulate import MODULATORS

RATE = audio.AUDIO_SAMPLE_RATE
GENERATORS, K = (0o171, 0o133), 7
ATTEMPT = ('qpsk', 1200, True, GENERATORS, K)   # mode 2, r1_2_k7


def burst(payload, level):
    frame = audio.frame_for_audio(link.build_frame(payload))
    symbols = MODULATORS['qpsk'](fec.encode_frame(frame, GENERATORS, K, marker=link.AUDIO_MARKER))
    return audio.modulate(symbols, 1200, 1650) * level


def run_detector(x, step_s):
    got = []
    detector = radio.BurstDetector(lambda: [ATTEMPT], 1650, lambda segment, r: got.append(r))
    step = int(step_s * RATE)
    for i in range(0, len(x), step):
        detector.feed(x[i:i + step])
        detector.step()
    return [r['payload'] for r in got if r['status'] == 'ok'], got


class BurstDetectorTests(unittest.TestCase):
    def test_back_to_back_bursts_come_out_in_order(self):
        # Bursts sent back to back (an AX.25 window of I-frames), each a
        # little stronger than the last, all in the buffer at one step: the
        # strongest marker is the last, but the first must not be lost.
        gap = np.zeros(int(0.4 * RATE))
        payloads = [b'A' * 73, b'B' * 45, b'C' * 15]
        x = np.concatenate([gap, burst(payloads[0], 0.3), gap, burst(payloads[1], 0.4),
                            gap, burst(payloads[2], 0.5), np.zeros(3 * RATE)])
        x += np.random.default_rng(1).normal(0, 0.01, len(x))
        for step_s in (radio.STEP_S, 1.0, 3.0, 6.0):
            with self.subTest(step_s=step_s):
                delivered, _ = run_detector(x, step_s)
                self.assertEqual(delivered, payloads)

    def test_a_batched_transmission_decodes_every_burst(self):
        # One key-up carrying several bursts 50 ms apart, as ota_station
        # sends them (BURST_BATCHING_PROPOSAL.md): only the first has a
        # lead-in. Each must decode, in order, however the steps fall.
        lead = int(round(audio.DEFAULT_LEAD_IN_S * RATE))
        gap = np.zeros(int(0.05 * RATE))
        payloads = [bytes([65 + i]) * n for i, n in enumerate((300, 40, 300, 120))]
        parts = [burst(payloads[0], 0.5)]
        for p in payloads[1:]:
            parts += [gap, burst(p, 0.5)[lead:]]
        x = np.concatenate([np.zeros(RATE // 2)] + parts + [np.zeros(3 * RATE)])
        x += np.random.default_rng(4).normal(0, 0.01, len(x))
        for step_s in (radio.STEP_S, 1.0, 4.0):
            with self.subTest(step_s=step_s):
                self.assertEqual(run_detector(x, step_s)[0], payloads)

    def test_noise_alone_delivers_nothing(self):
        x = np.random.default_rng(2).normal(0, 0.05, 6 * RATE)
        self.assertEqual(run_detector(x, radio.STEP_S)[1], [])


class TurnaroundTests(unittest.TestCase):
    def test_longer_turnaround_extends_the_reply_allowance(self):
        def make(**kw):
            return radio.RadioTransport(lambda pcm: None, lambda: [ATTEMPT], 1650, None, None, None, **kw)
        default = make()
        self.assertEqual(default.turnaround_s, radio.RadioTransport.DEFAULT_TURNAROUND_S)
        slow = make(turnaround_s=3.0)
        self.assertAlmostEqual(slow.overhead_s - default.overhead_s, 3.0 - default.turnaround_s)


class ToadsDetectionTests(unittest.TestCase):
    CARDS = 'card 2: Device [USB Audio Device], device 0: USB Audio [USB Audio]\n'

    def detect(self, usb_text):
        scan = f'{self.CARDS}---\n---\n{usb_text}'
        with mock.patch.object(radio_stations, '_run', return_value=scan):
            return radio_stations.detect('localhost')

    def test_pairs_the_card_with_its_own_hid_device(self):
        found = self.detect('hid hidraw0 0003:00000D8C:00000012 /sys/usb3/3-2\n'
                            'hid hidraw4 0003:00000D8C:00000012 /sys/usb3/3-1\n'
                            'card Device /sys/usb3/3-1\n')
        self.assertEqual([(s['name'], s['ptt_line'], s['ptt_port'], s['rx_device']) for s in found],
                         [('toads', 'cm108', '/dev/hidraw4', 'hw:CARD=Device,DEV=0')])

    def test_a_plain_sound_card_is_not_a_toads(self):
        for usb_text in ('card Device /sys/usb3/3-1\n',
                         'hid hidraw4 0003:00001234:00000012 /sys/usb3/3-1\ncard Device /sys/usb3/3-1\n'):
            with self.subTest(usb_text=usb_text):
                self.assertEqual(self.detect(usb_text), [])


class Cm108PttTests(unittest.TestCase):
    KEY, UNKEY = bytes([0, 0, 4, 4, 0]), bytes([0, 0, 0, 4, 0])

    def setUp(self):
        self.writes = []
        patches = [mock.patch.object(ptt_play.os, 'open', return_value=99),
                   mock.patch.object(ptt_play.os, 'close'),
                   mock.patch.object(ptt_play.os, 'write',
                                     side_effect=lambda fd, b: self.writes.append(b) or len(b))]
        for p in patches:
            p.start()
            self.addCleanup(p.stop)
        self.addCleanup(ptt_play._cm108_keyed.clear)

    def test_keys_for_the_audio_then_releases(self):
        with mock.patch.object(ptt_play, '_run_aplay',
                               side_effect=lambda *a: self.assertEqual(self.writes, [self.KEY])):
            ptt_play.key_and_play('tx.wav', 'dev', '/dev/hidraw9', 'cm108', key_delay=0)
        self.assertEqual(self.writes, [self.KEY, self.UNKEY])
        self.assertEqual(ptt_play._cm108_keyed, set())

    def test_releases_when_playback_fails(self):
        with mock.patch.object(ptt_play, '_run_aplay', side_effect=KeyboardInterrupt):
            with self.assertRaises(KeyboardInterrupt):
                ptt_play.key_and_play('tx.wav', 'dev', '/dev/hidraw9', 'cm108', key_delay=0)
        self.assertEqual(self.writes, [self.KEY, self.UNKEY])

    def test_release_all_clears_a_keyed_pin(self):
        ptt_play._cm108_set('/dev/hidraw9', True)
        ptt_play.release_all()
        ptt_play.release_all()      # nothing left to release
        self.assertEqual(self.writes, [self.KEY, self.UNKEY])


if __name__ == '__main__':
    unittest.main()
