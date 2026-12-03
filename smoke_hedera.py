"""SealedBook · Hedera 冒烟测试

一次跑通三件事，确认凭据和网络都对：
  1. 连上 Hedera testnet，认出 operator
  2. 查到余额（portal 新账号应该是 1000 HBAR）
  3. 建一个 HCS topic，并往里写第一条消息 —— 这条就是后续所有决策审计的落地处

用法：
    .venv/Scripts/python.exe smoke_hedera.py

凭据读同目录 .env（先 cp .env.example .env 再填）。
"""
from __future__ import annotations

import os
import sys
from pathlib import Path

from dotenv import load_dotenv

HERE = Path(__file__).resolve().parent
load_dotenv(HERE / ".env")

OPERATOR_ID = (os.getenv("OPERATOR_ID") or "").strip()
OPERATOR_KEY = (os.getenv("OPERATOR_KEY") or "").strip()
EXISTING_TOPIC = (os.getenv("HCS_TOPIC_ID") or "").strip()


def fail(msg: str, hint: str = "") -> "NoReturn":  # type: ignore[valid-type]
    print(f"\n[FAIL] {msg}")
    if hint:
        print(f"        {hint}")
    raise SystemExit(1)


if not OPERATOR_ID or not OPERATOR_KEY:
    fail(
        "缺 OPERATOR_ID / OPERATOR_KEY",
        f"在 {HERE / '.env'} 里填写（模板见 .env.example）",
    )

try:
    import hiero_sdk_python as hedera
    from hiero_sdk_python import AccountId, Client, PrivateKey
except ImportError:
    fail("hiero-sdk-python 没装好", "跑 .venv/Scripts/python.exe -m pip install hiero-sdk-python -i https://pypi.org/simple")


def parse_private_key(raw: str):
    """portal 给的私钥可能是 0x hex、裸 hex、或 303 开头的 DER，逐个试。"""
    text = raw.strip()
    if text.startswith("0x") or text.startswith("0X"):
        text = text[2:]
    candidates = (
        ("ECDSA-hex", PrivateKey.from_string_ecdsa),
        ("ED25519-hex", PrivateKey.from_string_ed25519),
        ("DER", PrivateKey.from_string_der),
        ("auto", PrivateKey.from_string),
    )
    for label, fn in candidates:
        try:
            return fn(text), label
        except Exception:
            continue
    fail(
        "私钥解析失败，四种格式都不认",
        "portal 上重新复制一次 ECDSA Private Key（DER Encoded 那串，303 开头）",
    )


def main() -> int:
    print("=" * 58)
    print("SealedBook · Hedera smoke test")
    print("=" * 58)

    client = Client.for_testnet()
    key, key_label = parse_private_key(OPERATOR_KEY)
    account = AccountId.from_string(OPERATOR_ID)
    client.set_operator(account, key)
    print(f"[1/4] OK  连上 testnet  operator={OPERATOR_ID}  key={key_label}")

    balance = None
    try:
        bal = hedera.CryptoGetAccountBalanceQuery().set_account_id(account).execute(client)
        balance = getattr(bal, "hbars", None) or getattr(bal, "balance", None)
    except Exception as exc:  # 查询是只读的，失败不该挡住建 topic
        print(f"[2/4] WARN 余额查询失败（不影响后续）：{type(exc).__name__}: {exc}")
    if balance is not None:
        print(f"[2/4] OK  余额 {balance}")
    elif balance is None:
        print("[2/4] --  余额未知，继续")

    topic_id = None
    if EXISTING_TOPIC:
        topic_id = EXISTING_TOPIC
        print(f"[3/4] OK  复用已有 topic {topic_id}")
    else:
        receipt = hedera.TopicCreateTransaction().set_memo("SealedBook decision audit").execute(client)
        topic_id = getattr(receipt, "topic_id", None)
        if topic_id is None:
            inner = getattr(receipt, "receipt", None)
            topic_id = getattr(inner, "topic_id", None)
        if topic_id is None:
            fail("建 topic 没拿到 topic_id", f"返回对象是 {type(receipt).__name__}，字段待查")
        print(f"[3/4] OK  建好 topic {topic_id}")
        print(f"          回填到 .env:  HCS_TOPIC_ID={topic_id}")

    import json
    import time

    message = json.dumps(
        {
            "kind": "smoke",
            "ts": int(time.time()),
            "note": "SealedBook audit channel online",
            "operator": OPERATOR_ID,
        },
        ensure_ascii=False,
        separators=(",", ":"),
    )
    resp = (
        hedera.TopicMessageSubmitTransaction()
        .set_topic_id(topic_id)
        .set_message(message)
        .execute(client)
    )
    seq = getattr(resp, "sequence_number", None) or getattr(getattr(resp, "receipt", None), "topic_sequence_number", None)
    print(f"[4/4] OK  消息已上链  seq={seq}  bytes={len(message.encode('utf-8'))}")

    print("-" * 58)
    print("HashScan 核对（评委要点的就是这个链接）：")
    print(f"  https://hashscan.io/testnet/topic/{topic_id}")
    print("=" * 58)
    client.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
