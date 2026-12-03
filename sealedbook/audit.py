"""HCS audit trail.

Every decision — including every refusal — is written to a Hedera Consensus
Service topic. The log is ordered, timestamped by the network, and readable by
anyone with the topic id, so a judge does not have to trust our server.

Two rules this module enforces:
  * a record never carries secrets (keys, raw balances, thresholds);
  * a record never exceeds 1 KiB, so it lands in a single HCS message.
"""
from __future__ import annotations

import json
import os
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from dotenv import load_dotenv

MAX_RECORD_BYTES = 1000

# Names that must never reach a public log. Checked shallowly and recursively.
FORBIDDEN_KEYS = frozenset(
    {
        "private_key", "privatekey", "secret", "seed", "mnemonic",
        "operator_key", "api_key", "apikey", "password", "token_secret",
        "cost_basis", "balance", "threshold", "limits",
    }
)


class AuditRejected(ValueError):
    """Raised when a record would leak a secret or overflow one message."""


@dataclass(frozen=True, slots=True)
class AuditResult:
    sequence_number: int | None
    transaction_id: str
    topic_id: str
    bytes: int
    ts: float


def _scan(node: Any, path: str = "") -> None:
    if isinstance(node, dict):
        for key, value in node.items():
            if str(key).strip().lower() in FORBIDDEN_KEYS:
                raise AuditRejected(f"field {path}{key!r} is not allowed in a public audit record")
            _scan(value, f"{path}{key}.")
    elif isinstance(node, (list, tuple)):
        for i, value in enumerate(node):
            _scan(value, f"{path}[{i}].")


class HcsAudit:
    """Thin, boring wrapper over TopicMessageSubmitTransaction."""

    def __init__(self, topic_id: str | None = None, client=None) -> None:
        load_dotenv(Path(__file__).resolve().parent.parent / ".env")
        self.topic_id = topic_id or os.getenv("HCS_TOPIC_ID", "")
        if not self.topic_id:
            raise RuntimeError("HCS_TOPIC_ID is not set (.env)")
        self._client = client
        self._topic = None

    # ------------------------------------------------------------------ public
    def append(self, payload: dict) -> AuditResult:
        import hiero_sdk_python as h

        _scan(payload)
        body = dict(payload)
        body.setdefault("v", 1)
        body.setdefault("ts", int(time.time() * 1000))
        raw = json.dumps(body, ensure_ascii=False, separators=(",", ":"), sort_keys=True)
        encoded = raw.encode("utf-8")
        if len(encoded) > MAX_RECORD_BYTES:
            raise AuditRejected(f"record is {len(encoded)} bytes, cap is {MAX_RECORD_BYTES}")

        client, topic = self._conn(h)
        receipt = (
            h.TopicMessageSubmitTransaction()
            .set_topic_id(topic)
            .set_message(raw)
            .execute(client)
        )
        seq = getattr(receipt, "topic_sequence_number", None)
        return AuditResult(
            sequence_number=seq,
            transaction_id=str(getattr(receipt, "transaction_id", "")),
            topic_id=self.topic_id,
            bytes=len(encoded),
            ts=time.time(),
        )

    # ----------------------------------------------------------------- helpers
    def _conn(self, h):
        if self._client is None:
            client = h.Client.for_testnet()
            key = h.PrivateKey.from_string_ecdsa(
                os.environ["OPERATOR_KEY"].removeprefix("0x").removeprefix("0X")
            )
            client.set_operator(h.AccountId.from_string(os.environ["OPERATOR_ID"]), key)
            self._client = client
        if self._topic is None:
            self._topic = h.TopicId.from_string(self.topic_id)
        return self._client, self._topic
