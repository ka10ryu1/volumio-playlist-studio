"""プレイリスト作成画面の「1. 選曲の条件」の入力欄。

作成方法（雰囲気と長さ、マップの円、アーティスト）ごとの条件の欄と、共通の長さ・年代・詳細設定の入力欄を表示し、
入力から生成条件（`playlist_conditions.Request`）を組み立てる。生成と、条件が足りない場合の警告・条件を緩和した
再生成は `playlist_page.py` で行う。

入力欄には `persist_state="session"` を付け、表示しない間（ほかの作成方法を選んでいる間や、ほかの画面を開いている間）も
Streamlit に値を保持させる。曲の編集やページ移動で、未生成の条件も失わないようにするため。

年代の欄（issue #65）には、年代ごとに、ほかの入力中の条件（雰囲気・円・アーティスト・ジャンルなど）に合う候補の
曲数を添える。そのため、年代の欄の場所だけを先に確保し、詳細設定を読んでから描く。
"""

from collections.abc import Callable
from dataclasses import dataclass, replace
from datetime import datetime
from functools import partial

import streamlit as st

from volumio_playlist_studio.albums import album_track_limit
from volumio_playlist_studio.artist_playlist import ArtistRequest, eligible_artist_candidates, list_artists
from volumio_playlist_studio.config import PlaylistDefaults
from volumio_playlist_studio.gui.context import PageContext
from volumio_playlist_studio.gui.views import mood_map_panel
from volumio_playlist_studio.gui.views.playlist_conditions import (
    Request,
    center_label,
    unapplied_changes,
    unapplied_message,
)
from volumio_playlist_studio.gui.views.playlist_era import EraInput, era_input
from volumio_playlist_studio.gui.views.playlist_save import manage_button
from volumio_playlist_studio.gui.views.playlist_state import current_result, generation_source
from volumio_playlist_studio.gui.widgets import format_duration, genre_label
from volumio_playlist_studio.models import (
    CLASSIFICATION_SOURCE_LABELS,
    MOOD_LABELS,
    CustomMood,
    Genre,
    Mood,
)
from volumio_playlist_studio.mood_map import (
    DISPLAY_SCALE,
    MOOD_POSITIONS,
    CircleRequest,
    album_limited_message,
    circle_candidates,
    era_limited_message,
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
    total_duration,
)
from volumio_playlist_studio.playlist_selection import eligible_candidates

_METHOD_KEY = "pl_method"
_MOOD_KEY = "pl_mood"
_CENTER_KEY = "pl_center"
_ARTISTS_KEY = "pl_artist_names"
_ARTIST_MOOD_KEY = "pl_artist_mood"
_GENRE_MODE_KEY = "pl_genre_mode"
_GENRES_KEY = "pl_genres"
_SEED_KEY = "pl_seed"
_ALBUM_LIMIT_ON_KEY = "pl_album_limit_on"
_ALBUM_LIMIT_KEY = "pl_album_limit"
# 円の中心の選択肢のうち、自由記述の雰囲気を表す値の接頭辞（既存の雰囲気は Mood の値そのもの）
_CUSTOM_CENTER_PREFIX = "custom:"
_MAX_SEED = 1_000_000
_CAP_NONE = "なし"
_CAP_DURATION = "再生時間"
_CAP_COUNT = "曲数"


@dataclass(frozen=True)
class _Options:
    """作成方法によらず共通の、詳細設定の値。"""

    genre_mode: GenreMode
    genres: tuple[Genre, ...]
    children_mode: ChildrenMode
    min_track_sec: int
    album_limit: int | None
    novelty: float
    randomness: float
    avoid_same_artist: bool
    avoid_duplicates: bool
    smooth_order: bool
    seed: int


@dataclass(frozen=True)
class Conditions:
    """条件の欄の入力のうち、作成画面の生成と曲の編集に渡すもの。

    Attributes:
        requested: 「プレイリストを生成」が押され、入力に不足がない場合に、生成する条件。それ以外は None。
        unapplied: 入力中の条件のうち、編集中の曲一覧に反映されていない項目
            （`playlist_conditions.unapplied_changes` の戻り値）。まだ生成していない場合や、違いがなければ None。
    """

    requested: Request | None
    unapplied: list[str] | None


def conditions_panel(
    defaults: PlaylistDefaults,
    ctx: PageContext,
    candidates: list[Candidate],
    custom_moods: list[CustomMood],
    on_manage: Callable[[int | None], None] | None,
) -> Conditions:
    """作成方法を選ぶ欄と、選んだ作成方法の条件の欄、生成ボタンを表示する。

    Args:
        defaults: 生成の既定値と制約。
        ctx: 画面の共通情報。
        candidates: 選曲の候補。アーティストの選択肢と、円で選ぶ場合のマップに使う。
        custom_moods: 自由記述の雰囲気。円の中心の選択肢とマップに使う。
        on_manage: プレイリスト管理画面へ移動する処理。1 画面だけを表示するテストでは None。
    """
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
        _ALBUM_LIMIT_ON_KEY: False,
        _ALBUM_LIMIT_KEY: defaults.default_album_limit,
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

        return _mood_conditions(defaults, ctx, candidates)


def mood_map(candidates: list[Candidate], custom_moods: list[CustomMood]) -> None:
    """雰囲気と長さで選ぶ場合に、条件の欄の下に折りたたんだ雰囲気マップを表示する。

    円で選ぶ場合は、条件の欄の中にマップを描く。アーティストで選ぶ場合は、ライブラリ全体のマップは
    選曲と関係が薄いため描かない。
    """
    if st.session_state.get(_METHOD_KEY) == CreationMethod.MOOD:
        with st.expander("雰囲気マップ"):
            mood_map_panel.render(candidates, custom_moods, selected=st.session_state.get(_MOOD_KEY))


def apply_genre_condition(genre: Genre) -> None:
    """ジャンル条件を「指定ジャンルのみ」の指定したジャンルに変更する。ほかの条件は変更しない。

    入力欄を描画した後はその値を変更できないため、本文を描画する前のコールバックから呼ぶ。
    """
    st.session_state[_GENRE_MODE_KEY] = GenreMode.ONLY
    st.session_state[_GENRES_KEY] = [genre]


def _mood_conditions(defaults: PlaylistDefaults, ctx: PageContext, candidates: list[Candidate]) -> Conditions:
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
    era_area = st.container()
    options = _detail_options(defaults, ctx, ranking="適合度順", preference_note=None)
    if mood is None or not _genres_selected(options):
        era_input(era_area, defaults, candidates, None, prefer_note=None)
        return _submit(ctx, None, options, missing=None if mood is not None else "雰囲気を選んでください。")

    current = PlaylistRequest(
        mood=mood,
        duration_min=None if by_count else duration,
        track_count=count if by_count else None,
        genre_mode=options.genre_mode,
        genres=options.genres,
        children_mode=options.children_mode,
        min_track_sec=options.min_track_sec,
        album_limit=options.album_limit,
        novelty=options.novelty,
        randomness=options.randomness,
        avoid_same_artist=options.avoid_same_artist,
        avoid_duplicates=options.avoid_duplicates,
        smooth_order=options.smooth_order,
        seed=options.seed,
    )
    era = era_input(
        era_area, defaults, candidates, partial(eligible_candidates, candidates, current, defaults), prefer_note=None
    )
    return _submit(ctx, _with_era(current, era), options, missing=era.missing)


def _circle_conditions(
    defaults: PlaylistDefaults,
    ctx: PageContext,
    candidates: list[Candidate],
    custom_moods: list[CustomMood],
    on_manage: Callable[[int | None], None] | None,
) -> Conditions:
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
    # 同じアルバムの曲数の上限は下の詳細設定で入力するため、読んでから上限の欄の近くに説明を出す
    album_note = st.container()
    era_area = st.container()
    options = _detail_options(
        defaults,
        ctx,
        ranking="中心に近い順",
        preference_note=None if cap != _CAP_NONE else "上限を付けたときだけ使います。",
    )
    if options.album_limit is not None:
        # どの曲を残すかは選ぶ順による。上限を付けた場合は意外性・ランダム性を、ジャンルを混ぜる場合は
        # ジャンルの交互の順を加味するため、中心に近い順とは限らない
        uncapped = cap == _CAP_NONE
        nearest_first = uncapped and options.genre_mode != GenreMode.MIX
        album_note.info(
            "詳細設定で同じアルバムの曲数を制限しているため、"
            f"{'上限なしでも、' if uncapped else ''}円の中の曲のうち、アルバムごとの上限を超える分は選びません"
            f"{'（中心に近い曲から選びます）' if nearest_first else ''}。",
            icon=":material/album:",
        )

    request: CircleRequest | None = None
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
            album_limit=options.album_limit,
            novelty=options.novelty,
            randomness=options.randomness,
            avoid_same_artist=options.avoid_same_artist,
            avoid_duplicates=options.avoid_duplicates,
            smooth_order=options.smooth_order,
            seed=options.seed,
        )

    era = era_input(
        era_area,
        defaults,
        candidates,
        None if request is None else partial(circle_candidates, candidates, request, defaults),
        prefer_note=(
            "上限なしでは円の中の曲をすべて選ぶため、「多めにする」は使いません。"
            "上限（再生時間か曲数）を付けると使えます。"
            if cap == _CAP_NONE
            else None
        ),
    )
    request = _with_era(request, era)
    with map_area:
        if request is None:
            mood_map_panel.render(candidates, custom_moods, selected=center)
        else:
            # 入力のたびに再実行されるため、曲順の調整は行わず、選ばれる曲だけを求める
            selection = select_circle_tracks(candidates, request, defaults)
            chosen = selection.tracks
            st.markdown(f"**選ばれる曲: {len(chosen)} 曲・合計 {format_duration(total_duration(chosen))}**")
            if selection.album_limited:
                st.caption(album_limited_message(selection.album_limited))

            if selection.era_limited:
                st.caption(era_limited_message(selection.era_limited))

            mood_map_panel.render(candidates, custom_moods, (request, chosen), selected=center)

    return _submit(
        ctx, request, options, missing="円の中心にする雰囲気を選んでください。" if center is None else era.missing
    )


def _artist_conditions(defaults: PlaylistDefaults, ctx: PageContext, candidates: list[Candidate]) -> Conditions:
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
    era_area = st.container()
    options = _detail_options(defaults, ctx, ranking="適合度順", preference_note=None)
    if not selected or not _genres_selected(options):
        era_input(era_area, defaults, candidates, None, prefer_note=None)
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
        album_limit=options.album_limit,
        novelty=options.novelty,
        randomness=options.randomness,
        avoid_same_artist=options.avoid_same_artist,
        avoid_duplicates=options.avoid_duplicates,
        smooth_order=options.smooth_order,
        seed=options.seed,
    )
    era = era_input(
        era_area,
        defaults,
        candidates,
        partial(eligible_artist_candidates, candidates, current, defaults),
        prefer_note=None,
    )
    return _submit(ctx, _with_era(current, era), options, missing=era.missing)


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


def _with_era[R: PlaylistRequest | CircleRequest](request: R | None, era: EraInput) -> R | None:
    """入力中の条件に年代の条件を加える。年代の入力が足りない場合は None（条件を組み立てられない）。"""
    if request is None or era.missing is not None:
        return None

    return replace(request, era=era.condition)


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
            key=_GENRE_MODE_KEY,
            persist_state="session",
        )
        genres = st.multiselect(
            "ジャンルを選ぶ（全ジャンル以外の場合）",
            list(Genre),
            format_func=genre_label,
            placeholder="ジャンルを選択",
            key=_GENRES_KEY,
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
        album_limit = _album_limit_input(defaults)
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
        album_limit=album_limit,
        novelty=novelty,
        randomness=randomness,
        avoid_same_artist=avoid_same_artist,
        avoid_duplicates=avoid_duplicates,
        smooth_order=smooth_order,
        seed=int(seed),
    )


def _album_limit_input(defaults: PlaylistDefaults) -> int | None:
    """同じアルバムの曲数の上限の入力欄。制限する場合は CD 1 枚の場合の上限を、しない場合は None を返す。

    複数枚組にも 1 枚と同じ上限が使われると誤解しないよう、枚数ごとの上限を併せて表示する。
    """
    enabled = st.checkbox(
        "自動選曲で、同じアルバムの曲数を制限する",
        key=_ALBUM_LIMIT_ON_KEY,
        persist_state="session",
        help=(
            "いろいろなアルバムから選ぶための設定です。手動で追加する曲と、アルバム名のタグがない曲は制限しません。"
            "複数枚組（CD1・Disc 2 などのフォルダやディスク番号のタグ）は 1 つのアルバムとして、"
            "音楽ライブラリにあるディスクの枚数で上限を決めます。"
        ),
    )
    # 制限しない場合も入力欄は隠さずに無効にし、入力済みの値を残す（ほかの詳細設定と同じ扱い）
    per_disc = st.number_input(
        "CD 1 枚の場合の上限（曲）",
        min_value=defaults.min_album_limit,
        max_value=defaults.max_album_limit,
        key=_ALBUM_LIMIT_KEY,
        persist_state="session",
        width=180,
        disabled=not enabled,
    )
    if not enabled:
        return None

    limit = int(per_disc)
    st.caption(
        f"1 枚：{album_track_limit(limit, 1)} 曲／2 枚組：合計 {album_track_limit(limit, 2)} 曲／"
        f"3 枚組：合計 {album_track_limit(limit, 3)} 曲"
        "（2 枚目からは 1 枚につき上限の半分（切り捨て）を加えます）"
    )
    return limit


def _submit(ctx: PageContext, current: Request | None, options: _Options, *, missing: str | None) -> Conditions:
    """生成ボタンを表示し、押された場合は入力の不足を確かめる。

    Args:
        ctx: 画面の共通情報。
        current: 入力中の条件。入力が足りず組み立てられない場合は None。
        options: 詳細設定の値。
        missing: 雰囲気・アーティストなど必須の入力が足りない場合に表示するエラー。足りていれば None。
    """
    unapplied = _replace_notice(ctx, current)
    if not st.button("プレイリストを生成", type="primary", width="stretch"):
        return Conditions(None, unapplied)

    if missing is not None:
        st.error(missing)
        return Conditions(None, unapplied)

    if not _genres_selected(options):
        st.error("ジャンルを 1 つ以上選んでください。")
        return Conditions(None, unapplied)

    return Conditions(current, unapplied)


def _genres_selected(options: _Options) -> bool:
    """ジャンルで絞り込む場合に、ジャンルを 1 つ以上選んでいるかどうか。"""
    return options.genre_mode == GenreMode.ALL or bool(options.genres)


def _replace_notice(ctx: PageContext, current: Request | None) -> list[str] | None:
    """生成ボタンの上に、生成すると編集中の曲一覧を置き換えることと、未反映の条件があることを示す。

    Returns:
        入力中の条件のうち、編集中の曲一覧に反映されていない項目。まだ生成していない場合や、違いがなければ None。
    """
    result = current_result()
    if result is None:
        return None

    replaced = "生成すると編集中の曲一覧を置き換えます。保存済みのプレイリストは残ります。"
    changes = unapplied_changes(result.request, generation_source(ctx), current, ctx.classification_source)
    if changes is None:
        st.caption(replaced)
    else:
        st.info(f"{unapplied_message(changes)}{replaced}", icon=":material/sync_problem:")

    return changes
