import base64
import json

from cryptography.hazmat.primitives.ciphers.aead import AESGCM


class WsEnvelope:
    def __init__(self, material: bytes, challenge: bytes):
        prefix = b'TFWS2:' + challenge
        if len(challenge) != 16 or len(material) != len(prefix) + 32 or not material.startswith(prefix):
            raise ValueError('Invalid WS key envelope')
        self._cipher = AESGCM(material[len(prefix):])
        self._aad = b'TFWS2:' + base64.b64encode(challenge)
        self._tx = 0
        self._rx = 0

    def seal(self, plain: bytes) -> bytes:
        nonce = b's2c:' + self._tx.to_bytes(8, 'big')
        encrypted = self._cipher.encrypt(nonce, plain, self._aad)
        frame = {'seq': self._tx, 'content': base64.b64encode(encrypted).decode('ascii')}
        self._tx += 1
        return json.dumps(frame, separators=(',', ':')).encode('ascii')

    def open(self, frame: dict) -> bytes:
        if (not isinstance(frame, dict) or frame.keys() != {'seq', 'content'}
                or type(frame['seq']) is not int or frame['seq'] != self._rx):
            raise ValueError('Invalid WS sequence')
        nonce = b'c2s:' + self._rx.to_bytes(8, 'big')
        encrypted = base64.b64decode(frame['content'], validate=True)
        plain = self._cipher.decrypt(nonce, encrypted, self._aad)
        self._rx += 1
        return plain
