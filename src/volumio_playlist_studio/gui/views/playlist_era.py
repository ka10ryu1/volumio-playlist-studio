"""プレイリスト作成画面の「1. 選曲の条件」のうち、年代（タグの年）の欄（issue #65）。

作成方法によらず共通の条件として、「指定しない／多めにする／この年代だけ」を選び、指定する場合だけ年代の選択
（件数付きで複数選べる）か、「年を細かく指定」に切り替えて開始年・終了年を入力する。年代と年の範囲は入力方法の
切り替えで、どちらか一方だけを条件にする。切り替えたときの値の引き継ぎは `_switch_era_input` を参照。

年代ごとの曲数は、ほかの入力中の条件に合う候補の数にするため、呼び出し側（`playlist_inputs.py`）が詳細設定を
読んだ後に、先に確保した場所へ描く。入力欄には `persist_state="session"` を付け、「指定しない」にしている間や
ほかの画面を開いている間も値を保持する。
"""

from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime

import streamlit as st
from streamlit.delta_generator import DeltaGenerator

from volumio_playlist_studio.config import PlaylistDefaults
from volumio_playlist_studio.eras import ERA_MODE_LABELS, EraCondition, EraMode, decade_counts, decade_of, era_label
from volumio_playlist_studio.playlist import Candidate

_ERA_MODE_KEY = "pl_era_mode"
_ERA_DECADES_KEY = "pl_era_decades"
_ERA_BY_RANGE_KEY = "pl_era_by_range"
_ERA_FROM_KEY = "pl_era_from"
_ERA_TO_KEY = "pl_era_to"
# 「指定しない」の値（指定する場合は EraMode の値）
_ERA_ANY = "any"


@dataclass(frozen=True)
class EraInput:
    """年代の欄の入力。

    Attributes:
        condition: 生成に使う年代の条件。指定しない場合や、入力が足りない・使えない場合は None。
        missing: 年代を指定したが入力が足りない場合に表示するエラー。足りていれば None。
    """

    condition: EraCondition | None
    missing: str | None


def era_input(
    area: DeltaGenerator,
    defaults: PlaylistDefaults,
    library: list[Candidate],
    eligible: Callable[[], list[Candidate]] | None,
    *,
    prefer_note: str | None,
) -> EraInput:
    """年代（タグの年）の欄を、確保した場所に描く。

    年代ごとの曲数は、年代の条件を除いたほかの入力中の条件に合う候補の数にする。年代の選択肢は、条件によって
    増減しないよう、ライブラリにある年代とする（ほかの条件に合う曲がない年代は 0 曲と表示する）。
    年代と年の範囲（「年を細かく指定」）は入力方法の切り替えとし、どちらか一方だけを条件にする。

    Args:
        area: 年代の欄を描く場所。
        defaults: 生成の制約。
        library: ライブラリ全体の選曲の候補。年代の選択肢と、年の範囲の初期値に使う。
        eligible: 年代の条件を除いた条件に合う候補を求める処理。入力のたびに全候補を判定しないよう、
            年代を指定したときだけ呼ぶ。ほかの入力が足りず求められない場合は None（ライブラリ全体の曲数を表示する）。
        prefer_note: 「多めにする」を使えない場合に表示する説明。使える場合は None。
    """
    st.session_state.setdefault(_ERA_MODE_KEY, _ERA_ANY)
    st.session_state.setdefault(_ERA_BY_RANGE_KEY, False)
    with area:
        # 3 つの選択肢を横に並べると、スマートフォンの幅では 2 行に折り返し、生成ボタンが最初の表示範囲から外れる。
        # 雰囲気と同じく 1 行の選択欄にし、一覧から選ぶだけなので文字入力は受け付けない
        mode = st.selectbox(
            "年代（タグの年）",
            [_ERA_ANY, *EraMode],
            format_func=lambda m: "指定しない" if m == _ERA_ANY else ERA_MODE_LABELS[EraMode(m)],
            key=_ERA_MODE_KEY,
            persist_state="session",
            filter_mode=None,
            help=(
                "音楽ファイルのタグの年で年代を決めます。"
                "初出年と再発年は区別できず、CD の発売日と一致するとは限りません。"
                "年が不明な曲は、「多めにする」ではほかの曲と同じく候補に残し、「この年代だけ」では選びません。"
            ),
        )
        if mode is None or mode == _ERA_ANY:
            return EraInput(None, None)

        return _era_detail(EraMode(mode), defaults, library, eligible, prefer_note=prefer_note)


def _era_detail(
    mode: EraMode,
    defaults: PlaylistDefaults,
    library: list[Candidate],
    eligible: Callable[[], list[Candidate]] | None,
    *,
    prefer_note: str | None,
) -> EraInput:
    """年代を指定する場合の、年代または年の範囲の入力欄と、指定中の条件の表示。"""
    counted = library if eligible is None else eligible()
    counts = decade_counts((c.track for c in counted), (c.track for c in library), defaults)
    decades = list(counts.by_decade)
    # ライブラリの変更で消えた年代が選択されたまま残ると、選択欄がエラーになるため外す
    selected_before = st.session_state.get(_ERA_DECADES_KEY) or []
    if any(d not in decades for d in selected_before):
        st.session_state[_ERA_DECADES_KEY] = [d for d in selected_before if d in decades]

    years = [y for c in library if (y := c.track.year) is not None and decade_of(y) in decades]
    st.session_state.setdefault(_ERA_FROM_KEY, min(years, default=datetime.now().year))
    st.session_state.setdefault(_ERA_TO_KEY, max(years, default=datetime.now().year))
    by_range = st.toggle(
        "年を細かく指定",
        key=_ERA_BY_RANGE_KEY,
        persist_state="session",
        on_change=_switch_era_input,
        args=(decades,),
        help="開始年・終了年で指定します。オフに戻すと年代の選択で指定します（どちらか一方だけを使います）。",
    )
    if by_range:
        condition, missing = _year_range_input(mode, defaults, counted)
    else:
        condition, missing = _decades_input(mode, counts.by_decade)

    scope = "" if eligible is not None else "（ほかの条件が足りないため、ライブラリ全体の曲数）"
    st.caption(
        f"年が不明な曲: {counts.unknown} 曲{scope}。「多めにする」ではほかの曲と同じく候補に残し、"
        "「この年代だけ」では選びません。"
    )
    if mode == EraMode.PREFER and prefer_note is not None:
        st.info(prefer_note, icon=":material/info:")
        return EraInput(None, None)

    if condition is not None:
        note = (
            f"（曲数・再生時間の約 {defaults.era_prefer_percent}% をこの年代から選びます）"
            if mode == EraMode.PREFER
            else ""
        )
        st.caption(f"指定中: {era_label(condition)}{note}")

    return EraInput(condition, missing)


def _decades_input(mode: EraMode, counts: dict[int, int]) -> tuple[EraCondition | None, str | None]:
    """年代を選ぶ欄。（年代の条件, 入力が足りない場合のエラー）を返す。"""
    if not counts:
        st.info("年のタグがある曲がありません。「年を細かく指定」で年を入力することはできます。")

    chosen = st.pills(
        "年代（複数選べます。括弧内は条件に合う曲数）",
        list(counts),
        selection_mode="multi",
        format_func=lambda d: f"{d} 年代（{counts[d]} 曲）",
        key=_ERA_DECADES_KEY,
        persist_state="session",
    )
    if not chosen:
        return None, "年代を 1 つ以上選んでください。"

    return EraCondition(mode, decades=tuple(sorted(chosen))), None


def _year_range_input(
    mode: EraMode, defaults: PlaylistDefaults, counted: list[Candidate]
) -> tuple[EraCondition | None, str | None]:
    """開始年・終了年の欄。（年代の条件, 入力が足りない場合のエラー）を返す。"""
    with st.container(horizontal=True):
        year_from = st.number_input(
            "開始年",
            min_value=defaults.min_era_year,
            max_value=defaults.max_era_year,
            key=_ERA_FROM_KEY,
            persist_state="session",
            width=140,
        )
        year_to = st.number_input(
            "終了年",
            min_value=defaults.min_era_year,
            max_value=defaults.max_era_year,
            key=_ERA_TO_KEY,
            persist_state="session",
            width=140,
        )

    if year_from > year_to:
        return None, "開始年は終了年と同じか、それより前の年にしてください。"

    condition = EraCondition(mode, year_from=int(year_from), year_to=int(year_to))
    matched = sum(1 for c in counted if condition.matches(c.track.year))
    st.caption(f"この範囲の曲: {matched} 曲")
    return condition, None


def _switch_era_input(decades: list[int]) -> None:
    """年代と年の範囲を切り替えたときに、切り替え前の入力を引き継ぐ。

    年の範囲に切り替えるときは、年代を選んでいれば、その最初の年から最後の年までを範囲にする。
    年代に切り替えるときは、年代を 1 つも選んでいなければ、範囲と重なる年代を選ぶ（選んでいれば、その選択を残す）。
    """
    selected = st.session_state.get(_ERA_DECADES_KEY) or []
    if st.session_state.get(_ERA_BY_RANGE_KEY):
        if selected:
            st.session_state[_ERA_FROM_KEY] = min(selected)
            st.session_state[_ERA_TO_KEY] = max(selected) + 9

        return

    if not selected:
        # 開始年・終了年は、切り替えの欄を描く前に初期値を入れている
        start, end = st.session_state[_ERA_FROM_KEY], st.session_state[_ERA_TO_KEY]
        st.session_state[_ERA_DECADES_KEY] = [d for d in decades if start <= d + 9 and d <= end]
