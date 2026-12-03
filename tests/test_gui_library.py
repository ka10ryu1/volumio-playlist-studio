"""音楽ライブラリの画面のテスト。Jev の実行ボタンは押さない。"""

import json
import sqlite3
from pathlib import Path

import pytest
from streamlit.testing.v1 import AppTest
from test_gui import click, run_view, select_rows, wait_for_jobs

from volumio_playlist_studio.albums import album_key, group_albums
from volumio_playlist_studio.config import JEV_ALBUM_QUESTION_VERSION
from volumio_playlist_studio.models import TitleSource, TrackMetadata
from volumio_playlist_studio.sample_data import DEMO_LIBRARY_ROOT, generate_sample_audio
from volumio_playlist_studio.scanner import scan_library
from volumio_playlist_studio.storage import settings_store
from volumio_playlist_studio.storage.album_judgments import AlbumJudgmentRecord, save_album_judgment
from volumio_playlist_studio.storage.database import transaction
from volumio_playlist_studio.storage.evaluations import Split, add_to_evaluation_set
from volumio_playlist_studio.storage.tracks import list_tracks, mark_missing, upsert_track

TABLE = "library-table"
GUIDE = "表の左端で曲を選ぶと、ここに曲の詳細を表示します。"
FILTERED_OUT = "選択していた曲が検索・絞り込みの条件から外れたため、選択を解除しました。"
DELETED = "選択していた曲がライブラリから削除されたため、選択を解除しました。"


def _meta(rel_path: str, genre: str | None = None, title: str = "曲", artist: str = "歌手") -> TrackMetadata:
    return TrackMetadata(
        rel_path=rel_path, title=title, artist=artist, album="アルバム", genre=genre, year=None,
        track_number=None, duration_sec=200.0, bitrate=None, sample_rate=None, channels=None, codec=None,
        file_size=100, mtime_ns=1, title_source=TitleSource.TAG, tags_repaired=False, quick_hash=None,
    )  # fmt: skip


def _add_tracks(conn: sqlite3.Connection, rel_paths: list[str]) -> None:
    """曲名・アーティスト名が同じで、ファイルだけが異なる曲を登録する。"""
    with transaction(conn):
        settings_store.set_value(conn, settings_store.MUSIC_ROOT_KEY, "/music")
        for rel_path in rel_paths:
            upsert_track(conn, "/music", _meta(rel_path), None)


def _detail_path(at: AppTest) -> str | None:
    """詳細に表示している曲のファイルの相対パス。詳細を表示していなければ None。"""
    captions = [c.value for c in at.caption]
    if "選択中の曲" not in captions:
        return None

    return captions[captions.index("選択中の曲") + 1]


def _selected_rows(at: AppTest) -> list[int]:
    return list(at.session_state[TABLE]["selection"]["rows"])


def _infos(at: AppTest) -> list[str]:
    return [message.value for message in at.info]


def test_library_view_with_demo_data(demo: sqlite3.Connection) -> None:
    at = run_view("library")

    assert any("楽曲一覧（60 曲）" in s.value for s in at.subheader)
    assert any("サンプルデータではスキャン" in c.value for c in at.caption)
    at.text_input[1].input("piano").run()
    assert not at.exception
    select_rows(at, TABLE, [0])
    assert any("ルールベース" in m.value for m in at.markdown)
    rows = at.dataframe[0].value
    assert len(rows) == 6
    assert set(rows["アーティスト"]) == {"Demo Quiet Piano"}


@pytest.mark.parametrize(
    ("query", "expected_titles"),
    [
        ("  PiAnO  ", [f"サンプル曲 2-{n}" for n in range(1, 7)]),
        ("サンプル曲 2-1", ["サンプル曲 2-1"]),
        ("サンプルアルバム 2", [f"サンプル曲 2-{n}" for n in range(1, 7)]),
        ("new age", [f"サンプル曲 2-{n}" for n in range(1, 7)]),
    ],
)
def test_library_search_filters_matching_tracks(
    demo: sqlite3.Connection, query: str, expected_titles: list[str]
) -> None:
    at = run_view("library")
    next(t for t in at.text_input if t.label.startswith("検索（")).input(query).run()

    assert not at.exception
    assert sorted(at.dataframe[0].value["曲名"].tolist()) == expected_titles


def test_library_search_no_matches_and_clear(demo: sqlite3.Connection) -> None:
    at = run_view("library")
    next(t for t in at.text_input if t.label.startswith("検索（")).input("該当しない検索語").run()

    assert not at.exception
    assert any(c.value == "0 / 60 曲を表示" for c in at.caption)
    assert not any("曲名" in frame.proto.column_order for frame in at.dataframe)
    assert any("条件に合う曲がありません" in message.value for message in at.info)
    assert not any(message.value == GUIDE for message in at.info)

    next(t for t in at.text_input if t.label.startswith("検索（")).input("   ").run()

    assert not at.exception
    assert len(at.dataframe[0].value) == 60
    assert not any("条件に合う曲がありません" in message.value for message in at.info)
    assert any(message.value == GUIDE for message in at.info)


def test_library_without_tracks_guides_to_scan(app_db: sqlite3.Connection, tmp_path: Path) -> None:
    folder = tmp_path / "Music"
    folder.mkdir()
    with transaction(app_db):
        settings_store.set_value(app_db, settings_store.MUSIC_ROOT_KEY, folder.as_posix())

    at = run_view("library")

    assert any(
        "登録されている曲がありません" in message.value and "スキャン（追加・更新を反映）" in message.value
        for message in at.info
    )
    assert not any("条件に合う曲がありません" in message.value for message in at.info)
    assert not any(t.label.startswith("検索（") for t in at.text_input)
    assert not next(b for b in at.button if b.label == "スキャン（追加・更新を反映）").disabled


@pytest.mark.parametrize(
    ("field", "value", "summary"),
    [
        ("query", "  PiAnO  ", "検索「PiAnO」"),
        ("analysis-state", "未解析", "解析状況「未解析」"),
        ("genre", "ジャズ", "判定ジャンル「ジャズ」"),
    ],
)
def test_library_can_clear_each_filter(demo: sqlite3.Connection, field: str, value: str, summary: str) -> None:
    at = run_view("library")
    assert not any(b.label == "検索・絞り込みを解除" for b in at.button)

    if field == "query":
        at.text_input(key="library-query").input(value).run()
    else:
        at.selectbox(key=f"library-{field}").select(value).run()

    assert not at.exception
    assert any(c.value == f"絞り込み中: {summary}" for c in at.caption)

    click(at, "検索・絞り込みを解除")

    assert len(at.dataframe[0].value) == 60
    assert at.text_input(key="library-query").value == ""
    assert at.selectbox(key="library-analysis-state").value == "すべて"
    assert at.selectbox(key="library-genre").value == "すべて"
    assert not any(c.value.startswith("絞り込み中:") for c in at.caption)
    assert not any(b.label == "検索・絞り込みを解除" for b in at.button)


def test_library_clears_combined_filters_without_changing_display_columns(demo: sqlite3.Connection) -> None:
    at = run_view("library")
    at.checkbox(key="library-detailed").check().run()
    at.text_input(key="library-query").input("該当しない検索語").run()
    at.selectbox(key="library-analysis-state").select("未解析").run()
    at.selectbox(key="library-genre").select("ジャズ").run()

    assert any(
        c.value == "絞り込み中: 検索「該当しない検索語」・解析状況「未解析」・判定ジャンル「ジャズ」"
        for c in at.caption
    )
    assert any(c.value == "0 / 60 曲を表示" for c in at.caption)
    assert not any("曲名" in frame.proto.column_order for frame in at.dataframe)

    click(at, "検索・絞り込みを解除")

    assert len(at.dataframe[0].value) == 60
    assert at.checkbox(key="library-detailed").value is True
    assert list(at.dataframe[0].proto.column_order) == [
        "曲名",
        "アーティスト",
        "時間",
        "解析",
        "判定ジャンル",
        "アルバム",
        "ジャンル（タグ）",
        "ムード",
    ]
    assert not any("条件に合う曲がありません" in message.value for message in at.info)


def test_library_view_scans_and_analyzes_real_folder(app_db: sqlite3.Connection, tmp_path: Path) -> None:
    folder = tmp_path / "Music"
    generate_sample_audio(folder, seconds=8.0)
    at = run_view("library")
    at.text_input[0].input(str(folder))
    click(at, "保存")
    assert settings_store.get_str(app_db, settings_store.MUSIC_ROOT_KEY) == folder.as_posix()

    click(at, "スキャン（追加・更新を反映）")
    wait_for_jobs(at)
    at.run()
    assert any("スキャン が完了しました" in s.value for s in at.success)
    assert any("楽曲一覧（4 曲）" in s.value for s in at.subheader)

    click(at, "未解析の曲を解析")
    wait_for_jobs(at)
    at.run()
    assert any("音響解析 が完了しました" in s.value and "解析 4 曲" in s.value for s in at.success)

    # 壊れたファイルを追加して解析すると、失敗した曲の再試行ボタンが表示される
    (folder / "壊れた.flac").write_bytes(b"broken" * 100)
    click(at, "スキャン（追加・更新を反映）")
    wait_for_jobs(at)
    at.run()
    click(at, "未解析の曲を解析")
    wait_for_jobs(at)
    at.run()
    click(at, "失敗した曲を再試行（1 曲）")
    wait_for_jobs(at)
    at.run()
    assert any("音響解析（再試行） が完了しました" in s.value and "失敗 1 曲" in s.value for s in at.success)


def test_music_folder_form_rejects_invalid_paths(app_db: sqlite3.Connection, tmp_path: Path) -> None:
    at = run_view("library")

    at.text_input[0].input("relative/path")
    click(at, "保存")
    assert any("絶対パス" in e.value for e in at.error)
    at.text_input[0].input(str(tmp_path / "missing"))
    click(at, "保存")
    assert any("見つかりません" in e.value for e in at.error)
    assert settings_store.get_str(app_db, settings_store.MUSIC_ROOT_KEY) is None


def test_jev_panel_shows_estimate_before_calling_api(
    app_db: sqlite3.Connection, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    folder = tmp_path / "Music"
    generate_sample_audio(folder, seconds=3.0)
    scan_library(app_db, folder)
    with transaction(app_db):
        settings_store.set_value(app_db, settings_store.MUSIC_ROOT_KEY, folder.as_posix())

    at = run_view("library")
    assert any("TYPESAFE_API_KEY が未設定" in i.value for i in at.info)

    monkeypatch.setenv("TYPESAFE_API_KEY", "dummy-key-for-test")
    at = run_view("library")
    assert any("未判定の曲: **4 曲**" in m.value for m in at.markdown)
    assert any("リクエスト: **4 件**" in m.value for m in at.markdown)
    assert next(b for b in at.button if b.label == "Jev で判定").disabled  # 確認前は押せない


def test_jev_panel_limits_targets_to_evaluation_split(
    app_db: sqlite3.Connection, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    folder = tmp_path / "Music"
    generate_sample_audio(folder, seconds=3.0)
    scan_library(app_db, folder)
    root = folder.as_posix()
    ids = [t.id for t in list_tracks(app_db, root)]
    with transaction(app_db):
        settings_store.set_value(app_db, settings_store.MUSIC_ROOT_KEY, root)
        add_to_evaluation_set(app_db, {ids[0]: Split.TUNING, ids[1]: Split.HOLDOUT})

    monkeypatch.setenv("TYPESAFE_API_KEY", "dummy-key-for-test")
    at = run_view("library")
    at.checkbox(key="jev-confirm-None").check().run()
    assert not next(b for b in at.button if b.label == "Jev で判定").disabled

    at.radio(key="jev-target").set_value(Split.TUNING).run()
    assert any("未判定の曲: **1 曲**" in m.value for m in at.markdown)
    assert any("リクエスト: **1 件**" in m.value for m in at.markdown)
    assert any("評価済みの曲も対象になります" in c.value for c in at.caption)
    # 判定する曲を切り替えたら、件数の確認をやり直すまで押せない
    assert not at.checkbox(key="jev-confirm-tuning").value
    assert next(b for b in at.button if b.label == "Jev で判定").disabled


def test_children_panel_shows_estimate_and_judged_albums(
    app_db: sqlite3.Connection, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    folder = tmp_path / "Music"
    generate_sample_audio(folder, seconds=3.0)
    scan_library(app_db, folder)
    root = folder.as_posix()
    tracks = list_tracks(app_db, root)
    with transaction(app_db):
        settings_store.set_value(app_db, settings_store.MUSIC_ROOT_KEY, root)
        record = AlbumJudgmentRecord(root, album_key(tracks[0]), JEV_ALBUM_QUESTION_VERSION, 0.9, None)
        save_album_judgment(app_db, record)

    pending = len(group_albums(tracks)) - 1
    assert pending > 0
    at = run_view("library")
    # API キーがなくても、判定済みの結果は確認できる
    assert any("未判定の曲は子供向けではないものとして扱います" in i.value for i in at.info)
    assert any("子供向けと判定したアルバム: 1 件" in m.value for m in at.markdown)

    monkeypatch.setenv("TYPESAFE_API_KEY", "dummy-key-for-test")
    at = run_view("library")
    assert any(f"未判定のアルバム: **{pending} 件**" in m.value for m in at.markdown)
    assert next(b for b in at.button if b.label == "子供向けか判定").disabled  # 確認前は押せない


def test_library_filters_and_empty_results(demo: sqlite3.Connection) -> None:
    at = run_view("library")
    next(s for s in at.selectbox if s.label == "解析状況").select("未解析").run()
    assert any("条件に合う曲がありません" in i.value for i in at.info)
    next(s for s in at.selectbox if s.label == "解析状況").select("解析済み").run()
    next(s for s in at.selectbox if s.label == "判定ジャンルで絞り込み").select("ジャズ").run()
    rows = at.dataframe[0].value
    assert len(rows) > 0
    assert set(rows["判定ジャンル"]) == {"ジャズ"}
    assert set(rows["解析"]) == {"解析済み"}
    select_rows(at, TABLE, [0])
    assert next(e for e in at.expander if e.label == "音響特徴量・判定の詳細").proto.expanded is False


def test_classification_details_do_not_show_none(demo: sqlite3.Connection) -> None:
    at = run_view("library")
    select_rows(at, TABLE, [0])
    details = next(d.value for d in at.dataframe if "確信度" in d.value.columns)
    assert set(details["確信度"]) == {"対象外"}
    assert "判定保留" in details["スコア (0〜1)"].tolist()
    assert not details.isna().any().any()


def test_genre_tags_lists_demo_tags_without_unmatched(demo: sqlite3.Connection) -> None:
    at = run_view("library")

    assert any(e.label == "ジャンルタグの表記（10 種類、当てはまらない表記 0 種類）" for e in at.expander)
    tags = next(d.value for d in at.dataframe if "表記" in d.value.columns)
    assert dict(zip(tags["表記"], tags["ジャンル"], strict=True))["（タグなし）"] == "不明"

    next(c for c in at.checkbox if c.label == "当てはまらない表記だけを表示").check().run()

    assert not at.exception
    assert any("該当する表記はありません" in c.value for c in at.caption)


def test_genre_tags_shows_unmatched_tags_on_screen(app_db: sqlite3.Connection) -> None:
    with transaction(app_db):
        settings_store.set_value(app_db, settings_store.MUSIC_ROOT_KEY, "/music")
        for i, genre in enumerate(["架空の表記", "架空の表記", "Rock", None]):
            upsert_track(app_db, "/music", _meta(f"{i}.flac", genre), None)

    at = run_view("library")
    assert any(e.label == "ジャンルタグの表記（3 種類、当てはまらない表記 1 種類）" for e in at.expander)

    next(c for c in at.checkbox if c.label == "当てはまらない表記だけを表示").check().run()

    tags = next(d.value for d in at.dataframe if "表記" in d.value.columns)
    assert tags.to_dict("records") == [{"表記": "架空の表記", "ジャンル": "不明", "曲数": 2}]


@pytest.mark.parametrize("row", [0, 9, 59])
def test_library_shows_detail_of_selected_row(demo: sqlite3.Connection, row: int) -> None:
    """表で選んだ行の曲の詳細を、表の 1 回の選択だけで表示する。選択を外すと案内に戻る。"""
    expected = list_tracks(demo, DEMO_LIBRARY_ROOT)[row]
    at = run_view("library")

    assert GUIDE in _infos(at)
    assert _detail_path(at) is None
    assert not any(e.label == "音響特徴量・判定の詳細" for e in at.expander)

    select_rows(at, TABLE, [row])

    assert _detail_path(at) == expected.rel_path
    assert any(m.value == f"**{expected.display_title}**" for m in at.markdown)
    assert GUIDE not in _infos(at)
    # 基本情報・音響特徴量・分類結果を引き続き確認できる
    assert any(m.value.startswith(f"アーティスト: {expected.display_artist}") for m in at.markdown)
    assert any("推定 BPM" in d.value["特徴量"].tolist() for d in at.dataframe if "特徴量" in d.value.columns)
    assert any(m.value == "**判定結果: ルールベース**" for m in at.markdown)

    select_rows(at, TABLE, [])

    assert _detail_path(at) is None
    assert GUIDE in _infos(at)


def test_library_distinguishes_tracks_with_same_title_and_artist(app_db: sqlite3.Connection) -> None:
    _add_tracks(app_db, ["a.flac", "b.flac", "c.flac"])
    at = run_view("library")
    assert set(at.dataframe[0].value["曲名"]) == {"曲"}

    select_rows(at, TABLE, [1])
    assert _detail_path(at) == "b.flac"

    select_rows(at, TABLE, [2])
    assert _detail_path(at) == "c.flac"


def test_library_ignores_selected_row_outside_listed_rows(app_db: sqlite3.Connection) -> None:
    """表示した行の範囲外の行番号は、どの曲にも対応付けない。"""
    _add_tracks(app_db, ["a.flac", "b.flac"])
    at = run_view("library")

    select_rows(at, TABLE, [2])

    assert _detail_path(at) is None
    assert GUIDE in _infos(at)


def test_library_keeps_selection_through_search_and_filters(demo: sqlite3.Connection) -> None:
    """選んだ曲が表示対象に残る間は、並びが変わっても同じ曲を選び続け、表の行選択も付け直す。"""
    tracks = list_tracks(demo, DEMO_LIBRARY_ROOT)
    target = next(t for t in tracks if t.display_title == "サンプル曲 4-4")
    at = run_view("library")
    select_rows(at, TABLE, [tracks.index(target)])
    genre = at.dataframe[0].value["判定ジャンル"].tolist()[tracks.index(target)]

    at.text_input(key="library-query").input("jazz").run()
    titles = at.dataframe[0].value["曲名"].tolist()
    assert 0 < titles.index(target.display_title) < tracks.index(target)
    assert _selected_rows(at) == [titles.index(target.display_title)]
    assert _detail_path(at) == target.rel_path

    at.selectbox(key="library-genre").select(genre).run()
    at.selectbox(key="library-analysis-state").select("解析済み").run()
    titles = at.dataframe[0].value["曲名"].tolist()
    assert _selected_rows(at) == [titles.index(target.display_title)]
    assert _detail_path(at) == target.rel_path

    click(at, "検索・絞り込みを解除")
    assert _selected_rows(at) == [tracks.index(target)]
    assert _detail_path(at) == target.rel_path
    assert not any(message in _infos(at) for message in (FILTERED_OUT, DELETED, GUIDE))


@pytest.mark.parametrize(
    ("key", "value", "no_results"),
    [
        ("library-query", "piano", False),
        ("library-query", "該当しない検索語", True),
        ("library-genre", "ジャズ", False),
        ("library-analysis-state", "未解析", True),
    ],
)
def test_library_clears_selection_when_track_is_filtered_out(
    demo: sqlite3.Connection, key: str, value: str, no_results: bool
) -> None:
    folk = next(i for i, t in enumerate(list_tracks(demo, DEMO_LIBRARY_ROOT)) if t.display_title == "サンプル曲 8-1")
    at = run_view("library")
    select_rows(at, TABLE, [folk])

    if key == "library-query":
        at.text_input(key=key).input(value).run()
    else:
        at.selectbox(key=key).select(value).run()

    assert not at.exception
    assert FILTERED_OUT in _infos(at)
    assert _detail_path(at) is None
    assert ("条件に合う曲がありません" in " ".join(_infos(at))) is no_results
    assert (GUIDE in _infos(at)) is not no_results

    # 条件を解除しても、外れた曲は選び直さない。解除の案内は 1 回だけ表示する
    click(at, "検索・絞り込みを解除")
    assert _detail_path(at) is None
    assert GUIDE in _infos(at)
    assert FILTERED_OUT not in _infos(at)


def test_library_clears_selection_when_track_is_deleted(app_db: sqlite3.Connection) -> None:
    _add_tracks(app_db, ["a.flac", "b.flac", "c.flac"])
    ids = [t.id for t in list_tracks(app_db, "/music")]
    at = run_view("library")
    select_rows(at, TABLE, [1])

    with transaction(app_db):
        mark_missing(app_db, [ids[1]])

    at.run()

    assert DELETED in _infos(at)
    assert _detail_path(at) is None
    assert _selected_rows(at) == []
    assert at.dataframe[0].value["曲名"].tolist() == ["曲", "曲"]

    # 削除後の並びでの行番号で、残った曲を選び直せる
    select_rows(at, TABLE, [1])
    assert _detail_path(at) == "c.flac"


def test_library_clears_selection_without_notice_when_library_is_switched(app_db: sqlite3.Connection) -> None:
    """音楽フォルダを切り替えたら、前のフォルダでの選択を引き継がず、削除されたとも案内しない。"""
    _add_tracks(app_db, ["a.flac", "b.flac"])
    at = run_view("library")
    select_rows(at, TABLE, [1])
    assert _detail_path(at) == "b.flac"

    click(at, "サンプルデータで試す")

    assert any("楽曲一覧（60 曲）" in s.value for s in at.subheader)
    assert _detail_path(at) is None
    assert GUIDE in _infos(at)
    assert DELETED not in _infos(at)
    assert FILTERED_OUT not in _infos(at)
    assert _selected_rows(at) == []

    select_rows(at, TABLE, [0])
    assert _detail_path(at) == list_tracks(app_db, DEMO_LIBRARY_ROOT)[0].rel_path


def test_library_clears_selection_when_library_becomes_empty(app_db: sqlite3.Connection) -> None:
    _add_tracks(app_db, ["a.flac"])
    at = run_view("library")
    select_rows(at, TABLE, [0])
    assert _detail_path(at) == "a.flac"

    with transaction(app_db):
        mark_missing(app_db, [t.id for t in list_tracks(app_db, "/music")])

    at.run()

    assert DELETED in _infos(at)
    assert any("登録されている曲がありません" in message for message in _infos(at))
    assert _detail_path(at) is None


def test_library_selection_follows_track_when_rows_shift(app_db: sqlite3.Connection) -> None:
    """スキャンで前に曲が増えて行番号がずれても、選んだ曲を選び続ける。"""
    _add_tracks(app_db, ["b.flac", "c.flac"])
    at = run_view("library")
    select_rows(at, TABLE, [1])

    _add_tracks(app_db, ["a.flac"])
    at.run()

    assert _detail_path(at) == "c.flac"
    assert _selected_rows(at) == [2]
    # 画面の表でも、ずれた後の行に選択を付け直す
    assert json.loads(at.dataframe[0].proto.selection_state)["selection"]["rows"] == [2]


def test_library_maps_selection_to_rows_shown_when_selected(app_db: sqlite3.Connection) -> None:
    """表示した後に一覧が変わっても、選んだ行は選んだときに表示していた並びで曲に対応付ける。"""
    _add_tracks(app_db, ["b.flac", "c.flac"])
    at = run_view("library")

    # 表示中の 2 行目（c.flac）を選んだときには、DB 側で前に曲が増えている
    _add_tracks(app_db, ["a.flac"])
    select_rows(at, TABLE, [1])

    assert _detail_path(at) == "c.flac"
    assert _selected_rows(at) == [2]
    assert at.dataframe[0].value["曲名"].tolist() == ["曲", "曲", "曲"]
