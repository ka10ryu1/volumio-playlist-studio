"""評価画面（分類結果の評価、プレイリストの満足度）のテスト。"""

import sqlite3
import threading
from dataclasses import replace
from pathlib import Path

import pytest
import soundfile as sf
from conftest import SAMPLE_RATE, sine
from streamlit.testing.v1 import AppTest
from test_gui import click, click_row, draft_rows, is_loading_track, run_view, wait_track_loaded

from volumio_playlist_studio.models import (
    Attribute,
    Genre,
    TitleSource,
    TrackMetadata,
)
from volumio_playlist_studio.storage import settings_store
from volumio_playlist_studio.storage.database import transaction
from volumio_playlist_studio.storage.evaluations import (
    EvaluationLabel,
    Split,
    Verdict,
    add_to_evaluation_set,
    load_labels,
    save_label,
)
from volumio_playlist_studio.storage.playlists import list_playlists
from volumio_playlist_studio.storage.tracks import upsert_track


def _successes(at: AppTest) -> list[str]:
    return [s.value for s in at.success]


def _toasts(at: AppTest) -> list[str]:
    return [t.value for t in at.toast]


def _selected_track(at: AppTest) -> int:
    value = next(s for s in at.selectbox if s.label == "曲").value
    assert isinstance(value, int)
    return value


def _open_tab(at: AppTest) -> str:
    """画面に表示するタブ。タブが状態を持つ場合だけ、選択中のタブが送られる。"""
    [tabs] = at.get("tab_container")
    index: int = tabs.proto.tab_container.default_tab_index
    return at.tabs[index].label


def _fail_on(conn: sqlite3.Connection, event: str, table: str) -> None:
    """保存の失敗（ディスクの空き不足など）を、DB の追加・更新を拒むトリガーで再現する。"""
    with transaction(conn):
        conn.execute(f"CREATE TRIGGER fail_{table} BEFORE {event} ON {table} BEGIN SELECT RAISE(ABORT, 'fail'); END")


def test_evaluation_flow(demo: sqlite3.Connection) -> None:
    at = run_view("evaluation_page")
    assert any("評価対象の曲がまだありません" in i.value for i in at.info)
    click(at, "無作為に選んで追加")
    assert any("評価対象: 40 曲" in m.value for m in at.markdown)
    # 追加した結果は、描き直した後も読める
    assert _successes(at) == ["40 曲を評価対象に追加しました。"]
    # 保存ボタンの位置までスクロールしていても分かるよう、同じ内容をトーストでも出す
    assert _toasts(at) == ["40 曲を評価対象に追加しました。"]
    ids = list(load_labels(demo))
    assert _selected_track(at) == ids[0]
    # 先頭以外の曲を選んで保存し、一覧から外れた後に先頭の未評価の曲へ進むことを確かめる
    next(s for s in at.selectbox if s.label == "曲").set_value(ids[1]).run()

    next(r for r in at.radio if r.label == "ジャンルの判定は").set_value(Verdict.INCORRECT)
    next(s for s in at.selectbox if s.label == "誤りの場合、正しいジャンル").set_value(Genre.WORLD)
    next(r for r in at.radio if r.label == "ムードの判定は").set_value(Verdict.PENDING)
    # 正しいムードの候補は、分類結果に現れるムードだけ（プレイリスト専用の雰囲気は含めない）
    mood_options = next(s for s in at.selectbox if s.label == "誤りの場合、正しいムード").options
    assert mood_options == ["リラックス", "集中・作業", "元気", "穏やかな夜"]
    # 属性の評価は任意のため、折りたたんである
    ratings = next(e for e in at.expander if e.label.startswith("属性の評価"))
    assert ratings.label == "属性の評価（任意。入力済み 0 / 7）"
    assert not ratings.proto.expanded
    next(s for s in at.select_slider if s.label == "リラックス度").set_value(4)
    click(at, "評価を保存")
    labels = [lb for lb in load_labels(demo).values() if lb.is_evaluated]
    assert [(lb.genre_label, lb.mood_label, lb.mood_verdict) for lb in labels] == [(Genre.WORLD, None, Verdict.PENDING)]
    assert labels[0].ratings == {Attribute.RELAXATION: 4}
    assert len(at.get("download_button")) == 1

    assert any("指標" in s.value for s in at.subheader)
    # 保存できたこと、残りの曲数、次の曲に進んだ理由が分かる。追加の通知は繰り返さない
    [notice] = _successes(at)
    assert "の評価を保存しました。未評価は残り 39 曲です。" in notice
    assert "「未評価の曲だけ表示」がオンのため、次の未評価の曲を表示しています。" in notice
    assert _toasts(at) == [notice]
    assert load_labels(demo)[ids[1]].is_evaluated
    assert _selected_track(at) == ids[0]
    assert any("評価済み 1 曲・未評価 39 曲" in m.value for m in at.markdown)

    # 別の操作で描き直すと、前回の通知は表示しない
    next(s for s in at.select_slider if s.label == "リラックス度").set_value(2).run()
    assert not _successes(at)
    assert not _toasts(at)


def test_saving_with_all_tracks_shown_keeps_selected_track(demo: sqlite3.Connection) -> None:
    at = run_view("evaluation_page")
    click(at, "無作為に選んで追加")
    next(c for c in at.checkbox if c.label == "未評価の曲だけ表示").uncheck().run()
    # 先頭の曲は選択の初期値と区別できないため、2 番目の曲を選ぶ
    track_id = list(load_labels(demo))[1]
    next(s for s in at.selectbox if s.label == "曲").set_value(track_id).run()
    assert _selected_track(at) == track_id
    next(r for r in at.radio if r.label == "ジャンルの判定は").set_value(Verdict.PENDING)
    next(r for r in at.radio if r.label == "ムードの判定は").set_value(Verdict.PENDING)

    click(at, "評価を保存")

    # 一覧から外れないため同じ曲を表示したまま（表示名に ✓ が付いても選択を保つ）、保存できたことを通知する
    [notice] = _successes(at)
    assert notice.endswith("の評価を保存しました。未評価は残り 39 曲です。")
    assert _selected_track(at) == track_id
    assert load_labels(demo)[track_id].is_evaluated
    assert any("評価済み 1 曲・未評価 39 曲" in m.value for m in at.markdown)


def test_track_options_show_split_and_rating_count(demo: sqlite3.Connection) -> None:
    at = run_view("evaluation_page")
    click(at, "無作為に選んで追加")
    next(c for c in at.checkbox if c.label == "未評価の曲だけ表示").uncheck().run()
    labels = load_labels(demo)
    track_id = next(i for i, lb in labels.items() if lb.split == Split.HOLDOUT)
    with transaction(demo):
        label = EvaluationLabel(track_id, Split.HOLDOUT, mood_verdict=Verdict.PENDING)
        save_label(demo, replace(label, ratings={Attribute.ENERGY: 1, Attribute.PARTY: 2}))

    at.run()
    selectbox = next(s for s in at.selectbox if s.label == "曲")
    options = dict(zip(list(labels), selectbox.options, strict=True))

    # 評価済みの曲は、属性の評価を途中まで入力した数が分かる
    assert options[track_id].startswith("✓ ")
    assert options[track_id].endswith("（検証用・属性 2/7）")
    # 属性の評価がない曲は 0/7。用途は追加時に決まったものを出す
    for i, lb in labels.items():
        if i != track_id:
            split = "調整用" if lb.split == Split.TUNING else "検証用"
            assert options[i].endswith(f"（{split}・属性 0/7）")
            assert not options[i].startswith("✓ ")

    # 属性の評価を保存すると、表示名の入力数も変わる
    selectbox.set_value(track_id).run()
    next(r for r in at.radio if r.label == "ジャンルの判定は").set_value(Verdict.PENDING)
    next(s for s in at.select_slider if s.label == "リラックス度").set_value(4)
    click(at, "評価を保存")
    assert load_labels(demo)[track_id].ratings == {Attribute.ENERGY: 1, Attribute.PARTY: 2, Attribute.RELAXATION: 4}
    selected = next(s for s in at.selectbox if s.label == "曲")
    assert selected.options[list(labels).index(track_id)].endswith("（検証用・属性 3/7）")


def test_failed_add_shows_error(demo: sqlite3.Connection) -> None:
    at = run_view("evaluation_page")
    _fail_on(demo, "INSERT", "evaluations")

    click(at, "無作為に選んで追加")

    assert any("評価対象を追加できませんでした" in e.value for e in at.error)
    assert not _successes(at)
    assert not load_labels(demo)


def test_evaluation_rejects_inconsistent_input(demo: sqlite3.Connection) -> None:
    at = run_view("evaluation_page")
    click(at, "無作為に選んで追加")
    # 「誤り」なのに正しいジャンルを選ばない
    next(r for r in at.radio if r.label == "ジャンルの判定は").set_value(Verdict.INCORRECT)
    next(r for r in at.radio if r.label == "ムードの判定は").set_value(Verdict.PENDING)

    track_id = _selected_track(at)

    click(at, "評価を保存")

    assert any("保存できます" in e.value for e in at.error)
    # 次の曲へ進まず、入力を残す
    assert not _successes(at)
    assert _selected_track(at) == track_id
    assert next(r for r in at.radio if r.label == "ジャンルの判定は").value == Verdict.INCORRECT
    assert not load_labels(demo)[track_id].is_evaluated


def test_failed_save_keeps_input_without_previous_notice(demo: sqlite3.Connection) -> None:
    at = run_view("evaluation_page")
    click(at, "無作為に選んで追加")
    next(r for r in at.radio if r.label == "ジャンルの判定は").set_value(Verdict.PENDING)
    next(r for r in at.radio if r.label == "ムードの判定は").set_value(Verdict.PENDING)
    click(at, "評価を保存")
    assert _successes(at)

    _fail_on(demo, "UPDATE", "evaluations")
    track_id = _selected_track(at)
    next(r for r in at.radio if r.label == "ジャンルの判定は").set_value(Verdict.PENDING)
    next(r for r in at.radio if r.label == "ムードの判定は").set_value(Verdict.PENDING)
    click(at, "評価を保存")

    # 前回の成功通知を残さず、失敗を伝える。次の曲へ進まず、入力も残す
    assert any("評価を保存できませんでした" in e.value for e in at.error)
    assert not _successes(at)
    assert not _toasts(at)
    assert _selected_track(at) == track_id
    assert next(r for r in at.radio if r.label == "ジャンルの判定は").value == Verdict.PENDING
    assert not load_labels(demo)[track_id].is_evaluated
    assert any("評価済み 1 曲・未評価 39 曲" in m.value for m in at.markdown)


def test_evaluation_requires_explicit_verdicts(demo: sqlite3.Connection) -> None:
    at = run_view("evaluation_page")
    click(at, "無作為に選んで追加")

    # 未評価の曲では判定を選んでいないため、保存できない
    assert next(r for r in at.radio if r.label == "ジャンルの判定は").value is None
    click(at, "評価を保存")

    assert any("判定を選んでください" in e.value for e in at.error)


def test_reopened_evaluation_keeps_saved_labels(demo: sqlite3.Connection) -> None:
    at = run_view("evaluation_page")
    click(at, "無作為に選んで追加")
    # 先頭の曲は選択の初期値と区別できないため、2 番目の曲を評価する
    next(s for s in at.selectbox if s.label == "曲").set_value(list(load_labels(demo))[1]).run()
    next(r for r in at.radio if r.label == "ジャンルの判定は").set_value(Verdict.INCORRECT)
    next(s for s in at.selectbox if s.label == "誤りの場合、正しいジャンル").set_value(Genre.WORLD)
    next(r for r in at.radio if r.label == "ムードの判定は").set_value(Verdict.PENDING)
    next(s for s in at.select_slider if s.label == "リラックス度").set_value(5)
    next(s for s in at.select_slider if s.label == "エネルギー感").set_value(1)
    click(at, "評価を保存")
    [(track_id, saved)] = [(k, v) for k, v in load_labels(demo).items() if v.is_evaluated]
    assert saved.ratings == {Attribute.RELAXATION: 5, Attribute.ENERGY: 1}

    # 評価済みの曲を開き直すと、保存済みの評価が入力欄に入っている
    at = run_view("evaluation_page")
    next(c for c in at.checkbox if c.label == "未評価の曲だけ表示").uncheck().run()
    next(s for s in at.selectbox if s.label == "曲").set_value(track_id).run()
    assert next(r for r in at.radio if r.label == "ジャンルの判定は").value == Verdict.INCORRECT
    assert next(s for s in at.selectbox if s.label == "誤りの場合、正しいジャンル").value == Genre.WORLD
    assert next(r for r in at.radio if r.label == "ムードの判定は").value == Verdict.PENDING
    assert next(s for s in at.select_slider if s.label == "リラックス度").value == 5
    assert next(s for s in at.select_slider if s.label == "エネルギー感").value == 1
    assert next(s for s in at.select_slider if s.label == "明るさ").value == "-"
    assert any(e.label == "属性の評価（任意。入力済み 2 / 7）" for e in at.expander)

    # メモだけを変えて保存しても、人手の正解は変わらない
    next(t for t in at.text_input if t.label == "メモ").input("メモだけ追記")
    click(at, "評価を保存")
    # 評価済みの曲を直しても、評価済みの曲数は増やさない
    [notice] = _successes(at)
    assert notice.endswith("の評価を更新しました（評価済みの曲数は変わりません）。未評価は残り 39 曲です。")
    assert any("評価済み 1 曲・未評価 39 曲" in m.value for m in at.markdown)
    assert _selected_track(at) == track_id
    updated = load_labels(demo)[track_id]
    assert (updated.genre_verdict, updated.genre_label, updated.mood_verdict) == (
        saved.genre_verdict,
        saved.genre_label,
        saved.mood_verdict,
    )
    assert updated.note == "メモだけ追記"
    assert updated.ratings == {Attribute.RELAXATION: 5, Attribute.ENERGY: 1}
    assert updated.classification_snapshot is not None


def test_playlist_feedback(demo: sqlite3.Connection) -> None:
    at = run_view("playlist_page")
    click(at, "プレイリストを生成")
    click(at, "プレイリストを保存")
    at = run_view("evaluation_page")

    next(s for s in at.slider if s.label.startswith("満足度")).set_value(5)
    assert at.multiselect[0].placeholder == "合わなかった曲を選択"
    at.multiselect[0].select(0)
    click(at, "評価を保存")

    [saved] = list_playlists(demo)
    assert saved.satisfaction == 5
    assert saved.entries[0].unsuitable
    assert _successes(at) == [f"「{saved.name}」の評価を保存しました。"]
    assert _toasts(at) == [f"「{saved.name}」の評価を保存しました。"]
    next(s for s in at.slider if s.label.startswith("満足度")).set_value(4).run()
    assert not _successes(at)
    assert not _toasts(at)


def test_failed_playlist_feedback_keeps_input(demo: sqlite3.Connection) -> None:
    at = run_view("playlist_page")
    click(at, "プレイリストを生成")
    click(at, "プレイリストを保存")
    at = run_view("evaluation_page")
    _fail_on(demo, "UPDATE", "playlists")

    next(s for s in at.slider if s.label.startswith("満足度")).set_value(5)
    click(at, "評価を保存")

    assert any("プレイリストの評価を保存できませんでした" in e.value for e in at.error)
    assert not _successes(at)
    assert next(s for s in at.slider if s.label.startswith("満足度")).value == 5
    [saved] = list_playlists(demo)
    assert saved.satisfaction is None


def test_exclusions_while_creating_playlist_are_summarized(demo: sqlite3.Connection) -> None:
    at = run_view("evaluation_page")
    assert any("「ジャンル違い」「好みでない」を押して除外すると" in c.value for c in at.caption)

    at = run_view("playlist_page")
    click(at, "プレイリストを生成")
    genre = draft_rows(at)[0]["genre"]
    click_row(at, "ジャンル違い", 0)
    at = run_view("evaluation_page")

    table = next(d.value for d in at.dataframe if "ジャンル違い" in d.value.columns)
    assert table.to_dict("records") == [
        {"分類結果": "jev_then_rules", "選曲に使ったジャンル": genre, "ジャンル違い": 1, "好みでない": 0}
    ]


def _meta(rel_path: str, title: str) -> TrackMetadata:
    return TrackMetadata(
        rel_path=rel_path, title=title, artist="歌手", album=None, genre=None, year=None, track_number=None,
        duration_sec=1.0, bitrate=None, sample_rate=None, channels=None, codec=None, file_size=100, mtime_ns=1,
        title_source=TitleSource.TAG, tags_repaired=False, quick_hash=None,
    )  # fmt: skip


@pytest.fixture
def playable(app_db: sqlite3.Connection, tmp_path: Path) -> dict[str, int]:
    """再生できる曲・ファイルがない曲・再生できない形式の曲を評価対象にした、架空のライブラリ。"""
    root = tmp_path / "music"
    (root / "album").mkdir(parents=True)
    sf.write(root / "album" / "a.wav", sine(1.0), SAMPLE_RATE)
    with transaction(app_db):
        ids = {
            title: upsert_track(app_db, str(root), _meta(rel_path, title), None)
            for title, rel_path in [("再生できる曲", "album/a.wav"), ("消えた曲", "album/b.flac"), ("未対応", "c.wma")]
        }
        add_to_evaluation_set(app_db, dict.fromkeys(ids.values(), Split.TUNING))
        settings_store.set_value(app_db, settings_store.MUSIC_ROOT_KEY, str(root))

    return ids


def test_saving_last_track_shows_completion(app_db: sqlite3.Connection, playable: dict[str, int]) -> None:
    with transaction(app_db):
        for title in ["再生できる曲", "消えた曲"]:
            save_label(app_db, EvaluationLabel(playable[title], Split.TUNING, mood_verdict=Verdict.PENDING))

    at = run_view("evaluation_page")
    assert not any("すべて評価しました" in s for s in _successes(at))
    assert _selected_track(at) == playable["未対応"]
    next(r for r in at.radio if r.label == "ジャンルの判定は").set_value(Verdict.PENDING)
    next(r for r in at.radio if r.label == "ムードの判定は").set_value(Verdict.PENDING)

    click(at, "評価を保存")

    # 最後の 1 曲を保存すると、残りの曲数の代わりに完了と次に進める操作を案内する
    assert _successes(at) == ["「未対応 — 歌手」の評価を保存しました。", "評価対象の 3 曲をすべて評価しました。"]
    assert not any(s.label == "曲" for s in at.selectbox)
    click(at, "評価済みの曲を見直す")
    assert not next(c for c in at.checkbox if c.label == "未評価の曲だけ表示").value
    assert next(s for s in at.selectbox if s.label == "曲").options == [
        "✓ 再生できる曲 — 歌手（調整用・属性 0/7）",
        "✓ 消えた曲 — 歌手（調整用・属性 0/7）",
        "✓ 未対応 — 歌手（調整用・属性 0/7）",
    ]
    assert not any(b.label == "評価済みの曲を見直す" for b in at.button)
    assert _open_tab(at) == "評価入力"
    click(at, "「集計・CSV」を開く")
    assert _open_tab(at) == "集計・CSV"


def test_adding_tracks_distinguishes_unavailable_states(app_db: sqlite3.Connection, tmp_path: Path) -> None:
    root = tmp_path / "music"
    with transaction(app_db):
        settings_store.set_value(app_db, settings_store.MUSIC_ROOT_KEY, str(root))

    at = run_view("evaluation_page")
    assert any("音楽ライブラリに曲がないため" in c.value for c in at.caption)
    assert next(b for b in at.button if b.label == "無作為に選んで追加").disabled

    with transaction(app_db):
        for title in ["曲A", "曲B"]:
            upsert_track(app_db, str(root), _meta(f"{title}.flac", title), None)

    at = run_view("evaluation_page")
    assert any("評価対象の曲がまだありません" in i.value for i in at.info)
    assert any(c.value == "追加できる曲: 2 曲" for c in at.caption)
    click(at, "無作為に選んで追加")

    # 指定した曲数より少ないことと、追加済みでこれ以上追加できないことを区別して示す
    assert _successes(at) == [
        "2 曲を評価対象に追加しました。追加できる曲が 2 曲だけだったため、指定した 40 曲より少なくなっています。"
    ]
    assert any("音楽ライブラリの曲は、すべて評価対象に追加済みです。" in c.value for c in at.caption)
    assert next(b for b in at.button if b.label == "無作為に選んで追加").disabled
    assert not any("すべて評価しました" in s for s in _successes(at))


def _open_track(track_id: int) -> AppTest:
    at = run_view("evaluation_page")
    next(s for s in at.selectbox if s.label == "曲").set_value(track_id).run()
    assert not at.exception
    return at


def test_evaluation_plays_selected_track(playable: dict[str, int]) -> None:
    at = wait_track_loaded(_open_track(playable["再生できる曲"]))

    [player] = at.get("audio")
    assert player.proto.url

    # 曲を変えると、その曲が再生できない理由を表示する
    at = wait_track_loaded(_open_track(playable["消えた曲"]))
    assert not at.get("audio")
    assert any("ファイルが見つからない" in w.value for w in at.warning)
    at = _open_track(playable["未対応"])
    assert not at.get("audio")
    assert any("この形式の曲は再生できません" in c.value for c in at.caption)


def test_slow_track_loading_does_not_block_evaluation(
    app_db: sqlite3.Connection, playable: dict[str, int], monkeypatch: pytest.MonkeyPatch
) -> None:
    """ネットワーク上のライブラリなどで読み込みが遅くても、読み込み中に評価を入力・保存できる。"""
    release = threading.Event()
    read_bytes = Path.read_bytes

    def slow_read_bytes(path: Path) -> bytes:
        release.wait(timeout=30)
        return read_bytes(path)

    monkeypatch.setattr(Path, "read_bytes", slow_read_bytes)
    track_id = playable["再生できる曲"]
    at = _open_track(track_id)

    assert is_loading_track(at)
    assert not at.get("audio")
    next(r for r in at.radio if r.label == "ジャンルの判定は").set_value(Verdict.PENDING)
    next(r for r in at.radio if r.label == "ムードの判定は").set_value(Verdict.PENDING)
    click(at, "評価を保存")
    assert load_labels(app_db)[track_id].is_evaluated

    # 読み終わると、評価済みの曲を開き直したときにプレーヤーが表示される
    release.set()
    next(c for c in at.checkbox if c.label == "未評価の曲だけ表示").uncheck().run()
    next(s for s in at.selectbox if s.label == "曲").set_value(track_id).run()
    at = wait_track_loaded(at)
    assert len(at.get("audio")) == 1


def test_unreadable_track_shows_reason(playable: dict[str, int], monkeypatch: pytest.MonkeyPatch) -> None:
    def denied(path: Path) -> bytes:
        raise PermissionError(13, "Permission denied", str(path))

    monkeypatch.setattr(Path, "read_bytes", denied)
    at = wait_track_loaded(_open_track(playable["再生できる曲"]))

    assert not at.get("audio")
    assert any("曲のファイルを読めない" in w.value for w in at.warning)
