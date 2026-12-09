"""プレイリスト作成画面。

「1. 選曲の条件」の入力欄（`playlist_inputs.py`）から受け取った条件でプレイリストを生成し、条件に合う曲が
足りない場合の警告と、条件を緩和した再生成を行う。生成後は「2. 曲を編集」（`playlist_editor.py`）と
「3. 保存」（`playlist_save.py`）のタブを表示する。
保存済みのプレイリストの一覧・削除・Volumio への登録と、自由記述の雰囲気の作成・削除はプレイリスト管理画面で行う。
"""

from collections.abc import Callable
from dataclasses import replace
from datetime import datetime

import streamlit as st

from volumio_playlist_studio.artist_playlist import ArtistRequest, generate_artist_playlist
from volumio_playlist_studio.catalog import load_candidates
from volumio_playlist_studio.config import PlaylistDefaults
from volumio_playlist_studio.gui.context import PageContext
from volumio_playlist_studio.gui.views.playlist_conditions import Request, playlist_title
from volumio_playlist_studio.gui.views.playlist_editor import draft_editor
from volumio_playlist_studio.gui.views.playlist_inputs import apply_genre_condition, conditions_panel, mood_map
from volumio_playlist_studio.gui.views.playlist_save import save_section
from volumio_playlist_studio.gui.views.playlist_state import (
    EDIT_TAB,
    NAME_KEY,
    SAVE_TAB,
    TABS_KEY,
    Result,
    current_result,
    start_draft,
)
from volumio_playlist_studio.gui.views.playlist_tracks import close_player
from volumio_playlist_studio.gui.widgets import genre_label, page_title, set_notice, show_notice
from volumio_playlist_studio.models import ClassificationSource, Genre
from volumio_playlist_studio.mood_map import CircleRequest, generate_circle_playlist
from volumio_playlist_studio.playlist import Candidate, PlaylistRequest
from volumio_playlist_studio.playlist_selection import generate_playlist
from volumio_playlist_studio.storage.custom_moods import list_custom_moods

_OPEN_EDIT_KEY = "pl_open_edit"
_SECONDS_PER_MINUTE = 60
_SUGGESTED_GENRE_KEY = "pl_suggested_genre"
_GENRE_APPLIED_KEY = "pl_genre_applied"


def suggest_genre(genre: Genre | None) -> None:
    """ダッシュボードで選んだジャンルを提案として受け取り、編集中の条件は保持する。"""
    if genre is None:
        st.session_state.pop(_SUGGESTED_GENRE_KEY, None)
    else:
        st.session_state[_SUGGESTED_GENRE_KEY] = genre


def _genre_suggestion() -> bool:
    """明示的に反映したときだけジャンル条件を変更する。生成済みの曲には触れない。"""
    if show_notice(_GENRE_APPLIED_KEY):
        return True

    genre = st.session_state.get(_SUGGESTED_GENRE_KEY)
    if genre is None:
        return False

    with st.container(border=True):
        st.write(f"ダッシュボードで選んだジャンル: {genre_label(genre)}")
        st.caption("反映すると「指定ジャンルのみ」に変更します。ほかの条件・編集中の曲・名前は保持します。")
        with st.container(horizontal=True):
            st.button("ジャンル条件に反映", on_click=_apply_genre, args=(genre,))
            st.button("見送る", on_click=suggest_genre, args=(None,))

    return False


def _apply_genre(genre: Genre) -> None:
    # 入力欄を描画した後はその値を変更できないため、本文描画前のコールバックで反映する。
    apply_genre_condition(genre)
    st.session_state.pop(_SUGGESTED_GENRE_KEY, None)
    set_notice(_GENRE_APPLIED_KEY, "ジャンル条件を反映しました。「プレイリストを生成」で曲を選び直せます。")


def render(
    ctx: PageContext,
    *,
    on_manage: Callable[[int | None], None] | None = None,
    on_library: Callable[[], None] | None = None,
) -> None:
    """プレイリスト作成画面を表示する。

    Args:
        ctx: 画面の共通情報。
        on_manage: プレイリスト管理画面へ移動する処理。引数は開くプレイリストの ID で、None は一覧を開く。
            1 画面だけを表示するテストでは None。
        on_library: 音楽ライブラリ画面へ移動する処理。1 画面だけを表示するテストでは None。
    """
    page_title("プレイリスト作成")
    candidates = (
        [] if ctx.library_root is None else load_candidates(ctx.conn, ctx.library_root, ctx.classification_source)
    )
    # ライブラリが空でも、既に編集中の曲がある場合はその内容を確認・保存できるようにする。
    if ctx.library_root is None or (not candidates and current_result() is None):
        st.info(
            "音楽フォルダが未設定です。音楽ライブラリ画面で指定するか、サンプルデータで試してください。"
            if ctx.library_root is None
            else "曲がまだ登録されていません。音楽ライブラリ画面でスキャンすると、プレイリストを作成できます。"
        )
        st.button(
            "音楽ライブラリを開く",
            type="primary",
            on_click=on_library,
            disabled=on_library is None,
            width="stretch",
        )
        return

    genre_applied = _genre_suggestion()
    defaults = PlaylistDefaults()
    custom_moods = list_custom_moods(ctx.conn)
    st.caption("1 条件を選ぶ → 2 曲を編集 → 3 保存（一覧・削除・Volumio への登録はプレイリスト管理画面）")
    with st.expander("1. 選曲の条件", expanded=genre_applied or current_result() is None):
        conditions = conditions_panel(defaults, ctx, candidates, custom_moods, on_manage)

    mood_map(candidates, custom_moods)
    if conditions.requested is not None:
        _generate(candidates, conditions.requested, defaults, ctx.classification_source)
        st.rerun()

    result = current_result()
    if result is not None:
        # 条件の緩和はタブの描画中にも行うため、次の再実行でタブを作る前に切り替える。
        if st.session_state.pop(_OPEN_EDIT_KEY, False):
            st.session_state[TABS_KEY] = EDIT_TAB

        # 曲一覧の下の「保存する」から保存タブへ切り替えられるよう、選択中のタブを状態として持つ
        edit_tab, save_tab = st.tabs([EDIT_TAB, SAVE_TAB], key=TABS_KEY, on_change="rerun")
        with edit_tab:
            _shortfall_notice(candidates, result, defaults, ctx.classification_source)
            draft_editor(ctx, candidates, result, conditions.unapplied)

        with save_tab:
            save_section(ctx, result, on_manage)


def _generate(
    candidates: list[Candidate], request: Request, defaults: PlaylistDefaults, source: ClassificationSource
) -> None:
    """プレイリストを生成し、編集中の曲を置き換える。

    Args:
        candidates: 選曲の候補。
        request: 生成条件。
        defaults: 生成の既定値と制約。
        source: 候補の読み込みに使った分類結果の種類。
    """
    result: Result
    if isinstance(request, CircleRequest):
        result = generate_circle_playlist(candidates, request, defaults)
    elif isinstance(request, ArtistRequest):
        result = generate_artist_playlist(candidates, request, defaults)
    else:
        result = generate_playlist(candidates, request, defaults)

    start_draft(result, source)
    st.session_state[_OPEN_EDIT_KEY] = True
    close_player()
    st.session_state[NAME_KEY] = f"{playlist_title(request)} {datetime.now():%Y-%m-%d %H:%M}"


def _shortfall_notice(
    candidates: list[Candidate], result: Result, defaults: PlaylistDefaults, source: ClassificationSource
) -> None:
    for warning in result.warnings:
        st.warning(warning)

    shortfall = result.shortfall
    if shortfall is None:
        return

    if shortfall.unit == "seconds":
        amount = (
            f"目標 {shortfall.requested / _SECONDS_PER_MINUTE:.0f} 分に対して "
            f"{shortfall.achieved / _SECONDS_PER_MINUTE:.0f} 分"
        )
    else:
        amount = f"目標 {shortfall.requested:.0f} 曲に対して {shortfall.achieved:.0f} 曲"

    excluded = "、".join(f"{reason} {n} 曲" for reason, n in shortfall.excluded.items() if n) or "なし"
    st.warning(
        f"条件に合う曲が足りません（{amount}）。除外した曲: {excluded}\n\n"
        + "\n".join(f"- {s}" for s in shortfall.suggestions)
    )
    request = result.request
    if isinstance(request, PlaylistRequest) and not request.relaxed and st.button("条件を緩和して再生成"):
        _generate(candidates, replace(request, relaxed=True), defaults, source)
        st.rerun()
