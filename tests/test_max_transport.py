import json
import struct
import unittest

import lz4.block
import msgpack

from max_transport import BinaryWebSocket


class Socket:
    def __init__(self, frame=b''):
        self.frame = frame
        self.sent = None

    def send(self, value):
        self.sent = value

    def recv(self, timeout=None):
        return self.frame

    def close(self):
        pass


class BinaryWebSocketTest(unittest.TestCase):
    def test_send_encodes_header_and_payload(self):
        sock = Socket()
        BinaryWebSocket(sock).send(json.dumps({'ver': 11, 'cmd': 0, 'seq': 12, 'opcode': 6, 'payload': {'id': 9000000000004}}))
        ver, cmd, seq, opcode, length = struct.unpack('>BBHHI', sock.sent[:10])
        self.assertEqual((11, 0, 12, 6, len(sock.sent) - 10), (ver, cmd, seq, opcode, length))
        self.assertEqual({'id': 9000000000004}, msgpack.unpackb(sock.sent[10:], raw=False))

    def test_receive_compressed_response_with_large_id_extension(self):
        number = 9000000000004
        data = msgpack.packb({'chatId': msgpack.ExtType(1, msgpack.packb(number))}, use_bin_type=True)
        compressed = lz4.block.compress(data, store_size=False)
        ratio = (len(data) + len(compressed) - 1) // len(compressed)
        packet = struct.pack('>BBHHI', 11, 1, 12, 19, ratio << 24 | len(compressed)) + compressed
        result = BinaryWebSocket(Socket(packet)).recv()
        self.assertEqual({'ver': 11, 'cmd': 1, 'seq': 12, 'opcode': 19, 'payload': {'chatId': number}}, result)

    def test_rejects_truncated_frame(self):
        packet = struct.pack('>BBHHI', 11, 1, 1, 6, 10) + b'abc'
        with self.assertRaises(ValueError):
            BinaryWebSocket(Socket(packet)).recv()
