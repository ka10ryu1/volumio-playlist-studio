"""未設定・未作成の状態から、次の操作へ進む画面遷移を検証する。"""

import sqlite3

import pytest
from streamlit.testing.v1 import AppTest
from test_gui import APP, TIMEOUT, click, draft_titles, navigate

from volumio_playlist_studio.models import Mood
from volumio_playlist_studio.storage import settings_store
from volumio_playlist_studio.storage.database import transaction
from volumio_playlist_studio.storage.playlists import list_playlists


@pytest.mark.parametrize("page", ["playlist", "manage"])
def test_unconfigured_page_opens_music_folder_setup(page: str) -> None:
    at = AppTest.from_file(APP, default_timeout=TIMEOUT).run()
    navigate(at, page)

    assert any("音楽フォルダが未設定" in message.value for message in at.info)
    click(at, "音楽ライブラリを開く")

    assert at.title[0].value == "音楽ライブラリ"
    assert any(field.label == "音楽フォルダ" for field in at.text_input)
    assert any(button.label == "サンプルデータで試す" for button in at.button)


def test_playlist_without_tracks_opens_library_scan(app_db: sqlite3.Connection) -> None:
    with transaction(app_db):
        settings_store.set_value(app_db, settings_store.MUSIC_ROOT_KEY, "/empty-music")

    at = AppTest.from_file(APP, default_timeout=TIMEOUT).run()
    navigate(at, "playlist")

    assert any("スキャン" in message.value for message in at.info)
    assert not any(button.label == "プレイリストを生成" for button in at.button)
    click(at, "音楽ライブラリを開く")

    assert at.title[0].value == "音楽ライブラリ"
    assert any(button.label == "スキャン（追加・更新を反映）" for button in at.button)


def test_empty_management_opens_creation(demo: sqlite3.Connection) -> None:
    at = AppTest.from_file(APP, default_timeout=TIMEOUT).run()
    navigate(at, "manage")

    assert any("保存したプレイリストがありません" in caption.value for caption in at.caption)
    click(at, "プレイリストを作成")

    assert at.title[0].value == "プレイリスト作成"
    assert any(button.label == "プレイリストを生成" for button in at.button)
    assert not list_playlists(demo)


def test_empty_management_returns_to_existing_draft(demo: sqlite3.Connection) -> None:
    at = AppTest.from_file(APP, default_timeout=TIMEOUT).run()
    click(at, "プレイリストを作成")
    click(at, "プレイリストを生成")
    click(at, "好みでない")
    before = draft_titles(at)
    at.text_input(key="pl_name").input("編集中のプレイリスト").run()
    at.selectbox(key="pl_mood").set_value(Mood.FOCUS).run()

    navigate(at, "manage")
    click(at, "プレイリストを作成")

    assert at.title[0].value == "プレイリスト作成"
    assert draft_titles(at) == before
    assert at.text_input(key="pl_name").value == "編集中のプレイリスト"
    assert at.selectbox(key="pl_mood").value == Mood.FOCUS
    assert not list_playlists(demo)
