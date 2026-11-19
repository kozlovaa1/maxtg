"""Binary MAX protocol framing over a WebSocket connection."""
import json
import struct

import lz4.block
import msgpack

_HEADER = struct.Struct('>BBHHI')
_MAX_DECOMPRESSED_SIZE = 64 * 1024 * 1024


def _decode_extension(code, data):
    if code == 1:
        try:
            value = msgpack.unpackb(data, raw=False, strict_map_key=False)
            if isinstance(value, int) and not isinstance(value, bool):
                return value
        except (ValueError, msgpack.ExtraData):
            pass
        return int.from_bytes(data, byteorder='big', signed=True)
    return msgpack.ExtType(code, data)


class BinaryWebSocket:
    def __init__(self, websocket):
        self.websocket = websocket

    def send(self, message):
        frame = json.loads(message)
        payload = msgpack.packb(frame.get('payload'), use_bin_type=True)
        if len(payload) > 0xffffff:
            raise ValueError('MAX payload exceeds maximum frame size')
        header = _HEADER.pack(frame['ver'], frame['cmd'], frame['seq'], frame['opcode'], len(payload))
        self.websocket.send(header + payload)

    def recv(self, timeout=None):
        data = self.websocket.recv() if timeout is None else self.websocket.recv(timeout=timeout)
        if not isinstance(data, bytes) or len(data) < _HEADER.size:
            raise ValueError('Invalid MAX binary frame')
        ver, cmd, seq, opcode, packed_length = _HEADER.unpack_from(data)
        length = packed_length & 0xffffff
        ratio = packed_length >> 24
        payload = data[_HEADER.size:]
        if len(payload) != length:
            raise ValueError('Invalid MAX binary frame length')
        if ratio:
            max_size = length * ratio
            if max_size > _MAX_DECOMPRESSED_SIZE:
                raise ValueError('MAX decompressed frame exceeds size limit')
            payload = lz4.block.decompress(payload, uncompressed_size=max_size)
        decoded = msgpack.unpackb(payload, raw=False, strict_map_key=False, ext_hook=_decode_extension) if payload else None
        return {'ver': ver, 'cmd': cmd, 'seq': seq, 'opcode': opcode, 'payload': decoded}

    def close(self):
        self.websocket.close()
