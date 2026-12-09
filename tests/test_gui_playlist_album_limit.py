"""プレイリスト作成画面のうち、同じアルバムの曲数の上限（issue #66）のテスト。

サンプルデータは 10 枚のアルバム（どれも 1 枚組）に 6 曲ずつ入っている。
画面を移動して戻ったときの入力の保持は test_gui.py で検証する。
"""

import re
import sqlite3

from streamlit.testing.v1 import AppTest
from test_gui import click, draft_rows, run_view
from test_gui_mood_map import save_jev_positions

from volumio_playlist_studio.models import Genre, Mood
from volumio_playlist_studio.playlist import CreationMethod, GenreMode
from volumio_playlist_studio.storage.playlists import list_playlists

LIMIT_LABEL = "自動選曲で、同じアルバムの曲数を制限する"
OVERRUN = "同じアルバムの曲数の上限（生成時の条件）を超えているアルバムがあります"
# 曲一覧の上の「15 曲・合計 1:02:03・10 アルバム」のような表示
_SUMMARY = re.compile(r"(?P<tracks>\d+) 曲・合計 [^・]+・(?P<albums>\d+) アルバム.*")


def _omakase_by_count(count: int, album_limit: int | None) -> AppTest:
    """雰囲気を「おまかせ」（全曲が候補）、曲数を指定し、アルバムの上限を設定した画面を返す（生成はしない）。"""
    at = run_view("playlist_page")
    at.selectbox(key="pl_mood").set_value(Mood.OMAKASE).run()
    at.radio(key="pl_length").set_value("曲数").run()
    at.number_input(key="pl_count").set_value(count).run()
    if album_limit is not None:
        at.checkbox(key="pl_album_limit_on").check().run()
        at.number_input(key="pl_album_limit").set_value(album_limit).run()

    return at


def _summary(at: AppTest) -> tuple[int, int]:
    """曲一覧の上に表示した（曲数, アルバム数）。"""
    [match] = [m for md in at.markdown if (m := _SUMMARY.fullmatch(md.value))]
    return int(match["tracks"]), int(match["albums"])


def test_album_limit_is_off_by_default_and_shows_limits_by_disc_count(demo: sqlite3.Connection) -> None:
    at = run_view("playlist_page")
    checkbox = at.checkbox(key="pl_album_limit_on")
    assert checkbox.label == LIMIT_LABEL
    assert not checkbox.value
    # 制限しない間も入力欄は隠さずに無効にし、初期値（2 曲）を残す
    per_disc = at.number_input(key="pl_album_limit")
    assert per_disc.disabled
    assert per_disc.value == 2
    assert (per_disc.min, per_disc.max) == (1, 10)
    assert not any("2 枚組" in c.value for c in at.caption)

    checkbox.check().run()
    assert not at.number_input(key="pl_album_limit").disabled
    assert any(c.value.startswith("1 枚：2 曲／2 枚組：合計 3 曲／3 枚組：合計 4 曲") for c in at.caption)
    at.number_input(key="pl_album_limit").set_value(3).run()
    assert any(c.value.startswith("1 枚：3 曲／2 枚組：合計 4 曲／3 枚組：合計 5 曲") for c in at.caption)
    at.number_input(key="pl_album_limit").set_value(1).run()
    assert any(c.value.startswith("1 枚：1 曲／2 枚組：合計 1 曲／3 枚組：合計 1 曲") for c in at.caption)


def test_generation_without_album_limit_selects_many_tracks_from_same_album(demo: sqlite3.Connection) -> None:
    at = _omakase_by_count(30, album_limit=None)
    click(at, "プレイリストを生成")

    tracks, albums = _summary(at)
    # 10 枚のアルバムから 30 曲を選ぶため、同じアルバムの曲が必ず複数入る
    assert tracks == 30
    assert albums <= 10
    assert not any("同じアルバム" in w.value for w in at.warning)


def test_generation_with_album_limit_explains_shortfall_and_saves_condition(demo: sqlite3.Connection) -> None:
    at = _omakase_by_count(15, album_limit=1)
    click(at, "プレイリストを生成")

    # 1 アルバム 1 曲までなので 10 枚から 10 曲。足りない理由にアルバムの上限を含める
    assert _summary(at) == (10, 10)
    [warning] = [w.value for w in at.warning if "条件に合う曲が足りません" in w.value]
    assert "目標 15 曲に対して 10 曲" in warning
    assert "同じアルバムの曲数の上限 50 曲" in warning
    assert "同じアルバムの曲数の上限を上げるか、制限をやめる" in warning
    assert any("同じアルバムは CD 1 枚 1 曲まで" in c.value for c in at.caption)
    assert not any(OVERRUN in w.value for w in at.warning)

    at.text_input(key="pl_name").input("アルバムの上限").run()
    click(at, "プレイリストを保存")
    [saved] = list_playlists(demo)
    assert saved.conditions["album_limit"] == 1
    assert len(saved.entries) == 10


def test_manual_addition_is_allowed_and_overrun_is_shown(demo: sqlite3.Connection) -> None:
    at = _omakase_by_count(10, album_limit=1)
    click(at, "プレイリストを生成")
    assert _summary(at) == (10, 10)
    assert any("上限に関係なく追加できます" in c.value for c in at.caption)

    # どのアルバムも 1 曲ずつ選ばれているため、どの曲を追加しても上限を超える
    next(s for s in at.selectbox if s.label == "追加する曲").select_index(0).run()
    click(at, "追加")

    assert len(draft_rows(at)) == 11
    assert _summary(at) == (11, 10)
    assert any(OVERRUN in w.value for w in at.warning)
    assert any(re.fullmatch(r"サンプルアルバム \d+: 2 曲（上限 1 曲）", t.value) for t in at.text)

    # 追加した曲を除外すると、上限を超えたアルバムはなくなる
    [b for b in at.button if b.label == "好みでない"][-1].click().run()
    assert _summary(at) == (10, 10)
    assert not any(OVERRUN in w.value for w in at.warning)


def test_changing_album_limit_after_generation_does_not_replace_draft(demo: sqlite3.Connection) -> None:
    at = _omakase_by_count(10, album_limit=None)
    click(at, "プレイリストを生成")
    before = [row["title"] for row in draft_rows(at)]

    at.checkbox(key="pl_album_limit_on").check().run()

    assert [row["title"] for row in draft_rows(at)] == before
    assert any("同じアルバムの曲数の上限" in i.value and "反映されていません" in i.value for i in at.info)
    # 制限せずに生成した曲一覧には、上限を超えたアルバムの案内を出さない
    assert not any(OVERRUN in w.value for w in at.warning)


def test_uncapped_circle_with_album_limit_explains_skipped_tracks(demo: sqlite3.Connection) -> None:
    # サンプルデータの先頭の 1 枚（6 曲）を、すべてリラックスの位置に置く
    save_jev_positions(demo, [(0.6, 0.25)] * 6)
    at = run_view("playlist_page")
    at.radio(key="pl_method").set_value(CreationMethod.CIRCLE).run()
    at.selectbox(key="pl_center").set_value(Mood.RELAX).run()
    assert any(m.value.startswith("**選ばれる曲: 6 曲・合計") for m in at.markdown)
    assert not any("アルバムごとの上限を超える分は選びません" in i.value for i in at.info)

    at.checkbox(key="pl_album_limit_on").check().run()

    # 上限なしでも、円の中の曲から上限を超える分は選ばないことを、上限の欄の近くとプレビューに示す
    assert any(i.value.startswith("詳細設定で同じアルバムの曲数を制限しているため、上限なしでも") for i in at.info)
    assert any(m.value.startswith("**選ばれる曲: 2 曲・合計") for m in at.markdown)
    assert any("円の中の 4 曲を選びませんでした" in c.value for c in at.caption)
    assert any(i.value.endswith("（中心に近い曲から選びます）。") for i in at.info)
    at.radio(key="pl_cap").set_value("曲数").run()
    assert any(i.value.startswith("詳細設定で同じアルバムの曲数を制限しているため、円の中の曲") for i in at.info)
    assert not any("中心に近い曲から選びます" in i.value for i in at.info)
    at.radio(key="pl_cap").set_value("なし").run()
    # ジャンルを混ぜる場合は、ジャンルを交互に取り出す順で選ぶため、中心に近い順とは言わない
    at.radio(key="pl_genre_mode").set_value(GenreMode.MIX).run()
    at.multiselect(key="pl_genres").set_value([Genre.ROCK]).run()
    assert any(i.value.startswith("詳細設定で同じアルバムの曲数を制限しているため、上限なしでも") for i in at.info)
    assert not any("中心に近い曲から選びます" in i.value for i in at.info)
    at.radio(key="pl_genre_mode").set_value(GenreMode.ALL).run()

    click(at, "プレイリストを生成")
    assert len(draft_rows(at)) == 2
    assert any("円の中の 4 曲を選びませんでした" in w.value for w in at.warning)
    assert _summary(at) == (2, 1)
