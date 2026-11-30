"""Tests for Google Drive ID parsing, virus-scan confirmation bypass, and folder selection."""

import pytest

from aio_dl.engines.gdrive import GDriveEngine


def test_gdrive_target_extraction():
    assert GDriveEngine.extract_target(
        "https://drive.google.com/file/d/1A2b3C4d5E6f7G8h9I/view?usp=sharing"
    ) == ("file", "1A2b3C4d5E6f7G8h9I")
    assert GDriveEngine.extract_target(
        "https://drive.google.com/open?id=1A2b3C4d5E6f7G8h9I"
    ) == ("file", "1A2b3C4d5E6f7G8h9I")
    assert GDriveEngine.extract_target(
        "https://drive.google.com/drive/folders/0B123456789abcdef?usp=sharing"
    ) == ("folder", "0B123456789abcdef")


def test_gdrive_virus_scan_confirmation_form():
    html = """
    <html>
      <head><title>big_archive.zip - Google Drive</title></head>
      <body>
        <span class="uc-name-size"><a href="#">big_archive.zip</a> (2.1G)</span>
        <form id="download-form" action="https://drive.usercontent.google.com/download" method="get">
          <input type="hidden" name="id" value="FILE_123">
          <input type="hidden" name="export" value="download">
          <input type="hidden" name="confirm" value="t">
          <input type="hidden" name="uuid" value="abcd-efgh">
        </form>
      </body>
    </html>
    """
    confirmed = GDriveEngine.parse_confirmation_form(html)
    assert confirmed is not None
    assert confirmed.startswith("https://drive.usercontent.google.com/download?")
    assert "id=FILE_123" in confirmed
    assert "confirm=t" in confirmed
    assert "uuid=abcd-efgh" in confirmed
    assert GDriveEngine._extract_title_from_html(html) == "big_archive.zip"


def test_gdrive_folder_entries_parsing():
    html = """
    <html>
      <head><title>Dataset Folder - Google Drive</title></head>
      <body>
        <div data-id="1AbCdEfGhIjKlMnOpQrS"><div aria-label="train.csv"></div></div>
        <div data-id="2ZyXwVuTsRqPoNmLkJiH"><div data-tooltip="weights.safetensors"></div></div>
      </body>
    </html>
    """
    entries = GDriveEngine.parse_folder_entries(html)
    assert entries == [
        ("1AbCdEfGhIjKlMnOpQrS", "train.csv"),
        ("2ZyXwVuTsRqPoNmLkJiH", "weights.safetensors"),
    ]


def test_gdrive_hex_escaped_ivd_and_embeddedfolderview_parsing():
    ivd_json = (
        '[[["1NjEQudp65MsEVDyZluyre2C6plkm2HS4",["FOLDER_ID"],"Episode 01.ass",'
        '"application/octetstream",0,null,0,0,0,1,1,null,null,47358],'
        '["1fRxany5YKal6lvxChu1Af39wbId7jbCF",["FOLDER_ID"],"Subfolder",'
        '"application/vnd.google-apps.folder",0,null,0,0,0,1,1,null,null,0]]]'
    )
    escaped = "".join(f"\\x{ord(ch):02x}" for ch in ivd_json)
    html_ivd = f"<script>window['_DRIVE_ivd'] = '{escaped}';</script>"
    items = GDriveEngine.parse_folder_items(html_ivd)
    assert items == [
        ("1NjEQudp65MsEVDyZluyre2C6plkm2HS4", "Episode 01.ass", 47358, "application/octetstream"),
        ("1fRxany5YKal6lvxChu1Af39wbId7jbCF", "Subfolder", 0, "application/vnd.google-apps.folder"),
    ]

    embed_html = """
    <div class="flip-entry" id="entry-FILE_XYZ">
      <div class="flip-entry-info">
        <a href="https://drive.google.com/file/d/FILE_XYZ/view">
          <div class="flip-entry-title">subs.ass</div>
        </a>
      </div>
    </div>
    """
    assert GDriveEngine.parse_folder_items(embed_html) == [("FILE_XYZ", "subs.ass", None, "")]
