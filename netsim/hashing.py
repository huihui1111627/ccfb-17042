"""可配置哈希：哈希函数、参与字段、种子、等价路径数量、mod/mask 选口。

关键点：报文在网络里流动时五元组不变，如果两级交换机用同一个
哈希函数+同样的字段+同样的种子，算出来的哈希值完全相同，
上一级按 hash % N1 分好的流量，下一级 hash % N2 会按同样的规律再分一遍
（尤其 N1、N2 有公因子时），这就是哈希极化。本模块把这个机制显式建模。
"""
from __future__ import annotations

import hashlib
import zlib
from dataclasses import dataclass, field

ALL_FIELDS = ("src_ip", "dst_ip", "src_port", "dst_port", "proto")


# ---- CRC16-CCITT（查表实现，模拟交换机常用的 CRC16 选路）----
def _mk_crc16_table():
    tbl = []
    for b in range(256):
        c = b << 8
        for _ in range(8):
            c = ((c << 1) ^ 0x1021) & 0xFFFF if c & 0x8000 else (c << 1) & 0xFFFF
        tbl.append(c)
    return tbl


_CRC16_TBL = _mk_crc16_table()


def h_crc16(data, seed):
    crc = 0xFFFF ^ (seed & 0xFFFF)
    for b in data:
        crc = ((crc << 8) & 0xFFFF) ^ _CRC16_TBL[((crc >> 8) ^ b) & 0xFF]
    return crc


def h_crc32(data, seed):
    return zlib.crc32(data, seed & 0xFFFFFFFF)


def h_md5(data, seed):
    d = hashlib.md5(seed.to_bytes(4, "little") + data).digest()
    return int.from_bytes(d[:8], "little")


def h_xor(data, seed):
    """简单的 XOR 折叠（有些低端芯片用），低位质量差，更容易极化。"""
    h = seed & 0xFFFFFFFF
    for i, b in enumerate(data):
        h ^= b << ((i % 4) * 8)
    h ^= h >> 16
    return h & 0xFFFFFFFF


HASH_FUNCS = {"crc16": h_crc16, "crc32": h_crc32, "md5": h_md5, "xor": h_xor}


@dataclass(frozen=True)
class HashConfig:
    """一台交换机（或一层交换机）的哈希配置。"""
    func: str = "crc16"
    fields: tuple = ALL_FIELDS
    seed: int = 0
    method: str = "mod"          # mod: hash % n；mask: hash & (n-1)（2 的幂时）

    def hash_key(self, key_bytes, salt=0):
        return HASH_FUNCS[self.func](key_bytes, self.seed + salt)

    def pick(self, key_bytes, n, salt=0):
        h = self.hash_key(key_bytes, salt)
        if self.method == "mask" and (n & (n - 1)) == 0:
            return h & (n - 1)
        return h % n

    def describe(self):
        return "%s/%s/seed=%d/%s" % (self.func, "+".join(self.fields),
                                     self.seed, self.method)


def flow_key_bytes(flow, fields):
    return "|".join(str(getattr(flow, f)) for f in fields).encode()
