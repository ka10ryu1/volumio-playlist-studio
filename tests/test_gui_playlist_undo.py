"""プレイリスト作成画面のうち、直前の除外の取り消し（「元に戻す」）のテスト。

除外そのもののテストは test_gui_playlist.py、画面を移動して戻った後の取り消しは test_gui.py で検証する。
"""

import sqlite3
from collections.abc import Callable

import pytest
from streamlit.proto.WidgetStates_pb2 import WidgetState
from streamlit.testing.v1 import AppTest
from streamlit.testing.v1.element_tree import Button
from test_gui import click, click_row, draft_rows, draft_titles, run_view

from volumio_playlist_studio.models import GENRE_LABELS, ClassificationResult, Genre
from volumio_playlist_studio.sample_data import DEMO_LIBRARY_ROOT
from volumio_playlist_studio.storage.analysis import save_classification
from volumio_playlist_studio.storage.database import transaction
from volumio_playlist_studio.storage.exclusions import ExclusionReason, list_exclusions
from volumio_playlist_studio.storage.playlists import list_playlists
from volumio_playlist_studio.storage.tracks import list_tracks

UNDO = "元に戻す"
EXCLUDED = "曲を除外しました"


def _generate(count: int = 5) -> AppTest:
    """曲数を指定して、雰囲気で選ぶプレイリストを生成する。"""
    at = run_view("playlist_page")
    at.radio(key="pl_length").set_value("曲数").run()
    at.number_input(key="pl_count").set_value(count).run()
    click(at, "プレイリストを生成")
    return at


def _undo_notices(at: AppTest) -> list[str]:
    return [t.value for t in at.text if t.value.startswith(EXCLUDED)]


def _undo_button(at: AppTest) -> Button | None:
    return next((b for b in at.button if b.label == UNDO), None)


def _press_stale(at: AppTest, button: Button) -> None:
    """描き直す前の画面に表示していたボタンが、今の画面の入力のまま押されたときと同じ要求を送る。

    連打や通信の遅れで、描き直した後に前の画面のボタンの操作が届く場合を再現する。
    """
    # AppTest の公開 API は今の画面にあるボタンしか押せないため、今の画面の入力に前のボタンの操作を加えて実行する
    states = at._tree.get_widget_states()
    states.widgets.append(WidgetState(id=button.id, trigger_value=True))
    at._run(states)
    assert not at.exception, [e.value for e in at.exception]


def _details(at: AppTest) -> list[dict[str, str]]:
    """「選曲の詳細」の表の各行（曲名と、適合度または「手動追加」）。"""
    records: list[dict[str, str]] = next(d.value for d in at.dataframe if "適合度" in d.value.columns).to_dict(
        "records"
    )
    return records


def _track_ids(demo: sqlite3.Connection) -> dict[str, int]:
    return {t.display_title: t.id for t in list_tracks(demo, DEMO_LIBRARY_ROOT)}


@pytest.mark.parametrize("label", ["ジャンル違い", "好みでない"])
@pytest.mark.parametrize("index", [0, -1], ids=["first", "last"])
def test_undo_restores_excluded_track_at_original_position(demo: sqlite3.Connection, label: str, index: int) -> None:
    at = _generate()
    rows, details = draft_rows(at), _details(at)
    title = rows[index]["title"]

    click_row(at, label, index)
    assert title not in draft_titles(at)
    [notice] = _undo_notices(at)
    assert label in notice
    assert title in notice
    assert len(list_exclusions(demo)) == 1

    click(at, UNDO)

    # 元の位置に、表示していたジャンル・適合度のまま戻り、その除外の記録は残らない
    assert draft_rows(at) == rows
    assert _details(at) == details
    assert list_exclusions(demo) == []
    assert not _undo_notices(at)
    assert _undo_button(at) is None
    # 保存していない下書きは、取り消した後も未保存のまま
    assert any("未保存" in c.value for c in at.caption)
    assert list_playlists(demo) == []


def test_undo_restores_last_remaining_track(demo: sqlite3.Connection) -> None:
    at = _generate(count=1)
    rows = draft_rows(at)

    click_row(at, "好みでない", 0)
    assert draft_rows(at) == []
    assert any("曲がありません" in i.value for i in at.info)

    # 曲がなくなっても「元に戻す」を表示し、最後の 1 曲を戻せる
    click(at, UNDO)
    assert draft_rows(at) == rows
    assert list_exclusions(demo) == []


def test_undo_keeps_manual_addition_and_classification_used_for_selection(demo: sqlite3.Connection) -> None:
    at = _generate(count=3)
    next(s for s in at.selectbox if s.label == "追加する曲").select_index(0).run()
    click(at, "追加")
    rows = draft_rows(at)
    added = rows[-1]
    assert _details(at)[-1]["適合度"] == "手動追加"

    click_row(at, "ジャンル違い", -1)
    [first] = list_exclusions(demo)
    # 除外した後に、その曲が別のジャンルに分類し直される
    other = next(g for g in Genre if GENRE_LABELS[g] != added["genre"])
    with transaction(demo):
        jev = ClassificationResult(
            engine="jev", engine_version="jev-test", model=None, genre=other, genre_confidence=None,
            genre_probabilities=None, mood=None, attributes={},
        )  # fmt: skip
        save_classification(demo, _track_ids(demo)[added["title"]], jev)

    click(at, UNDO)

    # 取り消すと、手動で追加した扱いと、選曲に使っていた分類結果のまま戻る
    assert draft_rows(at) == rows
    assert _details(at)[-1]["適合度"] == "手動追加"
    click_row(at, "ジャンル違い", -1)
    [second] = list_exclusions(demo)
    assert (second.track_id, second.genre, second.classification) == (
        first.track_id,
        first.genre,
        first.classification,
    )
    click(at, UNDO)
    at.text_input(key="pl_name").input("手動追加を含むリスト").run()
    click(at, "プレイリストを保存")
    [saved] = list_playlists(demo)
    assert [e.added_manually for e in saved.entries] == [False, False, False, True]


def test_undo_restores_saved_status_of_draft(demo: sqlite3.Connection) -> None:
    at = _generate()
    at.text_input(key="pl_name").input("保存したリスト").run()
    click(at, "プレイリストを保存")
    [saved] = list_playlists(demo)

    click_row(at, "好みでない", 0)
    assert any("未保存" in c.value for c in at.caption)
    assert "このプレイリストを開く" not in [b.label for b in at.button]

    # 保存した内容と同じ曲の並びに戻るため、保存済みの表示も戻る。保存済みのプレイリストは変えない
    click(at, UNDO)
    assert any("保存済みです" in c.value for c in at.caption)
    assert "このプレイリストを開く" in [b.label for b in at.button]
    assert list_playlists(demo) == [saved]


def test_excluding_another_track_makes_it_the_one_to_undo(demo: sqlite3.Connection) -> None:
    at = _generate()
    titles = draft_titles(at)
    ids = _track_ids(demo)

    click_row(at, "ジャンル違い", 0)
    click_row(at, "好みでない", 0)
    [notice] = _undo_notices(at)
    assert titles[1] in notice

    # 取り消せるのは直前の除外だけで、先に除外した曲とその記録はそのまま残る
    click(at, UNDO)
    assert draft_titles(at) == titles[1:]
    [kept] = list_exclusions(demo)
    assert (kept.track_id, kept.reason) == (ids[titles[0]], ExclusionReason.GENRE_MISMATCH)
    assert _undo_button(at) is None


def test_repeated_undo_clicks_restore_track_only_once(demo: sqlite3.Connection) -> None:
    at = _generate()
    titles = draft_titles(at)
    click_row(at, "ジャンル違い", 2)
    undo = _undo_button(at)
    assert undo is not None

    undo.click().run()
    assert draft_titles(at) == titles
    # 描き直す前の画面で続けて押した場合と同じ要求を送っても、曲は重複しない
    _press_stale(at, undo)

    assert draft_titles(at) == titles
    assert list_exclusions(demo) == []


def test_undo_from_earlier_screen_does_not_undo_later_exclusion(demo: sqlite3.Connection) -> None:
    at = _generate()
    titles = draft_titles(at)
    click_row(at, "ジャンル違い", 0)
    stale = _undo_button(at)
    assert stale is not None
    click(at, UNDO)

    # 取り消した後に別の曲を除外すると、DB の記録の ID は取り消した記録と同じ値が再利用される
    click_row(at, "ジャンル違い", 1)
    assert draft_titles(at) == [titles[0], *titles[2:]]
    [kept] = list_exclusions(demo)

    # 最初の除外の画面の「元に戻す」が後から届いても、後の除外は取り消さない
    _press_stale(at, stale)
    assert draft_titles(at) == [titles[0], *titles[2:]]
    assert list_exclusions(demo) == [kept]
    assert _undo_button(at) is not None


def test_undo_from_before_regeneration_does_not_change_new_draft(demo: sqlite3.Connection) -> None:
    at = _generate()
    click_row(at, "ジャンル違い", 0)
    stale = _undo_button(at)
    assert stale is not None

    at.number_input(key="pl_count").set_value(3).run()
    click(at, "プレイリストを生成")
    regenerated = draft_titles(at)
    assert len(regenerated) == 3
    assert _undo_button(at) is None
    # 生成し直す前の画面の「元に戻す」が押されても、新しい下書きと記録は変えない
    _press_stale(at, stale)
    assert draft_titles(at) == regenerated
    assert len(list_exclusions(demo)) == 1

    # 生成し直した後に除外した曲があっても、前の除外の「元に戻す」では取り消さない
    click_row(at, "好みでない", 0)
    remaining = draft_titles(at)
    _press_stale(at, stale)
    assert draft_titles(at) == remaining
    assert len(list_exclusions(demo)) == 2


def _add_track(at: AppTest) -> None:
    next(s for s in at.selectbox if s.label == "追加する曲").select_index(0).run()
    click(at, "追加")


def _move_down(at: AppTest) -> None:
    click(at, "下へ")


def _rename(at: AppTest) -> None:
    at.text_input(key="pl_name").input("別の名前").run()


def _save(at: AppTest) -> None:
    click(at, "プレイリストを保存")


@pytest.mark.parametrize("operation", [_add_track, _move_down, _rename, _save], ids=["add", "move", "rename", "save"])
def test_changing_draft_after_exclusion_ends_undo(
    demo: sqlite3.Connection, operation: Callable[[AppTest], None]
) -> None:
    at = _generate()
    click_row(at, "好みでない", 1)
    stale = _undo_button(at)
    assert stale is not None

    operation(at)
    after = draft_titles(at)

    # 除外の後に下書きを変えたら取り消せない。変える前の画面の「元に戻す」が押されても巻き戻さない
    assert not _undo_notices(at)
    assert _undo_button(at) is None
    _press_stale(at, stale)
    assert draft_titles(at) == after
    assert len(list_exclusions(demo)) == 1


def _fail_on_delete(conn: sqlite3.Connection) -> None:
    """除外の記録の削除の失敗を、削除を拒むトリガーで再現する。"""
    with transaction(conn):
        conn.execute(
            "CREATE TRIGGER fail_delete BEFORE DELETE ON track_exclusions BEGIN SELECT RAISE(ABORT, 'fail'); END"
        )


def test_failed_undo_keeps_track_excluded_and_can_retry(demo: sqlite3.Connection) -> None:
    at = _generate()
    titles = draft_titles(at)
    click_row(at, "ジャンル違い", 1)
    _fail_on_delete(demo)

    click(at, UNDO)

    # 記録を削除できなければ、画面の曲も戻さない。取り消しの案内は残し、もう一度試せる
    assert any("除外を取り消せませんでした" in e.value for e in at.error)
    assert draft_titles(at) == titles[:1] + titles[2:]
    assert len(list_exclusions(demo)) == 1
    assert _undo_button(at) is not None

    with transaction(demo):
        demo.execute("DROP TRIGGER fail_delete")

    click(at, UNDO)
    assert not at.error
    assert draft_titles(at) == titles
    assert list_exclusions(demo) == []


def test_undo_without_exclusion_record_does_not_restore_track(demo: sqlite3.Connection) -> None:
    at = _generate()
    titles = draft_titles(at)
    click_row(at, "ジャンル違い", 0)
    # DB を外から変更・復元したなどで、除外の記録がなくなった状態
    with transaction(demo):
        demo.execute("DELETE FROM track_exclusions")

    click(at, UNDO)

    assert any("除外の記録が見つからない" in e.value for e in at.error)
    assert draft_titles(at) == titles[1:]
    assert _undo_button(at) is None
    assert not _undo_notices(at)
