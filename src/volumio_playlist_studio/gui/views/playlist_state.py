"""プレイリスト作成画面の各部（条件・曲の編集・保存）で共有する、編集中のプレイリストの状態。

生成結果・編集中の曲・保存済みかどうかはブラウザセッション内だけで持つ。プレイリストとして DB に書き込むのは、
保存タブで「プレイリストを保存」を押したときだけにする。

直前の除外 1 件は、次に下書きを変える（曲の追加・並べ替え・別の曲の除外・名前の変更・保存・再生成）まで取り消せる。
下書きの変更はすべて `replace_draft` を通すため、そこで取り消しの情報を消す。
"""

import uuid
from dataclasses import dataclass, field

import streamlit as st

from volumio_playlist_studio.artist_playlist import ArtistRequest
from volumio_playlist_studio.gui.context import PageContext
from volumio_playlist_studio.models import ClassificationSource
from volumio_playlist_studio.mood_map import CircleRequest
from volumio_playlist_studio.playlist import GenerationResult, PlaylistRequest, SelectedTrack, remove_item
from volumio_playlist_studio.storage.exclusions import ExclusionReason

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
_LAST_EXCLUSION_KEY = "pl_last_exclusion"


@dataclass(frozen=True)
class LastExclusion:
    """取り消せる直前の除外。

    Attributes:
        exclusion_id: 除外したときに追加した記録の ID。取り消すときは、この記録だけを削除する。
        reason: 除外の理由。
        index: 除外する前の曲の位置（0 始まり）。
        item: 除外した曲。適合度・手動追加の扱い・分類結果の写しを含み、取り消すとそのまま戻す。
        saved_id: 除外する前に保存済みだった場合の、プレイリストの ID。取り消すと保存済みの扱いも戻す。
        token: 除外ごとに作る一意の値。「元に戻す」のキーに使う。記録の ID は削除後に再利用されるため、
            キーにすると、前の画面のボタンの操作が後から届いたときに別の除外を取り消しうる。
    """

    exclusion_id: int
    reason: ExclusionReason
    index: int
    item: SelectedTrack
    saved_id: int | None
    token: str = field(default_factory=lambda: uuid.uuid4().hex)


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
    """編集中の曲の並びを置き換える。曲が変わったため、保存済みの扱いを外し、それまでの除外は取り消せなくする。"""
    st.session_state[_DRAFT_KEY] = draft
    st.session_state.pop(_SAVED_KEY, None)
    st.session_state.pop(_LAST_EXCLUSION_KEY, None)


def exclude_from_draft(draft: list[SelectedTrack], index: int, reason: ExclusionReason, exclusion_id: int) -> None:
    """編集中の曲から 1 曲を除外し、次に下書きを変えるまで、この除外を取り消せるようにする。

    Args:
        draft: 編集中の曲の並び。
        index: 除外する曲の位置（0 始まり）。
        reason: 除外の理由。
        exclusion_id: 除外を記録した行の ID。
    """
    last = LastExclusion(exclusion_id, reason, index, draft[index], st.session_state.get(_SAVED_KEY))
    replace_draft(remove_item(draft, index))
    st.session_state[_LAST_EXCLUSION_KEY] = last


def last_exclusion() -> LastExclusion | None:
    """取り消せる直前の除外。なければ None。"""
    last: LastExclusion | None = st.session_state.get(_LAST_EXCLUSION_KEY)
    return last


def undo_exclusion(last: LastExclusion) -> None:
    """除外した曲を元の位置に戻し、保存済みの扱いも除外する前に戻す。除外の記録の削除は呼び出し元で行う。"""
    draft = current_draft()
    replace_draft([*draft[: last.index], last.item, *draft[last.index :]])
    if last.saved_id is not None:
        st.session_state[_SAVED_KEY] = last.saved_id


def discard_last_exclusion() -> None:
    """直前の除外を取り消せなくする。名前を変えたときなど、曲の並び以外の変更で使う。"""
    st.session_state.pop(_LAST_EXCLUSION_KEY, None)


def generation_source(ctx: PageContext) -> ClassificationSource:
    """編集中の曲を選んだときの分類結果の種類。記録がなければ現在の設定を使う。"""
    source = st.session_state.get(_SOURCE_KEY)
    return source if isinstance(source, ClassificationSource) else ctx.classification_source


def mark_saved(playlist_id: int, name: str) -> None:
    """編集中の曲を、指定した ID・名前のプレイリストとして保存したことを記録する。

    保存より前の除外は取り消せなくする。
    """
    st.session_state[_SAVED_KEY] = playlist_id
    st.session_state[_SAVED_NAME_KEY] = name
    discard_last_exclusion()


def saved_playlist_id(name: str) -> int | None:
    """編集中の曲を保存済みで、名前も保存時のままの場合に、保存したプレイリストの ID を返す。"""
    if st.session_state.get(_SAVED_NAME_KEY) != name.strip():
        return None

    saved_id: int | None = st.session_state.get(_SAVED_KEY)
    return saved_id
