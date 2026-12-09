"""プレイリスト作成画面の「2. 曲を編集」タブ。

生成した曲の並び替え・追加・除外と、今の曲一覧を生成した条件の表示を行う。曲ごとの再生・除外の一覧
（除外の理由は評価データとして DB に記録する）と、直前の除外の取り消しは `playlist_tracks.py` に置く。
曲数・アルバム数と、同じアルバムの曲数の上限を超えたアルバムの案内、年代を指定して生成した場合の年代の内訳は、
編集後の曲の並びから毎回求める（手動で追加する曲は上限や年代に関係なく追加できるため）。
編集中の曲の並びはセッション状態（`playlist_state.py`）にだけ持ち、プレイリストとしての保存は「3. 保存」タブで行う。
"""

import streamlit as st

from volumio_playlist_studio.albums import album_overruns, album_work_disc_counts, count_albums
from volumio_playlist_studio.catalog import load_candidates
from volumio_playlist_studio.config import PlaylistDefaults
from volumio_playlist_studio.eras import EraCondition, EraMode, era_breakdown, era_span_label
from volumio_playlist_studio.gui.context import PageContext
from volumio_playlist_studio.gui.views.playlist_conditions import (
    Request,
    condition_items,
    condition_summary,
    playlist_title,
    unapplied_message,
)
from volumio_playlist_studio.gui.views.playlist_state import (
    SAVE_TAB,
    TABS_KEY,
    Result,
    current_draft,
    generation_source,
    replace_draft,
)
from volumio_playlist_studio.gui.views.playlist_tracks import track_list, undo_notice
from volumio_playlist_studio.gui.widgets import format_duration, track_label
from volumio_playlist_studio.models import ClassificationSource
from volumio_playlist_studio.mood_map import DISPLAY_SCALE, CircleRequest
from volumio_playlist_studio.playlist import (
    Candidate,
    PlaylistRequest,
    SelectedTrack,
    add_item,
    move_item,
    total_duration,
)


def draft_editor(ctx: PageContext, candidates: list[Candidate], result: Result, changes: list[str] | None) -> None:
    """曲の編集タブを表示する。

    Args:
        ctx: 画面の共通情報。
        candidates: 現在の設定の分類結果で読み込んだ選曲の候補。追加する曲の選択肢に使う。
        result: 今の曲一覧を生成した結果。
        changes: 入力中の条件のうち、曲一覧に反映されていない項目。違いがなければ None。
    """
    draft = current_draft()
    request = result.request
    if isinstance(request, CircleRequest):
        note = f"（マップの円・半径 {request.radius * DISPLAY_SCALE:.1f}）"
        score_label = "中心への近さ"
    else:
        note = "（条件を緩和）" if request.relaxed else ""
        score_label = "適合度"

    source = generation_source(ctx)
    st.subheader(f"{playlist_title(request)}のプレイリスト")
    st.write(
        f"{len(draft)} 曲・合計 {format_duration(total_duration(draft))}・"
        f"{count_albums(t.track for t in draft)} アルバム{note}"
    )
    _generation_conditions(request, source, changes)
    _era_notice(draft, request.era)
    _album_limit_notice(draft, candidates, request.album_limit)
    # 最後の 1 曲を除外して曲がなくなった場合も取り消せるよう、曲一覧の有無によらず表示する
    if undo_notice(ctx):
        st.rerun()

    if draft:
        if track_list(ctx, draft, request.to_dict(), source):
            st.rerun()

        _edit_track(draft)
    else:
        st.info("曲がありません。「曲を追加する」か、条件を変えて生成してください。")

    # 生成後に設定で分類結果の種類を変えても、追加する曲は生成時の種類で選ぶ。
    # 除外や保存で記録する種類と、曲ごとの分類結果の写しを食い違わせないため
    if source != ctx.classification_source and ctx.library_root is not None:
        candidates = load_candidates(ctx.conn, ctx.library_root, source)

    in_draft = {t.track.id for t in draft}
    addable = [c for c in candidates if c.track.id not in in_draft]
    with st.expander("曲を追加する"):
        if request.album_limit is not None:
            st.caption("手動で追加する曲は、同じアルバムの曲数の上限に関係なく追加できます。")

        choice = st.selectbox(
            "追加する曲",
            addable,
            format_func=lambda c: track_label(c.track),
            index=None,
            placeholder="曲名・アーティストで検索",
        )
        if st.button("追加", disabled=choice is None) and choice is not None:
            _update_draft(add_item(draft, choice))

    with st.expander("選曲の詳細"):
        st.caption(f"seed: {result.request.seed}")
        st.dataframe(
            [
                {"曲名": t.track.display_title, score_label: "手動追加" if t.score is None else f"{t.score:.2f}"}
                for t in draft
            ],
            hide_index=True,
            width="stretch",
        )

    # 曲一覧を下までスクロールした位置から、上のタブに戻らずに保存へ進めるようにする
    st.caption(f"編集が終わったら「{SAVE_TAB}」タブで名前を付けて保存します。")
    st.button(
        "保存する",
        type="primary",
        icon=":material/save:",
        disabled=not draft,
        width="stretch",
        on_click=_open_save_tab,
        key="pl-open-save-tab",
    )


def _generation_conditions(request: Request, source: ClassificationSource, changes: list[str] | None) -> None:
    """今の曲一覧を生成した条件と、入力中の条件のうち未反映のものを示す。"""
    st.caption(f"生成時の条件: {condition_summary(request)}")
    if changes is not None:
        st.info(
            f"{unapplied_message(changes)}「1. 選曲の条件」の「プレイリストを生成」で反映します"
            "（並べ替え・追加・除外した内容は置き換わります）。",
            icon=":material/sync_problem:",
        )

    with st.popover("生成時の条件をすべて表示", icon=":material/tune:"):
        lines = [f"{label}: {value}" for label, value in condition_items(request, source)]
        if isinstance(request, PlaylistRequest) and request.relaxed:
            lines.append("条件の緩和: あり（適合度の基準を下げて選曲）")

        # アーティスト名などタグ由来の文字列を含むため、Markdown として解釈させない
        st.text("\n".join(lines))
        st.caption("保存すると、条件の欄の入力ではなく、この条件と分類結果の種類を記録します。")


def _era_notice(draft: list[SelectedTrack], era: EraCondition | None) -> None:
    """年代を指定して生成した場合に、編集後の曲の並びの年代の内訳（曲数・割合と年が不明な曲数）を示す。"""
    if era is None or not draft:
        return

    counts = era_breakdown((t.track for t in draft), era)
    by_count = round(100 * counts.matched / len(draft))
    by_time = f"・再生時間の {round(100 * counts.matched_sec / counts.total_sec)}%" if counts.total_sec else ""
    # 目安を併せて示し、指定した年代の曲が足りずにほかの年代で埋めたかどうかを判断できるようにする
    target = f"。「多めにする」の目安は {PlaylistDefaults().era_prefer_percent}%" if era.mode == EraMode.PREFER else ""
    st.caption(
        f"タグの年に基づく年代: {era_span_label(era)} {counts.matched} 曲（曲数の {by_count}%{by_time}{target}）・"
        f"それ以外の年代 {counts.others} 曲・年が不明 {counts.unknown} 曲"
    )


def _album_limit_notice(draft: list[SelectedTrack], library: list[Candidate], album_limit: int | None) -> None:
    """同じアルバムの曲数を制限して生成した場合に、編集後の曲の並びで上限を超えているアルバムを示す。

    Args:
        draft: 編集中の曲の並び。
        library: 作品の枚数を求める、ライブラリ全体の選曲の候補。
        album_limit: 生成時の CD 1 枚の場合の上限。制限せずに生成した場合は None（何も表示しない）。
    """
    if album_limit is None or not draft:
        return

    tracks = [t.track for t in draft]
    overruns = album_overruns(tracks, album_limit, album_work_disc_counts(c.track for c in library))
    if not overruns:
        return

    st.warning(
        "同じアルバムの曲数の上限（生成時の条件）を超えているアルバムがあります。"
        "自動選曲では上限を守りますが、手動で追加した曲は制限しません。",
        icon=":material/album:",
    )
    # アルバム名はタグ由来のため、Markdown として解釈させない
    st.text("\n".join(f"{o.album}: {o.tracks} 曲（上限 {o.limit} 曲）" for o in overruns))


def _open_save_tab() -> None:
    st.session_state[TABS_KEY] = SAVE_TAB


def _edit_track(draft: list[SelectedTrack]) -> None:
    ids = [item.track.id for item in draft]
    selected_id = st.selectbox(
        "並べ替える曲",
        ids,
        format_func=lambda track_id: f"{ids.index(track_id) + 1}. {track_label(draft[ids.index(track_id)].track)}",
        key="pl_edit_track",
        persist_state="session",
        filter_mode=None,
    )
    if selected_id is None:
        return

    selected = ids.index(selected_id)
    # 曲名は標準のテキスト表示に任せ、タグ由来の文字列を HTML として解釈させない。
    st.text(track_label(draft[selected].track))
    with st.container(horizontal=True):
        if st.button("上へ", disabled=selected == 0, icon=":material/arrow_upward:"):
            _update_draft(move_item(draft, selected, -1))

        if st.button("下へ", disabled=selected == len(draft) - 1, icon=":material/arrow_downward:"):
            _update_draft(move_item(draft, selected, 1))


def _update_draft(draft: list[SelectedTrack]) -> None:
    replace_draft(draft)
    st.rerun()
