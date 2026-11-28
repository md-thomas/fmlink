#!/usr/bin/env python3
"""
Live FMlink station: builds/parses real FMlink frames and pushes them
through the actual modem chain (modulate -> pulse-shape on TX, matched-
filter -> demodulate -> sync/FEC on RX) to/from a peer station, relayed
through an `ota_sim` network simulator (see /data/Projects/ota_sim) that
models path loss, fading, AWGN, and latency between them.

Unlike pipeline_test.sh/file_xfer_test.sh (one-shot, file-based, single
process), this runs as a live, interactive, bidirectional process - type a
line, it gets framed/modulated/sent; incoming decoded messages print as
they arrive. Two of these plus one `python3 -m ota_sim.simulator` make up
a full simulated link. All three processes can run on one machine, or be
split across two or three separate machines - each just needs to be told
the others' network addresses (--sim-host/--sim-port).

By default stations exchange complex baseband IQ. With --phy audio they
exchange real 48 kHz audio on a carrier tone instead (fmlink_audio.py),
for a radio's audio port, through the simulator's --channel fm FM
transceiver model. --audio-port mic|data picks the radio connection and
caps the usable modes to what its passband carries.

Requires `ota_sim` installed: from this repo, `pip install -e ../ota_sim`.

Known v1 limitations:
  - Without --auto, both stations must be launched with the SAME --mode
    (and --fec on/off) - the receiver has to already know which modulation
    to demodulate with. --auto negotiates this automatically: the station
    that gets a message ready FIRST measures its own link and tells the
    peer to use that mode too (see negotiate()/fmlink_link.py's
    MODE_SNR_TABLE) - lazily, on that station's own first send, not
    eagerly at startup. Session-scoped, not continuous - re-run it anytime
    with the /renegotiate command. /ping and /ping survey give a live look
    at how the link (or every mode) is actually performing right now.
    MODE_SNR_TABLE's 16-QAM threshold is deliberately conservative (its
    own comment has the full story); BPSK/QPSK are grounded in real
    round-trip reliability measurements.
  - This is an interactive-messaging tool, not a bulk-file-transfer one:
    use file_xfer_test.sh for bulk transfers.
  - --ack retries per fragment (stop-and-wait: send one, await its own
    ACK, then the next), so a lost fragment only costs that fragment a
    retry, not the whole message - but fragments are still sent strictly
    one at a time, so more fragments means more round-trip latency, not
    more risk. True windowed/parallel selective-repeat (multiple
    fragments in flight at once) isn't implemented - would also need
    FragmentReassembler reworked to tolerate out-of-order arrival.

    # station K0MDT, talking to W1AW, via a simulator on this same machine
    python3 ota_station.py --station-id K0MDT --dst W1AW --sim-host 127.0.0.1

    # the other end
    python3 ota_station.py --station-id W1AW --dst K0MDT --sim-host 127.0.0.1

    # with FEC and a closed ACK loop
    python3 ota_station.py --station-id K0MDT --dst W1AW --sim-host 127.0.0.1 --fec --ack

    # let both ends negotiate mode/FEC automatically instead of matching --mode by hand
    python3 ota_station.py --station-id K0MDT --dst W1AW --sim-host 127.0.0.1 --auto --ack
"""
import argparse
import asyncio
import itertools
import os
import signal
import sys
import threading
import time

try:
    # Importing this is enough to make input() (see _stdin_lines()) do
    # readline-style line editing and up/down-arrow history for free -
    # it's not a function this module calls directly, just a hook Python's
    # input() picks up automatically once it's imported. Not in the
    # stdlib on Windows; degrades to plain input() (no history) there.
    import readline  # noqa: F401
except ImportError:
    pass

try:
    # POSIX-only, like readline above - see main()'s SIGINT handler for why
    # this is needed at all (restoring the terminal's own echo, which
    # readline turns off for its own line-editing and would otherwise never
    # get to turn back on itself - see that handler's docstring).
    import termios
except ImportError:
    termios = None

import numpy as np

import fmlink_audio as audio_phy
import fmlink_fec as fec
import fmlink_link as link
import fmlink_modem as modem
import fmlink_pulse as pulse
import fmlink_sync as sync
from modulate import MODULATORS
from demodulate import DEMODULATORS

import fmlink_radio as radio
import ptt_play
import radio_stations

try:
    from ota_sim.simulator import SimClient
except ImportError:
    SimClient = None  # only needed to talk to a simulator, not for --radio

RETRY_POLL_INTERVAL_S = 0.2

# --phy audio: bits per symbol, to trim a recovered symbol stream to whole
# bytes.
BITS_PER_SYMBOL = {'bpsk': 1, 'qpsk': 2, '16qam': 4}


DEFAULT_FEC_PRESET = 'r1_4_k7'
# --auto's mode-negotiation handshake always runs at this fixed mode/FEC,
# regardless of whatever data mode is currently active - see Station's
# negotiate()/_handle_control_frame(). Has to be fixed and known to both
# sides ahead of time (a receiver can't demodulate a burst without already
# knowing its modulation), and should be as robust as possible so a
# MODE_REQUEST/MODE_GRANT can get through even on a link too weak for any
# negotiated data mode.
#
# NOT r1_4_k9 (the data channel's own most-robust floor preset - see
# fmlink_link.py's MODE_SNR_TABLE): measured directly while building
# this - a Control frame's fixed ~120-byte overhead (preamble+header+CRC+
# padding) already costs ~81KB at BPSK+r1_4_k9 after pulse-shaping, over
# the old single-UDP-datagram ceiling (~64KB) before any actual payload
# was even counted, so a MODE_GRANT could never be sent at all. (The relay
# is TCP now, with no such ceiling - r1_4_k9 would fit today, but switching
# changes the control channel both peers must agree on, so it stays a
# deliberate protocol decision rather than a side effect.) r1_2_k9 is the strongest preset
# that measurably still fits (~52KB, ~13KB of headroom) - it's the same
# rate as r1_2_k3 (the OTHER empirical anchor, proven good at 0dB) with
# the best available K for slightly better correction at that rate, NOT
# an equivalent substitute for r1_4_k9's much stronger low-SNR margin (K
# mainly buys free-distance at a fixed rate; the big low-SNR gains come
# from a LOWER rate, which doesn't fit here). Real, honest consequence:
# the control channel's own low-SNR ceiling is likely higher (needs a
# better link) than the data channel's r1_4_k9 floor - worth confirming
# during the live SNR-sweep testing pass (see tasklist.txt).
CONTROL_MODE_ID = 0
CONTROL_FEC_PRESET = 'r1_2_k9'
NEGOTIATE_MAX_ATTEMPTS = 4
# /ping and /ping survey - see Station.ping()/ping_survey()/_ping_trials().
PING_TRIAL_COUNT = 5
PING_TIMEOUT_S = 2.0
# --bandwidth narrow's ceiling on what --auto is willing to pick (see
# Station.__init__'s bandwidth param/negotiate()) - this simulator's own
# channel model has no concept of a symbol-rate limit (mode 5's 9600
# sym/s is exactly as "free" here as mode 0's 600), but a real deployment
# might (e.g. a narrowband/audio-bandwidth channel that just can't carry
# a faster symbol rate no matter how good its SNR is). 1200 caps
# selection to modes 0-2 - the highest symbol rate in WAVEFORM_MODES that
# still has a BPSK sibling one step down, i.e. the same "1200 sym/s
# ceiling" a classic packet-radio-style narrowband channel would impose.
NARROWBAND_MAX_SYMBOL_RATE = 1200

# Burst batching (BURST_BATCHING_PROPOSAL.md, part 1): on the audio PHY,
# bursts queued within BATCH_COLLECT_S of each other go out as ONE
# transmission - one PTT key-up and one lead-in - instead of each keying
# the radio separately. Later bursts in a batch start BATCH_GAP_S after the
# previous one instead of after a full lead-in; the receiver decodes
# back-to-back bursts in order. A batch stops growing at max_tx_s of
# airtime (a radio's transmit time-out; a shared channel needs gaps).
BATCH_COLLECT_S = 0.05
# Receiving a whole batched transmission at once (the simulator): audio
# before the decoded burst is searched for earlier bursts only when there's
# more of it than a lone burst's lead-in and key-up.
EARLIER_BURST_MIN_S = 0.5
BATCH_GAP_S = 0.05
DEFAULT_MAX_TX_S = 30.0

# What Station.update_settings() can change while running.
SETTINGS = ('station_id', 'dst_id', 'mode_id', 'fec_preset', 'bandwidth', 'ack', 'auto',
            'lead_in_s', 'tx_level', 'turnaround_s', 'max_tx_s', 'batching')


def _human_size(num_bytes, short=False):
    """num_bytes -> auto-scaled 'N.NN KB (N bytes)' label, matching
    pipeline_test.sh's human_size() convention elsewhere in this project.
    short=True drops the '(N bytes)' suffix - for compact summary lines
    where the exact byte count isn't the point (unlike e.g. a [tx error]
    message, which needs it to explain exactly why a burst didn't fit)."""
    if num_bytes < 1024:
        label = f"{num_bytes} B"
    elif num_bytes < 1024 * 1024:
        label = f"{num_bytes / 1024:.2f} KB"
    else:
        label = f"{num_bytes / (1024 * 1024):.2f} MB"
    return label if short else f"{label} ({num_bytes} bytes)"


def _snr_db_to_evm_percent(snr_db):
    """Converts fmlink_modem.py's estimate_snr_db() output back to an
    EVM_rms percentage - the conventional RF unit for this exact same
    measurement. estimate_snr_db() computes SNR_dB = 10*log10(1/noise_power)
    with signal energy normalized to 1, so noise_power (mean-square error)
    = 10**(-SNR_dB/10) and EVM_rms (a fraction of the ideal symbol
    magnitude) = sqrt(noise_power) = 10**(-SNR_dB/20); this just expresses
    that as a percentage instead of re-deriving it from symbols - it's a
    pure unit conversion of the same underlying blind estimate, not a
    separate/more accurate measurement (see that function's docstring for
    the estimator's own accuracy caveats, which apply here identically)."""
    return 100 * 10 ** (-snr_db / 20)


# LinkReceiver.counts entries worth ever mentioning in ota_station.py's own
# output, grouped the way _link_stats_lines()/_link_counts_compact() render
# them - zero-value counters are always omitted (except 'ok', the anchor
# metric), so a clean session doesn't drown in "Bad length:0  Truncated:0
# ..." noise. LinkReceiver.stats_line() itself is untouched (fmlink_cli.py
# still uses it directly) - this is a separate, more scannable rendering
# just for this file's own logging.
_FRAME_COUNT_LABELS = (('crc_fail', 'crc-fail'), ('bad_length', 'bad-length'),
                        ('truncated', 'truncated'), ('dup', 'dup'), ('lost', 'lost'))
_FRAG_COUNT_LABELS = (('frag_aborted', 'aborted'), ('frag_overflow', 'overflow'),
                       ('frag_discarded', 'discarded'))


def _nonzero_parts(counts, labels):
    return [f"{counts[key]} {label}" for key, label in labels if counts[key]]


def _link_counts_compact(receiver):
    """LinkReceiver.counts -> one short 'N ok, N crc-fail, ...' string,
    zero-value counters omitted - used for the session summary's terse
    link total."""
    c = receiver.counts
    parts = [f"{c['ok']} ok"] + _nonzero_parts(c, _FRAME_COUNT_LABELS)
    if c['acks_rx']:
        parts.append(f"{c['acks_rx']} acks rx")
    parts += _nonzero_parts(c, _FRAG_COUNT_LABELS)
    if c['not_for_us']:
        parts.append(f"{c['not_for_us']} not-for-us")
    return ', '.join(parts)


def _link_stats_lines(receiver, indent='  '):
    """LinkReceiver's counters/last-frame state -> a short, scannable list
    of lines for --verbose per-message [stats] logging - a structured
    alternative to LinkReceiver.stats_line()'s single dense line, with
    zero-value counters omitted."""
    c = receiver.counts
    frame_parts = [f"{c['ok']} ok"] + _nonzero_parts(c, _FRAME_COUNT_LABELS)
    lines = [f"{indent}frames:  {', '.join(frame_parts)}"]
    if c['acks_rx']:
        lines.append(f"{indent}acks:    {c['acks_rx']} received")
    frag_parts = _nonzero_parts(c, _FRAG_COUNT_LABELS)
    if frag_parts:
        lines.append(f"{indent}message segments: {', '.join(frag_parts)}")
    if c['not_for_us']:
        lines.append(f"{indent}filtered: {c['not_for_us']} not for us")
    mode_info = link.WAVEFORM_MODES.get(receiver.last_mode)
    modulation = mode_info['modulation'] if mode_info else 'unknown'
    seq_str = str(receiver.last_seq) if receiver.last_seq is not None else '-'
    lines.append(f"{indent}session: seq {seq_str}, mode {receiver.last_mode} ({modulation}), "
                 f"{receiver.last_src or '-'} -> {receiver.last_dst or '-'}")
    return lines


def _traffic_line(label, num_messages, text_bytes, air_bytes, arrow, extra_parts):
    """One line of the session summary's sent/received traffic totals -
    label padded for alignment, byte counts in short (no raw-byte-suffix)
    human-readable form, extra_parts (fragment count, bps, ...) only shown
    when there's actually traffic to report."""
    if num_messages == 0:
        return f"{label:<9} 0 messages"
    msg_word = 'message' if num_messages == 1 else 'messages'
    line = (f"{label:<9} {num_messages} {msg_word}, "
            f"{_human_size(text_bytes, short=True)} text {arrow} "
            f"{_human_size(air_bytes, short=True)} on-air")
    if extra_parts:
        line += f" ({', '.join(extra_parts)})"
    return line


def _ping_survey_summary(rows):
    """rows: list of (mode_id, results, per-trial-summary-string), one
    per mode tested by ping_survey() -> a final consolidated block
    recapping every mode together - the per-mode rows already printed
    live scroll away in a longer session, so this is the "see everything
    at once, after the fact" view - plus a pick for the best mode that
    was FULLY reliable (every trial succeeded), matching the same "use
    the best you can reliably get, not more than the link needs"
    philosophy as MODE_SNR_TABLE itself. "Best" is ranked by actual
    throughput (link.mode_raw_bps()), NOT by mode_id/row order - mode_id
    is not guaranteed to increase monotonically with throughput (see
    WAVEFORM_MODES' comment - e.g. mode 5 is slower than mode 4)."""
    lines = ["[ping] survey summary:"]
    best_mode_id = None
    for mode_id, results, summary in rows:
        mode_info = link.WAVEFORM_MODES[mode_id]
        label = f"Mode {mode_id} ({mode_info['modulation']}, {mode_info['symbol_rate']} sym/s)"
        lines.append(f"  {label:<32} {summary}")
        if results and all(r['ok'] for r in results):
            if best_mode_id is None or link.mode_raw_bps(mode_id) > link.mode_raw_bps(best_mode_id):
                best_mode_id = mode_id

    if best_mode_id is not None:
        mode_info = link.WAVEFORM_MODES[best_mode_id]
        lines.append(f"  best fully-reliable mode: Mode {best_mode_id} "
                     f"({mode_info['modulation']}, {mode_info['symbol_rate']} sym/s)")
    else:
        lines.append("  no mode was fully reliable this pass (every mode dropped at least "
                     "one ping) - the link may be too weak or too fading-prone right now")
    return "\n".join(lines)


def _waveform_modes_table():
    lines = ["Waveform Modes (fmlink_link.py's WAVEFORM_MODES):"]
    for mode_id, info in sorted(link.WAVEFORM_MODES.items()):
        lines.append(f"  {mode_id}: {info['modulation']:<5} {info['symbol_rate']:>5} sym/s  "
                     f"(mode's own default fec_preset: {info['fec_preset']})")
    lines.append("")
    lines.append(f"FEC presets (fmlink_fec.py's PRESETS): {', '.join(sorted(fec.PRESETS))}")
    return "\n".join(lines)


def _help_text():
    """The full interactive-command reference for /help - see
    _handle_command() for what each one actually does. Kept separate from
    the one-line startup hint (which just names the commands) since this
    is meant to be read on demand, not on every launch."""
    return "\n".join([
        "Commands (anything else is sent as a chat message):",
        "  /ping                       quick round-trip timing/quality check at the current mode",
        "  /ping survey                really tests every mode this station can use (see /bandwidth)",
        "  /renegotiate                re-run the mode/FEC handshake with the peer now",
        "  /mode [N]                   show the current mode, or switch to Waveform Mode N (tells the peer)",
        "  /modes                      list the Waveform Modes table",
        "  /fec [PRESET]               show the current FEC preset, or switch it (keeps the mode, tells the peer)",
        "  /bandwidth [narrow|wide]    show or set the ceiling on automatic mode selection",
        "  /ack [on|off]               show or set whether this station's messages request ACKs/retries",
        "  /auto [on|off]              show or set automatic mode negotiation (on: negotiates on next send)",
        "  /lead-in [MS]               --phy audio: show or set the silence before each burst",
        "  /tx-level [0-1]             --radio: show or set the transmit audio level",
        "  /turnaround [MS]            --radio: show or set the wait after receiving before keying up",
        "  /max-tx [S]                 show or set the longest single transmission (burst batching)",
        "  /batch [on|off]             show or set burst batching (tells the peer)",
        "  /help (or /?)               show this list",
        "  /quit (or /exit)            close this station",
    ])


class Station:
    """One live FMlink station. connect() to an ota_sim simulator, then
    send text via send_text(); received, decoded messages arrive via the
    on_message callback. Talks to a peer only indirectly, through the
    simulator's relay - never directly to the peer's address."""

    def __init__(self, station_id, dst_id, mode_id=0, use_fec=False,
                 fec_preset=None, use_ack=False, auto=False, bandwidth='wide',
                 on_message=None, verbose=False, on_log=None, on_symbols=None, on_ax25=None,
                 phy='iq', audio_port=None, lead_in_s=audio_phy.DEFAULT_LEAD_IN_S,
                 max_tx_s=DEFAULT_MAX_TX_S, batching=True, on_event=None):
        # Structured events for a live display (fmlink_web): on_event(dict)
        # with a 'type' - see _emit() for the list. None (the default) costs
        # nothing.
        self._on_event = on_event
        self._message_ids = 0
        self.station_id = station_id
        self.max_tx_s = max_tx_s
        # Batched messages with selective ACKs (BURST_BATCHING_PROPOSAL.md
        # part 2): offered in negotiation when batching is on, used once the
        # peer offers it too (see batch_active).
        self.batching = batching
        self._peer_capabilities = 0
        self._batch_wait = None      # the batch awaiting a selective ACK, while sending
        self._abort_send = False     # set by abort_tx(); _send_with_retry/_send_batched give
                                      # up instead of retrying when they see this, cleared fresh
                                      # at the start of every send_text()
        self._batch_ack_timer = None # pending "batch is over" selective ACK, while receiving
        self._tx_batch = []          # (pcm16 bytes, lead-in samples) waiting to be sent
        self._tx_flush = None        # the scheduled _flush_tx_batch, if any
        self.dst_id = dst_id
        self.use_fec = use_fec
        self.use_ack = use_ack
        self.auto = auto
        # Optional GUI hooks - both None by default, in which case behavior
        # is identical to before they existed (_log() prints to stderr as
        # always; nothing extra happens in _handle_received_samples()). See
        # fmlink_ui, which uses these instead of scraping stderr or
        # duplicating the RX pipeline to get at received symbols.
        self._on_log = on_log
        self._on_symbols = on_symbols
        # fmlink_tnc.py's hook: called with each received AX.25 frame
        # (packet type AX.25), which bypasses the chat link layer entirely.
        self._on_ax25 = on_ax25
        # Ceiling on what --auto is willing to pick (see
        # NARROWBAND_MAX_SYMBOL_RATE/select_mode_for_snr's max_symbol_rate
        # param) - None (wide, the default) considers every mode, matching
        # behavior before this parameter existed. Manual --mode/--fec and
        # /ping survey are NOT constrained by this - it only limits what
        # negotiate() will automatically choose.
        #
        # phy='audio' (a radio's audio port, through ota_sim's FM channel)
        # adds a second, HARD ceiling: the port's passband simply can't
        # carry faster symbol rates (see fmlink_audio.PORT_PROFILES), so
        # it caps manual /mode and /ping survey too, and /bandwidth wide
        # can't lift it.
        if phy not in ('iq', 'audio'):
            raise ValueError(f"phy must be 'iq' or 'audio', not {phy!r}")
        self.phy = phy
        self.audio_port = audio_port
        self.lead_in_s = lead_in_s
        self._phy_max_symbol_rate = None
        if phy == 'audio':
            if audio_port not in audio_phy.PORT_PROFILES:
                raise ValueError(f"phy='audio' needs audio_port, one of {sorted(audio_phy.PORT_PROFILES)}")
            self._phy_max_symbol_rate = audio_phy.PORT_PROFILES[audio_port]['max_symbol_rate']
            if link.WAVEFORM_MODES[mode_id]['symbol_rate'] > self._phy_max_symbol_rate:
                raise ValueError(f"{link.format_mode(mode_id)} doesn't fit the {audio_port} audio port "
                                 f"(max {self._phy_max_symbol_rate} sym/s)")
        self.bandwidth = bandwidth
        self.max_symbol_rate = self._ceiling_for(bandwidth)
        # Airtime of the last burst sent (0 for IQ, which has no sample
        # rate) - reply timeouts stretch by it, see _reply_timeout_s().
        self._last_tx_airtime_s = 0.0
        self.verbose = verbose
        self._on_message = on_message
        # negotiate() runs lazily, at most once, on this station's own
        # FIRST send - see send_text(). A station that only ever RECEIVES
        # never calls negotiate() itself at all (it stays silent and just
        # responds to a peer's MODE_REQUEST when one arrives - see
        # _handle_control_frame - regardless of this flag).
        self._auto_negotiate_done = False

        self.session_start = time.monotonic()
        self.stats = {
            'sent_messages': 0, 'sent_text_bytes': 0, 'sent_air_bytes': 0, 'sent_fragments': 0,
            'received_messages': 0, 'received_text_bytes': 0, 'received_air_bytes': 0,
        }

        self._sim = None  # ota_sim SimClient, set by connect()
        self._seq = 0

        self.receiver = link.LinkReceiver(
            station_id=station_id,
            on_message=self._handle_message,
            on_ack_needed=self._on_ack_needed,
            on_ack_received=self._on_ack_received,
            on_selective_ack_needed=self._on_selective_ack_needed,
            on_selective_ack_received=self._on_selective_ack_received,
        )
        self.retry_mgr = link.RetryManager() if use_ack else None
        self._suppress_next_message = False
        self._pending_message_seq = None
        self._last_delivered_seq = None

        # Fixed, never changes regardless of negotiate() - see
        # CONTROL_MODE_ID/CONTROL_FEC_PRESET's module-level docstring.
        control_info = link.WAVEFORM_MODES[CONTROL_MODE_ID]
        self._control_modulation = control_info['modulation']
        self._control_modulate = MODULATORS[self._control_modulation]
        self._control_demodulate = DEMODULATORS[self._control_modulation]
        self._control_fec_generators, self._control_fec_k = fec.PRESETS[CONTROL_FEC_PRESET]
        self._negotiation_seq = None  # seq of our own outstanding negotiate() request, if any
        self._negotiation_event = None
        self._mode_set_seq = None  # seq of our own outstanding MODE_SET, if any
        self._mode_set_event = None
        self._ping_seq = None  # seq of our own outstanding /ping, if any
        self._ping_event = None
        # Set by _handle_received_samples() whenever a burst arrives (or
        # fails to even sync) WHILE a ping is outstanding - lets
        # _ping_trials() tell "nothing came back at all" apart from "a
        # reply came back but was corrupted" on a timeout, instead of
        # reporting both identically as "timed out". Reset at the start
        # of each trial.
        self._ping_last_rx_status = None
        self._negotiating = False  # reentrancy guard - see negotiate()
        self._last_rx_snr_db = None
        self._last_rx_symbol_rate = None   # symbol rate of the burst that SNR came from
        self._last_rx_quality = None

        self._apply_mode(mode_id, fec_preset)

    def _apply_mode(self, mode_id, fec_preset=None):
        """(Re)configures this station's mode/FEC - used for BOTH sending
        and receiving (see _demod_attempts()). Called once from __init__,
        and again by _handle_control_frame() once negotiate() (initiator
        side) or an incoming MODE_SET (responder side) establishes the
        session's one mode - see negotiate()'s docstring for the full
        two-phase handshake. Never touches the control channel (see
        __init__'s control_info block) - that's fixed for the station's
        whole lifetime."""
        mode_info = link.WAVEFORM_MODES[mode_id]
        self.mode_id = mode_id
        self.modulation = mode_info['modulation']
        self._symbol_rate = mode_info['symbol_rate']
        self._modulate = MODULATORS[self.modulation]
        self._demodulate = DEMODULATORS[self.modulation]
        # fec_preset defaults to the mode's own WAVEFORM_MODES entry, but can
        # be overridden independently - e.g. to use a stronger code than the
        # mode's documented default without changing WAVEFORM_MODES itself.
        self.fec_preset = fec_preset or mode_info['fec_preset']
        self._fec_generators, self._fec_k = fec.PRESETS[self.fec_preset]

        # build_fragmented_frames()'s chunk_size in send_text(). Once had
        # to shrink per mode/FEC to fit one UDP datagram; the TCP relay has
        # no per-burst ceiling, so it's simply the protocol's own limit.
        self.max_fragment_chars = link.MAX_PAYLOAD_LEN
        self._emit('link', **self.link_state())

    def _handle_message(self, text):
        if self._suppress_next_message:
            self._log(f"[rx] duplicate of the last message (already delivered) - "
                      f"the peer's ACK likely didn't make it back last time, so it retried")
            return
        self._last_delivered_seq = self._pending_message_seq
        self.stats['received_messages'] += 1
        self.stats['received_text_bytes'] += len(text.encode('utf-8'))
        self._log(f"{self.dst_id}: {text}")
        self._emit('message_rx', src=self.receiver.last_src or self.dst_id, text=text)
        if self.verbose:
            self._log("[stats]\n" + "\n".join(_link_stats_lines(self.receiver)))
        if self._on_message:
            self._on_message(text)

    def _emit(self, event_type, **fields):
        """Hand a structured event to on_event, if set. Types and fields:
          log           text
          link          see link_state()
          message_tx    id, dst, text, segments, ack
          delivery      id, acked, total, done, failed
          message_rx    src, text
          burst_rx      status, mode_id, modulation, symbol_rate, snr_db, quality,
                        fading, src, packet_type
          constellation modulation, points ([re, im] pairs, at most 300)
          tx            state ('queued' by the station; 'keyed'/'released' by a
                        radio), seconds, bursts (queued only)
          level         rms_dbfs, peak_dbfs, transmitting (a radio's input)
        Every event also has 'time' (Unix seconds). A failing handler is
        reported on stderr and otherwise ignored."""
        if self._on_event is None:
            return
        try:
            self._on_event({'type': event_type, 'time': time.time(), **fields})
        except Exception as exc:  # a display must never break the station
            print(f"[event handler error] {exc!r}", file=sys.stderr)

    def _radio_event(self, event):
        event = dict(event)
        self._emit(event.pop('type'), **event)

    def _radio_info(self):
        """The radio interface in use (name, audio devices, PTT port and
        line, host), or None off a radio."""
        iface = getattr(self, '_radio_interface', None)
        if iface is None or not isinstance(self._sim, radio.RadioTransport):
            return None
        return {key: iface.get(key) for key in ('name', 'host', 'rx_device', 'tx_device',
                                                 'ptt_port', 'ptt_line')}

    RADIO_TESTS = ('carrier', 'tone')
    TEST_TONE_HZ = 1000.0

    def radio_test(self, kind='carrier', seconds=1.0):
        """Key the radio for seconds (0.5-5): 'carrier' sends silence (does
        PTT work?), 'tone' a steady TEST_TONE_HZ tone at the TX level (for
        the other station to check its receive level). Goes through the
        normal transmit queue, so it waits for the turnaround and shows up
        in 'tx' events. Raises ValueError off a radio or for bad arguments."""
        if not isinstance(self._sim, radio.RadioTransport):
            raise ValueError('radio tests need a real radio (--radio)')
        if kind not in self.RADIO_TESTS:
            raise ValueError(f"kind must be one of {', '.join(self.RADIO_TESTS)}")
        if isinstance(seconds, bool) or not isinstance(seconds, (int, float)) or not 0.5 <= seconds <= 5:
            raise ValueError('seconds must be from 0.5 to 5')
        n = int(seconds * audio_phy.AUDIO_SAMPLE_RATE)
        if kind == 'tone':
            t = np.arange(n) / audio_phy.AUDIO_SAMPLE_RATE
            samples = np.sin(2 * np.pi * self.TEST_TONE_HZ * t)
            ramp = min(n // 2, int(0.01 * audio_phy.AUDIO_SAMPLE_RATE))
            samples[:ramp] *= np.linspace(0, 1, ramp)
            samples[-ramp:] *= np.linspace(1, 0, ramp)
        else:
            samples = np.zeros(n)
        self._log(f"[radio test] {kind} for {seconds:g} s")
        self._sim.send(audio_phy.audio_to_pcm16(samples))   # scaled to the TX level by the transport
        self._emit('tx', state='queued', bursts=0, seconds=float(seconds), test=kind)

    def abort_tx(self):
        """Stop sending the current message right away, including any
        connection-setup step still in progress - not just the current
        burst's audio. On a radio, cuts the in-progress audio short and
        releases PTT immediately instead of waiting for the rest of it
        (works on VOX too - stopping the audio is all software can do
        there, see ptt_reset()); drops anything else already queued
        behind it too. Either way (radio or simulator), also stops:
          - send_text()'s ACK/retry loop (RetryManager's policy would
            otherwise keep resending the whole message on its own,
            regardless of the abort, since a cut-short burst just looks
            lost rather than cancelled);
          - negotiate()'s probe and _announce_mode()'s confirm loop (each
            retries up to NEGOTIATE_MAX_ATTEMPTS on its own - previously
            not abortable at all, so hitting abort during negotiation
            did nothing until it ran its own course).
        Returns whether there was actually something in flight to abort."""
        self._abort_send = True
        batch_in_flight = self._batch_wait is not None
        if batch_in_flight:
            self._batch_wait['event'].set()   # wake _send_batched's wait early, not after its timeout
        if self._negotiation_event is not None:
            self._negotiation_event.set()   # wake negotiate()'s probe wait early
        if self._mode_set_event is not None:
            self._mode_set_event.set()      # wake _announce_mode()'s confirm wait early
        radio_aborted = self._sim.abort_tx() if isinstance(self._sim, radio.RadioTransport) else False
        aborted = (radio_aborted or batch_in_flight or self._negotiating
                   or (self.retry_mgr is not None and self.retry_mgr.is_pending))
        self._log('[tx] transmission aborted' if aborted else '[tx] abort requested - nothing was transmitting')
        return aborted

    def ptt_reset(self):
        """Force PTT released - for a radio stuck keyed (e.g. its USB
        device dropped mid-transmission, so the normal release never
        reached the hardware). Clears this station's own 'mid-transmission'
        state even if the serial release itself fails, so sends aren't
        stuck waiting on a turnaround that will never come. Raises
        ValueError off a radio, or on a VOX interface - it keys itself off
        audio energy, so there's no line for software to release at all."""
        if not isinstance(self._sim, radio.RadioTransport):
            raise ValueError('ptt reset needs a real radio (--radio)')
        iface = self._radio_interface or {}
        if iface.get('ptt_line') == 'vox':
            raise ValueError("no PTT line to release on a VOX interface - "
                              "it keys off audio, not software; unplug it if it's stuck keyed")
        ok = self._sim.ptt_reset(iface.get('ptt_port'), iface.get('ptt_line'))
        self._log('[ptt reset] released' if ok else
                   '[ptt reset] could not reach the PTT port - check the radio is plugged in')

    def link_state(self):
        """The station's current setup, as a 'link' event carries it."""
        return {
            'station_id': self.station_id, 'dst_id': self.dst_id, 'phy': self.phy,
            'audio_port': self.audio_port, 'mode_id': self.mode_id,
            'modulation': self.modulation, 'symbol_rate': self._symbol_rate,
            'fec': self.use_fec, 'fec_preset': self.fec_preset, 'ack': self.use_ack,
            'auto': self.auto, 'bandwidth': self.bandwidth,
            'max_symbol_rate': getattr(self, 'max_symbol_rate', None),
            'batching': self.batching, 'batch_active': self.batch_active,
            'lead_in_s': self.lead_in_s, 'max_tx_s': self.max_tx_s,
            'tx_level': getattr(self._sim, 'tx_level', None),
            'turnaround_s': getattr(self._sim, 'turnaround_s', None),
            'connected': bool(self._sim is not None and self._sim.connected),
            'radio': self._radio_info(),
            'last_rx_snr_db': getattr(self, '_last_rx_snr_db', None),
        }

    def _log(self, msg):
        self._emit('log', text=msg)
        self._trace(msg)
        if self._on_log:
            self._on_log(msg)
        else:
            print(msg, file=sys.stderr)

    def open_log_file(self, path):
        """Append everything the station logs, timestamped, to path (see
        --log-file). _trace() lines go only here, not to the terminal."""
        self._log_file = open(path, 'a', buffering=1)
        self._trace(f"=== {self.station_id} session start ===")

    def _trace(self, msg):
        f = getattr(self, '_log_file', None)
        if f is not None:
            f.write(f"{time.strftime('%H:%M:%S')} {msg}\n")

    def _carrier_for(self, symbol_rate):
        """Audio carrier for a symbol rate on this station's port."""
        return audio_phy.carrier_for(self.audio_port, symbol_rate)

    def _ceiling_for(self, bandwidth):
        """Effective max symbol rate for a --bandwidth setting: the
        narrowband ceiling (if narrow) and the audio port's (if any),
        whichever is lower; None means unlimited."""
        limits = [r for r in (NARROWBAND_MAX_SYMBOL_RATE if bandwidth == 'narrow' else None,
                              self._phy_max_symbol_rate) if r is not None]
        return min(limits) if limits else None

    def _ceiling_reason(self):
        if self._phy_max_symbol_rate is not None and self.max_symbol_rate == self._phy_max_symbol_rate:
            return f"{self.audio_port} audio port"
        return "bandwidth=narrow"

    def _reply_timeout_s(self, base_s):
        """How long to wait for a reply to the burst just sent: base_s
        plus twice its airtime - once for it to finish airing, once for a
        similar-sized reply to air back. Equals base_s for IQ. A real radio
        adds its transport's per-direction overhead (PTT, mute, detection)."""
        overhead = getattr(self._sim, 'overhead_s', 0.0)
        return base_s + 2 * self._last_tx_airtime_s + 2 * overhead

    def send_ax25(self, ax25_frame, src_call='', dst_call=''):
        """Transmit one AX.25 frame (as KISS carries it) as a single
        FMlink frame of packet type AX.25, at the current mode/FEC. No
        FMlink ACK or fragmentation: AX.25 does its own. src_call /
        dst_call go in the FMlink header (callsigns it can pack, else
        left blank) - informational, the AX.25 frame carries the real
        addresses. Returns the burst's airtime in seconds."""
        def packable(call):
            try:
                link.pack_callsign(call)
                return call
            except ValueError:
                return ''
        if len(ax25_frame) > link.MAX_PAYLOAD_LEN:
            raise ValueError(f"AX.25 frame of {len(ax25_frame)} bytes exceeds {link.MAX_PAYLOAD_LEN}")
        frame = link.build_frame(
            ax25_frame, packet_type=link.PACKET_TYPE_AX25, mode_id=self.mode_id, seq=self._seq,
            src_id=packable(src_call), dst_id=packable(dst_call))
        self._seq = (self._seq + 1) % link.SEQ_MODULUS
        self.stats['sent_ax25_frames'] = self.stats.get('sent_ax25_frames', 0) + 1
        self._transmit_frame(frame)
        return self._last_tx_airtime_s

    # -- simulator connection -----------------------------------------
    async def connect(self, sim_host, sim_port):
        """Connect to an ota_sim simulator. Registers this station's
        peer_id immediately, so a receive-only station is reachable before
        it ever sends anything."""
        self._sim = await SimClient(self.station_id, self._burst_received).connect(sim_host, sim_port)

    async def connect_radio(self, station, tx_level=0.5, capture=None, player=None, turnaround_s=None):
        """Use a radio's audio interface (a radio_stations.py station)
        instead of a simulator. capture / player replace the real audio
        in and out (fmlink_radio.SimulatedAir uses that for testing)."""
        if self.phy != 'audio':
            raise ValueError("a radio needs --phy audio")
        self._radio_interface = dict(station)   # for link_state()'s 'radio'
        abort_tx = threading.Event()   # shared with the player - see RadioTransport.abort_tx()

        def attempts():
            return [(modulation, rate, use_fec, gens, k)
                    for modulation, rate, _demod, use_fec, gens, k in self._demod_attempts()]
        self._sim = await radio.RadioTransport(
            self._burst_received, attempts, self._carrier_for,
            capture or (lambda: radio.arecord_chunks(station['rx_device'], station['rx_channels'])),
            player or radio.make_player(station, abort=abort_tx), asyncio.get_running_loop(), tx_level,
            self._log, abort_tx=abort_tx,
            trace=self._trace, on_event=self._radio_event if self._on_event else None,
            **({} if turnaround_s is None else {'turnaround_s': turnaround_s}),
        ).connect()

    def close(self):
        if self._batch_ack_timer is not None:
            self._batch_ack_timer.cancel()
            self._batch_ack_timer = None
        if self._tx_batch:
            self._flush_tx_batch()
        if self._sim is not None:
            self._sim.close()
        if getattr(self, '_log_file', None) is not None:
            self._trace("=== session end ===")
            self._log_file.close()
            self._log_file = None

    def _burst_received(self, payload):
        try:
            self._handle_received_samples(payload)
        except Exception as exc:  # a malformed/short burst shouldn't kill the station
            self._log(f"[rx error] {exc!r}")

    def _demod_attempts(self):
        """(modulation, demodulate_fn, use_fec, fec_generators, fec_k)
        tuples to try, in order, for an incoming burst: this station's
        current mode first (the common case once negotiated - both
        directions always share one mode, see negotiate()), falling back
        to the fixed CONTROL mode so a MODE_REQUEST/GRANT/SET/SET_ACK can
        always be heard no matter what data mode is currently active.
        Skipped entirely when they're already identical (e.g. before any
        negotiation has happened, mode 0 usually already IS the control
        mode)."""
        attempts = [(self.modulation, self._symbol_rate, self._demodulate, self.use_fec,
                     self._fec_generators, self._fec_k)]
        control_rate = link.WAVEFORM_MODES[CONTROL_MODE_ID]['symbol_rate']
        if (self.modulation, self._symbol_rate, self._fec_generators, self._fec_k) != \
                (self._control_modulation, control_rate, self._control_fec_generators,
                 self._control_fec_k) \
                or not self.use_fec:
            attempts.append((self._control_modulation, control_rate, self._control_demodulate, True,
                              self._control_fec_generators, self._control_fec_k))
        return attempts

    # -- RX pipeline: samples -> demod -> sync/FEC -> LinkReceiver -----
    def _symbol_recoverer(self, payload):
        """Returns recover(modulation, symbol_rate) -> (symbols, snr_db,
        marker_index) for this burst. IQ: one fixed-timing symbol stream
        for every attempt (sps=4, no symbol-rate concept), snr_db and
        marker_index None (SNR estimated blind afterwards). Audio: each
        (modulation, symbol rate) needs its own demodulation - sps, the
        correlation reference and the drift tracker's decisions all depend
        on it - cached per pair, with fmlink_audio's data-aided snr_db
        and where the frame's marker starts in the symbols."""
        if self.phy == 'iq':
            samples = np.frombuffer(payload, dtype=np.complex64)
            num_symbols = pulse.expected_symbol_count(len(samples))
            filtered = pulse.matched_filter(samples)
            offset = pulse.group_delay()
            symbols = pulse.decimate(filtered, sps=4, offset=offset)[:num_symbols]
            return lambda modulation, symbol_rate: (symbols, None, None)

        audio = audio_phy.pcm16_to_audio(payload)
        cache = {}
        timings = {}   # (modulation, symbol rate) -> the marker's sample index
        qualities = {}  # ... -> the marker correlation's sync quality (0-1)

        def recover(modulation, symbol_rate):
            if (modulation, symbol_rate) not in cache:
                bps = BITS_PER_SYMBOL[modulation]
                symbols, info = audio_phy.demodulate(
                    audio, symbol_rate, self._carrier_for(symbol_rate),
                    MODULATORS[modulation](link.AUDIO_MARKER),
                    constellation=modem._CONSTELLATIONS[modulation])
                symbols = symbols[:len(symbols) - len(symbols) % (8 // bps)]  # whole bytes
                cache[(modulation, symbol_rate)] = (symbols, info['snr_db'], info['marker_index'])
                timings[(modulation, symbol_rate)] = info['timing']
                qualities[(modulation, symbol_rate)] = info['quality']
            return cache[(modulation, symbol_rate)]
        recover.timings = timings
        recover.qualities = qualities
        return recover

    def _burst_quality(self, frames, modulation, symbols, marker_index, symbol_rate,
                       use_fec, fec_generators, fec_k):
        """fmlink_audio.burst_quality() for a decoded audio burst (average
        SNR and fading), or None if nothing decoded. A frame that passed
        CRC can be rebuilt exactly - header, payload, CRC, FEC - so its
        transmitted symbols are known end to end, and the per-symbol error
        across the whole burst is exact rather than decision-directed."""
        decoded = next(((h, p) for status, h, p in frames if status == 'ok'), None)
        if decoded is None:
            return None
        header, payload = decoded
        frame = audio_phy.frame_for_audio(link.build_frame(
            payload, **{key: value for key, value in header.items() if key not in ('payload_len',)}))
        coded = (fec.encode_frame(frame, fec_generators, fec_k, marker=link.AUDIO_MARKER)
                 if use_fec else frame)
        reference = np.asarray(MODULATORS[modulation](coded), dtype=complex)
        received = np.asarray(symbols[marker_index:marker_index + len(reference)])
        if len(received) < len(reference):
            return None
        return audio_phy.burst_quality(received, reference, symbol_rate)

    def _fading(self):
        return bool(self._last_rx_quality and self._last_rx_quality['fading'])

    def _select_mode(self):
        """(mode_id, fec_preset) for the last burst received: MODE_SNR_TABLE
        on its SNR, or - if it showed fading - FADING_MODE_SNR_TABLE on its
        whole-burst average SNR (what that table is calibrated against)."""
        if self._fading():
            return link.select_mode_for_snr(self._last_rx_quality['snr_db'],
                                            max_symbol_rate=self.max_symbol_rate,
                                            table=link.FADING_MODE_SNR_TABLE)
        # On the audio path a faster mode sees more of the channel's noise, so
        # judge the probe's SNR at each candidate's own symbol rate.
        probe_rate = self._last_rx_symbol_rate if self.phy == 'audio' else None
        return link.select_mode_for_snr(self._last_rx_snr_db, max_symbol_rate=self.max_symbol_rate,
                                        probe_symbol_rate=probe_rate)

    def _snr_note(self):
        """'~X dB', plus a fading note when the last burst showed fading."""
        note = f"~{self._last_rx_snr_db:.1f}dB"
        if self._fading():
            note += (f" (fading: {100 * self._last_rx_quality['fade_fraction']:.0f}% of the burst "
                     f"in dropouts, burst average ~{self._last_rx_quality['snr_db']:.1f}dB)")
        return note

    def _handle_received_samples(self, payload, trailing=False):
        """trailing: payload is what followed an already-decoded burst in the
        same transmission (see _handle_trailing_bursts) - stay quiet if it
        holds no burst."""
        self.stats['received_air_bytes'] += len(payload)
        recover = self._symbol_recoverer(payload)

        # Try each candidate mode until one yields an actual 'ok' frame -
        # NOT just "yields anything", since a wrong-mode demod attempt can
        # still produce plausible-looking (but CRC-failing) sync hits, and
        # stopping on those would mean a burst sent in the OTHER mode never
        # gets its real, correct-mode attempt tried at all. If nothing ever
        # produces an 'ok', fall back to the first attempt's raw results so
        # existing crc_fail/bad_length diagnostics still fire exactly once.
        #
        # A wrong-mode attempt can also outright RAISE (e.g. demodulating a
        # burst at the wrong bits/symbol count can leave demodulate_qam16's
        # bit count not a multiple of 8) rather than just failing CRC
        # cleanly - confirmed live while testing this. Each candidate is
        # therefore tried in isolation: an exception there just means THIS
        # candidate is a bad fit (exactly as informative as a clean
        # crc_fail would have been), not a reason to give up on the burst
        # entirely before ever trying the mode that actually matches.
        matched = None
        fallback = None
        for modulation, symbol_rate, demod_fn, use_fec, fec_generators, fec_k in self._demod_attempts():
            symbols, snr_db, marker_index = None, None, None
            try:
                symbols, snr_db, marker_index = recover(modulation, symbol_rate)
                recovered = demod_fn(symbols)
                # Audio: the demodulator already found the marker by
                # correlating against the samples - decode right there
                # instead of re-finding it in hard bits, where a fade
                # across the marker can fail an otherwise decodable frame.
                first_marker_bit = (None if marker_index is None
                                    else marker_index * BITS_PER_SYMBOL[modulation])
                marker = link.AUDIO_MARKER if self.phy == 'audio' else None
                found = (fec.decode_frames(recovered, fec_generators, fec_k,
                                           first_marker_bit=first_marker_bit, marker=marker)
                         if use_fec else sync.iter_frames_correlated(recovered, marker=marker))
                # An audio burst carries one frame; any burst after it in the
                # same transmission gets its own sync (_handle_trailing_bursts),
                # so don't read on into it from this burst's symbols.
                candidate = list(itertools.islice(found, 1)) if self.phy == 'audio' else list(found)
            except Exception:
                candidate = []
            attempt = (candidate, modulation, symbols, snr_db, marker_index,
                       (symbol_rate, use_fec, fec_generators, fec_k))
            if fallback is None:
                fallback = attempt
            if any(status == 'ok' for status, _, _ in candidate):
                matched = attempt
                break
        frames, matched_modulation, symbols, snr_db, marker_index, phy_params = matched or fallback

        if not frames:
            if trailing:
                return
            self._log("[rx] no frame found in this burst - link too weak to even find sync "
                      "(try a shorter --distance-km or a higher --base-snr-db on the simulator)")
            if self._ping_event is not None:
                self._ping_last_rx_status = 'no_sync'
            return

        if self.phy == 'audio':
            # Even when nothing decoded: the strongest marker can belong to a
            # burst cut off at the end of this audio, with a whole one before it.
            self._handle_earlier_bursts(payload, recover, matched_modulation, phy_params[0])

        self._last_rx_snr_db = (snr_db if snr_db is not None
                                else modem.estimate_snr_db(symbols, matched_modulation))
        self._last_rx_symbol_rate = phy_params[0]
        # Whole-burst quality incl. fading detection (audio only) - see
        # _burst_quality() and _select_mode().
        self._last_rx_quality = None
        if marker_index is not None:
            self._last_rx_quality = self._burst_quality(
                frames, matched_modulation, symbols, marker_index, *phy_params)
        if self._on_symbols:
            self._on_symbols(symbols, matched_modulation, self._last_rx_snr_db)
        if self._on_event is not None:
            ok_headers = [h for status, h, _ in frames if status == 'ok']
            quality = getattr(recover, 'qualities', {}).get((matched_modulation, phy_params[0]))
            self._emit('burst_rx', status=frames[0][0], modulation=matched_modulation,
                       symbol_rate=phy_params[0], snr_db=self._last_rx_snr_db, quality=quality,
                       fading=(self._last_rx_quality or {}).get('fading'),
                       mode_id=ok_headers[0]['mode_id'] if ok_headers else None,
                       packet_type=ok_headers[0]['packet_type'] if ok_headers else None,
                       src=link.decode_station_id(ok_headers[0]['src_id']) if ok_headers else None)
            frame_symbols = symbols
            if ok_headers and marker_index is not None and self.phy == 'audio':
                # Just the decoded frame: the tracker also samples the silence
                # after it, which would plot as a blob at the origin.
                n = (radio.burst_air_samples(matched_modulation, *phy_params,
                                             ok_headers[0]['payload_len'])
                     // audio_phy.samples_per_symbol(phy_params[0]))
                frame_symbols = symbols[marker_index:marker_index + n]
            if frame_symbols is not None and len(frame_symbols):
                step = max(1, len(frame_symbols) // 300)
                pts = np.asarray(frame_symbols[::step][:300])
                self._emit('constellation', modulation=matched_modulation,
                           points=np.round(np.stack([pts.real, pts.imag], axis=1), 3).tolist())
        if self.verbose:
            # Full explanation of what this number is/isn't (blind estimate,
            # no pilot symbols) lives once in fmlink_modem.py's
            # estimate_snr_db() docstring - repeating it on every burst
            # under --verbose was pure noise.
            self._log(f"[rx] SNR {self._snr_note()} ({matched_modulation})")

        for status, header, payload_bytes in frames:
            if status == 'ok':
                if header['packet_type'] == link.PACKET_TYPE_AX25:
                    # A KISS TNC passes every frame up, like any TNC: the host's
                    # AX.25 stack does the addressing, ACKs and ordering.
                    try:
                        ax25_frame = link.application_payload(header, payload_bytes)
                    except ValueError:
                        self.receiver.counts['bad_extension'] += 1
                        continue
                    self.stats['received_ax25_frames'] = self.stats.get('received_ax25_frames', 0) + 1
                    if self._on_ax25:
                        self._on_ax25(ax25_frame)
                    continue
                if header['packet_type'] == link.PACKET_TYPE_CONTROL:
                    try:
                        control_payload = link.application_payload(header, payload_bytes)
                    except ValueError:
                        self.receiver.counts['bad_extension'] += 1
                        continue
                    self._handle_control_frame(header, control_payload)
                    continue
                # LinkReceiver itself tracks a repeated seq as a 'dup' stat
                # but still delivers it (the right call for its other use -
                # offline analysis of a capture file, where you may want to
                # see every frame including retransmits) - a live station
                # should only ever show the user each message once, so
                # suppress on_message without touching LinkReceiver's own
                # counts/behavior. Compared against our OWN last-delivered
                # seq (not receiver.last_seq, which is overwritten by every
                # individual fragment fed, including ones that never
                # publish) - a retried multi-fragment message's LAST
                # fragment carries the same seq as the original run's last
                # fragment, which is exactly what LinkReceiver._publish()
                # uses to identify the whole reassembled message either
                # way, single-fragment or not.
                self._pending_message_seq = header['seq']
                self._suppress_next_message = (header['seq'] == self._last_delivered_seq)
                counts_before = dict(self.receiver.counts)
                self.receiver.feed_frame(header, payload_bytes)
                self._log_fragment_events(counts_before)
            else:
                self._log(f"[rx] {status} - burst not recovered "
                          f"(try --fec, a shorter --distance-km, or a higher --base-snr-db)")
                self.receiver.feed_crc_failure(status)
                if self._ping_event is not None:
                    self._ping_last_rx_status = status

        if self.phy == 'audio' and matched is not None:
            self._handle_trailing_bursts(payload, recover, matched_modulation, phy_params, frames)

    def _handle_earlier_bursts(self, payload, recover, modulation, symbol_rate):
        """The demodulator locks onto the STRONGEST marker in the audio, which
        in a batched transmission (see _handle_trailing_bursts) needn't be
        the first. Decode the audio before it first, so bursts are handled
        in the order they were sent. A lone burst has only its lead-in
        before it, under EARLIER_BURST_MIN_S, so this costs nothing then."""
        timing = recover.timings.get((modulation, symbol_rate))
        if timing is None:
            return
        sps = audio_phy.samples_per_symbol(symbol_rate)
        cut = timing - audio_phy.SPAN_SYMBOLS * sps - int(0.01 * audio_phy.AUDIO_SAMPLE_RATE)
        if cut >= EARLIER_BURST_MIN_S * audio_phy.AUDIO_SAMPLE_RATE:
            self.stats['received_air_bytes'] -= 2 * cut   # counted again below
            self._handle_received_samples(payload[:2 * cut], trailing=True)

    def _handle_trailing_bursts(self, payload, recover, modulation, phy_params, frames):
        """A transmission can carry several bursts back to back (burst
        batching). Over a real radio fmlink_radio's BurstDetector splits
        them before they get here; the simulator delivers the whole
        transmission at once. So after decoding a burst, decode whatever
        follows it in the same audio, if there's enough left to hold one."""
        timing = recover.timings.get((modulation, phy_params[0]))
        decoded = [header for status, header, _ in frames if status == 'ok']
        if timing is None or not decoded:
            return
        end = timing + radio.burst_air_samples(modulation, *phy_params, decoded[-1]['payload_len'])
        rest = payload[2 * end:]
        if len(rest) // 2 >= audio_phy.AUDIO_SAMPLE_RATE // 4:
            self.stats['received_air_bytes'] -= len(rest)   # counted again below
            self._handle_received_samples(rest, trailing=True)

    def _log_fragment_events(self, counts_before):
        """FragmentReassembler (via LinkReceiver) tracks aborted/overflowed/
        discarded fragment runs as plain counters, with no callback of its
        own - a missing fragment just leaves it waiting forever, silently,
        until a later mismatched fragment (or a fresh run starting) trips
        one of these counts. Without this, a multi-fragment message that
        loses even one fragment along the way vanishes with zero
        indication why - the single biggest reason a longer message
        'just doesn't arrive' while individual bursts look fine. Fragments
        themselves are NOT ACK/retry-tracked (see build_fragmented_frames'
        docstring), so a lost fragment's data is unrecoverable either way -
        this only makes that loss visible instead of silent."""
        c = self.receiver.counts
        if c['frag_aborted'] > counts_before['frag_aborted']:
            self._log("[rx] a multi-segment message was abandoned mid-run - a message segment "
                      "never arrived (lost/corrupted) before a later one broke the sequence. "
                      "Message segments aren't retried, so this message is unrecoverable - try "
                      "a shorter message, a stronger --fec, or a better link.")
        if c['frag_overflow'] > counts_before['frag_overflow']:
            self._log("[rx] a multi-segment message exceeded the segment-count safety limit "
                      "without completing - abandoned.")
        if c['frag_discarded'] > counts_before['frag_discarded']:
            self._log("[rx] ignored a stray message segment that didn't match any message in "
                      "progress (wrong sequence/index/source - likely a symptom of an earlier "
                      "lost segment).")

    def _handle_control_frame(self, header, payload):
        """Dispatches a decoded PACKET_TYPE_CONTROL frame - see
        fmlink_link.py's CONTROL_OP_* constants and this class's
        negotiate() for the full two-phase handshake (probe so the
        initiator has something to measure, then an authoritative
        MODE_SET both stations end up sharing)."""
        try:
            parsed = link.parse_control_payload(payload)
        except ValueError as exc:
            self._log(f"[negotiate] ignoring malformed Control frame: {exc}")
            return

        if parsed['op'] == link.CONTROL_OP_MODE_REQUEST:
            # Phase 1 reply: purely something for the requester to measure
            # (self._last_rx_snr_db was already updated off THIS frame by
            # _handle_received_samples before this dispatch). Still
            # computes/logs an opinion for visibility, but does NOT apply
            # anything here - only an eventual MODE_SET is authoritative.
            # Respects OUR OWN --bandwidth ceiling even though this reply
            # is non-binding, so the logged opinion doesn't suggest a mode
            # this station wouldn't actually be willing to use itself.
            proposed_mode_id, proposed_fec_preset = self._select_mode()
            grant = link.build_mode_grant_frame(
                header['seq'], proposed_mode_id, proposed_fec_preset, self._last_rx_snr_db,
                capabilities=self._capabilities(),
                mode_id=CONTROL_MODE_ID, src_id=self.station_id.encode(),
                dst_id=self.dst_id.encode(),
            )
            self._transmit_control_frame(grant)
            self._log(f"[negotiate] {self.dst_id} probed the link (estimated their SNR "
                      f"{self._snr_note()}) - replied so they can measure us "
                      f"(our own, non-authoritative opinion: "
                      f"{link.format_mode(proposed_mode_id)}/{proposed_fec_preset})")
            return

        if parsed['op'] == link.CONTROL_OP_MODE_GRANT:
            if self._negotiation_event is None or header['seq'] != self._negotiation_seq:
                return  # stale/unmatched reply (e.g. a retried request's earlier reply) - ignore
            self._set_peer_capabilities(parsed['capabilities'])
            # self._last_rx_snr_db is OUR OWN measurement of this frame -
            # negotiate() decides from that, not from parsed['mode_id']/
            # fec_preset (the peer's own opinion, logged only).
            self._log(f"[negotiate] measured {self.dst_id}'s reply at "
                      f"{self._snr_note()} (their own, non-authoritative opinion: "
                      f"{link.format_mode(parsed['mode_id'])}/{parsed['fec_preset']})")
            self._negotiation_event.set()
            return

        if parsed['op'] == link.CONTROL_OP_MODE_SET:
            # The peer initiated and measured its own link to us - adopt
            # its decision for BOTH directions, and mark ourselves as
            # already negotiated so our own first send later doesn't
            # redundantly re-negotiate and second-guess an already-
            # established session mode.
            # A negotiated MODE_SET always carries a real, calibrated FEC
            # preset (select_mode_for_snr() never returns "no FEC") - so
            # adopting one means actually USING FEC, not just remembering
            # its preset name for later. Without this, a station that
            # started with FEC off (no --fec/--auto) would silently keep
            # sending/expecting unencoded frames after "adopting" a
            # negotiated mode, while the peer (which measured/chose this
            # preset) sends FEC-encoded ones - every burst then fails to
            # decode despite negotiate() having just reported success.
            self.use_fec = True
            self._apply_mode(parsed['mode_id'], parsed['fec_preset'])
            self._set_peer_capabilities(parsed['capabilities'])
            self._auto_negotiate_done = True
            ack = link.build_mode_set_ack_frame(
                header['seq'], mode_id=CONTROL_MODE_ID, src_id=self.station_id.encode(),
                dst_id=self.dst_id.encode())
            self._transmit_control_frame(ack)
            self._log(f"[negotiate] {self.dst_id} set the link to "
                      f"{link.format_mode(parsed['mode_id'])}/{parsed['fec_preset']} - adopted")
            return

        if parsed['op'] == link.CONTROL_OP_MODE_SET_ACK:
            if self._mode_set_event is None or header['seq'] != self._mode_set_seq:
                return  # stale/unmatched ack - ignore
            self._mode_set_event.set()
            return

        if parsed['op'] == link.CONTROL_OP_PING:
            # Reply at THIS station's current active mode (not the fixed
            # control mode) - /ping and /ping survey exist specifically to
            # measure real round-trip behavior at whatever mode is in use,
            # see _ping_trials()/_transmit_frame() (default = current mode).
            pong = link.build_pong_frame(
                header['seq'], mode_id=self.mode_id, src_id=self.station_id.encode(),
                dst_id=self.dst_id.encode())
            self._transmit_frame(pong)
            return

        if parsed['op'] == link.CONTROL_OP_PONG:
            if self._ping_event is None or header['seq'] != self._ping_seq:
                return  # stale/unmatched pong - ignore
            self._ping_event.set()

    async def negotiate(self):
        """Two-phase handshake, run by whichever station has a message
        ready first (see send_text()) - or explicitly via /renegotiate:
        (1) probe the peer, since a station can only ever measure signals
        arriving AT it, never what it sends - this station has nothing to
        measure until the peer replies; (2) having now measured its OWN
        reception of that reply, pick a mode/FEC (fmlink_link.py's
        MODE_SNR_TABLE/select_mode_for_snr()) and authoritatively tell
        the peer to use it too, via _announce_mode() - both stations end
        up on the SAME mode for BOTH directions, not two independently-
        chosen ones (see fmlink_link.py's CONTROL_OP_* module comment
        for the full rationale). Session-scoped: call once before the
        first send_text() (already done automatically - see send_text()),
        or again at any time via /renegotiate; not continuous. Known gap:
        if both stations happen to get their own first message to send
        within the same handshake window, both may start this as their
        own initiator concurrently - not handled (no tie-breaking). A
        non-responding peer at either phase is non-fatal: logs a warning
        and leaves (or proceeds with) the current mode/FEC. Guarded
        against overlapping calls (self._negotiating) - a second call
        while one's already in flight is a no-op, not a second concurrent
        handshake stomping on the first's state."""
        if self._negotiating:
            self._log("[negotiate] already negotiating - ignoring overlapping call")
            return
        self._negotiating = True
        self._abort_send = False   # a stale abort from before this handshake started mustn't kill it
        try:
            # -- Phase 1: probe, so we have something of the peer's to measure --
            seq = self._seq
            self._seq = (self._seq + 1) % link.SEQ_MODULUS
            self._negotiation_seq = seq
            self._negotiation_event = asyncio.Event()

            request = link.build_mode_request_frame(
                seq, mode_id=CONTROL_MODE_ID, src_id=self.station_id.encode(),
                dst_id=self.dst_id.encode())

            probed = aborted = False
            for attempt in range(NEGOTIATE_MAX_ATTEMPTS):
                if self._abort_send:
                    aborted = True
                    break
                self._transmit_control_frame(request)
                try:
                    await asyncio.wait_for(self._negotiation_event.wait(),
                                            timeout=self._reply_timeout_s(RETRY_POLL_INTERVAL_S * 10))
                    if self._abort_send:   # abort_tx() wakes this event too, not just a real reply
                        aborted = True
                        break
                    probed = True
                    break
                except asyncio.TimeoutError:
                    if self.verbose:
                        self._log(f"[negotiate] no response yet (attempt {attempt + 1}/"
                                  f"{NEGOTIATE_MAX_ATTEMPTS}), retrying")

            self._negotiation_seq = None
            self._negotiation_event = None

            if aborted:
                self._log("[negotiate] aborted - not retrying")
                return
            if not probed:
                self._log(f"[negotiate] {self.dst_id} did not respond after "
                          f"{NEGOTIATE_MAX_ATTEMPTS} attempts - keeping "
                          f"{link.format_mode(self.mode_id)}/{self.fec_preset}")
                return

            # -- Decide from OUR OWN measurement, then tell the peer (phase 2) --
            mode_id, fec_preset = self._select_mode()
            self._log(f"[negotiate] measured our own link at {self._snr_note()} - "
                      f"setting both directions to {link.format_mode(mode_id)}/{fec_preset}")
            # See the matching comment on the CONTROL_OP_MODE_SET handler -
            # select_mode_for_snr() always returns a real FEC preset, so
            # acting on one means actually enabling FEC, not just applying
            # its preset name.
            self.use_fec = True
            await self._announce_mode(mode_id, fec_preset)
        finally:
            self._negotiating = False

    # -- settings changed while running (fmlink_web, /commands) -----
    def _mode_not_allowed(self, mode_id):
        """Why mode_id can't be used now (a str), or None if it can."""
        if mode_id not in link.WAVEFORM_MODES:
            return f"{mode_id!r} is not a Waveform Mode ID"
        symbol_rate = link.WAVEFORM_MODES[mode_id]['symbol_rate']
        if self.max_symbol_rate is not None and symbol_rate > self.max_symbol_rate:
            return (f"{link.format_mode(mode_id)} needs {symbol_rate} sym/s, over the "
                    f"{self._ceiling_reason()} ceiling of {self.max_symbol_rate} sym/s")
        return None

    def _check_settings(self, changes):
        """ValueError (with every problem) unless all of changes can apply."""
        problems = []
        radio_only = ('tx_level', 'turnaround_s')

        def number(key, low, high):
            value = changes[key]
            if isinstance(value, bool) or not isinstance(value, (int, float)) \
                    or not low <= value <= high:
                problems.append(f"{key} must be a number from {low:g} to {high:g}")

        for key in changes:
            if key not in SETTINGS:
                problems.append(f"unknown setting {key!r} (one of {', '.join(SETTINGS)})")
        for key in ('station_id', 'dst_id'):
            if key in changes:
                value = changes[key]
                try:
                    if not isinstance(value, str) or not value.strip():
                        raise ValueError('must not be empty')
                    link.pack_callsign(value.strip().upper())
                except ValueError as exc:
                    problems.append(f"{key}: {exc}")
        if 'mode_id' in changes:
            why = (self._mode_not_allowed(changes['mode_id'])
                   if isinstance(changes['mode_id'], int) and not isinstance(changes['mode_id'], bool)
                   else f"{changes['mode_id']!r} is not a Waveform Mode ID")
            if why:
                problems.append(f"mode_id: {why}")
        if 'fec_preset' in changes and changes['fec_preset'] not in fec.PRESETS:
            problems.append(f"fec_preset must be one of {', '.join(sorted(fec.PRESETS))}")
        if 'bandwidth' in changes and changes['bandwidth'] not in ('narrow', 'wide'):
            problems.append("bandwidth must be 'narrow' or 'wide'")
        for key in ('ack', 'auto', 'batching'):
            if key in changes and not isinstance(changes[key], bool):
                problems.append(f"{key} must be true or false")
        if 'lead_in_s' in changes:
            number('lead_in_s', 0, 2)
            if self.phy != 'audio':
                problems.append("lead_in_s only applies to the audio PHY")
        if 'tx_level' in changes:
            number('tx_level', 0.01, 1)
        if 'turnaround_s' in changes:
            number('turnaround_s', 0, 10)
        if 'max_tx_s' in changes:
            number('max_tx_s', 1, 300)
        if any(key in changes for key in radio_only) and not isinstance(self._sim, radio.RadioTransport):
            problems.append(f"{' and '.join(k for k in radio_only if k in changes)} "
                            f"only apply to a real radio (--radio)")
        if problems:
            raise ValueError('; '.join(problems))

    async def update_settings(self, **changes):
        """Change settings while running: any of SETTINGS. All are checked
        first - a ValueError naming every problem, and nothing applied, if
        one is invalid. Mode and FEC changes are announced to the peer (as
        /mode and /fec do); so is a batching change, once a session with the
        peer exists, so both stations agree on it. Changing either callsign
        (station_id, dst_id) forgets the peer's capabilities and the
        negotiated session, so the next message negotiates afresh. Emits a
        'link' event and returns link_state()."""
        self._check_settings(changes)
        for key in ('station_id', 'dst_id'):
            if key in changes:
                changes[key] = changes[key].strip().upper()
        new_identity = any(key in changes and changes[key] != getattr(self, key)
                           for key in ('station_id', 'dst_id'))
        if 'station_id' in changes:
            self.station_id = changes['station_id']
            self.receiver.station_id = self.station_id
        if 'dst_id' in changes:
            self.dst_id = changes['dst_id']
        if new_identity:
            # A different station pair: what we know about the peer (its
            # capabilities, the negotiated mode) no longer applies, so the
            # next message negotiates afresh (with --auto).
            self._peer_capabilities = 0
            self.receiver.selective = False
            self._auto_negotiate_done = False
        if 'bandwidth' in changes:
            self.bandwidth = changes['bandwidth']
            self.max_symbol_rate = self._ceiling_for(self.bandwidth)
        if 'ack' in changes:
            self.use_ack = changes['ack']
            if self.use_ack and self.retry_mgr is None:
                self.retry_mgr = link.RetryManager()
        if 'auto' in changes:
            self.auto = changes['auto']
            if self.auto:
                self._auto_negotiate_done = False
        if 'lead_in_s' in changes:
            self.lead_in_s = float(changes['lead_in_s'])
        if 'tx_level' in changes:
            self._sim.tx_level = float(changes['tx_level'])
        if 'turnaround_s' in changes:
            self._sim.turnaround_s = float(changes['turnaround_s'])
        if 'max_tx_s' in changes:
            self.max_tx_s = float(changes['max_tx_s'])
        batching_changed = 'batching' in changes and changes['batching'] != self.batching
        if 'batching' in changes:
            self.batching = changes['batching']
            self.receiver.selective = self.batch_active
        if 'mode_id' in changes or 'fec_preset' in changes:
            if 'fec_preset' in changes:
                self.use_fec = True
            await self._announce_mode(changes.get('mode_id', self.mode_id),
                                      changes.get('fec_preset', self.fec_preset if
                                                  'mode_id' not in changes else None))
            self._auto_negotiate_done = True
        elif batching_changed and self._auto_negotiate_done:
            await self._announce_mode(self.mode_id, self.fec_preset)   # carries the new capabilities
        changed = ', '.join(f"{key}={value}" for key, value in changes.items())
        self._log(f"[settings] {changed}")
        state = self.link_state()
        self._emit('link', **state)
        return state

    async def _announce_mode(self, mode_id, fec_preset=None):
        """Applies mode_id/fec_preset to THIS station immediately, then
        authoritatively tells the peer to do the same (MODE_SET, retried
        until MODE_SET_ACK confirms) - negotiate()'s phase 2, factored out
        so it's reusable anywhere a mode/FEC needs to be EXPLICITLY chosen
        (not one picked from select_mode_for_snr()) and communicated to
        the peer: ping_survey() (switching through every mode to test it
        for real) and the /mode, /fec commands (a manual override) both
        go through this. A lost/unconfirmed MODE_SET could otherwise
        leave the two stations on different modes, which earlier live-
        testing showed goes badly.
        Returns True if the peer confirmed, False if it never did (the
        local application happens either way - proceeding anyway is the
        right call: a peer that never confirms is either not listening
        or doesn't support this, and there's nothing better to fall back
        to)."""
        self._apply_mode(mode_id, fec_preset)

        seq = self._seq
        self._seq = (self._seq + 1) % link.SEQ_MODULUS
        self._mode_set_seq = seq
        self._mode_set_event = asyncio.Event()

        set_frame = link.build_mode_set_frame(
            seq, mode_id, self.fec_preset, capabilities=self._capabilities(), mode_id=CONTROL_MODE_ID,
            src_id=self.station_id.encode(), dst_id=self.dst_id.encode())

        confirmed = aborted = False
        for attempt in range(NEGOTIATE_MAX_ATTEMPTS):
            if self._abort_send:
                aborted = True
                break
            self._transmit_control_frame(set_frame)
            try:
                await asyncio.wait_for(self._mode_set_event.wait(),
                                        timeout=self._reply_timeout_s(RETRY_POLL_INTERVAL_S * 10))
                if self._abort_send:   # abort_tx() wakes this event too, not just a real confirm
                    aborted = True
                    break
                confirmed = True
                break
            except asyncio.TimeoutError:
                if self.verbose:
                    self._log(f"[negotiate] {self.dst_id} hasn't confirmed "
                              f"{link.format_mode(mode_id)}/{self.fec_preset} yet "
                              f"(attempt {attempt + 1}/{NEGOTIATE_MAX_ATTEMPTS}), retrying")

        self._mode_set_seq = None
        self._mode_set_event = None

        if confirmed:
            self._log(f"[negotiate] {self.dst_id} confirmed - both directions now "
                      f"{link.format_mode(mode_id)}/{self.fec_preset}")
        elif aborted:
            self._log("[negotiate] aborted - not retrying")
        else:
            self._log(f"[negotiate] {self.dst_id} never confirmed "
                      f"{link.format_mode(mode_id)}/{self.fec_preset} after "
                      f"{NEGOTIATE_MAX_ATTEMPTS} attempts - proceeding anyway on our end")
        return confirmed

    async def _ping_trials(self, count=PING_TRIAL_COUNT):
        """Runs `count` ping/pong round trips at whatever mode is
        CURRENTLY active (no mode-switching here - see ping()/
        ping_survey() for that). Each trial is a single attempt with its
        own short timeout - a lost ping is recorded as a failure for
        that trial, not retried within it, matching a real `ping` tool's
        semantics rather than the ACK/negotiate retry-until-success
        pattern used elsewhere in this file.

        Returns (results, summary_line); results is a list of one dict
        per trial: {'ok': bool, 'rtt_s': float|None, 'snr_db': float|None,
        'evm_percent': float|None, 'burst_bytes': int, 'failure_reason':
        str|None}. burst_bytes is always set (the ping itself is sent
        regardless of outcome, and is the same size every trial - mode/
        FEC/payload don't change within one call); the rest are only set
        on success (or, for failure_reason, only on failure).
        failure_reason distinguishes a genuine timeout - nothing arrived
        at all ('no_reply') - from a reply that DID arrive but couldn't
        be used ('no_sync', or a decode status like 'crc_fail'/
        'bad_length'/'truncated') - see _handle_received_samples()'s
        _ping_last_rx_status hook. This is an approximation: it
        attributes ANY RX failure seen while this ping is outstanding to
        the ping itself, which is usually right (nothing else is
        normally in flight during a ping trial) but isn't a guarantee in
        a busier session."""
        results = []
        for i in range(count):
            seq = self._seq
            self._seq = (self._seq + 1) % link.SEQ_MODULUS
            self._ping_seq = seq
            self._ping_event = asyncio.Event()
            self._ping_last_rx_status = None

            ping_frame = link.build_ping_frame(
                seq, mode_id=self.mode_id, src_id=self.station_id.encode(),
                dst_id=self.dst_id.encode())
            air_bytes_before = self.stats['sent_air_bytes']
            started_at = time.monotonic()
            self._transmit_frame(ping_frame)
            burst_bytes = self.stats['sent_air_bytes'] - air_bytes_before
            try:
                await asyncio.wait_for(self._ping_event.wait(),
                                       timeout=self._reply_timeout_s(PING_TIMEOUT_S))
                rtt_s = time.monotonic() - started_at
                snr_db = self._last_rx_snr_db
                evm_percent = _snr_db_to_evm_percent(snr_db)
                results.append({'ok': True, 'rtt_s': rtt_s, 'snr_db': snr_db,
                                 'evm_percent': evm_percent, 'burst_bytes': burst_bytes,
                                 'failure_reason': None})
                if self.verbose:
                    self._log(f"[ping] {i + 1}/{count}: {rtt_s * 1000:.0f}ms, "
                              f"SNR ~{snr_db:.1f}dB (EVM ~{evm_percent:.1f}%)")
            except asyncio.TimeoutError:
                reason = self._ping_last_rx_status or 'no_reply'
                results.append({'ok': False, 'rtt_s': None, 'snr_db': None,
                                 'evm_percent': None, 'burst_bytes': burst_bytes,
                                 'failure_reason': reason})
                if self.verbose:
                    self._log(f"[ping] {i + 1}/{count}: failed ({reason})")
            finally:
                self._ping_seq = None
                self._ping_event = None
                self._ping_last_rx_status = None

        burst_bytes = results[0]['burst_bytes'] if results else 0
        successes = [r for r in results if r['ok']]
        if successes:
            rtts_ms = [r['rtt_s'] * 1000 for r in successes]
            avg_rtt_ms = sum(rtts_ms) / len(rtts_ms)
            avg_snr = sum(r['snr_db'] for r in successes) / len(successes)
            avg_evm = sum(r['evm_percent'] for r in successes) / len(successes)
            rtt_range = f"{min(rtts_ms):.0f}-{max(rtts_ms):.0f}ms" if len(rtts_ms) > 1 \
                else f"{rtts_ms[0]:.0f}ms"
            summary = (f"{len(successes)}/{count} ok, RTT {rtt_range} (avg {avg_rtt_ms:.0f}ms), "
                       f"SNR ~{avg_snr:.1f}dB (EVM ~{avg_evm:.1f}%), {burst_bytes}B/burst")
        else:
            summary = f"0/{count} ok, {burst_bytes}B/burst"

        failures = [r for r in results if not r['ok']]
        if failures:
            reason_counts = {}
            for r in failures:
                reason_counts[r['failure_reason']] = reason_counts.get(r['failure_reason'], 0) + 1
            reasons = ', '.join(f"{n} {reason}" for reason, n in sorted(reason_counts.items()))
            summary += f", {len(failures)} failed ({reasons})"

        return results, summary

    async def ping(self):
        """/ping: a quick round-trip timing/quality check at the
        CURRENTLY active mode - see _ping_trials(). To really test every
        mode instead of just this one, see ping_survey()."""
        self._log(f"[ping] testing {link.format_mode(self.mode_id)}/{self.fec_preset} "
                  f"against {self.dst_id}...")
        _, summary = await self._ping_trials()
        self._log(f"[ping] {summary}")

    async def ping_survey(self):
        """/ping survey: really tests every waveform mode this station is
        willing to use against the peer, one at a time - not predicted
        from a single measurement (see MODE_SNR_TABLE's own comment for
        why that's unreliable under fading). Respects --bandwidth: narrow
        only tests modes at or below NARROWBAND_MAX_SYMBOL_RATE (there's
        no point surveying a mode this station won't ever actually pick
        or be willing to use) - unlike --auto's ceiling, which only
        constrains automatic selection, the survey's whole point is
        showing real performance for modes actually in play, so it
        follows the same ceiling rather than testing modes off-limits
        under the current deployment. Each mode is actually switched to
        on BOTH stations first (_announce_mode()'s normal confirmed
        MODE_SET/MODE_SET_ACK exchange - the same mechanism negotiate()
        uses, just with an explicitly chosen mode instead of one picked
        from the SNR table) before testing it for real, so this needs no
        new "guess what mode an unexpected burst might be" machinery on
        the receive side. Restores the original mode afterward and logs a
        final consolidated summary of every mode tested together (see
        _ping_survey_summary()) - the live per-mode rows printed during
        the survey scroll away in a longer session, so this is the
        look-back-at-everything-at-once view. Takes several seconds (a
        confirmed mode switch plus PING_TRIAL_COUNT round trips, per
        mode). Known limitation: a real chat message sent by either
        operator during an active survey would be misinterpreted, since
        the active mode is being changed underneath it - not guarded
        against."""
        original_mode_id, original_fec_preset = self.mode_id, self.fec_preset
        mode_ids = sorted(link.WAVEFORM_MODES)
        if self.max_symbol_rate is not None:
            mode_ids = [m for m in mode_ids
                        if link.WAVEFORM_MODES[m]['symbol_rate'] <= self.max_symbol_rate]
        scope = f"modes at or below {self.max_symbol_rate} sym/s" \
            if self.max_symbol_rate is not None else "all modes"
        self._log(f"[ping] surveying {scope} against {self.dst_id} "
                  f"({PING_TRIAL_COUNT} trials each)...")
        rows = []
        for mode_id in mode_ids:
            await self._announce_mode(mode_id)
            results, summary = await self._ping_trials()
            self._log(f"[ping]   {link.format_mode(mode_id):<28} {summary}")
            rows.append((mode_id, results, summary))

        await self._announce_mode(original_mode_id, original_fec_preset)
        self._log(f"[ping] survey complete - back to {link.format_mode(self.mode_id)}/"
                  f"{self.fec_preset}")
        self._log(_ping_survey_summary(rows))

    # -- TX pipeline: frame bytes -> FEC -> modulate -> pulse-shape -----
    def _transmit_frame(self, frame_bytes, modulate_fn=None, use_fec=None,
                         fec_generators=None, fec_k=None, symbol_rate=None):
        """Defaults to the station's current DATA mode/FEC. Control frames
        (see _transmit_control_frame) pass the fixed control-channel
        modulate/FEC/symbol rate instead, reusing this same send/stats
        logic rather than duplicating it."""
        modulate_fn = modulate_fn or self._modulate
        symbol_rate = symbol_rate or self._symbol_rate
        use_fec = self.use_fec if use_fec is None else use_fec
        fec_generators = self._fec_generators if fec_generators is None else fec_generators
        fec_k = self._fec_k if fec_k is None else fec_k

        marker = None
        if self.phy == 'audio':
            frame_bytes, marker = audio_phy.frame_for_audio(frame_bytes), link.AUDIO_MARKER
        encoded = (fec.encode_frame(frame_bytes, fec_generators, fec_k, marker=marker)
                   if use_fec else frame_bytes)
        symbols = modulate_fn(encoded)
        if self.phy == 'audio':
            samples = audio_phy.modulate(symbols, symbol_rate, self._carrier_for(symbol_rate),
                                         lead_in_s=self.lead_in_s)
            out = audio_phy.audio_to_pcm16(samples)
            airtime_s = len(samples) / audio_phy.AUDIO_SAMPLE_RATE
        else:
            samples = pulse.pulse_shape(symbols)
            out = samples.astype(np.complex64).tobytes()
            airtime_s = 0.0
        if self._sim is None or not self._sim.connected:
            self._log("[tx error] not connected to the simulator - burst NOT sent")
            return
        if self.phy == 'audio':
            self._queue_burst(out, int(round(self.lead_in_s * audio_phy.AUDIO_SAMPLE_RATE)))
        else:
            self._sim.send(out)
            self._emit('tx', state='queued', bursts=1, seconds=0.0)
        self._last_tx_airtime_s = airtime_s
        self.stats['sent_air_bytes'] += len(out)

    def _queue_burst(self, pcm, lead_samples):
        """Hold an audio burst for BATCH_COLLECT_S so any sent right after it
        join the same transmission (see BATCH_COLLECT_S)."""
        self._tx_batch.append((pcm, lead_samples))
        if self._tx_flush is not None:
            return
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            self._flush_tx_batch()  # no event loop to wait on: send now
            return
        self._tx_flush = loop.call_later(BATCH_COLLECT_S, self._flush_tx_batch)

    def _flush_tx_batch(self):
        """Send the queued bursts, as few transmissions as max_tx_s allows."""
        if self._tx_flush is not None:
            self._tx_flush.cancel()
        self._tx_flush = None
        bursts, self._tx_batch = self._tx_batch, []
        if not bursts:
            return
        rate = audio_phy.AUDIO_SAMPLE_RATE
        gap = bytes(2 * int(round(BATCH_GAP_S * rate)))
        transmissions, current = [], b''
        for pcm, lead_samples in bursts:
            if not current:
                current = pcm
                continue
            follow = gap + pcm[2 * lead_samples:]   # no lead-in: the radio is already keyed
            if (len(current) + len(follow)) / 2 / rate > self.max_tx_s:
                transmissions.append(current)
                current = pcm
            else:
                current += follow
        transmissions.append(current)
        if len(bursts) > 1:
            self._trace(f"[tx] batched {len(bursts)} bursts into {len(transmissions)} transmission(s)")
        self._emit('tx', state='queued', bursts=len(bursts),
                   seconds=round(sum(len(p) for p in transmissions) / 2 / rate, 2))
        for pcm in transmissions:
            if self._sim is None or not self._sim.connected:
                self._log("[tx error] not connected - burst NOT sent")
                return
            self._sim.send(pcm)

    def _transmit_control_frame(self, frame_bytes):
        self._transmit_frame(frame_bytes, modulate_fn=self._control_modulate, use_fec=True,
                              fec_generators=self._control_fec_generators,
                              fec_k=self._control_fec_k,
                              symbol_rate=link.WAVEFORM_MODES[CONTROL_MODE_ID]['symbol_rate'])

    async def send_text(self, text):
        """Build, FEC-encode (if enabled), modulate, pulse-shape, and
        transmit one message. Longer-than-max_fragment_chars messages
        auto-split into independent bursts (build_fragmented_frames()'s
        existing semantics - each fragment is its own frame/burst).

        With --ack, fragments are sent stop-and-wait: each one is
        transmitted and its OWN ACK awaited (with retry) before the next
        is sent, so a lost fragment only costs that fragment a retry, not
        the whole message - see fmlink_link.py's LinkReceiver, which
        acks every fragment individually as it arrives, not just the last
        one. If any single fragment exhausts its retries, the remaining
        fragments aren't sent - a still-incomplete message isn't worth
        the extra channel traffic once one piece has already failed.

        With --auto, THIS station's very first send_text() call triggers
        negotiate() first (before building/transmitting anything else),
        exactly once for the whole session - see self._auto_negotiate_done.
        Deliberately not run any earlier than this (e.g. not eagerly at
        startup): a station with nothing to send yet should stay silent
        and just listen, only transmitting once it actually has a message
        to deliver. This is also why a purely receiving station (one that
        never calls send_text() itself) never negotiates its OWN sending
        mode at all - it only ever responds to what it hears (see
        _handle_control_frame), which needs no negotiate() call of its
        own. Attempted once regardless of outcome - a peer that never
        responds isn't retried on every subsequent send, matching --auto's
        setup-only design."""
        self._abort_send = False   # a stale abort from before this message existed mustn't kill it
        if self.auto and not self._auto_negotiate_done:
            self._auto_negotiate_done = True
            self._log(f"[negotiate] have a message to send - negotiating with {self.dst_id} first")
            await self.negotiate()
            if self._abort_send:
                self._log("[tx] message aborted during negotiation - not sending")
                return
            self._log(_mode_banner(self.station_id, self))

        text_bytes = text.encode('utf-8')
        flags = link.FLAG_ACK_REQUESTED if self.use_ack else 0
        frames, self._seq = link.build_fragmented_frames(
            text_bytes, seq_start=self._seq, mode_id=self.mode_id,
            chunk_size=self.max_fragment_chars,
            flags=flags, src_id=self.station_id.encode(), dst_id=self.dst_id.encode(),
        )
        first_seq = (self._seq - len(frames)) % link.SEQ_MODULUS
        self._message_ids += 1
        message_id = self._message_ids
        self._emit('message_tx', id=message_id, dst=self.dst_id, text=text,
                   segments=len(frames), ack=self.use_ack)

        self.stats['sent_messages'] += 1
        self.stats['sent_text_bytes'] += len(text_bytes)
        self.stats['sent_fragments'] += len(frames)
        air_bytes_before = self.stats['sent_air_bytes']

        if not self.use_ack:
            for frame in frames:
                self._transmit_frame(frame)
            self._emit('delivery', id=message_id, acked=None, total=len(frames), done=True,
                       failed=False)
            if self.verbose:
                air_bytes = self.stats['sent_air_bytes'] - air_bytes_before
                self._log(f"[stats] sent {_human_size(len(text_bytes))} text -> "
                          f"{len(frames)} message segment(s), {_human_size(air_bytes)} on-air "
                          f"(no --ack: no delivery confirmation)")
            return

        started_at = time.monotonic()
        if self.batch_active and len(frames) > 1:
            # The same segments without the ACK request, for all but the
            # last of each batch (see _send_batched).
            plain, _ = link.build_fragmented_frames(
                text_bytes, seq_start=first_seq, mode_id=self.mode_id,
                chunk_size=self.max_fragment_chars,
                src_id=self.station_id.encode(), dst_id=self.dst_id.encode(),
            )
            if not await self._send_batched(first_seq, frames, plain, message_id):
                self._emit('delivery', id=message_id, acked=None, total=len(frames), done=True,
                           failed=True)
                return
        else:
            for i, frame in enumerate(frames):
                seq = (first_seq + i) % link.SEQ_MODULUS
                if not await self._send_with_retry(seq, frame):
                    self._log(f"[ack] gave up on message segment {i + 1}/{len(frames)} (seq {seq}) - "
                              f"message incomplete, aborting remaining segments")
                    self._emit('delivery', id=message_id, acked=i, total=len(frames), done=True,
                               failed=True)
                    return
                self._emit('delivery', id=message_id, acked=i + 1, total=len(frames),
                           done=i + 1 == len(frames), failed=False)
                if self.verbose and len(frames) > 1:
                    self._log(f"[ack] message segment {i + 1}/{len(frames)} delivered")

        elapsed = time.monotonic() - started_at
        note = ""
        if self.verbose:
            air_bytes = self.stats['sent_air_bytes'] - air_bytes_before
            bps = (len(text_bytes) * 8 / elapsed) if elapsed > 0 else 0
            note = (f" ({_human_size(len(text_bytes))} text / {_human_size(air_bytes)} on-air "
                    f"in {elapsed:.2f}s, {bps:.0f} bps text-level)")
        self._log(f"[ack] delivered - {len(frames)} message segment(s) acknowledged by "
                  f"{self.dst_id} (mode {self.mode_id}/{self.modulation}, {self.fec_preset}){note}")

    # -- ACK/retry ------------------------------------------------------
    def _on_ack_needed(self, seq):
        ack_frame = link.build_ack_frame(
            seq, mode_id=self.mode_id, src_id=self.station_id.encode(),
            dst_id=self.dst_id.encode(),
        )
        self._transmit_frame(ack_frame)

    def _on_ack_received(self, seq):
        if self.retry_mgr:
            self.retry_mgr.note_ack(seq)

    # -- burst batching with selective ACKs (BURST_BATCHING_PROPOSAL.md) --
    def _capabilities(self):
        return link.CAP_BATCH if self.batching else 0

    def _set_peer_capabilities(self, capabilities):
        self._peer_capabilities = capabilities
        self.receiver.selective = self.batch_active
        self._emit('link', **self.link_state())
        if self.verbose:
            self._log(f"[negotiate] batching {'on' if self.batch_active else 'off'} "
                      f"(peer {'offers' if capabilities & link.CAP_BATCH else 'does not offer'} it)")

    @property
    def batch_active(self):
        """Both stations offered batching when they last negotiated."""
        return bool(self.batching and self._peer_capabilities & link.CAP_BATCH)

    def _payload_airtime_s(self, payload_len):
        """Airtime of one data burst of payload_len bytes at the current mode,
        lead-in included (0 on the IQ PHY, which has no airtime)."""
        if self.phy != 'audio':
            return 0.0
        samples = radio.burst_air_samples(self.modulation, self._symbol_rate, self.use_fec,
                                          self._fec_generators, self._fec_k, payload_len)
        return self.lead_in_s + samples / audio_phy.AUDIO_SAMPLE_RATE

    def _batch_quiet_s(self):
        """How long a receiver waits after a batched segment before deciding
        the batch is over: a full segment's airtime plus the transport's
        overhead and a margin."""
        return (self._payload_airtime_s(link.MAX_PAYLOAD_LEN)
                + 2 * getattr(self._sim, 'overhead_s', 0.0) + 1.0)

    async def _send_batched(self, first_seq, acked_frames, plain_frames, message_id=None):
        """Send a message's segments in batches - as many per transmission as
        max_tx_s allows, only the last asking for an ACK - and resend just
        the ones the selective ACK says are missing. Gives up after the
        retry limit's worth of rounds in a row with no progress. Returns
        True when every segment is acknowledged."""
        n = len(acked_frames)
        pending = list(range(n))
        stalls = 0
        payload_lens = [link.parse_header(f[f.find(link.IQ_MARKER) + len(link.IQ_MARKER):]
                                          [:link.HEADER_LEN])['payload_len'] for f in acked_frames]
        overhead = getattr(self._sim, 'overhead_s', 0.0)
        while pending:
            if self._abort_send:
                self._log(f"[ack] aborted: {n - len(pending)}/{n} message segments acknowledged - "
                          f"message incomplete")
                return False
            batch, airtime = [], 0.0
            for i in pending:
                burst = self._payload_airtime_s(payload_lens[i])
                extra = burst if not batch else burst - self.lead_in_s + BATCH_GAP_S
                if batch and airtime + extra > self.max_tx_s:
                    break
                batch.append(i)
                airtime += extra
            wait = {'first_seq': first_seq, 'event': asyncio.Event(), 'received': set()}
            self._batch_wait = wait
            for i in batch[:-1]:
                self._transmit_frame(plain_frames[i])
            self._transmit_frame(acked_frames[batch[-1]])
            timeout = (self.retry_mgr.timeout_s + airtime + self._batch_quiet_s()
                       + 2 * overhead + self._payload_airtime_s(1 + link.MAX_FRAGMENTS // 8))
            try:
                await asyncio.wait_for(wait['event'].wait(), timeout)
            except asyncio.TimeoutError:
                pass
            self._batch_wait = None
            if self._abort_send:
                self._log(f"[ack] aborted: {n - len(pending)}/{n} message segments acknowledged - "
                          f"message incomplete")
                return False
            got = [i for i in pending if i in wait['received']]
            pending = [i for i in pending if i not in wait['received']]
            if got:
                self._emit('delivery', id=message_id, acked=n - len(pending), total=n,
                           done=not pending, failed=False)
            if not pending:
                break
            stalls = 0 if got else stalls + 1
            if stalls > self.retry_mgr.max_retries:
                self._log(f"[ack] gave up: {n - len(pending)}/{n} message segments acknowledged, "
                          f"no progress in {stalls} tries - message incomplete")
                return False
            if self.verbose:
                self._log(f"[ack] {n - len(pending)}/{n} message segments acknowledged - "
                          f"resending {len(pending)}")
        return True

    def _on_selective_ack_received(self, seq, count, received):
        wait = self._batch_wait
        if wait is not None and seq == wait['first_seq']:
            wait['received'] |= received
            wait['event'].set()

    def _on_selective_ack_needed(self, src_id, first_seq, now):
        """A batched segment arrived. If it asked for an ACK it ended its
        batch: acknowledge now. Otherwise the batch may still be arriving -
        acknowledge once _batch_quiet_s() passes with nothing more, in case
        the batch's last segment was lost."""
        if self._batch_ack_timer is not None:
            self._batch_ack_timer.cancel()
            self._batch_ack_timer = None
        if now:
            self._send_selective_ack(src_id, first_seq)
            return
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return
        self._batch_ack_timer = loop.call_later(self._batch_quiet_s(), self._send_selective_ack,
                                                src_id, first_seq)

    def _send_selective_ack(self, src_id, first_seq):
        self._batch_ack_timer = None
        status = self.receiver.selective_reassembler.status(src_id, first_seq)
        if status is None:
            return
        count, received = status
        self._transmit_frame(link.build_selective_ack_frame(
            first_seq, count, received, mode_id=self.mode_id,
            src_id=self.station_id.encode(), dst_id=self.dst_id.encode()))

    async def _send_with_retry(self, seq, frame_bytes):
        """Transmit frame_bytes (seq already baked into its header) and
        wait for its ACK, retrying per RetryManager's policy - reused
        as-is, just reset and driven fresh per fragment here instead of
        once per whole message. Returns True if acked, False if retries
        were exhausted."""
        self.retry_mgr.reset()
        # note_sent() before the actual transmit: an incoming ACK is only
        # ever processed by the event loop on a later iteration (never
        # synchronously inside our own send() call), so this ordering
        # doesn't matter in practice - but marking "pending" first, before
        # anything could possibly race it, costs nothing and removes the
        # assumption entirely.
        base_timeout_s = self.retry_mgr.timeout_s
        self.retry_mgr.note_sent(seq)
        self._transmit_frame(frame_bytes)
        self.retry_mgr.timeout_s = self._reply_timeout_s(base_timeout_s)
        while True:
            await asyncio.sleep(RETRY_POLL_INTERVAL_S)
            if self._abort_send:
                self.retry_mgr.timeout_s = base_timeout_s
                self._log(f"[ack] seq {seq} aborted - not retrying")
                return False
            state = self.retry_mgr.poll()
            if state == 'idle':
                self.retry_mgr.timeout_s = base_timeout_s
                return True
            if state == 'retry':
                if self.verbose:
                    self._log(f"[ack] seq {seq} timed out, retrying")
                self.retry_mgr.note_sent(seq)
                self._transmit_frame(frame_bytes)
                self.retry_mgr.timeout_s = self._reply_timeout_s(base_timeout_s)
            elif state == 'give_up':
                self.retry_mgr.timeout_s = base_timeout_s
                return False

    def stats_summary(self):
        """Session totals: messages/bytes sent and received, at both the
        text level (what you typed) and the on-air level (actual bytes
        transmitted as complex samples - inflated by FEC and, at low-order
        modulation, by bits/symbol), plus average throughput over the
        whole session (includes idle time between messages, so this is a
        session-average, not an instantaneous rate) and the underlying
        LinkReceiver's own counters (OK/CRC fail/Dup/Lost/etc)."""
        elapsed = time.monotonic() - self.session_start
        s = self.stats
        sent_bps = (s['sent_text_bytes'] * 8 / elapsed) if elapsed > 0 else 0
        recv_bps = (s['received_text_bytes'] * 8 / elapsed) if elapsed > 0 else 0
        sent_extra = ([f"{s['sent_fragments']} message segments"] if s['sent_fragments'] != s['sent_messages'] else []) \
            + [f"{sent_bps:.0f} bps"]
        lines = [
            f"[{self.station_id}] session summary ({elapsed:.1f}s):",
            "  " + _traffic_line('sent', s['sent_messages'], s['sent_text_bytes'], s['sent_air_bytes'],
                                 '->', sent_extra),
            "  " + _traffic_line('received', s['received_messages'], s['received_text_bytes'],
                                 s['received_air_bytes'], '<-', [f"{recv_bps:.0f} bps"]),
            f"  link      {_link_counts_compact(self.receiver)}",
        ]
        return "\n".join(lines)


async def _stdin_lines():
    """Yield lines typed on stdin without blocking the event loop.

    Uses input(), not sys.stdin.readline() - the two look interchangeable
    but aren't: readline (the module, imported at the top of this file)
    only hooks into input(), giving up/down-arrow command history and
    basic line editing for free. sys.stdin.readline() is a plain buffered
    read with none of that, no matter what's imported. input() raises
    EOFError at end-of-input instead of returning '' - caught below to
    end the generator the same way the old readline()-based version did."""
    loop = asyncio.get_running_loop()
    while True:
        try:
            line = await loop.run_in_executor(None, input)
        except EOFError:
            return
        line = line.rstrip('\n')
        if line:
            yield line


async def _handle_command(station, line):
    """Dispatches a '/'-prefixed stdin line to a diagnostic/control action
    instead of sending it as a chat message - see run()'s stdin loop.

    /ping and /ping survey (or --survey) map to Station.ping()/
    ping_survey(). /renegotiate to Station.negotiate() (works regardless
    of --auto, and regardless of whether this station has already
    negotiated once). /modes lists the Waveform Modes table. /mode [N]
    with no argument reports the current mode/FEC; with one, switches to
    Waveform Mode N - like /fec PRESET (switches just the FEC preset,
    keeping the current mode), both go through _announce_mode(), the same
    confirmed MODE_SET/MODE_SET_ACK exchange negotiate()/ping_survey()
    already use, so the peer is actually told and confirms before this
    station considers the switch done - not just a local setting change.
    Either one also marks the session as already-negotiated
    (_auto_negotiate_done), so a manual choice made before this station's
    own first send isn't immediately overridden by --auto's lazy trigger.
    /mode also enforces the current --bandwidth ceiling (max_symbol_rate)
    - a narrow ceiling is a hard limit on what this deployment can
    actually carry, not just a hint for automatic selection, so a manual
    /mode request above it is rejected rather than silently honored.
    /bandwidth [narrow|wide] reports or changes the --bandwidth ceiling
    (Station.max_symbol_rate) live - unlike /mode and /fec, it's a
    constraint on FUTURE automatic selection, not a mode choice itself,
    so it doesn't touch the current mode or trigger a re-negotiation on
    its own (follow up with /renegotiate to actually apply it). /help (or
    /?) prints the full command reference (_help_text()) - the one-line
    startup hint just points here rather than listing every command.

    /ack, /auto and /lead-in change this station's own --ack, --auto and
    --lead-in-ms settings live. /ack only affects this station's sends -
    a receiver always acknowledges frames that ask for it, so the peer
    needn't change anything. /auto on re-arms negotiation for this
    station's next send, even if the session already negotiated once.

    Unrecognized commands, an out-of-range mode, an unknown FEC preset, or
    an invalid /bandwidth, /ack, /auto or /lead-in value just log an error
    - not fatal.

    Returns True to keep the session running, False if the command was
    /quit or /exit and run()'s stdin loop should stop."""
    parts = line[1:].split()
    cmd = parts[0].lower() if parts else ''

    if cmd == 'ping':
        survey = len(parts) > 1 and parts[1].lstrip('-').lower() == 'survey'
        await (station.ping_survey() if survey else station.ping())

    elif cmd == 'renegotiate':
        await station.negotiate()

    elif cmd == 'modes':
        station._log(_waveform_modes_table())

    elif cmd == 'mode':
        if len(parts) < 2:
            station._log(f"[cmd] current: {link.format_mode(station.mode_id)}/"
                         f"{station.fec_preset} - usage: /mode N (see /modes for the list)")
            return True
        try:
            mode_id = int(parts[1])
            if mode_id not in link.WAVEFORM_MODES:
                raise ValueError
        except ValueError:
            station._log(f"[cmd] /mode: {parts[1]!r} is not a valid Waveform Mode ID - see /modes")
            return True
        # A narrow --bandwidth/--bandwidth ceiling is a hard limit on what
        # this deployment can actually carry, not just a hint for
        # automatic selection to prefer - /mode must respect it too, the
        # same as negotiate()/ping_survey() already do, or "narrow" would
        # be trivially bypassable by hand.
        symbol_rate = link.WAVEFORM_MODES[mode_id]['symbol_rate']
        if station.max_symbol_rate is not None and symbol_rate > station.max_symbol_rate:
            reason = station._ceiling_reason()
            hint = (" - use /bandwidth wide first if you really want this mode"
                    if reason == 'bandwidth=narrow' else " - that port's passband can't carry it")
            station._log(f"[cmd] /mode: {link.format_mode(mode_id)} needs {symbol_rate} sym/s, "
                         f"over the {reason} ceiling of {station.max_symbol_rate} sym/s{hint}")
            return True
        await station._announce_mode(mode_id)
        station._auto_negotiate_done = True

    elif cmd == 'fec':
        if len(parts) < 2:
            station._log(f"[cmd] current FEC preset: {station.fec_preset} "
                         f"(use={'on' if station.use_fec else 'off'}) - usage: /fec PRESET "
                         f"(one of {', '.join(sorted(fec.PRESETS))})")
            return True
        preset = parts[1]
        if preset not in fec.PRESETS:
            station._log(f"[cmd] /fec: {preset!r} is not a known FEC preset - "
                         f"one of {', '.join(sorted(fec.PRESETS))}")
            return True
        # Explicitly requesting a preset unambiguously means "use FEC,
        # with this preset" - without this, /fec on a station started
        # without --fec/--auto would silently do nothing (fec_preset gets
        # set, but self.use_fec stays off, so nothing on the wire
        # actually changes).
        station.use_fec = True
        await station._announce_mode(station.mode_id, preset)
        station._auto_negotiate_done = True

    elif cmd == 'bandwidth':
        if len(parts) < 2:
            port_note = (f" (the {station.audio_port} audio port caps it at "
                         f"{station._phy_max_symbol_rate} sym/s either way)"
                         if station._phy_max_symbol_rate is not None else "")
            station._log(f"[cmd] current bandwidth: {station.bandwidth}{port_note} - "
                         f"usage: /bandwidth {{narrow,wide}}")
            return True
        value = parts[1].lower()
        if value not in ('narrow', 'wide'):
            station._log(f"[cmd] /bandwidth: {parts[1]!r} must be 'narrow' or 'wide'")
            return True
        # Unlike /mode and /fec, this is a CEILING on future automatic
        # selection (--auto/negotiate()/ping_survey()), not a mode choice
        # itself - see Station.__init__'s max_symbol_rate. Doesn't touch
        # the currently active mode or re-negotiate on its own; the
        # ceiling only takes effect the next time something picks a mode
        # automatically.
        station.bandwidth = value
        station.max_symbol_rate = station._ceiling_for(value)
        station._log(f"[cmd] bandwidth set to {value} - doesn't change the current mode by "
                     f"itself; use /renegotiate (or /mode) to actually apply it")

    elif cmd in ('ack', 'auto'):
        current = station.use_ack if cmd == 'ack' else station.auto
        if len(parts) < 2:
            station._log(f"[cmd] {cmd}: {'on' if current else 'off'} - usage: /{cmd} on|off")
            return True
        value = parts[1].lower()
        if value not in ('on', 'off'):
            station._log(f"[cmd] /{cmd}: {parts[1]!r} must be 'on' or 'off'")
            return True
        enabled = value == 'on'
        if cmd == 'ack':
            station.use_ack = enabled
            if enabled and station.retry_mgr is None:
                station.retry_mgr = link.RetryManager()
            station._log(f"[cmd] ack {value} - " + (
                "messages now request ACKs and retry if none comes back"
                if enabled else "messages are now sent once, without delivery confirmation"))
        else:
            station.auto = enabled
            if enabled:
                station._auto_negotiate_done = False
            station._log(f"[cmd] auto {value} - " + (
                f"will negotiate mode/FEC with {station.dst_id} on the next send"
                if enabled else "keeping the current mode; no automatic negotiation"))

    elif cmd == 'lead-in':
        if station.phy != 'audio':
            station._log("[cmd] /lead-in only applies with --phy audio")
            return True
        if len(parts) < 2:
            station._log(f"[cmd] lead-in: {station.lead_in_s * 1000:g} ms - usage: /lead-in MS")
            return True
        try:
            ms = float(parts[1])
        except ValueError:
            ms = -1.0
        if ms < 0:
            station._log(f"[cmd] /lead-in: {parts[1]!r} must be a number of milliseconds, 0 or more")
            return True
        before = station.lead_in_s * 1000
        station.lead_in_s = ms / 1000
        station._log(f"[cmd] lead-in: {before:g} -> {ms:g} ms (must cover the transmitter's key-up "
                     f"plus the far squelch's opening time)")

    elif cmd in ('tx-level', 'turnaround', 'max-tx', 'batch'):
        key, unit, scale = {'tx-level': ('tx_level', '', 1.0),
                            'turnaround': ('turnaround_s', ' ms', 1000.0),
                            'max-tx': ('max_tx_s', ' s', 1.0),
                            'batch': ('batching', '', None)}[cmd]
        current = station.link_state()[key]
        if len(parts) < 2:
            shown = (('on' if current else 'off') if scale is None
                     else 'n/a (no radio)' if current is None else f"{current * scale:g}{unit}")
            station._log(f"[cmd] {cmd}: {shown} - usage: /{cmd} "
                         + ('on|off' if scale is None else f"VALUE{unit}"))
            return True
        try:
            if scale is None:
                if parts[1].lower() not in ('on', 'off'):
                    raise ValueError(f"{parts[1]!r} must be 'on' or 'off'")
                value = parts[1].lower() == 'on'
            else:
                value = float(parts[1]) / scale
            await station.update_settings(**{key: value})
        except ValueError as exc:
            station._log(f"[cmd] /{cmd}: {exc}")

    elif cmd in ('help', '?'):
        station._log(_help_text())

    elif cmd in ('quit', 'exit'):
        station._log("[cmd] closing...")
        return False

    else:
        station._log(f"[cmd] unrecognized command: {line!r} - try /help")

    return True


def _mode_banner(station_id, station):
    fec_note = f"on ({station.fec_preset})" if station.use_fec else "off"
    return (f"[{station_id}] mode={station.mode_id} ({station.modulation}) fec={fec_note} "
            f"- max {station.max_fragment_chars} chars per burst; longer messages "
            f"auto-split into multiple message segments.")


def default_log_path(station_id):
    """logs/<station>-<date>-<time>.log next to this script (gitignored): one
    new file per run, so a session can be read back afterwards."""
    stamp = time.strftime('%Y%m%d-%H%M%S')
    return os.path.join(os.path.dirname(os.path.abspath(__file__)), 'logs', f'{station_id}-{stamp}.log')


async def connect_from_args(station, args):
    """Connect station to a real radio (args.radio, with args.ptt_line and
    args.tx_level) or the ota_sim simulator (args.sim_host/args.sim_port);
    exits with a message on failure. Returns a short description of the
    link. Shared with fmlink_tnc.py."""
    if args.radio is not None:
        try:
            st = dict(radio_stations.pick_local(args.radio or None))
        except ValueError as exc:
            sys.exit(f"error: {exc}")
        if args.ptt_line:
            st['ptt_line'] = args.ptt_line
        if not st['ptt_port'] and st['ptt_line'] != 'vox':
            sys.exit(f"error: {st['name']} has no PTT port detected, so it can't transmit")
        turnaround_ms = getattr(args, 'turnaround_ms', None)
        if st['ptt_line'] == 'cm108':
            # Clears a pin left keyed by a killed run, and finds a permission
            # problem now rather than at the first transmission.
            try:
                ptt_play.release(st['ptt_port'], st['ptt_line'])
            except OSError as exc:
                sys.exit(f"error: can't control PTT on {st['ptt_port']}: {exc} "
                         f"(see RADIO_SETUP.md, 'PTT permission')")
        await station.connect_radio(st, args.tx_level,
                                    turnaround_s=None if turnaround_ms is None else turnaround_ms / 1000)
        return f"on air via {st['name']} (PTT {st['ptt_line'].upper()}, {st['rx_device']})"
    if SimClient is None:
        sys.exit("error: ota_sim is not installed - run `pip install -e ../ota_sim` "
                 "from this repo (see /data/Projects/ota_sim/README.md)")
    try:
        await station.connect(args.sim_host, args.sim_port)
    except OSError as exc:
        sys.exit(f"error: can't reach the ota_sim simulator at {args.sim_host}:{args.sim_port} "
                 f"({exc}) - is `python3 -m ota_sim.simulator` running?")
    return f"relaying via {args.sim_host}:{args.sim_port}"


async def run(args):
    # --auto's whole point is picking the mode/FEC for you from the
    # threshold table (see fmlink_link.py's MODE_SNR_TABLE), which is
    # denominated in FEC-preset terms - so it implies FEC is in play even
    # if --fec itself wasn't passed. --fec/--fec-preset still work
    # standalone without --auto, unchanged.
    station = Station(
        station_id=args.station_id, dst_id=args.dst, mode_id=args.mode,
        use_fec=args.fec or args.auto, fec_preset=args.fec_preset, use_ack=args.ack,
        auto=args.auto, bandwidth=args.bandwidth, verbose=args.verbose,
        phy=args.phy, audio_port=args.audio_port, lead_in_s=args.lead_in_ms / 1000,
        max_tx_s=args.max_tx_s, batching=not args.no_batch,
    )
    log_path = None
    if not args.no_log:
        log_path = args.log_file or default_log_path(args.station_id)
        os.makedirs(os.path.dirname(os.path.abspath(log_path)), exist_ok=True)
        station.open_log_file(log_path)
        station._trace(f"args: {' '.join(sys.argv[1:])}")
    link_note = await connect_from_args(station, args)
    bandwidth_note = f" bandwidth={args.bandwidth}" if args.auto else ""
    carriers = sorted({audio_phy.carrier_for(args.audio_port, m['symbol_rate'])
                       for m in link.WAVEFORM_MODES.values()
                       if m['symbol_rate'] <= audio_phy.PORT_PROFILES[args.audio_port]['max_symbol_rate']}) \
        if args.phy == 'audio' else []
    phy_note = (f"phy=audio ({args.audio_port} port, "
                f"{' / '.join(f'{c:g}' for c in carriers)} Hz carrier)"
                if args.phy == 'audio' else "phy=iq")
    print(f"[{args.station_id}] {phy_note} ack={'on' if args.ack else 'off'} "
          f"auto={'on' if args.auto else 'off'}{bandwidth_note} - connected, {link_note}.",
          file=sys.stderr)
    print(_mode_banner(args.station_id, station), file=sys.stderr)
    if log_path:
        print(f"[{args.station_id}] logging to {log_path}", file=sys.stderr)

    # With --auto, negotiation is deliberately NOT run here - it happens
    # lazily, at most once, on this station's own first send_text() call
    # (see Station.send_text()'s docstring): a station with nothing to
    # send yet just listens, and only responds to a peer's incoming
    # MODE_REQUEST if/when one arrives (_handle_control_frame, unconditional
    # regardless of --auto) - it never probes on its own until it actually
    # has a message to deliver.
    if args.auto:
        print(f"[{args.station_id}] --auto: will negotiate mode/FEC with {args.dst} on first "
              f"send, not now - listening until then.", file=sys.stderr)

    print(f"[{args.station_id}] type a message and press Enter, or a command "
          f"(/help for the list).", file=sys.stderr)

    try:
        async for line in _stdin_lines():
            station._trace(f"[typed] {line}")
            if line.startswith('/'):
                if not await _handle_command(station, line):
                    break
            else:
                await station.send_text(line)
    finally:
        station.close()
        print(station.stats_summary(), file=sys.stderr)


def main():
    parser = argparse.ArgumentParser(
        description=__doc__, epilog=_waveform_modes_table(),
        formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument('--station-id', required=True, help="This station's own callsign")
    parser.add_argument('--dst', default='ALL', help="Peer's callsign (default: ALL/broadcast)")
    parser.add_argument('--sim-host', help='ota_sim simulator address (not needed with --radio)')
    parser.add_argument('--sim-port', type=int, default=9500, help='ota_sim simulator port (default: 9500)')
    parser.add_argument('--radio', nargs='?', const='', metavar='INTERFACE',
                         help="transmit and receive over this computer's radio interface "
                              "(e.g. aioc or digirig; omit the name if only one is attached; see "
                              "./radio_stations.py) instead of a simulator. Needs --phy audio. THIS "
                              "TRANSMITS: use a clear frequency, low power, and ./level_meter.py "
                              "to set the receive volume first.")
    parser.add_argument('--log-file', metavar='PATH',
                         help='write the session log here instead of the default '
                              'logs/<station>-<date>-<time>.log. A log is ALWAYS written (see '
                              '--no-log): everything this station prints, timestamped, plus with '
                              '--radio every burst heard (mode, SNR, sync quality, peak) and every '
                              'transmission. Share it to debug a link.')
    parser.add_argument('--no-log', action='store_true', help='do not write a session log')
    parser.add_argument('--tx-level', type=float, default=0.5,
                         help='with --radio: peak TX audio level into the radio, 0-1 (default 0.5)')
    parser.add_argument('--ptt-line', choices=('dtr', 'rts', 'cm108', 'vox'),
                         help="with --radio: override the interface's PTT line")
    parser.add_argument('--turnaround-ms', type=float, default=None,
                         help='with --radio: wait this long after a received burst before keying '
                              'up (default 600); raise it for a radio whose transmit audio is late '
                              'after receiving (a TIDRADIO HT needed 3000)')
    parser.add_argument('--mode', type=int, default=0, choices=sorted(link.WAVEFORM_MODES),
                         help='Waveform Mode ID - selects modulation/symbol rate (see Waveform '
                              'Modes table below; default: 0)')
    parser.add_argument('--fec', action='store_true',
                         help=f'FEC-encode/decode using --fec-preset (default: {DEFAULT_FEC_PRESET})')
    parser.add_argument('--fec-preset', choices=sorted(fec.PRESETS), default=DEFAULT_FEC_PRESET,
                         help=f'FEC preset to use when --fec is set - overrides the --mode\'s own '
                              f'default preset (default: {DEFAULT_FEC_PRESET}; see FEC presets below)')
    parser.add_argument('--ack', action='store_true',
                         help='Request ACKs and retry on timeout, per fragment (stop-and-wait: '
                              'each fragment is sent and its own ACK awaited/retried before the '
                              'next - a lost fragment only costs that fragment a retry, not the '
                              'whole message)')
    parser.add_argument('--auto', action='store_true',
                         help='Negotiate mode/FEC with the peer automatically instead of requiring '
                              'matching --mode/--fec on both ends - whichever station gets a '
                              'message ready first probes the peer, measures its OWN reception of '
                              'the reply, and picks the best mode/FEC both stations then use (see '
                              'fmlink_link.py\'s MODE_SNR_TABLE). Implies FEC is available even '
                              'without --fec. Runs lazily on this station\'s own first send, not '
                              'eagerly at startup; session-scoped, not continuous - re-run anytime '
                              'with /renegotiate.')
    parser.add_argument('--bandwidth', choices=('narrow', 'wide'), default='wide',
                         help='Ceiling on what --auto is willing to pick (default: wide, no '
                              'ceiling - every mode in WAVEFORM_MODES is eligible). narrow caps '
                              f'selection to modes at or below {NARROWBAND_MAX_SYMBOL_RATE} '
                              'sym/s, for a link that physically cannot carry a faster symbol '
                              'rate no matter how good its SNR is (this simulator\'s own channel '
                              'model has no such limit on its own). Does not affect manual '
                              '--mode/--fec or /ping survey, only automatic selection.')
    parser.add_argument('--phy', choices=('iq', 'audio'), default='iq',
                         help="iq (default): complex baseband IQ, for ota_sim's default --channel "
                              "iq. audio: real 48 kHz audio on a carrier tone, for a radio's audio "
                              "port - run ota_sim with --channel fm and the matching --port. Both "
                              "stations and the simulator must agree.")
    parser.add_argument('--audio-port', choices=sorted(audio_phy.PORT_PROFILES),
                         help="with --phy audio: which radio connection - mic (300-3000 Hz; "
                              "modes 0-3, mode 3 on a 2000 Hz carrier) or data (flat 6-pin data "
                              "port, modes 0-3). A hard mode ceiling, unlike --bandwidth.")
    parser.add_argument('--no-batch', action='store_true',
                         help='with --auto --ack: don\'t offer burst batching (several message '
                              'segments per transmission, one selective ACK) - send each segment '
                              'and wait for its ACK, as stations without batching do')
    parser.add_argument('--max-tx-s', type=float, default=DEFAULT_MAX_TX_S,
                         help='with --phy audio: longest single transmission. Bursts sent together '
                              'share one key-up and lead-in, up to this many seconds '
                              f'(default: {DEFAULT_MAX_TX_S:g}; keep it under your radio\'s '
                              'transmit time-out)')
    parser.add_argument('--lead-in-ms', type=float, default=audio_phy.DEFAULT_LEAD_IN_S * 1000,
                         help='with --phy audio: silence before each burst so the far radio\'s '
                              'squelch is open before the frame starts - must exceed TX key-up '
                              f'plus squelch opening time (default: {audio_phy.DEFAULT_LEAD_IN_S * 1000:g})')
    parser.add_argument('--verbose', '-v', action='store_true',
                         help='Print per-message stats as they happen (size, fragment count, '
                              'timing/throughput, LinkReceiver counters). A session summary '
                              '(bytes/messages sent+received, elapsed time) always prints on exit '
                              'regardless of this flag.')
    args = parser.parse_args()
    for name, callsign in (('--station-id', args.station_id), ('--dst', args.dst)):
        try:
            link.pack_callsign(callsign)
        except ValueError as exc:
            parser.error(f"{name}: {exc}")
    if args.radio is None and not args.sim_host:
        parser.error("give --sim-host (simulator) or --radio (a real radio)")
    if args.radio is not None and args.phy != 'audio':
        parser.error("--radio needs --phy audio")
    if args.phy == 'audio':
        if args.audio_port is None:
            parser.error("--phy audio needs --audio-port mic or --audio-port data")
        port_max = audio_phy.PORT_PROFILES[args.audio_port]['max_symbol_rate']
        if link.WAVEFORM_MODES[args.mode]['symbol_rate'] > port_max:
            parser.error(f"--mode {args.mode} needs {link.WAVEFORM_MODES[args.mode]['symbol_rate']} "
                         f"sym/s; the {args.audio_port} audio port carries at most {port_max}")

    # _stdin_lines() reads via input() on a background thread (see its own
    # docstring) so readline can give free history/line-editing. That's a
    # real problem specifically for Ctrl+C: asyncio can never actually
    # cancel a thread already blocked inside a blocking call (a documented
    # asyncio/run_in_executor limitation - concurrent.futures.Future.
    # cancel() is a no-op once the underlying call has started), so the
    # normal KeyboardInterrupt -> asyncio.run() shutdown path doesn't just
    # fail to stop that read promptly, it HANGS INDEFINITELY - asyncio.run()
    # tries to cancel and then wait for every remaining task before
    # returning, including that stuck one, which never completes on its
    # own without more stdin input. Confirmed with a pty-based repro: the
    # process was still alive 30+s after SIGINT. And because that
    # background input() never gets to return normally, readline never
    # restores the raw/echo-off terminal mode it set up for its own line-
    # editing either, leaving the shell this was run from echo-less - the
    # visible symptom (typed characters stop appearing) of the same root
    # cause as the hang.
    #
    # Handling SIGINT directly, restoring the terminal ourselves, and
    # exiting immediately via os._exit() - instead of letting a raised
    # KeyboardInterrupt unwind through asyncio.run()'s own cancel-and-wait
    # shutdown sequence at all - sidesteps both problems in one step.
    # os._exit() skips further Python-level cleanup (no waiting for
    # threads, no atexit handlers), which is exactly what's needed here:
    # nothing else CAN cleanly finish given the stuck background thread.
    saved_termios = None
    if termios is not None:
        try:
            saved_termios = termios.tcgetattr(sys.stdin.fileno())
        except termios.error:
            pass  # not a real tty (e.g. piped input) - nothing to save/restore

    def _handle_sigint(signum, frame):
        ptt_play.release_all()      # os._exit() skips atexit
        if saved_termios is not None:
            termios.tcsetattr(sys.stdin.fileno(), termios.TCSADRAIN, saved_termios)
        os._exit(0)

    signal.signal(signal.SIGINT, _handle_sigint)

    try:
        asyncio.run(run(args))
    except KeyboardInterrupt:
        pass


if __name__ == '__main__':
    main()
