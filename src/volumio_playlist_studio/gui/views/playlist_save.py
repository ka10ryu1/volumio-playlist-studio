"""プレイリスト作成画面の「3. 保存」タブ。

編集中の曲に名前を付けて保存する。保存するたびに新しいプレイリストを作り、一覧・削除・Volumio への登録は
プレイリスト管理画面で行う。
"""

from collections.abc import Callable

import streamlit as st

from volumio_playlist_studio.gui.context import PageContext
from volumio_playlist_studio.gui.views.playlist_conditions import Request
from volumio_playlist_studio.gui.views.playlist_state import (
    NAME_KEY,
    Result,
    current_draft,
    discard_last_exclusion,
    generation_source,
    mark_saved,
    saved_playlist_id,
)
from volumio_playlist_studio.gui.widgets import format_duration, set_notice, show_notice
from volumio_playlist_studio.playlist import SelectedTrack, total_duration
from volumio_playlist_studio.storage.database import transaction
from volumio_playlist_studio.storage.playlists import PlaylistDraft, PlaylistEntry, save_playlist

_SAVED_NOTICE_KEY = "pl_saved_notice"


def save_section(ctx: PageContext, result: Result, on_manage: Callable[[int | None], None] | None) -> None:
    """保存タブを表示し、「プレイリストを保存」が押されたら編集中の曲を保存する。

    Args:
        ctx: 画面の共通情報。
        result: 今の曲一覧を生成した結果。生成条件を保存に記録する。
        on_manage: プレイリスト管理画面へ移動する処理。1 画面だけを表示するテストでは None。
    """
    draft = current_draft()
    st.subheader("名前を付けて保存")
    st.caption(f"{len(draft)} 曲・合計 {format_duration(total_duration(draft))}")
    with st.popover("保存について", icon=":material/info:"):
        st.write(
            "名前の入力や Enter キーだけでは保存しません。「プレイリストを保存」を押してください。"
            "保存するたびに新しいプレイリストを作ります。保存したプレイリストの一覧・削除・Volumio への登録は、"
            "プレイリスト管理画面で行います。"
        )

    name = st.text_input(
        "プレイリスト名",
        key=NAME_KEY,
        persist_state="session",
        help="入力後に「プレイリストを保存」を押してください。",
        # 名前を変えたら、直前の除外は取り消せなくする
        on_change=discard_last_exclusion,
    )
    # 名前の確定前にボタンを無効化すると、キーボードを閉じた後にもう一度タップする必要がある。
    if st.button("プレイリストを保存", type="primary", disabled=not draft, width="stretch"):
        if not name.strip():
            st.error("プレイリスト名を入力してください。")
            return

        playlist_id = _save(ctx, name, result.request, draft)
        mark_saved(playlist_id, name.strip())
        # 「2. 曲を編集」はこのタブより先に描くため、保存前に表示した除外の「元に戻す」が残らないよう描き直す
        set_notice(
            _SAVED_NOTICE_KEY, f"「{name.strip()}」を保存しました。プレイリスト管理画面から Volumio に登録できます。"
        )
        st.rerun()

    if not show_notice(_SAVED_NOTICE_KEY):
        st.caption(
            "保存済みです。Volumio との照合・登録はプレイリスト管理画面で行えます。"
            if saved_playlist_id(name) is not None
            else "編集中の内容は未保存です。曲を変更したら、もう一度保存してください。"
        )

    with st.container(horizontal=True):
        saved_id = saved_playlist_id(name)
        if saved_id is not None:
            # 同じ名前のプレイリストが複数あっても、いま保存したものを開けるよう ID で指定する
            st.button(
                "このプレイリストを開く",
                icon=":material/open_in_new:",
                on_click=on_manage,
                args=(saved_id,),
                disabled=on_manage is None,
                key="pl-open-saved",
            )

        manage_button(on_manage, key="pl-manage-playlists")


def manage_button(on_manage: Callable[[int | None], None] | None, *, key: str) -> None:
    """プレイリスト管理画面の一覧を開くボタン。保存タブのほか、条件の欄（雰囲気の作成・削除への案内）でも使う。"""
    st.button(
        "プレイリスト管理を開く",
        icon=":material/folder_open:",
        on_click=on_manage,
        args=(None,),
        disabled=on_manage is None,
        key=key,
    )


def _save(ctx: PageContext, name: str, request: Request, draft: list[SelectedTrack]) -> int:
    with transaction(ctx.conn):
        return save_playlist(
            ctx.conn,
            PlaylistDraft(
                name=name,
                conditions=request.to_dict(),
                seed=request.seed,
                classification_source=generation_source(ctx).value,
                total_duration_sec=total_duration(draft),
                entries=[PlaylistEntry(t.track.id, t.score, t.added_manually) for t in draft],
            ),
        )
