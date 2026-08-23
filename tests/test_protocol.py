import json
import unittest
from uuid import uuid4

from ahrc.errors import PROTOCOL_UNSUPPORTED, VALIDATION_FAILED, ProtocolError
from ahrc.protocol import Envelope, MAX_MESSAGE_BYTES


def envelope_dict(**overrides):
    message = {
        "protocol_version": 1,
        "message_id": str(uuid4()),
        "type": "session.heartbeat",
        "sent_at": "2026-08-23T12:00:00Z",
        "device_id": str(uuid4()),
        "request_id": str(uuid4()),
        "payload": {},
    }
    message.update(overrides)
    return message


class EnvelopeTests(unittest.TestCase):
    def test_accepts_valid_envelope(self):
        parsed = Envelope.from_json(json.dumps(envelope_dict()))
        self.assertEqual(parsed.type, "session.heartbeat")
        self.assertTrue(parsed.sent_at.endswith("Z"))

    def test_rejects_unknown_protocol_version(self):
        with self.assertRaisesRegex(ProtocolError, PROTOCOL_UNSUPPORTED):
            Envelope.from_json(json.dumps(envelope_dict(protocol_version=2)))

    def test_rejects_oversized_message(self):
        with self.assertRaisesRegex(ProtocolError, VALIDATION_FAILED):
            Envelope.from_json("x" * (MAX_MESSAGE_BYTES + 1))
