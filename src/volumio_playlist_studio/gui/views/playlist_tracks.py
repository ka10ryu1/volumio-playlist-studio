"""プレイリスト作成画面の曲一覧。

曲ごとに、ブラウザでの再生と、理由を選んで除外するボタンを置く。再生は画面を開いている端末のブラウザで行い、
Volumio の再生状態は変えない。音楽ファイルは読むだけで、除外してもファイルは変更しない。
除外の理由は評価データとして DB に記録する（`storage/exclusions.py`）。直前の除外 1 件は「元に戻す」で取り消せ、
取り消すとその操作で追加した記録だけを削除する（取り消せる期間は `playlist_state.py` を参照）。
"""

import logging
import sqlite3
from dataclasses import dataclass

import streamlit as st

from volumio_playlist_studio.gui.audio_player import track_player
from volumio_playlist_studio.gui.context import PageContext
from volumio_playlist_studio.gui.views.playlist_state import (
    discard_last_exclusion,
    exclude_from_draft,
    last_exclusion,
    undo_exclusion,
)
from volumio_playlist_studio.gui.widgets import format_duration, genre_label, track_label
from volumio_playlist_studio.models import ClassificationSource
from volumio_playlist_studio.playlist import SelectedTrack
from volumio_playlist_studio.storage.database import transaction
from volumio_playlist_studio.storage.exclusions import (
    ExclusionReason,
    TrackExclusion,
    delete_exclusion,
    record_exclusion,
)

logger = logging.getLogger(__name__)

# プレーヤーを開いている曲の ID。再生用のデータは audio_player がセッションごとに 1 曲分だけ持つ
_PLAYING_KEY = "pl_playing_track"
# 曲がこの数を超えたら、一覧を固定の高さにして中をスクロールさせる。下の操作や「保存する」を遠ざけないため
_SCROLL_AFTER_TRACKS = 8
_LIST_HEIGHT = 480
_UNDO_PERIOD = "曲の追加・並べ替え・別の曲の除外・名前の変更・保存・再生成をするまで"


@dataclass(frozen=True)
class _ReasonButton:
    label: str
    icon: str
    help: str


_REASON_BUTTONS = {
    ExclusionReason.GENRE_MISMATCH: _ReasonButton(
        "ジャンル違い",
        ":material/block:",
        "ジャンルとして不適切なため除外します。分類の誤りとして記録し、分類の評価・改善に使います。",
    ),
    ExclusionReason.PREFERENCE: _ReasonButton(
        "好みでない",
        ":material/thumb_down:",
        "好みの問題で除外します。記録するだけで、次回以降の選曲からは除外しません。",
    ),
}


def track_list(
    ctx: PageContext,
    draft: list[SelectedTrack],
    conditions: dict[str, object],
    classification_source: ClassificationSource,
) -> bool:
    """曲一覧を表示する。除外のボタンが押されたら、理由を記録して編集中の曲から除外する。

    Args:
        ctx: 画面の共通情報。
        draft: 編集中の曲の並び。
        conditions: プレイリストの生成条件。除外の記録に残す。
        classification_source: 曲を選んだときの分類結果の種類。生成後に設定を変えても、生成時の種類を記録する。

    Returns:
        曲を除外した場合は True。
    """
    st.caption(
        "「再生」で、この画面を開いている端末のブラウザで曲を確かめられます（Volumio では再生しません）。"
        "「ジャンル違い」「好みでない」を押すと、その理由を記録して曲を除外します。"
        f"除外した直後は、{_UNDO_PERIOD}「元に戻す」で取り消せます。"
    )
    excluded: tuple[int, ExclusionReason] | None = None
    with st.container(height=_LIST_HEIGHT if len(draft) > _SCROLL_AFTER_TRACKS else "content", key="pl-track-list"):
        for index, item in enumerate(draft):
            reason = _track_row(ctx, index, item)
            if reason is not None:
                excluded = (index, reason)

    if excluded is None:
        return False

    index, reason = excluded
    item = draft[index]
    with transaction(ctx.conn):
        exclusion_id = record_exclusion(
            ctx.conn,
            TrackExclusion(
                track_id=item.track.id,
                reason=reason,
                genre=item.candidate.genre,
                classification_source=classification_source.value,
                classification=item.candidate.classification,
                conditions=conditions,
            ),
        )

    if st.session_state.get(_PLAYING_KEY) == item.track.id:
        st.session_state.pop(_PLAYING_KEY)

    exclude_from_draft(draft, index, reason, exclusion_id)
    return True


def undo_notice(ctx: PageContext) -> bool:
    """取り消せる除外があれば、除外したことと「元に戻す」を表示し、押されたら除外を取り消す。

    取り消すと、除外した曲を元の位置に選曲時の情報のまま戻し、その除外で追加した記録だけを DB から削除する。
    記録の削除に失敗した場合は、記録を残したまま曲だけを戻さないよう、曲を戻さない（もう一度押せる）。
    取り消す記録が見つからない場合も、取り消す操作を特定できないため曲を戻さず、取り消しをやめる。

    Returns:
        除外を取り消した場合は True。
    """
    last = last_exclusion()
    if last is None:
        return False

    area = st.empty()
    with area.container(border=True, gap="small", key="pl-last-exclusion"):
        # 曲名はタグ由来のため、Markdown として解釈させない
        st.text(f"曲を除外しました（{_REASON_BUTTONS[last.reason].label}）: {track_label(last.item.track)}")
        st.caption(f"{_UNDO_PERIOD}取り消せます。")
        # 前の除外や生成し直す前の画面から押されても、別の除外を取り消さないよう、除外ごとに別のキーにする
        clicked = st.button("元に戻す", icon=":material/undo:", key=f"pl-undo-exclusion-{last.token}")

    if not clicked:
        return False

    try:
        with transaction(ctx.conn):
            delete_exclusion(ctx.conn, last.exclusion_id, last.item.track.id, last.reason)
    except ValueError:
        # 通常の操作では起きない（DB を外から変更・復元した場合など）。取り消す操作を特定できないため、
        # 曲も戻さずに取り消しをやめる
        logger.warning("exclusion undo skipped: exclusion_id=%d reason=not_found", last.exclusion_id)
        discard_last_exclusion()
        area.empty()
        st.error("除外の記録が見つからないため、元に戻せませんでした。")
        return False
    except sqlite3.Error:
        logger.exception("exclusion undo failed: exclusion_id=%d", last.exclusion_id)
        st.error(
            "除外を取り消せませんでした。曲は除外したままです。時間をおいて、もう一度「元に戻す」を押してください。"
        )
        return False

    undo_exclusion(last)
    return True


def close_player() -> None:
    """開いているプレーヤーを閉じる。曲一覧を作り直したときに、前の一覧で開いた曲のプレーヤーを残さないために使う。"""
    st.session_state.pop(_PLAYING_KEY, None)


def _track_row(ctx: PageContext, index: int, item: SelectedTrack) -> ExclusionReason | None:
    """曲 1 行分を表示し、押された除外のボタンの理由を返す。"""
    track = item.track
    playing = st.session_state.get(_PLAYING_KEY) == track.id
    reason = None
    # 曲ごとに枠で囲み、どのボタンがどの曲のものか、ボタンが折り返す狭い画面でも分かるようにする
    with st.container(border=True, gap="small"):
        # 曲名はタグ由来のため、Markdown として解釈させない
        st.text(
            f"{index + 1}. {track_label(track)}"
            f"（{format_duration(track.duration_sec)}・{genre_label(item.candidate.genre)}）"
        )
        with st.container(horizontal=True, gap="small"):
            st.button(
                "閉じる" if playing else "再生",
                icon=":material/stop:" if playing else ":material/play_arrow:",
                key=f"pl-play-{track.id}",
                on_click=_toggle_player,
                args=(track.id,),
            )
            for candidate_reason, button in _REASON_BUTTONS.items():
                if st.button(
                    button.label, icon=button.icon, help=button.help, key=f"pl-exclude-{candidate_reason}-{track.id}"
                ):
                    reason = candidate_reason

        if playing:
            _player(ctx, item)

    return reason


def _toggle_player(track_id: int) -> None:
    if st.session_state.get(_PLAYING_KEY) == track_id:
        st.session_state.pop(_PLAYING_KEY)
    else:
        st.session_state[_PLAYING_KEY] = track_id


def _player(ctx: PageContext, item: SelectedTrack) -> None:
    # 音楽フォルダを変更した後に残っていた曲は、今の音楽フォルダのファイルとして読まない
    if ctx.library_root is None or item.track.library_root != ctx.library_root:
        st.caption("現在の音楽フォルダの曲ではないため再生できません。")
        return

    track_player(ctx.library_root, item.track)
