"""プレイリスト作成画面のうち、年代（タグの年）の条件（issue #65）のテスト。

サンプルデータの 10 枚のアルバム（6 曲ずつ）の年を、次のように書き換えて使う。
1 枚目: 1975 年、2・3 枚目: 1985 年、4〜6 枚目: 1995 年、7〜9 枚目: 2005 年、10 枚目: 年が不明。
年代ごとの曲数は 1970 年代 6 曲、1980 年代 12 曲、1990 年代 18 曲、2000 年代 18 曲、年が不明 6 曲になる。
画面を移動して戻ったときの入力の保持は test_gui.py で検証する。
"""

import re
import sqlite3
from collections import Counter

import pytest
from streamlit.testing.v1 import AppTest
from test_gui import click, draft_rows, run_view
from test_gui_mood_map import save_jev_positions

from volumio_playlist_studio.eras import EraMode
from volumio_playlist_studio.models import Mood
from volumio_playlist_studio.playlist import CreationMethod
from volumio_playlist_studio.sample_data import DEMO_LIBRARY_ROOT
from volumio_playlist_studio.storage.database import transaction
from volumio_playlist_studio.storage.playlists import list_playlists
from volumio_playlist_studio.storage.tracks import list_tracks

ALBUM_YEARS: dict[int, int | None] = {1: 1975, 2: 1985, 3: 1985, 4: 1995, 5: 1995, 6: 1995}
ALBUM_YEARS |= {7: 2005, 8: 2005, 9: 2005, 10: None}
UNAPPLIED = "まだ曲一覧に反映されていません"
# 曲一覧の上の「タグの年に基づく年代: 1990 年代 7 曲（曲数の 70%・…）・それ以外の年代 3 曲・年が不明 0 曲」
_BREAKDOWN = re.compile(r"タグの年に基づく年代: (?P<span>.+?) (?P<matched>\d+) 曲（曲数の (?P<share>\d+)%.*")


@pytest.fixture
def eras(demo: sqlite3.Connection) -> sqlite3.Connection:
    """サンプルデータのアルバムの年を、年代が分かれるように書き換えた DB。"""
    with transaction(demo):
        for number, year in ALBUM_YEARS.items():
            demo.execute("UPDATE tracks SET year = ? WHERE album = ?", (year, f"サンプルアルバム {number}"))

    return demo


def _omakase_by_count(count: int) -> AppTest:
    """雰囲気を「おまかせ」（全曲が候補）にし、曲数を指定した画面を返す（生成はしない）。"""
    at = run_view("playlist_page")
    at.selectbox(key="pl_mood").set_value(Mood.OMAKASE).run()
    at.radio(key="pl_length").set_value("曲数").run()
    at.number_input(key="pl_count").set_value(count).run()
    return at


def _decade_options(at: AppTest) -> list[str]:
    return list(at.pills(key="pl_era_decades").options)


def _breakdown(at: AppTest) -> re.Match[str]:
    [match] = [m for c in at.caption if (m := _BREAKDOWN.fullmatch(c.value))]
    return match


def _years(at: AppTest, eras: sqlite3.Connection) -> list[int | None]:
    """曲一覧の曲の年（曲名から DB の曲を引く）。"""
    by_title = {t.title: t.year for t in list_tracks(eras, DEMO_LIBRARY_ROOT)}
    return [by_title[row["title"]] for row in draft_rows(at)]


def test_era_is_not_specified_by_default_and_shows_counts_when_specified(eras: sqlite3.Connection) -> None:
    at = _omakase_by_count(10)
    era = at.selectbox(key="pl_era_mode")
    assert era.label == "年代（タグの年）"
    assert era.value == "any"
    assert list(era.options) == ["指定しない", "多めにする", "この年代だけ"]
    # 指定しない間は、年代の選択を表示しない
    assert not at.pills

    era.set_value(EraMode.PREFER).run()

    assert _decade_options(at) == [
        "1970 年代（6 曲）",
        "1980 年代（12 曲）",
        "1990 年代（18 曲）",
        "2000 年代（18 曲）",
    ]
    assert any(c.value.startswith("年が不明な曲: 6 曲。") for c in at.caption)
    assert not at.toggle(key="pl_era_by_range").value


def test_decade_counts_follow_other_conditions_and_show_empty_decades(eras: sqlite3.Connection) -> None:
    at = run_view("playlist_page")
    at.radio(key="pl_method").set_value(CreationMethod.ARTIST).run()
    at.selectbox(key="pl_era_mode").set_value(EraMode.ONLY).run()
    # アーティストを選ぶまでは、ほかの条件が足りないためライブラリ全体の曲数を表示する
    assert _decade_options(at)[2] == "1990 年代（18 曲）"
    assert any("ライブラリ全体の曲数" in c.value for c in at.caption)

    # 4 枚目のアルバム（1995 年）のアーティストだけを選ぶと、ほかの年代は 0 曲になる（選択肢には残す）
    at.multiselect(key="pl_artist_names").set_value(["Example Jazz Trio"]).run()

    assert _decade_options(at) == ["1970 年代（0 曲）", "1980 年代（0 曲）", "1990 年代（6 曲）", "2000 年代（0 曲）"]
    assert any(c.value.startswith("年が不明な曲: 0 曲。") for c in at.caption)
    assert not any("ライブラリ全体の曲数" in c.value for c in at.caption)


def test_prefer_selects_about_seventy_percent_and_shows_actual_share(eras: sqlite3.Connection) -> None:
    at = _omakase_by_count(10)
    at.selectbox(key="pl_era_mode").set_value(EraMode.PREFER).run()
    at.pills(key="pl_era_decades").set_value([1990]).run()
    assert any(c.value.startswith("指定中: 1990 年代を多め") for c in at.caption)

    click(at, "プレイリストを生成")

    years = _years(at, eras)
    assert len(years) == 10
    assert sum(1 for y in years if y == 1995) == 7
    breakdown = _breakdown(at)
    assert (breakdown["span"], breakdown["matched"], breakdown["share"]) == ("1990 年代", "7", "70")
    assert "「多めにする」の目安は 70%" in breakdown.string
    assert any("・1990 年代を多め・全ジャンル" in c.value for c in at.caption if c.value.startswith("生成時の条件"))

    at.text_input(key="pl_name").input("年代を多め").run()
    click(at, "プレイリストを保存")
    [saved] = list_playlists(eras)
    assert saved.conditions["era"] == {"mode": "prefer", "decades": [1990], "year_from": None, "year_to": None}


def test_only_does_not_mix_other_eras_and_explains_shortfall(eras: sqlite3.Connection) -> None:
    at = _omakase_by_count(25)
    at.selectbox(key="pl_era_mode").set_value(EraMode.ONLY).run()
    at.pills(key="pl_era_decades").set_value([1990]).run()

    click(at, "プレイリストを生成")

    assert _years(at, eras) == [1995] * 18
    [warning] = [w.value for w in at.warning if "条件に合う曲が足りません" in w.value]
    assert "目標 25 曲に対して 18 曲" in warning
    assert "指定した年代以外 36 曲" in warning
    assert "年が不明 6 曲" in warning
    assert "年代を追加するか年の範囲を広げる" in warning
    assert _breakdown(at)["share"] == "100"
    assert any(c.value.endswith("それ以外の年代 0 曲・年が不明 0 曲") for c in at.caption)


def test_era_specified_without_decade_is_reported_on_generation(eras: sqlite3.Connection) -> None:
    at = _omakase_by_count(10)
    at.selectbox(key="pl_era_mode").set_value(EraMode.PREFER).run()

    click(at, "プレイリストを生成")

    assert [e.value for e in at.error] == ["年代を 1 つ以上選んでください。"]
    assert not draft_rows(at)


def test_switching_between_decades_and_year_range_carries_values(eras: sqlite3.Connection) -> None:
    at = _omakase_by_count(10)
    at.selectbox(key="pl_era_mode").set_value(EraMode.ONLY).run()
    # 年の範囲の初期値は、ライブラリの最も古い年から最も新しい年まで
    assert (at.session_state["pl_era_from"], at.session_state["pl_era_to"]) == (1975, 2005)
    at.pills(key="pl_era_decades").set_value([1980, 1990]).run()

    # 年代を選んでいれば、その最初の年から最後の年までを範囲にする
    at.toggle(key="pl_era_by_range").set_value(True).run()
    assert not at.pills
    assert (at.number_input(key="pl_era_from").value, at.number_input(key="pl_era_to").value) == (1980, 1999)
    assert any(c.value == "この範囲の曲: 30 曲" for c in at.caption)
    assert any(c.value.startswith("指定中: 1980〜1999 年だけ") for c in at.caption)
    at.number_input(key="pl_era_from").set_value(1990).run()
    assert any(c.value == "この範囲の曲: 18 曲" for c in at.caption)

    # 年代に戻すと、選んでいた年代を残す（範囲から作り直さない）
    at.toggle(key="pl_era_by_range").set_value(False).run()
    assert at.pills(key="pl_era_decades").value == [1980, 1990]
    assert any(c.value.startswith("指定中: 1980・1990 年代だけ") for c in at.caption)

    # 年代を選んでいない場合は、範囲と重なる年代を選ぶ
    at.pills(key="pl_era_decades").set_value([]).run()
    at.toggle(key="pl_era_by_range").set_value(True).run()
    assert (at.number_input(key="pl_era_from").value, at.number_input(key="pl_era_to").value) == (1990, 1999)
    at.number_input(key="pl_era_from").set_value(1995).run()
    at.number_input(key="pl_era_to").set_value(2003).run()
    at.toggle(key="pl_era_by_range").set_value(False).run()
    # 年代の途中から始まる範囲でも、範囲と重なる年代はすべて選ぶ
    assert at.pills(key="pl_era_decades").value == [1990, 2000]


def test_reversed_year_range_is_reported_on_generation(eras: sqlite3.Connection) -> None:
    at = _omakase_by_count(10)
    at.selectbox(key="pl_era_mode").set_value(EraMode.ONLY).run()
    at.toggle(key="pl_era_by_range").set_value(True).run()
    # 開始年と終了年が同じ年は、その 1 年だけを指定したものとして扱う
    at.number_input(key="pl_era_from").set_value(1995).run()
    at.number_input(key="pl_era_to").set_value(1995).run()
    assert any(c.value.startswith("指定中: 1995 年だけ") for c in at.caption)
    at.number_input(key="pl_era_from").set_value(2000).run()
    at.number_input(key="pl_era_to").set_value(1999).run()
    assert not any(c.value.startswith("指定中:") for c in at.caption)

    click(at, "プレイリストを生成")

    assert [e.value for e in at.error] == ["開始年は終了年と同じか、それより前の年にしてください。"]


def test_year_range_selects_only_tracks_within_range(eras: sqlite3.Connection) -> None:
    at = _omakase_by_count(30)
    at.selectbox(key="pl_era_mode").set_value(EraMode.ONLY).run()
    at.toggle(key="pl_era_by_range").set_value(True).run()
    at.number_input(key="pl_era_from").set_value(1985).run()
    at.number_input(key="pl_era_to").set_value(1995).run()

    click(at, "プレイリストを生成")

    assert Counter(_years(at, eras)) == {1985: 12, 1995: 18}
    assert _breakdown(at)["span"] == "1985〜1995 年"


def test_changing_era_after_generation_is_reported_as_unapplied(eras: sqlite3.Connection) -> None:
    at = _omakase_by_count(10)
    click(at, "プレイリストを生成")
    before = [row["title"] for row in draft_rows(at)]
    # 年代を指定せずに生成した曲一覧には、年代の内訳を表示しない
    assert not any(_BREAKDOWN.fullmatch(c.value) for c in at.caption)

    at.selectbox(key="pl_era_mode").set_value(EraMode.PREFER).run()
    at.pills(key="pl_era_decades").set_value([1980]).run()

    assert [row["title"] for row in draft_rows(at)] == before
    assert any("年代" in i.value and UNAPPLIED in i.value for i in at.info)
    # 「指定しない」に戻すと、年代の選択は残したまま、反映済みの扱いに戻る
    at.selectbox(key="pl_era_mode").set_value("any").run()
    assert not any(UNAPPLIED in i.value for i in at.info)
    at.selectbox(key="pl_era_mode").set_value(EraMode.PREFER).run()
    assert at.pills(key="pl_era_decades").value == [1980]


def test_uncapped_circle_disables_prefer_and_keeps_only(eras: sqlite3.Connection) -> None:
    # 1 枚目（1975 年）と 4 枚目（1995 年）の曲を、リラックスの位置に置く
    tracks = list_tracks(eras, DEMO_LIBRARY_ROOT)
    in_circle = [t for t in tracks if t.album in ("サンプルアルバム 1", "サンプルアルバム 4")]
    assert len(in_circle) == 12
    save_jev_positions(eras, [(0.6, 0.25) if t in in_circle else (0.0, 1.0) for t in tracks])
    at = run_view("playlist_page")
    at.radio(key="pl_method").set_value(CreationMethod.CIRCLE).run()
    at.selectbox(key="pl_center").set_value(Mood.RELAX).run()
    at.selectbox(key="pl_era_mode").set_value(EraMode.PREFER).run()
    at.pills(key="pl_era_decades").set_value([1990]).run()
    # 年代ごとの曲数は、円の中の曲の数
    assert _decade_options(at) == ["1970 年代（6 曲）", "1980 年代（0 曲）", "1990 年代（6 曲）", "2000 年代（0 曲）"]

    # 上限なしでは「多めにする」を使わず、そのことと上限を付ければ使えることを示す。入力は残す
    assert any(
        i.value.startswith("上限なしでは円の中の曲をすべて選ぶため、「多めにする」は使いません") for i in at.info
    )
    assert any(m.value.startswith("**選ばれる曲: 12 曲・合計") for m in at.markdown)
    assert at.pills(key="pl_era_decades").value == [1990]

    # 上限を付けると使える。円の中の 1990 年代は 6 曲だけのため、10 曲の残りは 1970 年代で埋める
    at.radio(key="pl_cap").set_value("曲数").run()
    at.number_input(key="pl_count").set_value(10).run()
    assert not any(i.value.startswith("上限なしでは円の中の曲をすべて選ぶ") for i in at.info)
    click(at, "プレイリストを生成")
    assert Counter(_years(at, eras)) == {1975: 4, 1995: 6}

    # 「この年代だけ」は上限なしでも使え、選ばなかった曲数を示す
    at.radio(key="pl_cap").set_value("なし").run()
    at.selectbox(key="pl_era_mode").set_value(EraMode.ONLY).run()
    assert any(m.value.startswith("**選ばれる曲: 6 曲・合計") for m in at.markdown)
    assert any("円の中の 6 曲を選びませんでした（年が不明な曲も選びません" in c.value for c in at.caption)
    click(at, "プレイリストを生成")
    assert _years(at, eras) == [1995] * 6


def test_library_without_years_explains_and_treats_all_as_unknown(demo: sqlite3.Connection) -> None:
    with transaction(demo):
        demo.execute("UPDATE tracks SET year = NULL")

    at = _omakase_by_count(10)
    at.selectbox(key="pl_era_mode").set_value(EraMode.ONLY).run()

    assert any(i.value.startswith("年のタグがある曲がありません。") for i in at.info)
    assert _decade_options(at) == []
    assert any(c.value.startswith("年が不明な曲: 60 曲。") for c in at.caption)
    click(at, "プレイリストを生成")
    assert [e.value for e in at.error] == ["年代を 1 つ以上選んでください。"]


def test_decade_removed_from_library_is_unselected(eras: sqlite3.Connection) -> None:
    at = _omakase_by_count(10)
    at.selectbox(key="pl_era_mode").set_value(EraMode.ONLY).run()
    at.pills(key="pl_era_decades").set_value([1970, 1990]).run()

    # 1970 年代の曲（1 枚目）の年が変わり、ライブラリから 1970 年代がなくなる
    with transaction(eras):
        eras.execute("UPDATE tracks SET year = 1985 WHERE album = ?", ("サンプルアルバム 1",))

    at.run()
    assert not at.exception
    assert at.pills(key="pl_era_decades").value == [1990]
    assert _decade_options(at) == ["1980 年代（18 曲）", "1990 年代（18 曲）", "2000 年代（18 曲）"]
