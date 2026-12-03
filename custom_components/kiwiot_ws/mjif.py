"""KiwiOT .mjif 事件视频解密.

.mjif 是 KiwiOT 私有封装: 每个数据包 = JPEG 头 + 自定义 APP2 元数据 +
加密后的 JPEG 扫描数据 + alaw 音频. 视频数据使用 AES-128-ECB 生成密钥流,
每 256 字节(16 个 AES 块)只处理第 1 个块, 与 APP2 中的 pts/utc/包长/序号
组合成 salt, 与密文异或即可恢复 JPEG 帧.
"""

from __future__ import annotations

import logging

from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes

_LOGGER = logging.getLogger(__name__)

SOI = 0xFFD8
EOI = 0xFFD9
APP2 = 0xFFE2
SOS = 0xFFDA


def _u16(data: bytes, offset: int) -> int:
    return (data[offset] << 8) | data[offset + 1]


def _u32(data: bytes, offset: int) -> int:
    return (_u16(data, offset) << 16) | _u16(data, offset + 2)


def _salt(pts: int, utc: int, length: int, block: int) -> bytes:
    values = (pts & 0xFFFFFFFF, utc & 0xFFFFFFFF, length & 0xFFFFFFFF, block & 0xFFFFFFFF)
    return b"".join(value.to_bytes(4, "big") for value in values)


def _decrypt_video(
    encryptor,
    buf: bytearray,
    offset: int,
    size: int,
    pts: int,
    utc: int,
    length: int,
    index: int,
) -> None:
    """按厂商算法解密视频扫描数据(原地修改)."""
    blocks = (size + 15) // 16
    for block in range(blocks):
        if block % 16 != 0:
            continue
        salt = _salt(pts, utc, length, (index << 16) | block)
        keystream = encryptor.update(salt)
        count = min(16, size - block * 16)
        pos = offset + block * 16
        for i in range(count):
            buf[pos + i] ^= keystream[i]


def decode_keyframes(data: bytes, secret: str) -> list[bytes]:
    """将 .mjif 内容解码为关键帧(I 帧) JPEG 列表.

    其余帧为厂商私有的差分帧, 需要官方 wasm 解码器才能还原, 这里跳过.
    """
    frames: list[bytes] = []
    if not secret:
        return frames

    cipher = Cipher(algorithms.AES(bytes.fromhex(secret)), modes.ECB())
    encryptor = cipher.encryptor()

    total = len(data)
    pos = 0
    while pos + 16 < total:
        if _u16(data, pos) != SOI:
            nxt = data.find(b"\xff\xd8", pos + 1)
            if nxt < 0:
                break
            pos = nxt
            continue

        # 读取 APP2 自定义头
        p = pos + 2
        header = None
        sos_data = None
        sos_size = 0
        while p + 4 <= total:
            if data[p] != 0xFF:
                break
            marker = _u16(data, p)
            seg_len = _u16(data, p + 2)

            if marker == APP2:
                q = p + 4
                header = {
                    "length": _u32(data, q + 2),
                    "index": _u16(data, q + 6),
                    "type": data[q + 12],
                    "crypt": data[q + 15],
                    "pts": _u32(data, q + 16),
                    "utc": _u32(data, q + 20),
                    "video_size": _u32(data, q + 24),
                    "audio_size": _u32(data, q + 28),
                }
            elif marker == SOS:
                if header is None:
                    break
                sos_data = p + 2 + seg_len
                sos_size = header["video_size"]
                if sos_size <= 0 or sos_size > total - sos_data:
                    sos_size = total - sos_data
                break

            p += 2 + seg_len

        if header is None or sos_data is None:
            break

        buf = bytearray(data[: sos_data + sos_size])
        if header["crypt"] > 0:
            _decrypt_video(
                encryptor,
                buf,
                sos_data,
                sos_size,
                header["pts"],
                header["utc"],
                header["length"],
                header["index"],
            )

        if header["type"] == 1:
            frames.append(bytes(buf) + b"\xff\xd9")

        step = header["length"] or (sos_data + sos_size - pos)
        pos += max(step, sos_size)

    return frames
