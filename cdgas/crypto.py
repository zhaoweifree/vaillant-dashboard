"""成都燃气微网厅报文所需的最小 RSA/DER 实现（纯标准库）。

微网厅握手要求客户端生成 1024 位 RSA 密钥对，上传 SPKI DER 公钥，
并用服务端 RSA 公钥 PKCS#1 v1.5 加密 16 字节 AES 密钥；
AES-128-ECB 部分复用 sgcc.aes。
"""
from __future__ import annotations

import secrets
import string

from sgcc.aes import aes_ecb_decrypt, aes_ecb_encrypt

_SMALL_PRIMES = (2, 3, 5, 7, 11, 13, 17, 19, 23, 29, 31, 37)


def _is_probable_prime(value: int) -> bool:
    if value < 2:
        return False
    for prime in _SMALL_PRIMES:
        if value % prime == 0:
            return value == prime
    odd = value - 1
    shifts = 0
    while odd % 2 == 0:
        odd //= 2
        shifts += 1
    for base in _SMALL_PRIMES:
        witness = pow(base, odd, value)
        if witness in (1, value - 1):
            continue
        for _ in range(shifts - 1):
            witness = pow(witness, 2, value)
            if witness == value - 1:
                break
        else:
            return False
    return True


def _random_prime(bits: int) -> int:
    top = (1 << (bits - 1)) | (1 << (bits - 2))
    while True:
        candidate = secrets.randbits(bits) | top | 1
        if _is_probable_prime(candidate):
            return candidate


def generate_rsa_key(bits: int = 1024) -> dict[str, int]:
    """生成 RSA 密钥对；1024 位为微网厅握手要求。"""
    exponent = 65537
    while True:
        p = _random_prime(bits // 2)
        q = _random_prime(bits // 2)
        if p == q:
            continue
        phi = (p - 1) * (q - 1)
        try:
            d = pow(exponent, -1, phi)
        except ValueError:
            continue
        modulus = p * q
        if modulus.bit_length() != bits:
            continue
        return {"n": modulus, "e": exponent, "d": d, "p": p, "q": q}


def _der_length(size: int) -> bytes:
    if size < 0x80:
        return bytes([size])
    raw = size.to_bytes((size.bit_length() + 7) // 8, "big")
    return bytes([0x80 | len(raw)]) + raw


def _der_tlv(tag: int, value: bytes) -> bytes:
    return bytes([tag]) + _der_length(len(value)) + value


def _der_integer(value: int) -> bytes:
    raw = value.to_bytes((value.bit_length() + 7) // 8 or 1, "big")
    if raw[0] & 0x80:
        raw = b"\x00" + raw
    return _der_tlv(0x02, raw)


def der_spki(n: int, e: int) -> bytes:
    """编码 SubjectPublicKeyInfo（rsaEncryption）。"""
    algorithm = _der_tlv(
        0x30, _der_tlv(0x06, bytes.fromhex("2A864886F70D010101")) + _der_tlv(0x05, b"")
    )
    pkcs1 = _der_tlv(0x30, _der_integer(n) + _der_integer(e))
    return _der_tlv(0x30, algorithm + _der_tlv(0x03, b"\x00" + pkcs1))


def _read_tlv(data: bytes, offset: int = 0) -> tuple[int, bytes, int]:
    tag = data[offset]
    offset += 1
    length = data[offset]
    offset += 1
    if length & 0x80:
        count = length & 0x7F
        length = int.from_bytes(data[offset:offset + count], "big")
        offset += count
    return tag, data[offset:offset + length], offset + length


def parse_public_der(der: bytes) -> tuple[int, int]:
    """解析 SPKI 或 PKCS#1 DER 公钥，返回 (n, e)。"""
    tag, value, _ = _read_tlv(der)
    if tag != 0x30:
        raise ValueError("Invalid RSA public key DER")
    try:
        first_tag, first_val, offset = _read_tlv(value)
        second_tag, second_val, _ = _read_tlv(value, offset)
        if first_tag == 0x02 and second_tag == 0x02:
            return int.from_bytes(first_val, "big"), int.from_bytes(second_val, "big")
    except (IndexError, ValueError):
        pass
    _, _, offset = _read_tlv(value)
    bit_tag, bit_val, _ = _read_tlv(value, offset)
    if bit_tag == 0x03 and bit_val.startswith(b"\x00"):
        return parse_public_der(bit_val[1:])
    raise ValueError("Unsupported RSA public key DER")


def rsa_encrypt_pkcs1v15(public: tuple[int, int], data: bytes) -> bytes:
    """PKCS#1 v1.5 公钥加密。"""
    n, e = public
    size = (n.bit_length() + 7) // 8
    if len(data) > size - 11:
        raise ValueError("RSA data too large")
    alphabet = (string.ascii_letters + string.digits).encode("ascii")
    padding = bytes(secrets.choice(alphabet) for _ in range(size - len(data) - 3))
    em = b"\x00\x02" + padding + b"\x00" + data
    return pow(int.from_bytes(em, "big"), e, n).to_bytes(size, "big")


def rsa_decrypt_pkcs1v15(private: dict[str, int], data: bytes) -> bytes:
    """PKCS#1 v1.5 私钥解密。"""
    n, d = private["n"], private["d"]
    size = (n.bit_length() + 7) // 8
    if len(data) != size:
        raise ValueError("Invalid RSA ciphertext length")
    em = pow(int.from_bytes(data, "big"), d, n).to_bytes(size, "big")
    if not em.startswith(b"\x00\x02"):
        raise ValueError("Invalid PKCS#1 v1.5 padding")
    separator = em.find(b"\x00", 2)
    if separator < 10:
        raise ValueError("Invalid PKCS#1 v1.5 padding")
    return em[separator + 1:]


def aes_encrypt(key: bytes, data: bytes) -> bytes:
    return aes_ecb_encrypt(key, data)


def aes_decrypt(key: bytes, data: bytes) -> bytes:
    return aes_ecb_decrypt(key, data)
