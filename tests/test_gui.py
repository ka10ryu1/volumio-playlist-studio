"""Streamlit の画面のテストのうち、アプリ全体や複数の画面にまたがるもの。

画面ごとのテストは test_gui_<画面>.py に置き、AppTest で画面を操作するヘルパー（run_view、click など）は
このファイルから import する。実際の外部 API・Volumio とは通信しない。
"""

import re
import sqlite3
import time
from pathlib import Path

import pytest
from streamlit.proto.SelectWidgetFilterMode_pb2 import SelectWidgetFilterMode
from streamlit.testing.v1 import AppTest

from volumio_playlist_studio.eras import EraMode
from volumio_playlist_studio.jobs import BackgroundJob
from volumio_playlist_studio.models import Mood
from volumio_playlist_studio.playlist import ChildrenMode, CreationMethod
from volumio_playlist_studio.sample_data import DEMO_LIBRARY_ROOT, load_demo_library
from volumio_playlist_studio.storage import settings_store
from volumio_playlist_studio.storage.database import transaction
from volumio_playlist_studio.storage.exclusions import ExclusionReason, list_exclusions
from volumio_playlist_studio.storage.playlists import (
    PlaylistDraft,
    PlaylistEntry,
    delete_playlist,
    list_playlists,
    save_playlist,
)
from volumio_playlist_studio.storage.tracks import list_tracks

APP = str(Path(__file__).parents[1] / "src" / "volumio_playlist_studio" / "gui" / "app.py")
TIMEOUT = 60
# プレイリスト作成画面の曲一覧の 1 行（「1. 曲名 — アーティスト（3:20・ジャンル）」）
_DRAFT_ROW = re.compile(
    r"(?P<number>\d+)\. (?P<title>.+) — (?P<artist>.+)（(?P<duration>[^（）・]+)・(?P<genre>[^（）]+)）"
)
_LOADING = "曲を読み込んでいます"
# 曲の読み込みが終わるのを待つ上限（回数 × 間隔）
_WAIT_TRIES = 200
_WAIT_INTERVAL_SEC = 0.05


def view_script(view: str) -> None:
    """1 つの画面だけを表示するスクリプト。AppTest がこの関数のソースを実行する。"""
    import importlib

    from volumio_playlist_studio.gui.context import open_context, show_job_message, show_jobs

    ctx = open_context()
    try:
        show_job_message()
        show_jobs()
        importlib.import_module(f"volumio_playlist_studio.gui.views.{view}").render(ctx)
    finally:
        ctx.conn.close()


def run_view(view: str) -> AppTest:
    at = AppTest.from_function(view_script, args=(view,), default_timeout=TIMEOUT)
    at.run()
    assert not at.exception
    return at


def click(at: AppTest, label: str) -> AppTest:
    next(b for b in at.button if b.label == label).click().run()
    assert not at.exception, [e.value for e in at.exception]
    return at


def navigate(at: AppTest, url_path: str) -> None:
    """本体で登録されたページへ、サイドバーで選んだ場合と同じ要求を送る。"""
    # AppTest.switch_page はファイルのページしか扱えないため、関数で定義したページでは
    # AppTest 内部の遷移先指定を使う。ページの登録・実行と入力保持は本体に任せる。
    at._page_hash = next(
        page_hash for page_hash, page in at._registered_pages.items() if page.get("url_pathname") == url_path
    )
    at.run()
    assert not at.exception, [e.value for e in at.exception]
    # 遷移先の指定を残すと、以降の操作のたびにこのページへ戻されるため、ブラウザと同じく
    # 最後に表示したページ（画面のボタンで移動した先を含む）で再実行させる
    at._page_hash = ""


def select_rows(at: AppTest, key: str, rows: list[int]) -> AppTest:
    """表（st.dataframe）の行を、画面で左端を選んだ場合と同じように選ぶ。"""
    # AppTest は表の行選択を操作できないため、選択状態をセッション状態に書き込んで再実行する
    at.session_state[key] = {"selection": {"rows": rows, "columns": []}}
    at.run()
    assert not at.exception, [e.value for e in at.exception]
    return at


def draft_rows(at: AppTest) -> list[dict[str, str]]:
    """プレイリスト作成画面の曲一覧の各行を、表示順に返す。

    Returns:
        行ごとの曲名（title）・アーティスト（artist）・時間（duration）・ジャンル（genre）。
    """
    rows = [m for t in at.text if (m := _DRAFT_ROW.fullmatch(t.value))]
    assert [int(m["number"]) for m in rows] == list(range(1, len(rows) + 1))
    return [{k: v for k, v in m.groupdict().items() if k != "number"} for m in rows]


def draft_titles(at: AppTest) -> list[str]:
    """プレイリスト作成画面の曲一覧の曲名を、表示順に返す。"""
    return [row["title"] for row in draft_rows(at)]


def click_row(at: AppTest, label: str, index: int) -> AppTest:
    """プレイリスト作成画面の曲一覧で、index 番目（0 始まり）の行のボタンを押す。"""
    [b for b in at.button if b.label == label][index].click().run()
    assert not at.exception, [e.value for e in at.exception]
    return at


def is_loading_track(at: AppTest) -> bool:
    """曲を再生するプレーヤーが、曲のファイルを読み込み中かどうか。"""
    return any(_LOADING in c.value for c in at.caption)


def wait_track_loaded(at: AppTest) -> AppTest:
    """バックグラウンドでの曲の読み込みが終わるまで、画面を再実行する。"""
    for _ in range(_WAIT_TRIES):
        if not is_loading_track(at):
            return at

        time.sleep(_WAIT_INTERVAL_SEC)
        at.run()
        assert not at.exception

    raise AssertionError("track did not finish loading")


def submit(at: AppTest, form_id: str) -> None:
    """フォームの送信ボタンを押す。同じ「保存」ボタンが複数あるため、フォームの ID で区別する。"""
    next(b for b in at.button if b.form_id == form_id).click().run()
    assert not at.exception, [e.value for e in at.exception]


def wait_for_jobs(at: AppTest) -> None:
    jobs: dict[str, BackgroundJob] = at.session_state["jobs"]
    for job in jobs.values():
        job.join(timeout=TIMEOUT)


def show_job_result(at: AppTest) -> None:
    """バックグラウンド処理の終了を待ち、結果のメッセージを表示させる。

    処理がすぐに終わると、ボタンを押した後の再実行の中で結果が表示済みになる。
    もう一度実行するとメッセージが消えるため、結果をまだ表示していない場合だけ再実行する。
    """
    wait_for_jobs(at)
    if at.session_state["jobs"]:
        at.run()
        assert not at.exception


def test_app_starts_without_library_and_loads_demo() -> None:
    at = AppTest.from_file(APP, default_timeout=TIMEOUT)
    at.run()

    assert not at.exception
    assert any("未設定" in i.value for i in at.info)
    click(at, "サンプルデータで試す")

    metrics = {m.label: m.value for m in at.metric}
    assert metrics["登録楽曲数"] == "60"
    assert any(m.value == "音響解析済み **60 曲**　／　未解析 **0 曲**" for m in at.markdown)


def test_refresh_button_shows_latest_data(app_db: sqlite3.Connection) -> None:
    at = AppTest.from_file(APP, default_timeout=TIMEOUT)
    at.run()
    assert any("未設定" in i.value for i in at.info)

    # 別の画面やバックグラウンド処理で DB が更新された状態にする
    load_demo_library(app_db)
    with transaction(app_db):
        settings_store.set_value(app_db, settings_store.MUSIC_ROOT_KEY, DEMO_LIBRARY_ROOT)

    click(at, "更新")

    metrics = {m.label: m.value for m in at.metric}
    assert metrics["登録楽曲数"] == "60"


@pytest.mark.parametrize(
    "view",
    ["dashboard", "library", "playlist_page", "manage_page", "evaluation_page", "settings_page", "release_notes_page"],
)
def test_every_view_has_refresh_button(demo: sqlite3.Connection, view: str) -> None:
    at = run_view(view)

    assert [b.label for b in at.button].count("更新") == 1
    click(at, "更新")


def test_sidebar_links_to_github_issues() -> None:
    at = AppTest.from_file(APP, default_timeout=TIMEOUT)
    at.run()

    assert not at.exception
    links = [e.proto for e in at.sidebar.get("link_button")]
    assert [(link.label, link.url) for link in links] == [
        ("問い合わせ（GitHub）", "https://github.com/ka10ryu1/volumio-playlist-studio/issues")
    ]


@pytest.mark.parametrize(
    ("host", "expected"),
    [
        ("192.168.1.22:3000", [("Volumio を開く", "http://192.168.1.22:3000/")]),
        # 形式が不正な接続先では、別の URL を開かないようボタンを出さない
        ("http://volumio.local/api", []),
    ],
)
def test_sidebar_links_to_volumio(demo: sqlite3.Connection, host: str, expected: list[tuple[str, str]]) -> None:
    with transaction(demo):
        settings_store.set_value(demo, settings_store.VOLUMIO_HOST_KEY, host)

    at = AppTest.from_file(APP, default_timeout=TIMEOUT)
    at.run()

    assert not at.exception
    links = [e.proto for e in at.sidebar.get("link_button")]
    assert [(link.label, link.url) for link in links] == [
        ("問い合わせ（GitHub）", "https://github.com/ka10ryu1/volumio-playlist-studio/issues"),
        *expected,
    ]


def test_release_notes_page_is_registered_in_navigation() -> None:
    at = AppTest.from_file(APP, default_timeout=TIMEOUT).run()
    navigate(at, "release-notes")

    assert [t.value for t in at.title] == ["リリースノート"]
    assert any(e.label.endswith("　リリースノート画面を追加") for e in at.expander)


def test_dashboard_navigates_to_playlist(demo: sqlite3.Connection) -> None:
    at = AppTest.from_file(APP, default_timeout=TIMEOUT).run()
    click(at, "プレイリストを作成")
    assert [t.value for t in at.title] == ["プレイリスト作成"]
    click(at, "プレイリストを生成")
    assert not next(e for e in at.expander if e.label == "1. 選曲の条件").proto.expanded
    assert [t.label for t in at.tabs] == ["2. 曲を編集", "3. 保存"]
    assert draft_rows(at)


def test_dashboard_navigates_to_library(demo: sqlite3.Connection) -> None:
    at = AppTest.from_file(APP, default_timeout=TIMEOUT).run()
    click(at, "音楽ライブラリを開く")
    assert [t.value for t in at.title] == ["音楽ライブラリ"]


def test_select_widgets_do_not_accept_typing_except_track_search(demo: sqlite3.Connection) -> None:
    """選択欄は文字入力を受け付けない（スマートフォンでソフトウェアキーボードを出さない）。

    曲名で検索して選ぶ「追加する曲」だけは文字入力を受け付ける。
    """
    at = run_view("playlist_page")
    click(at, "プレイリストを生成")
    click(at, "プレイリストを保存")
    screens = [at, run_view("library"), run_view("settings_page")]
    at = run_view("evaluation_page")
    click(at, "無作為に選んで追加")
    screens.append(at)

    widgets = [w for screen in screens for w in [*screen.selectbox, *screen.multiselect]]
    typable = [w.label for w in widgets if w.proto.filter_mode != SelectWidgetFilterMode.FILTER_MODE_NONE]

    assert typable == ["追加する曲"]
    assert [w.label for w in widgets].count("プレイリスト") == 1
    assert {w.label for w in widgets} >= {
        "ジャンルを選ぶ（全ジャンル以外の場合）",
        "並べ替える曲",
        "プレイリスト",
        "解析状況",
        "判定ジャンルで絞り込み",
        "サンプリング周波数（Hz）",
        "曲",
        "誤りの場合、正しいジャンル",
        "誤りの場合、正しいムード",
        "雰囲気に合わなかった曲",
    }


def test_playlist_round_trip_keeps_unsaved_inputs_and_draft(demo: sqlite3.Connection) -> None:
    at = AppTest.from_file(APP, default_timeout=TIMEOUT).run()
    click(at, "プレイリストを作成")
    click(at, "プレイリストを生成")
    click(at, "好みでない")
    before = draft_titles(at)
    at.text_input(key="pl_name").input("戻って編集する名前").run()
    at.selectbox(key="pl_mood").set_value(Mood.FOCUS).run()
    at.radio(key="pl_length").set_value("曲数").run()
    at.number_input(key="pl_count").set_value(7).run()
    at.number_input(key="pl_seed").set_value(2024).run()
    unapplied = [i.value for i in at.info if "まだ曲一覧に反映されていません" in i.value]
    assert unapplied
    navigate(at, "settings")
    assert [t.value for t in at.title] == ["設定"]
    assert not draft_rows(at)
    navigate(at, "playlist")
    assert [t.value for t in at.title] == ["プレイリスト作成"]
    assert at.text_input(key="pl_name").value == "戻って編集する名前"
    assert at.selectbox(key="pl_mood").value == Mood.FOCUS
    assert at.number_input(key="pl_count").value == 7
    assert at.number_input(key="pl_seed").value == 2024
    assert draft_titles(at) == before
    # 画面移動では再生成せず、戻った後も未反映の条件として同じ案内を表示する
    assert [i.value for i in at.info if "まだ曲一覧に反映されていません" in i.value] == unapplied


def test_playlist_round_trip_keeps_track_selected_for_reordering(demo: sqlite3.Connection) -> None:
    at = AppTest.from_file(APP, default_timeout=TIMEOUT).run()
    navigate(at, "playlist")
    click(at, "プレイリストを生成")
    first = at.selectbox(key="pl_edit_track").value
    at.selectbox(key="pl_edit_track").select_index(1).run()
    second = at.selectbox(key="pl_edit_track").value
    assert second not in (None, first)

    navigate(at, "settings")
    navigate(at, "playlist")

    # 戻った後も、並べ替える曲として選んでいた 2 曲目が選ばれたままになっている
    assert at.selectbox(key="pl_edit_track").value == second


def test_playlist_round_trip_keeps_detail_options(demo: sqlite3.Connection) -> None:
    at = AppTest.from_file(APP, default_timeout=TIMEOUT).run()
    navigate(at, "playlist")
    click(at, "プレイリストを生成")
    at.slider(key="pl_duration").set_value(90).run()
    at.radio(key="pl_children").set_value(ChildrenMode.INCLUDE).run()
    at.number_input(key="pl_min_track_sec").set_value(30).run()
    at.checkbox(key="pl_album_limit_on").check().run()
    at.number_input(key="pl_album_limit").set_value(4).run()
    at.slider(key="pl_novelty").set_value(0.8).run()
    at.slider(key="pl_randomness").set_value(0.9).run()
    at.checkbox(key="pl_artist").uncheck().run()
    at.checkbox(key="pl_duplicates").uncheck().run()
    at.checkbox(key="pl_smooth").uncheck().run()
    unapplied = unapplied_notices(at)
    assert unapplied

    navigate(at, "settings")
    navigate(at, "playlist")

    # 作成方法によらず表示する詳細設定も、画面を往復した後に入力した値のまま残り、未反映の案内も変わらない
    assert at.slider(key="pl_duration").value == 90
    assert at.radio(key="pl_children").value == ChildrenMode.INCLUDE
    assert at.number_input(key="pl_min_track_sec").value == 30
    assert at.checkbox(key="pl_album_limit_on").value
    assert at.number_input(key="pl_album_limit").value == 4
    assert at.slider(key="pl_novelty").value == 0.8
    assert at.slider(key="pl_randomness").value == 0.9
    assert not at.checkbox(key="pl_artist").value
    assert not at.checkbox(key="pl_duplicates").value
    assert not at.checkbox(key="pl_smooth").value
    assert unapplied_notices(at) == unapplied


def test_playlist_round_trip_keeps_circle_conditions(demo: sqlite3.Connection) -> None:
    at = AppTest.from_file(APP, default_timeout=TIMEOUT).run()
    navigate(at, "playlist")
    at.radio(key="pl_method").set_value(CreationMethod.CIRCLE).run()
    at.selectbox(key="pl_center").set_value(Mood.FOCUS).run()
    at.slider(key="pl_radius").set_value(4.0).run()
    at.radio(key="pl_cap").set_value("曲数").run()
    click(at, "プレイリストを生成")
    assert not unapplied_notices(at)

    navigate(at, "settings")
    navigate(at, "playlist")

    # 円で選ぶ条件は、画面を往復しても生成時のまま残り、未反映とは表示しない
    assert at.radio(key="pl_method").value == CreationMethod.CIRCLE
    assert at.selectbox(key="pl_center").value == Mood.FOCUS
    assert at.slider(key="pl_radius").value == 4.0
    assert at.radio(key="pl_cap").value == "曲数"
    assert not unapplied_notices(at)


def test_playlist_round_trip_keeps_artist_conditions(demo: sqlite3.Connection) -> None:
    at = AppTest.from_file(APP, default_timeout=TIMEOUT).run()
    navigate(at, "playlist")
    at.radio(key="pl_method").set_value(CreationMethod.ARTIST).run()
    at.multiselect(key="pl_artist_names").set_value(["Example Jazz Trio"]).run()
    at.selectbox(key="pl_artist_mood").set_value(Mood.FOCUS).run()
    click(at, "プレイリストを生成")
    assert not unapplied_notices(at)

    navigate(at, "settings")
    navigate(at, "playlist")

    # アーティストで選ぶ条件は、画面を往復しても生成時のまま残り、未反映とは表示しない
    assert at.radio(key="pl_method").value == CreationMethod.ARTIST
    assert at.multiselect(key="pl_artist_names").value == ["Example Jazz Trio"]
    assert at.selectbox(key="pl_artist_mood").value == Mood.FOCUS
    assert not unapplied_notices(at)


def test_playlist_round_trip_keeps_era_conditions(demo: sqlite3.Connection) -> None:
    at = AppTest.from_file(APP, default_timeout=TIMEOUT).run()
    navigate(at, "playlist")
    at.selectbox(key="pl_era_mode").set_value(EraMode.ONLY).run()
    # サンプルデータの年は 2000〜2009 年
    at.pills(key="pl_era_decades").set_value([2000]).run()
    at.toggle(key="pl_era_by_range").set_value(True).run()
    at.number_input(key="pl_era_from").set_value(2003).run()
    click(at, "プレイリストを生成")
    assert not unapplied_notices(at)

    navigate(at, "settings")
    navigate(at, "playlist")

    # 年の範囲と、範囲で指定している間は表示しない年代の選択も、画面を往復した後に残る
    assert at.selectbox(key="pl_era_mode").value == EraMode.ONLY
    assert at.toggle(key="pl_era_by_range").value
    assert (at.number_input(key="pl_era_from").value, at.number_input(key="pl_era_to").value) == (2003, 2009)
    assert not unapplied_notices(at)
    at.toggle(key="pl_era_by_range").set_value(False).run()
    assert at.pills(key="pl_era_decades").value == [2000]


def test_playlist_round_trip_keeps_last_exclusion_undoable(demo: sqlite3.Connection) -> None:
    at = AppTest.from_file(APP, default_timeout=TIMEOUT).run()
    navigate(at, "playlist")
    click(at, "プレイリストを生成")
    titles = draft_titles(at)
    click_row(at, "ジャンル違い", 0)
    click_row(at, "好みでない", 0)
    assert draft_titles(at) == titles[2:]

    navigate(at, "settings")
    navigate(at, "playlist")

    # 画面を移動して戻っただけでは、直前の除外を取り消せるまま残る
    assert any(t.value.startswith("曲を除外しました") for t in at.text)
    click(at, "元に戻す")
    assert draft_titles(at) == titles[1:]
    assert [e.reason for e in list_exclusions(demo)] == [ExclusionReason.GENRE_MISMATCH]

    # 取り消した除外は、精度評価画面の集計に残らない
    navigate(at, "evaluation")
    table = next(d.value for d in at.dataframe if "ジャンル違い" in d.value.columns)
    assert table[["ジャンル違い", "好みでない"]].to_dict("records") == [{"ジャンル違い": 1, "好みでない": 0}]


def unapplied_notices(at: AppTest) -> list[str]:
    """条件が曲一覧に未反映であることの案内。"""
    return [i.value for i in at.info if "まだ曲一覧に反映されていません" in i.value]


def test_playlist_page_opens_manage_page_after_saving(demo: sqlite3.Connection) -> None:
    at = AppTest.from_file(APP, default_timeout=TIMEOUT).run()
    navigate(at, "playlist")
    click(at, "プレイリストを生成")
    at.text_input(key="pl_name").input("管理画面で見る").run()
    click(at, "プレイリストを保存")
    assert any("プレイリスト管理画面から Volumio に登録できます" in s.value for s in at.success)

    click(at, "プレイリスト管理を開く")

    assert [t.value for t in at.title] == ["プレイリスト管理"]
    assert [t.label for t in at.tabs] == ["プレイリスト", "雰囲気"]
    assert at.dataframe[0].value["名前"].tolist() == ["管理画面で見る"]


def test_saved_playlist_opens_its_details_by_id(demo: sqlite3.Connection) -> None:
    at = AppTest.from_file(APP, default_timeout=TIMEOUT).run()
    navigate(at, "playlist")
    click(at, "プレイリストを生成")
    at.text_input(key="pl_name").input("同じ名前").run()
    assert "このプレイリストを開く" not in [b.label for b in at.button]
    click(at, "プレイリストを保存")
    assert "このプレイリストを開く" in [b.label for b in at.button]
    [first] = list_playlists(demo)
    # 曲を変えると未保存に戻る。同じ名前で保存し直すと、別のプレイリストとして保存される
    click(at, "好みでない")
    assert "このプレイリストを開く" not in [b.label for b in at.button]
    click(at, "プレイリストを保存")
    [second] = [p for p in list_playlists(demo) if p.id != first.id]
    assert second.name == first.name == "同じ名前"
    assert len(second.entries) == len(first.entries) - 1
    # 別のタブなどで、同じ名前のプレイリストがさらに後から保存された状態にする（一覧では先頭に並ぶ）
    other_tracks = list_tracks(demo, DEMO_LIBRARY_ROOT)[:2]
    with transaction(demo):
        newest_id = save_playlist(
            demo,
            PlaylistDraft(
                name="同じ名前", conditions={"mood": "relax"}, seed=1, classification_source="rules",
                total_duration_sec=360.0, entries=[PlaylistEntry(t.id, 0.5) for t in other_tracks],
            ),
        )  # fmt: skip

    assert list_playlists(demo)[0].id == newest_id
    assert len(other_tracks) not in (len(first.entries), len(second.entries))
    # 追加したプレイリストが読み込まれた状態で、ボタンを押す
    click(at, "更新")

    click(at, "このプレイリストを開く")

    assert [t.value for t in at.title] == ["プレイリスト管理"]
    # 詳細は「プレイリスト」タブ（既定で選ばれるタブ）に表示する
    playlists_tab = next(t for t in at.tabs if t.label == "プレイリスト")
    assert "同じ名前" in [h.value for h in playlists_tab.subheader]
    tracks = next(d for d in playlists_tab.dataframe if "No." in d.value.columns)
    assert len(tracks.value) == len(second.entries)
    assert "一覧に戻る" in [b.label for b in at.button]
    # 削除の確認は外れた状態から始まり、確認すると開いたプレイリストだけを削除する
    section = next(e for e in at.expander if e.label == "プレイリストの削除")
    assert next(b for b in section.button if b.label == "選んだプレイリストを削除").disabled
    next(c for c in section.checkbox if c.label == "選んだ 1 件のプレイリストを削除します").check().run()
    click(at, "選んだプレイリストを削除")
    assert [p.id for p in list_playlists(demo)] == [newest_id, first.id]


def test_saved_playlist_does_not_carry_delete_confirmation(demo: sqlite3.Connection) -> None:
    at = AppTest.from_file(APP, default_timeout=TIMEOUT).run()
    navigate(at, "playlist")
    click(at, "プレイリストを生成")
    at.text_input(key="pl_name").input("最初のリスト").run()
    click(at, "プレイリストを保存")
    click(at, "このプレイリストを開く")
    # 削除の確認だけ入れて、削除せずに作成画面へ戻る
    next(c for c in at.checkbox if c.label == "選んだ 1 件のプレイリストを削除します").check().run()

    navigate(at, "playlist")
    at.text_input(key="pl_name").input("次のリスト").run()
    click(at, "プレイリストを保存")
    click(at, "このプレイリストを開く")

    assert "次のリスト" in [h.value for h in at.subheader]
    assert not next(c for c in at.checkbox if c.label == "選んだ 1 件のプレイリストを削除します").value
    assert next(b for b in at.button if b.label == "選んだプレイリストを削除").disabled
    assert sorted(p.name for p in list_playlists(demo)) == ["最初のリスト", "次のリスト"]

    # 「プレイリスト管理を開く」では、前に開いたプレイリストではなく一覧を表示する
    navigate(at, "playlist")
    click(at, "プレイリスト管理を開く")
    assert "一覧に戻る" not in [b.label for b in at.button]
    assert not any("削除されています" in message.value for message in at.info)
    assert at.dataframe[0].value["名前"].tolist() == ["次のリスト", "最初のリスト"]


def test_saved_playlist_deleted_before_open_returns_to_list(demo: sqlite3.Connection) -> None:
    at = AppTest.from_file(APP, default_timeout=TIMEOUT).run()
    navigate(at, "playlist")
    click(at, "プレイリストを生成")
    at.text_input(key="pl_name").input("消えるリスト").run()
    click(at, "プレイリストを保存")
    [saved] = list_playlists(demo)
    # 別のタブなどで、移動する前に削除された状態にする
    with transaction(demo):
        delete_playlist(demo, saved.id)

    click(at, "このプレイリストを開く")

    assert [t.value for t in at.title] == ["プレイリスト管理"]
    assert any("削除されています" in message.value for message in at.info)
    assert "消えるリスト" not in [h.value for h in at.subheader]
    assert any("保存したプレイリストがありません" in caption.value for caption in at.caption)
    # 案内の後は一覧の表示に戻り、再表示しても削除済みのプレイリストを開こうとしない
    click(at, "更新")
    assert not any("削除されています" in message.value for message in at.info)
