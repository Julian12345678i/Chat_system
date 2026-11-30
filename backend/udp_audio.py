"""
UDP voice demo (Phase 4) - to SEE how UDP differs from TCP.

Browser calls use WebRTC (see frontend/calls.js). This file is the hands-on
lab: it captures microphone audio, chops it into 20 ms frames, sends each frame
as ONE UDP datagram, and plays whatever arrives.

TCP vs UDP for live audio
    TCP: reliable + ordered. A lost packet stalls everything behind it until it
         is retransmitted -> audio freezes and then rushes ("head-of-line blocking").
    UDP: no retransmit, no ordering, no connection. Packets can be LOST, arrive
         LATE, arrive OUT OF ORDER or DUPLICATED. For voice it is better to
         skip 20 ms of sound than to wait 200 ms for it.

What WE must handle because UDP will not:
    * ordering / loss detection -> sequence number in every packet header
    * jitter (uneven arrival times) -> JitterBuffer: collect a few frames, then
      play out at a steady 20 ms rhythm
    * loss -> "concealment": repeat the previous frame quieter, then silence

Packet:  | seq (u32) | timestamp ms (u32) | 640 bytes = 320 x int16 mono @ 16 kHz |   (little-endian PCM)

Usage (needs a mic + speakers, `pip install sounddevice`, PortAudio):
    python -m backend.udp_audio duplex --listen-port 5004 --peer-host 127.0.0.1 --peer-port 5005   # on A
    python -m backend.udp_audio duplex --listen-port 5005 --peer-host 127.0.0.1 --peer-port 5004   # on B
No audio hardware? Run the self-test (synthetic tone, simulated loss/reorder/jitter):
    python -m backend.udp_audio selftest --loss 0.15 --reorder 0.1
"""
import argparse
import array
import math
import random
import socket
import struct
import threading
import time

SAMPLE_RATE = 16000
FRAME_MS = 20
FRAME_SAMPLES = SAMPLE_RATE * FRAME_MS // 1000      # 320
FRAME_BYTES = FRAME_SAMPLES * 2                     # int16 -> 640 bytes (+8 header, far below MTU)
HEADER = struct.Struct("!II")
SILENCE = bytes(FRAME_BYTES)


def pack_packet(seq, payload):
    return HEADER.pack(seq & 0xFFFFFFFF, int(time.time() * 1000) & 0xFFFFFFFF) + payload


def unpack_packet(data):
    """Returns (seq, payload) or None for garbage (UDP accepts datagrams from anyone)."""
    if len(data) != HEADER.size + FRAME_BYTES:
        return None
    seq, _ts = HEADER.unpack_from(data)
    return seq, data[HEADER.size:]


class JitterBuffer:
    """Reorders packets and releases one frame per 20 ms tick.

    pop() returns the next frame's bytes, or None when that frame is missing
    (lost / still late) so the caller can conceal the gap.
    """

    def __init__(self, depth=3, max_depth=20, resync_after=50):
        self.depth, self.max_depth, self.resync_after = depth, max_depth, resync_after
        self._frames, self._next, self._started = {}, None, False
        self._highest, self._empty_streak = -1, 0
        self._lock = threading.Lock()
        self.stats = dict(received=0, played=0, lost=0, late=0, duplicate=0, reordered=0, underruns=0)

    def push(self, seq, payload):
        with self._lock:
            self.stats["received"] += 1
            if self._next is None or (not self._started and seq < self._next):
                self._next = seq                       # before playout starts, lowest seq seen = start
            if self._started and seq < self._next:
                self.stats["late"] += 1                # its slot already passed -> useless now
                return
            if seq in self._frames:
                self.stats["duplicate"] += 1
                return
            if seq < self._highest:
                self.stats["reordered"] += 1
            self._highest = max(self._highest, seq)
            self._frames[seq] = payload
            if len(self._frames) > self.max_depth:     # we fell far behind: skip ahead, keep latency bounded
                self._next = min(self._frames)

    def pop(self):
        with self._lock:
            if not self._started:
                if len(self._frames) < self.depth:
                    return None                        # still pre-buffering
                self._started = True
            if self._next in self._frames:
                self._empty_streak = 0
                self.stats["played"] += 1
                frame = self._frames.pop(self._next)
                self._next += 1
                return frame
            if self._frames:                           # newer frames exist -> this one is lost
                self.stats["lost"] += 1
                self._next += 1
                return None
            self.stats["underruns"] += 1               # nothing buffered at all: wait for the sender
            self._empty_streak += 1
            if self._empty_streak > self.resync_after: # sender silent ~1 s: re-buffer from scratch
                self._started, self._next, self._empty_streak, self._highest = False, None, 0, -1
            return None


def conceal(last_frame, consecutive_losses):
    """Packet-loss concealment: repeat the last frame at half volume once, then silence."""
    if last_frame is None or consecutive_losses > 1:
        return SILENCE
    samples = array.array("h")
    samples.frombytes(last_frame)
    for i, s in enumerate(samples):
        samples[i] = s // 2
    return samples.tobytes()


class Player:
    """Pulls frames from the jitter buffer; applies concealment; remembers the last good frame."""

    def __init__(self, jb):
        self.jb, self._last, self._losses = jb, None, 0

    def next_frame(self):
        frame = self.jb.pop()
        if frame is None:
            self._losses += 1
            return conceal(self._last, self._losses)
        self._last, self._losses = frame, 0
        return frame


def receiver_loop(sock, jb, stop):
    sock.settimeout(0.2)
    while not stop.is_set():
        try:
            data, _addr = sock.recvfrom(2048)         # one recvfrom() == one whole datagram (unlike TCP)
        except socket.timeout:
            continue
        except OSError:
            break
        parsed = unpack_packet(data)
        if parsed:
            jb.push(*parsed)


# --------------------------------------------------------------------------- self-test
def selftest(loss=0.1, reorder=0.1, seconds=2.0, jitter_ms=15, seed=None):
    """No hardware needed: sends a 440 Hz tone over real UDP on loopback with simulated network trouble."""
    rng = random.Random(seed)
    rx = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)    # SOCK_DGRAM = UDP
    rx.bind(("127.0.0.1", 0))
    port = rx.getsockname()[1]
    tx = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    jb, stop, played = JitterBuffer(), threading.Event(), []
    player = Player(jb)
    threading.Thread(target=receiver_loop, args=(rx, jb, stop), daemon=True).start()

    def playout():
        nxt = time.perf_counter()
        while not stop.is_set():
            played.append(player.next_frame())
            nxt += FRAME_MS / 1000
            time.sleep(max(0, nxt - time.perf_counter()))
    pt = threading.Thread(target=playout, daemon=True)
    pt.start()

    total, dropped, held = int(seconds * 1000 / FRAME_MS), 0, None
    start = time.perf_counter()
    for seq in range(total):
        pcm = array.array("h", (int(8000 * math.sin(2 * math.pi * 440 * (seq * FRAME_SAMPLES + i) / SAMPLE_RATE))
                                for i in range(FRAME_SAMPLES))).tobytes()
        pkt = pack_packet(seq, pcm)
        time.sleep(max(0, start + seq * FRAME_MS / 1000 + rng.uniform(0, jitter_ms / 1000) - time.perf_counter()))
        if rng.random() < loss:
            dropped += 1                                   # the "network" ate it
            continue
        if held is None and rng.random() < reorder:
            held = pkt                                     # delay it: next packet overtakes it
            continue
        tx.sendto(pkt, ("127.0.0.1", port))
        if held:
            tx.sendto(held, ("127.0.0.1", port))
            held = None
    if held:
        tx.sendto(held, ("127.0.0.1", port))
    time.sleep(0.4)
    stop.set()
    pt.join(1)
    rx.close(); tx.close()
    out = dict(jb.stats, sent=total, dropped_by_network=dropped, frames_played_out=len(played))
    return out


# --------------------------------------------------------------------------- live audio
def _sounddevice():
    try:
        import sounddevice as sd
        return sd
    except (ImportError, OSError) as e:
        raise SystemExit(f"Audio unavailable ({e}).\nInstall with: pip install sounddevice  "
                         "(Linux also needs: sudo apt install libportaudio2)")


def run_duplex(listen_port, peer_host, peer_port, depth=3):
    sd = _sounddevice()
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    sock.bind(("0.0.0.0", listen_port))
    jb, stop = JitterBuffer(depth=depth), threading.Event()
    player, seq = Player(jb), [0]
    threading.Thread(target=receiver_loop, args=(sock, jb, stop), daemon=True).start()

    def on_mic(indata, frames, t, status):                 # called by PortAudio every 20 ms
        sock.sendto(pack_packet(seq[0], bytes(indata)), (peer_host, peer_port))
        seq[0] += 1

    def on_speaker(outdata, frames, t, status):
        outdata[:] = player.next_frame()

    kw = dict(samplerate=SAMPLE_RATE, channels=1, dtype="int16", blocksize=FRAME_SAMPLES)
    print(f"Listening on UDP :{listen_port}, sending to {peer_host}:{peer_port}. Ctrl+C to stop. Use headphones!")
    try:
        with sd.RawInputStream(callback=on_mic, **kw), sd.RawOutputStream(callback=on_speaker, **kw):
            while True:
                time.sleep(2)
                print("stats:", jb.stats)
    except KeyboardInterrupt:
        pass
    finally:
        stop.set()
        sock.close()


def main():
    ap = argparse.ArgumentParser(description="OG CHAT UDP audio demo")
    sub = ap.add_subparsers(dest="cmd", required=True)
    d = sub.add_parser("duplex", help="talk both ways over UDP")
    d.add_argument("--listen-port", type=int, required=True)
    d.add_argument("--peer-host", default="127.0.0.1")
    d.add_argument("--peer-port", type=int, required=True)
    s = sub.add_parser("selftest", help="synthetic tone, simulated loss/reorder/jitter, no hardware")
    s.add_argument("--loss", type=float, default=0.1)
    s.add_argument("--reorder", type=float, default=0.1)
    s.add_argument("--seconds", type=float, default=2.0)
    a = ap.parse_args()
    if a.cmd == "duplex":
        run_duplex(a.listen_port, a.peer_host, a.peer_port)
    else:
        print("self-test result:", selftest(a.loss, a.reorder, a.seconds))


if __name__ == "__main__":
    main()
