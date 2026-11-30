import unittest

from backend import udp_audio as u


def frame(n):
    return bytes([n % 256]) * u.FRAME_BYTES


class JitterBufferTests(unittest.TestCase):
    def test_reorders_and_plays_in_sequence(self):
        jb = u.JitterBuffer(depth=3)
        for seq in (1, 0, 3, 2):                     # arrive out of order
            jb.push(seq, frame(seq))
        self.assertEqual([jb.pop(), jb.pop(), jb.pop(), jb.pop()], [frame(0), frame(1), frame(2), frame(3)])
        self.assertEqual(jb.stats["reordered"], 2)

    def test_lost_packet_is_reported_as_gap(self):
        jb = u.JitterBuffer(depth=3)
        for seq in (0, 1, 3, 4):                     # 2 never arrives
            jb.push(seq, frame(seq))
        out = [jb.pop() for _ in range(5)]
        self.assertEqual(out[:2], [frame(0), frame(1)])
        self.assertIsNone(out[2])
        self.assertEqual(out[3:], [frame(3), frame(4)])
        self.assertEqual(jb.stats["lost"], 1)

    def test_late_and_duplicate_packets_dropped(self):
        jb = u.JitterBuffer(depth=2)
        for seq in (0, 1, 2):
            jb.push(seq, frame(seq))
        jb.pop(); jb.pop()
        jb.push(0, frame(0))                         # slot already played -> late
        jb.push(2, frame(2))                         # still buffered -> duplicate
        self.assertEqual((jb.stats["late"], jb.stats["duplicate"]), (1, 1))

    def test_prebuffering_returns_none(self):
        jb = u.JitterBuffer(depth=3)
        jb.push(0, frame(0))
        self.assertIsNone(jb.pop())

    def test_packet_format_and_garbage_rejected(self):
        pkt = u.pack_packet(7, frame(9))
        self.assertEqual(u.unpack_packet(pkt), (7, frame(9)))
        self.assertIsNone(u.unpack_packet(b"junk"))
        self.assertEqual(len(pkt), 8 + 640)

    def test_concealment(self):
        quiet = u.conceal(u.pack_packet(0, b"\x00\x10" * 320)[8:], 1)
        self.assertEqual(quiet[:2], b"\x00\x08")      # 0x1000 halved -> 0x0800 (little-endian)
        self.assertEqual(u.conceal(frame(1), 2), u.SILENCE)


class UdpLoopbackTests(unittest.TestCase):
    def test_selftest_over_real_udp_with_loss_and_reorder(self):
        r = u.selftest(loss=0.15, reorder=0.15, seconds=1.5, seed=42)
        self.assertEqual(r["received"] + r["dropped_by_network"], r["sent"])      # nothing vanished unexplained
        self.assertGreater(r["played"], 0.6 * r["sent"])
        self.assertGreaterEqual(r["lost"], 1)                                      # loss was noticed, not hidden


if __name__ == "__main__":
    unittest.main()
