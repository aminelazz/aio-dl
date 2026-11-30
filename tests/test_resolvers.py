"""Tests for Buzzheavier, FuckingFast, MediaFire, 1Fichier, KrakenFiles, and Cloud/Dev resolvers."""

import base64

import aiohttp
import pytest
from aiohttp import web

from aio_dl.engines.buzzheavier import BuzzheavierEngine
from aio_dl.engines.cloud_dev import CloudDevEngine
from aio_dl.engines.filehosts import FileHostEngine
from aio_dl.engines.gofile import GofileEngine
from aio_dl.engines.http import DEFAULT_USER_AGENT, HttpEngine
from aio_dl.engines.mediafire import MediafireEngine
from aio_dl.models import DownloadOptions, DownloadTask


def test_cloud_dev_url_transforms():
    assert (
        CloudDevEngine.transform_dropbox_url("https://www.dropbox.com/s/abc/test.zip?dl=0")
        == "https://www.dropbox.com/s/abc/test.zip?dl=1"
    )
    assert (
        CloudDevEngine.transform_huggingface_url(
            "https://huggingface.co/meta-llama/Llama-3/blob/main/config.json"
        )
        == "https://huggingface.co/meta-llama/Llama-3/resolve/main/config.json?download=true"
    )
    token = CloudDevEngine.encode_onedrive_share_token("https://1drv.ms/u/s!abc")
    assert token.startswith("u!")


@pytest.mark.asyncio
async def test_cloud_dev_github_blob_resolve():
    engine = CloudDevEngine(HttpEngine())
    task = DownloadTask(url="https://github.com/python/cpython/blob/main/README.rst")
    async with aiohttp.ClientSession() as session:
        items = await engine.resolve(task, session)
    assert len(items) == 1
    assert items[0].url == "https://raw.githubusercontent.com/python/cpython/main/README.rst"
    assert items[0].filename == "README.rst"


def test_buzzheavier_and_fuckingfast_html_parsers():
    ff_html = """
    <html>
      <meta name="title" content="game_patch.rar">
      <script>
        function dl() { window.open("https://fuckingfast.co/dl/xyz987/game_patch.rar"); }
      </script>
    </html>
    """
    url, name = BuzzheavierEngine.parse_fuckingfast_html(ff_html)
    assert url == "https://fuckingfast.co/dl/xyz987/game_patch.rar"
    assert name == "game_patch.rar"


def test_mediafire_direct_and_scrambled_extraction():
    scrambled = base64.b64encode(b"https://download123.mediafire.com/abc/file.zip").decode()
    html_scrambled = f'<a id="downloadButton" data-scrambled-url="{scrambled}">Download</a>'
    url, _ = MediafireEngine.extract_direct_link(html_scrambled)
    assert url == "https://download123.mediafire.com/abc/file.zip"

    html_direct = (
        '<div class="dl-btn-label" title="archive.7z"></div>'
        '<a id="downloadButton" href="https://download99.mediafire.com/xyz/archive.7z">DL</a>'
    )
    url2, name2 = MediafireEngine.extract_direct_link(html_direct)
    assert url2 == "https://download99.mediafire.com/xyz/archive.7z"
    assert name2 == "archive.7z"


def test_filehost_1fichier_and_kraken_parsers():
    fichier_html = (
        '<a class="ok btn-general btn-orange" href="https://a-1.1fichier.com/c123456">Click</a>'
    )
    assert (
        FileHostEngine.parse_1fichier_download_link(fichier_html)
        == "https://a-1.1fichier.com/c123456"
    )

    kraken_html = """
    <form id="dl-form" action="/download/hash999" method="post">
      <input type="hidden" id="dl-token" name="token" value="tok_secret_123" />
    </form>
    """
    action, token = FileHostEngine.parse_kraken_form(kraken_html)
    assert action == "/download/hash999"
    assert token == "tok_secret_123"


@pytest.mark.asyncio
async def test_buzzheavier_mock_hx_redirect_end_to_end(tmp_path):
    async def handle_page(request: web.Request) -> web.Response:
        return web.Response(text="<html><title>modpack.zip</title></html>")

    async def handle_dl_req(request: web.Request) -> web.Response:
        assert request.headers.get("HX-Request") == "true"
        return web.Response(status=200, headers={"hx-redirect": "/cdn/modpack.zip"})

    async def handle_cdn(request: web.Request) -> web.Response:
        return web.Response(body=b"ZIPDATA123")

    app = web.Application()
    app.router.add_get("/item1", handle_page)
    app.router.add_get("/item1/download", handle_dl_req)
    app.router.add_get("/cdn/modpack.zip", handle_cdn)
    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, "127.0.0.1", 0)
    await site.start()
    port = site._server.sockets[0].getsockname()[1]

    try:
        http_engine = HttpEngine()
        buzz_engine = BuzzheavierEngine(http_engine)
        task = DownloadTask(
            url=f"http://127.0.0.1:{port}/item1",
            options=DownloadOptions(output_dir=str(tmp_path)),
        )

        async def _noop(t: DownloadTask) -> None:
            return None

        async with aiohttp.ClientSession() as session:
            out = await buzz_engine.download(task, session, _noop)
        assert out.name == "modpack.zip"
        assert out.read_bytes() == b"ZIPDATA123"
    finally:
        await runner.cleanup()


def test_gofile_website_token_generation():
    wt = GofileEngine.generate_website_token(
        token="tok123",
        user_agent=DEFAULT_USER_AGENT,
        language="en-US",
        salt="12af056dacea0b",
        timestamp=14400 * 100,
    )
    assert len(wt) == 64
    assert wt == GofileEngine.generate_website_token(
        token="tok123",
        user_agent=DEFAULT_USER_AGENT,
        language="en-US",
        salt="12af056dacea0b",
        timestamp=14400 * 100 + 60,
    )
