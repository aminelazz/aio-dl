"""Tests for Mega.nz key unpacking, AES-CBC attribute decryption, and streaming AES-CTR decryption."""

import base64
import json
from pathlib import Path

import pytest
from aiohttp import web
from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes

from aio_dl.engines.mega import (
    MegaEngine,
    a32_to_str,
    decrypt_attr,
    str_to_a32,
    unpack_file_key,
)
from aio_dl.models import DownloadOptions, DownloadTask


def _b64url(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).decode("ascii").rstrip("=")


def _encrypt_attr(name: str, aes_key: bytes) -> str:
    raw = f'MEGA{json.dumps({"n": name})}'.encode("utf-8")
    pad_len = (16 - (len(raw) % 16)) % 16
    raw_padded = raw + b"\x00" * pad_len
    enc = Cipher(algorithms.AES(aes_key), modes.CBC(b"\x00" * 16)).encryptor()
    ct = enc.update(raw_padded) + enc.finalize()
    return _b64url(ct)


def test_mega_key_unpacking_and_attr_decryption():
    # Construct 32-byte Mega file key where words[0..3]^words[4..7] = aes_key
    aes_words = (0x11223344, 0x55667788, 0x99AABBCC, 0xDDEEFF00)
    iv_words = (0xCAFEBABE, 0xDEADBEEF, 0x01020304, 0x05060708)
    packed_words = tuple(aes_words[i] ^ iv_words[i] for i in range(4)) + iv_words
    key_b64 = _b64url(a32_to_str(packed_words))

    aes_key, ctr_iv = unpack_file_key(key_b64)
    assert aes_key == a32_to_str(aes_words)
    assert ctr_iv == a32_to_str((iv_words[0], iv_words[1], 0, 0))

    at_b64 = _encrypt_attr("secret_archive.tar.gz", aes_key)
    attrs = decrypt_attr(at_b64, aes_key)
    assert attrs["n"] == "secret_archive.tar.gz"


@pytest.mark.asyncio
async def test_mega_streaming_ctr_decryption_roundtrip(tmp_path: Path):
    aes_key = b"0123456789abcdef"
    ctr_iv = b"nonce123\x00\x00\x00\x00\x00\x00\x00\x00"
    plaintext = b"Mega streaming AES-128-CTR test payload! " * 2500

    enc = Cipher(algorithms.AES(aes_key), modes.CTR(ctr_iv)).encryptor()
    ciphertext = enc.update(plaintext) + enc.finalize()

    async def handle_dl(request: web.Request) -> web.Response:
        rng = request.headers.get("Range")
        if rng:
            start = int(rng.replace("bytes=", "").split("-")[0])
            return web.Response(status=206, body=ciphertext[start:])
        return web.Response(body=ciphertext)

    app = web.Application()
    app.router.add_get("/mega_blob", handle_dl)
    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, "127.0.0.1", 0)
    await site.start()
    port = site._server.sockets[0].getsockname()[1]

    import aiohttp

    try:
        engine = MegaEngine(chunk_size=1024)
        task = DownloadTask(
            url="https://mega.nz/file/test#key",
            options=DownloadOptions(output_dir=str(tmp_path)),
        )
        dest = tmp_path / "mega_out.bin"

        async def _noop(t: DownloadTask) -> None:
            return None

        async with aiohttp.ClientSession() as session:
            await engine._download_and_decrypt_stream(
                task,
                session,
                f"http://127.0.0.1:{port}/mega_blob",
                aes_key,
                ctr_iv,
                dest,
                len(plaintext),
                0,
                _noop,
            )
        assert dest.read_bytes() == plaintext
    finally:
        await runner.cleanup()
