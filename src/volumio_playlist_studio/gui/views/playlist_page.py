"""プレイリスト作成画面。

条件を指定した生成（雰囲気と長さ、マップの円、またはアーティストで選ぶ）と雰囲気マップの表示を行い、
生成後は「2. 曲を編集」（`playlist_editor.py`）と「3. 保存」（`playlist_save.py`）のタブを表示する。
保存済みのプレイリストの一覧・削除・Volumio への登録と、自由記述の雰囲気の作成・削除はプレイリスト管理画面で行う。

入力欄には `persist_state="session"` を付け、表示しない間（ほかの作成方法を選んでいる間や、ほかの画面を開いている間）も
Streamlit に値を保持させる。曲の編集やページ移動で、未生成の条件も失わないようにするため。
"""

from collections.abc import Callable
from dataclasses import dataclass, replace
from datetime import datetime

import streamlit as st

from volumio_playlist_studio.artist_playlist import ArtistRequest, generate_artist_playlist, list_artists
from volumio_playlist_studio.catalog import load_candidates
from volumio_playlist_studio.config import PlaylistDefaults
from volumio_playlist_studio.gui.context import PageContext
from volumio_playlist_studio.gui.views import mood_map_panel
from volumio_playlist_studio.gui.views.playlist_conditions import (
    Request,
    center_label,
    playlist_title,
    unapplied_changes,
    unapplied_message,
)
from volumio_playlist_studio.gui.views.playlist_editor import draft_editor
from volumio_playlist_studio.gui.views.playlist_save import manage_button, save_section
from volumio_playlist_studio.gui.views.playlist_state import (
    EDIT_TAB,
    NAME_KEY,
    SAVE_TAB,
    TABS_KEY,
    Result,
    current_result,
    generation_source,
    start_draft,
)
from volumio_playlist_studio.gui.views.playlist_tracks import close_player
from volumio_playlist_studio.gui.widgets import format_duration, genre_label, page_title, set_notice, show_notice
from volumio_playlist_studio.models import (
    CLASSIFICATION_SOURCE_LABELS,
    MOOD_LABELS,
    ClassificationSource,
    CustomMood,
    Genre,
    Mood,
)
from volumio_playlist_studio.mood_map import (
    DISPLAY_SCALE,
    MOOD_POSITIONS,
    CircleRequest,
    generate_circle_playlist,
    select_circle_tracks,
)
from volumio_playlist_studio.playlist import (
    CHILDREN_MODE_LABELS,
    CREATION_METHOD_LABELS,
    GENRE_MODE_LABELS,
    PLAYLIST_MOODS,
    Candidate,
    ChildrenMode,
    CreationMethod,
    GenreMode,
    PlaylistRequest,
    generate_playlist,
    total_duration,
)
from volumio_playlist_studio.storage.custom_moods import list_custom_moods

_METHOD_KEY = "pl_method"
_MOOD_KEY = "pl_mood"
_CENTER_KEY = "pl_center"
_ARTISTS_KEY = "pl_artist_names"
_ARTIST_MOOD_KEY = "pl_artist_mood"
_SEED_KEY = "pl_seed"
_OPEN_EDIT_KEY = "pl_open_edit"
# 円の中心の選択肢のうち、自由記述の雰囲気を表す値の接頭辞（既存の雰囲気は Mood の値そのもの）
_CUSTOM_CENTER_PREFIX = "custom:"
_MAX_SEED = 1_000_000
_SECONDS_PER_MINUTE = 60
_CAP_NONE = "なし"
_CAP_DURATION = "再生時間"
_CAP_COUNT = "曲数"
_SUGGESTED_GENRE_KEY = "pl_suggested_genre"
_GENRE_APPLIED_KEY = "pl_genre_applied"


@dataclass(frozen=True)
class _Options:
    """作成方法によらず共通の、詳細設定の値。"""

    genre_mode: GenreMode
    genres: tuple[Genre, ...]
    children_mode: ChildrenMode
    min_track_sec: int
    novelty: float
    randomness: float
    avoid_same_artist: bool
    avoid_duplicates: bool
    smooth_order: bool
    seed: int


@dataclass(frozen=True)
class _Conditions:
    """条件の欄の入力。

    Attributes:
        current: 入力中の条件。雰囲気・アーティスト・ジャンルが足りず組み立てられない場合は None。
        requested: 「プレイリストを生成」が押され、入力に不足がない場合に、生成する条件。
    """

    current: Request | None
    requested: Request | None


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
    st.session_state["pl_genre_mode"] = GenreMode.ONLY
    st.session_state["pl_genres"] = [genre]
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
        conditions = _conditions_panel(defaults, ctx, candidates, custom_moods, on_manage)

    # 円で選ぶ場合は、条件の欄の中にマップを描く。
    # アーティストで選ぶ場合は、ライブラリ全体のマップは選曲と関係が薄いため描かない
    if st.session_state.get(_METHOD_KEY) == CreationMethod.MOOD:
        with st.expander("雰囲気マップ"):
            mood_map_panel.render(candidates, custom_moods, selected=st.session_state.get(_MOOD_KEY))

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
            draft_editor(ctx, candidates, result, _unapplied_changes(ctx, result, conditions.current))

        with save_tab:
            save_section(ctx, result, on_manage)


def _conditions_panel(
    defaults: PlaylistDefaults,
    ctx: PageContext,
    candidates: list[Candidate],
    custom_moods: list[CustomMood],
    on_manage: Callable[[int | None], None] | None,
) -> _Conditions:
    if _SEED_KEY not in st.session_state:
        st.session_state[_SEED_KEY] = int(datetime.now().timestamp()) % _MAX_SEED

    for key, value in {
        _METHOD_KEY: CreationMethod.MOOD,
        _ARTIST_MOOD_KEY: Mood.OMAKASE,
        "pl_duration": defaults.default_duration_min,
        "pl_count": 15,
        # 半径は画面の表示（0〜10）に合わせた値で持つ
        "pl_radius": defaults.default_circle_radius * DISPLAY_SCALE,
        "pl_children": ChildrenMode.EXCLUDE,
        "pl_min_track_sec": 0,
        "pl_novelty": 0.3,
        "pl_randomness": 0.3,
        "pl_artist": True,
        "pl_duplicates": True,
        "pl_smooth": True,
    }.items():
        st.session_state.setdefault(key, value)

    with st.container():
        method = st.radio(
            "作成方法",
            list(CreationMethod),
            format_func=CREATION_METHOD_LABELS.__getitem__,
            horizontal=True,
            key=_METHOD_KEY,
            persist_state="session",
        )
        if method == CreationMethod.CIRCLE:
            return _circle_conditions(defaults, ctx, candidates, custom_moods, on_manage)

        if method == CreationMethod.ARTIST:
            return _artist_conditions(defaults, ctx, candidates)

        return _mood_conditions(defaults, ctx)


def _mood_conditions(defaults: PlaylistDefaults, ctx: PageContext) -> _Conditions:
    mood = st.selectbox(
        "雰囲気",
        PLAYLIST_MOODS,
        format_func=MOOD_LABELS.__getitem__,
        key=_MOOD_KEY,
        persist_state="session",
        filter_mode=None,
    )
    length = st.radio(
        "長さの指定", [_CAP_DURATION, _CAP_COUNT], horizontal=True, key="pl_length", persist_state="session"
    )
    duration, count = _length_inputs(defaults, mode=length)
    by_count = length == _CAP_COUNT
    options = _detail_options(defaults, ctx, ranking="適合度順", preference_note=None)
    if mood is None or not _genres_selected(options):
        return _submit(ctx, None, options, missing=None if mood is not None else "雰囲気を選んでください。")

    current = PlaylistRequest(
        mood=mood,
        duration_min=None if by_count else duration,
        track_count=count if by_count else None,
        genre_mode=options.genre_mode,
        genres=options.genres,
        children_mode=options.children_mode,
        min_track_sec=options.min_track_sec,
        novelty=options.novelty,
        randomness=options.randomness,
        avoid_same_artist=options.avoid_same_artist,
        avoid_duplicates=options.avoid_duplicates,
        smooth_order=options.smooth_order,
        seed=options.seed,
    )
    return _submit(ctx, current, options, missing=None)


def _circle_conditions(
    defaults: PlaylistDefaults,
    ctx: PageContext,
    candidates: list[Candidate],
    custom_moods: list[CustomMood],
    on_manage: Callable[[int | None], None] | None,
) -> _Conditions:
    centers = _center_options(custom_moods)
    # 削除した自由記述の雰囲気が選択されたまま残らないようにする
    if st.session_state.get(_CENTER_KEY) not in centers:
        st.session_state.pop(_CENTER_KEY, None)

    selected = st.selectbox(
        "円の中心（雰囲気）",
        list(centers),
        format_func=lambda key: center_label(centers[key]),
        key=_CENTER_KEY,
        persist_state="session",
        filter_mode=None,
    )
    center = None if selected is None else centers[selected]
    with st.container(horizontal=True, vertical_alignment="center"):
        st.caption(
            "説明文から雰囲気を作る（Jev を使用）・作った雰囲気を削除するには、"
            "プレイリスト管理画面の「雰囲気」タブを開きます。"
        )
        manage_button(on_manage, key="pl-manage-moods")

    shown_radius = st.slider(
        "円の大きさ（半径）",
        defaults.min_circle_radius * DISPLAY_SCALE,
        defaults.max_circle_radius * DISPLAY_SCALE,
        step=0.5,
        format="%.1f",
        key="pl_radius",
        persist_state="session",
        help=f"マップの縦横はそれぞれ 0〜{DISPLAY_SCALE} です。円の中の曲を、明るさとエネルギー感の位置で選びます。",
    )
    # 表示の倍率で割ったときの誤差で、範囲の検証に失敗しないよう丸める
    radius = round(shown_radius / DISPLAY_SCALE, 4)
    # 上限などの入力を読んでから、選ばれる曲を描く
    map_area = st.container()
    cap = st.radio(
        "上限", [_CAP_NONE, _CAP_DURATION, _CAP_COUNT], horizontal=True, key="pl_cap", persist_state="session"
    )
    duration, count = _length_inputs(defaults, mode=cap)
    st.caption("上限を付けると、円の中の曲から中心に近い順に、上限を超えない範囲で選びます。")
    options = _detail_options(
        defaults,
        ctx,
        ranking="中心に近い順",
        preference_note=None if cap != _CAP_NONE else "上限を付けたときだけ使います。",
    )
    request = None
    if center is not None and _genres_selected(options):
        request = CircleRequest(
            mood=center,
            radius=radius,
            duration_min=duration if cap == _CAP_DURATION else None,
            track_count=count if cap == _CAP_COUNT else None,
            genre_mode=options.genre_mode,
            genres=options.genres,
            children_mode=options.children_mode,
            min_track_sec=options.min_track_sec,
            novelty=options.novelty,
            randomness=options.randomness,
            avoid_same_artist=options.avoid_same_artist,
            avoid_duplicates=options.avoid_duplicates,
            smooth_order=options.smooth_order,
            seed=options.seed,
        )

    with map_area:
        if request is None:
            mood_map_panel.render(candidates, custom_moods, selected=center)
        else:
            # 入力のたびに再実行されるため、曲順の調整は行わず、選ばれる曲だけを求める
            chosen = select_circle_tracks(candidates, request, defaults)
            st.markdown(f"**選ばれる曲: {len(chosen)} 曲・合計 {format_duration(total_duration(chosen))}**")
            mood_map_panel.render(candidates, custom_moods, (request, chosen), selected=center)

    return _submit(ctx, request, options, missing="円の中心にする雰囲気を選んでください。" if center is None else None)


def _artist_conditions(defaults: PlaylistDefaults, ctx: PageContext, candidates: list[Candidate]) -> _Conditions:
    artists = {summary.name: summary.track_count for summary in list_artists(candidates)}
    # ライブラリの変更で消えたアーティストが選択されたまま残ると、選択欄がエラーになるため外す
    selected_before = st.session_state.get(_ARTISTS_KEY, [])
    if any(name not in artists for name in selected_before):
        st.session_state[_ARTISTS_KEY] = [name for name in selected_before if name in artists]

    if not artists:
        st.info("アーティスト名のタグが付いた曲がありません。")

    selected = st.multiselect(
        "アーティスト（複数選べます）",
        list(artists),
        format_func=lambda name: f"{name}（{artists[name]} 曲）",
        placeholder="アーティスト名で検索",
        key=_ARTISTS_KEY,
        persist_state="session",
    )
    st.caption(
        "タグのアーティスト名が一致する曲を選びます（「feat.」などを含む表記は別のアーティストとして扱います）。"
    )
    mood = st.selectbox(
        "雰囲気（おまかせなら雰囲気で絞り込みません）",
        PLAYLIST_MOODS,
        format_func=MOOD_LABELS.__getitem__,
        key=_ARTIST_MOOD_KEY,
        persist_state="session",
        filter_mode=None,
    )
    length = st.radio(
        "長さの指定", [_CAP_DURATION, _CAP_COUNT], horizontal=True, key="pl_length", persist_state="session"
    )
    duration, count = _length_inputs(defaults, mode=length)
    by_count = length == _CAP_COUNT
    options = _detail_options(defaults, ctx, ranking="適合度順", preference_note=None)
    if not selected or not _genres_selected(options):
        return _submit(ctx, None, options, missing=None if selected else "アーティストを 1 つ以上選んでください。")

    current = ArtistRequest(
        artists=tuple(selected),
        mood=mood or Mood.OMAKASE,
        duration_min=None if by_count else duration,
        track_count=count if by_count else None,
        genre_mode=options.genre_mode,
        genres=options.genres,
        children_mode=options.children_mode,
        min_track_sec=options.min_track_sec,
        novelty=options.novelty,
        randomness=options.randomness,
        avoid_same_artist=options.avoid_same_artist,
        avoid_duplicates=options.avoid_duplicates,
        smooth_order=options.smooth_order,
        seed=options.seed,
    )
    return _submit(ctx, current, options, missing=None)


def _center_options(custom_moods: list[CustomMood]) -> dict[str, Mood | CustomMood]:
    """円の中心の選択肢。セッションに保存する値は文字列にし、ページ移動や削除の後も比較できるようにする。"""
    options: dict[str, Mood | CustomMood] = {mood.value: mood for mood in Mood if mood in MOOD_POSITIONS}
    for mood in custom_moods:
        options[f"{_CUSTOM_CENTER_PREFIX}{mood.id}"] = mood

    return options


def _length_inputs(defaults: PlaylistDefaults, *, mode: str | None) -> tuple[int, int]:
    """選んだ長さの入力欄だけを有効にし、切り替える前の値も保持する。"""
    with st.container(horizontal=True):
        duration = st.slider(
            "再生時間（分）",
            defaults.min_duration_min,
            defaults.max_duration_min,
            step=5,
            key="pl_duration",
            persist_state="session",
            disabled=mode != _CAP_DURATION,
        )
        count = st.number_input(
            "曲数",
            min_value=1,
            max_value=defaults.max_track_count,
            key="pl_count",
            persist_state="session",
            width=140,
            disabled=mode != _CAP_COUNT,
        )

    if mode == _CAP_NONE:
        st.caption("上限なしでは、再生時間・曲数の値は使いません。")
    elif mode == _CAP_COUNT:
        st.caption("曲数で選曲します。再生時間の値は使いません。")
    else:
        st.caption("再生時間で選曲します。曲数の値は使いません。")

    return int(duration), int(count)


def _detail_options(
    defaults: PlaylistDefaults, ctx: PageContext, *, ranking: str, preference_note: str | None
) -> _Options:
    """詳細設定の欄。

    Args:
        defaults: 生成の既定値と制約。
        ctx: 画面の共通情報。
        ranking: ランダム性が 0 のときの選曲の順（例: 適合度順）。ランダム性の説明に使う。
        preference_note: 意外性・ランダム性を使わない場合に、入力欄を無効にして表示する説明。使う場合は None。
    """
    with st.expander("詳細設定", key="playlist-options"):
        with st.popover("選曲設定のヒント", icon=":material/info:"):
            st.markdown(
                "**意外性**は、これまでプレイリストに使っていない曲を選びやすくする設定です。\n\n"
                "**ランダム性**を上げると、適合度が高い曲以外も選ばれやすくなります。\n\n"
                "**seed** は抽選の番号です。同じ曲・分類結果・利用履歴・条件なら、同じ番号で選曲を再現できます。\n\n"
                "条件を変えただけでは編集中の曲は変わりません。「プレイリストを生成」で反映します。"
            )

        st.caption(f"選曲に使う分類結果: {CLASSIFICATION_SOURCE_LABELS[ctx.classification_source]}（設定画面で変更）")
        genre_mode = st.radio(
            "ジャンル",
            list(GenreMode),
            format_func=lambda m: GENRE_MODE_LABELS[m],
            horizontal=True,
            key="pl_genre_mode",
            persist_state="session",
        )
        genres = st.multiselect(
            "ジャンルを選ぶ（全ジャンル以外の場合）",
            list(Genre),
            format_func=genre_label,
            placeholder="ジャンルを選択",
            key="pl_genres",
            persist_state="session",
            # 一覧から選ぶだけなので文字入力を受け付けず、スマートフォンでキーボードを出さない
            filter_mode=None,
            disabled=genre_mode == GenreMode.ALL,
        )
        children_mode = st.radio(
            "子供向けの曲",
            list(ChildrenMode),
            format_func=CHILDREN_MODE_LABELS.__getitem__,
            horizontal=True,
            key="pl_children",
            persist_state="session",
            help=(
                "音楽ライブラリ画面で、Jev がアルバムごとに判定した結果を使います。"
                "未判定の曲は子供向けではないものとして扱います。"
            ),
        )
        min_track_sec = st.number_input(
            "短い曲を除外（この秒数より短い曲を選ばない。0 なら除外しない）",
            min_value=0,
            max_value=defaults.max_min_track_sec,
            step=10,
            key="pl_min_track_sec",
            persist_state="session",
            help="ジングルや効果音などの短い曲を外すときに使います。再生時間が不明な曲も除外します。",
        )
        # 使わない場合も入力欄は隠さずに無効にし、入力済みの値と、それを使わないことが分かるようにする
        disabled = preference_note is not None
        novelty = st.slider(
            "選曲の意外性（左: 定番中心 / 右: 新しい発見）",
            0.0,
            1.0,
            step=0.1,
            key="pl_novelty",
            persist_state="session",
            disabled=disabled,
        )
        randomness = st.slider(
            f"ランダム性（左: {ranking} / 右: ランダム）",
            0.0,
            1.0,
            step=0.1,
            key="pl_randomness",
            persist_state="session",
            disabled=disabled,
        )
        if preference_note is not None:
            st.caption(f"選曲の意外性・ランダム性は、{preference_note}")

        avoid_same_artist = st.checkbox("同じアーティストの連続を避ける", key="pl_artist", persist_state="session")
        avoid_duplicates = st.checkbox("同じ曲の重複を避ける", key="pl_duplicates", persist_state="session")
        smooth_order = st.checkbox("曲順を自然につなぐ", key="pl_smooth", persist_state="session")
        seed = st.number_input(
            "seed（同じ値なら同じ結果を再現します）",
            min_value=0,
            max_value=_MAX_SEED,
            key=_SEED_KEY,
            persist_state="session",
        )

    return _Options(
        genre_mode=genre_mode or GenreMode.ALL,
        genres=tuple(genres),
        children_mode=children_mode or ChildrenMode.EXCLUDE,
        min_track_sec=int(min_track_sec),
        novelty=novelty,
        randomness=randomness,
        avoid_same_artist=avoid_same_artist,
        avoid_duplicates=avoid_duplicates,
        smooth_order=smooth_order,
        seed=int(seed),
    )


def _submit(ctx: PageContext, current: Request | None, options: _Options, *, missing: str | None) -> _Conditions:
    """生成ボタンを表示し、押された場合は入力の不足を確かめる。

    Args:
        ctx: 画面の共通情報。
        current: 入力中の条件。入力が足りず組み立てられない場合は None。
        options: 詳細設定の値。
        missing: 雰囲気・アーティストなど必須の入力が足りない場合に表示するエラー。足りていれば None。
    """
    _replace_notice(ctx, current)
    if not st.button("プレイリストを生成", type="primary", width="stretch"):
        return _Conditions(current, None)

    if missing is not None:
        st.error(missing)
        return _Conditions(current, None)

    if not _genres_selected(options):
        st.error("ジャンルを 1 つ以上選んでください。")
        return _Conditions(current, None)

    return _Conditions(current, current)


def _genres_selected(options: _Options) -> bool:
    """ジャンルで絞り込む場合に、ジャンルを 1 つ以上選んでいるかどうか。"""
    return options.genre_mode == GenreMode.ALL or bool(options.genres)


def _replace_notice(ctx: PageContext, current: Request | None) -> None:
    """生成ボタンの上に、生成すると編集中の曲一覧を置き換えることと、未反映の条件があることを示す。"""
    result = current_result()
    if result is None:
        return

    replaced = "生成すると編集中の曲一覧を置き換えます。保存済みのプレイリストは残ります。"
    changes = _unapplied_changes(ctx, result, current)
    if changes is None:
        st.caption(replaced)
    else:
        st.info(f"{unapplied_message(changes)}{replaced}", icon=":material/sync_problem:")


def _unapplied_changes(ctx: PageContext, result: Result, current: Request | None) -> list[str] | None:
    """入力中の条件のうち、編集中の曲一覧に反映されていない項目。違いがなければ None。"""
    return unapplied_changes(result.request, generation_source(ctx), current, ctx.classification_source)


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
