"""プレイリスト作成画面の各部（条件・曲の編集・保存）で共有する、編集中のプレイリストの状態。

生成結果・編集中の曲・保存済みかどうかはブラウザセッション内だけで持つ。プレイリストとして DB に書き込むのは、
保存タブで「プレイリストを保存」を押したときだけにする。
"""

import streamlit as st

from volumio_playlist_studio.artist_playlist import ArtistRequest
from volumio_playlist_studio.gui.context import PageContext
from volumio_playlist_studio.models import ClassificationSource
from volumio_playlist_studio.mood_map import CircleRequest
from volumio_playlist_studio.playlist import GenerationResult, PlaylistRequest, SelectedTrack

type Result = GenerationResult[PlaylistRequest] | GenerationResult[CircleRequest] | GenerationResult[ArtistRequest]

NAME_KEY = "pl_name"
TABS_KEY = "playlist-tabs"
EDIT_TAB = "2. 曲を編集"
SAVE_TAB = "3. 保存"
_RESULT_KEY = "pl_result"
_DRAFT_KEY = "pl_draft"
_SAVED_KEY = "pl_saved_id"
_SAVED_NAME_KEY = "pl_saved_name"
# 編集中の曲を選んだときの分類結果の種類。生成後に設定を変えても、保存・除外の記録には生成時の種類を残す
_SOURCE_KEY = "pl_source"


def current_result() -> Result | None:
    """今の曲一覧を生成した結果。まだ生成していなければ None。"""
    result: Result | None = st.session_state.get(_RESULT_KEY)
    return result


def start_draft(result: Result, source: ClassificationSource) -> None:
    """生成結果で、編集中の曲を置き換える。

    Args:
        result: 生成結果。
        source: 候補の読み込みに使った分類結果の種類。
    """
    st.session_state[_RESULT_KEY] = result
    replace_draft(list(result.tracks))
    st.session_state[_SOURCE_KEY] = source


def current_draft() -> list[SelectedTrack]:
    """編集中の曲の並び。"""
    draft: list[SelectedTrack] = st.session_state.get(_DRAFT_KEY, [])
    return draft


def replace_draft(draft: list[SelectedTrack]) -> None:
    """編集中の曲の並びを置き換える。曲が変わったため、保存済みの扱いを外す。"""
    st.session_state[_DRAFT_KEY] = draft
    st.session_state.pop(_SAVED_KEY, None)


def generation_source(ctx: PageContext) -> ClassificationSource:
    """編集中の曲を選んだときの分類結果の種類。記録がなければ現在の設定を使う。"""
    source = st.session_state.get(_SOURCE_KEY)
    return source if isinstance(source, ClassificationSource) else ctx.classification_source


def mark_saved(playlist_id: int, name: str) -> None:
    """編集中の曲を、指定した ID・名前のプレイリストとして保存したことを記録する。"""
    st.session_state[_SAVED_KEY] = playlist_id
    st.session_state[_SAVED_NAME_KEY] = name


def saved_playlist_id(name: str) -> int | None:
    """編集中の曲を保存済みで、名前も保存時のままの場合に、保存したプレイリストの ID を返す。"""
    if st.session_state.get(_SAVED_NAME_KEY) != name.strip():
        return None

    saved_id: int | None = st.session_state.get(_SAVED_KEY)
    return saved_id
