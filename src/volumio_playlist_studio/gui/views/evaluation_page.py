"""精度評価画面。判定結果を人手で評価・修正し、分類エンジンごとの指標を比較する。"""

import logging
import sqlite3

import streamlit as st

from volumio_playlist_studio.classify.base import MOOD_COMPONENTS
from volumio_playlist_studio.classify.jev import ENGINE_NAME as JEV_ENGINE
from volumio_playlist_studio.classify.rules import ENGINE_NAME as RULES_ENGINE
from volumio_playlist_studio.config import RATING_MAX, RATING_MIN, EvaluationDefaults
from volumio_playlist_studio.evaluation import (
    EngineMetrics,
    compute_engine_metrics,
    exclusion_summary,
    export_csv,
    initial_verdict,
    playlist_feedback_metrics,
    select_evaluation_sample,
)
from volumio_playlist_studio.gui.audio_player import track_player
from volumio_playlist_studio.gui.context import PageContext
from volumio_playlist_studio.gui.widgets import (
    classification_details,
    genre_label,
    mood_label,
    page_title,
    track_label,
)
from volumio_playlist_studio.models import ATTRIBUTE_LABELS, Attribute, Genre, Mood, Track
from volumio_playlist_studio.playlist import CREATION_METHOD_LABELS, CreationMethod
from volumio_playlist_studio.storage import analysis as analysis_store
from volumio_playlist_studio.storage.analysis import StoredClassification
from volumio_playlist_studio.storage.database import transaction
from volumio_playlist_studio.storage.evaluations import (
    EvaluationLabel,
    Split,
    Verdict,
    add_to_evaluation_set,
    load_labels,
    save_label,
)
from volumio_playlist_studio.storage.exclusions import list_exclusions
from volumio_playlist_studio.storage.playlists import SavedPlaylist, list_playlists, set_feedback
from volumio_playlist_studio.storage.tracks import get_track, list_tracks

logger = logging.getLogger(__name__)

_ENGINE_LABELS = {RULES_ENGINE: "ルールベース（Baseline）", JEV_ENGINE: "Jev"}
_VERDICT_LABELS = {
    Verdict.CORRECT: "正しい",
    Verdict.INCORRECT: "誤り",
    Verdict.PENDING: "判定保留（人でも判断できない）",
}
_SPLIT_LABELS = {Split.TUNING: "調整用", Split.HOLDOUT: "検証用"}
# 分類結果に現れるムードだけを正解の候補にする
_MOODS = list(MOOD_COMPONENTS)
_TABS_KEY = "evaluation-tabs"
_METRICS_TAB = "集計・CSV"
_ONLY_PENDING_KEY = "eval_only_pending"
_TRACK_KEY = "eval_track"
# 保存・追加の結果は st.rerun() で描き直した後に読めるよう、次の表示まで持ち越して 1 回だけ表示する
_ADDED_NOTICE_KEY = "eval_added_notice"
_SAVED_NOTICE_KEY = "eval_saved_notice"
_FEEDBACK_NOTICE_KEY = "eval_feedback_notice"


def render(ctx: PageContext) -> None:
    """精度評価画面を表示する。"""
    page_title("精度評価")
    if ctx.library_root is None:
        st.info("音楽フォルダが未設定です。")
        return

    tracks = {t.id: t for t in list_tracks(ctx.conn, ctx.library_root)}
    labels = {k: v for k, v in load_labels(ctx.conn).items() if k in tracks}
    # 全件を評価した後の案内から「集計・CSV」へ切り替えられるよう、選択中のタブを状態として持つ
    labeling, metrics, feedback = st.tabs(["評価入力", _METRICS_TAB, "プレイリスト"], key=_TABS_KEY, on_change="rerun")
    with labeling:
        _sample_section(ctx, list(tracks.values()), labels)
        if labels:
            _labeling_section(ctx, tracks, labels)

    with metrics:
        if labels:
            _metrics_section(ctx, labels)
            _export_section(ctx, tracks, labels)
        else:
            st.info("「評価入力」で評価対象を追加すると、集計を確認できます。")

    with feedback:
        _playlist_feedback_section(ctx)


def _sample_section(ctx: PageContext, tracks: list[Track], labels: dict[int, EvaluationLabel]) -> None:
    defaults = EvaluationDefaults()
    _show_notice(_ADDED_NOTICE_KEY)
    if labels:
        evaluated = sum(1 for lb in labels.values() if lb.is_evaluated)
        st.write(f"評価対象: {len(labels)} 曲（評価済み {evaluated} 曲・未評価 {len(labels) - evaluated} 曲）")
    else:
        st.info("評価対象の曲がまだありません。「評価対象を追加する」で曲を追加してください。")

    with st.popover("評価の進め方", icon=":material/info:"):
        st.write(
            "曲を選び、判定が正しいかを入力して「評価を保存」を押してください。"
            "「未評価の曲だけ表示」がオンの場合、保存した曲は一覧から外れ、次の曲を表示します。"
        )
        st.write(
            "評価対象は「調整用」と「検証用」に半分ずつ分けます。ルールの調整には調整用を使い、"
            "改善の確認には検証用を使います。"
        )

    addable = sum(1 for t in tracks if t.id not in labels)
    with st.expander("評価対象を追加する", expanded=not labels):
        if not tracks:
            st.caption("音楽ライブラリに曲がないため、追加できません。")
        elif not addable:
            st.caption("音楽ライブラリの曲は、すべて評価対象に追加済みです。")
        else:
            st.caption(f"追加できる曲: {addable} 曲")

        size = st.slider(
            "追加する曲数",
            defaults.min_sample_size,
            defaults.max_sample_size,
            defaults.default_sample_size,
        )
        seed = st.number_input("seed", min_value=0, value=0, key="eval-seed")
        if st.button("無作為に選んで追加", disabled=not addable):
            _add_sample(ctx, select_evaluation_sample(tracks, set(labels), size, int(seed), defaults), size)


def _add_sample(ctx: PageContext, assignments: dict[int, Split], size: int) -> None:
    try:
        with transaction(ctx.conn):
            add_to_evaluation_set(ctx.conn, assignments)
    except sqlite3.Error:
        logger.exception("evaluation sample add failed: count=%d", len(assignments))
        st.error("評価対象を追加できませんでした。時間をおいて、もう一度お試しください。")
        return

    notice = f"{len(assignments)} 曲を評価対象に追加しました。"
    if len(assignments) < size:
        notice += f"追加できる曲が {len(assignments)} 曲だけだったため、指定した {size} 曲より少なくなっています。"

    st.session_state[_ADDED_NOTICE_KEY] = notice
    st.rerun()


def _labeling_section(ctx: PageContext, tracks: dict[int, Track], labels: dict[int, EvaluationLabel]) -> None:
    st.subheader("判定結果を評価する")
    engine = st.radio("評価する判定結果", list(_ENGINE_LABELS), format_func=_ENGINE_LABELS.__getitem__, horizontal=True)
    classifications = analysis_store.load_classifications(ctx.conn, engine)

    # 完了時の「評価済みの曲を見直す」から切り替えるため、既定値は value= ではなくセッション状態で与える
    st.session_state.setdefault(_ONLY_PENDING_KEY, True)
    only_pending = st.checkbox("未評価の曲だけ表示", key=_ONLY_PENDING_KEY)
    _show_notice(_SAVED_NOTICE_KEY)
    if all(lb.is_evaluated for lb in labels.values()):
        _completion_notice(len(labels), only_pending)
        if only_pending:
            return

    ids = [i for i in labels if not (only_pending and labels[i].is_evaluated)]
    track_id = st.selectbox(
        "曲",
        ids,
        format_func=lambda i: (
            f"{'✓ ' if labels[i].is_evaluated else ''}{track_label(tracks[i])}（{_SPLIT_LABELS[labels[i].split]}）"
        ),
        # 一覧から選ぶだけなので文字入力を受け付けず、スマートフォンでキーボードを出さない
        filter_mode=None,
        # 保存して表示名に ✓ が付いても選択中の曲を保つ。一覧から外れた場合（未評価の曲だけ表示）は先頭の曲に進む
        key=_TRACK_KEY,
    )
    if track_id is None:
        return

    st.caption("評価済み" if labels[track_id].is_evaluated else "未評価")
    stored = classifications.get(track_id)
    with st.container(border=True):
        st.markdown(f"**{track_label(tracks[track_id])}**")
        st.caption(
            f"アルバム: {tracks[track_id].album or '（不明）'}　ジャンルタグ: {tracks[track_id].genre or '（なし）'}"
        )
        if ctx.library_root is not None:
            track_player(ctx.library_root, tracks[track_id])

        with st.expander("判定の詳細・属性スコア"):
            classification_details(None if stored is None else stored.result)

    _label_form(ctx, tracks[track_id], labels, stored, only_pending)


def _completion_notice(total: int, only_pending: bool) -> None:
    """評価対象をすべて評価したことと、次に進める操作を表示する。"""
    st.success(f"評価対象の {total} 曲をすべて評価しました。")
    st.write("「集計・CSV」で指標を確認し、評価結果を CSV で保存できます。評価済みの曲を開き直すと、評価を直せます。")
    with st.container(horizontal=True):
        if only_pending:
            st.button("評価済みの曲を見直す", on_click=_show_evaluated_tracks)

        st.button(f"「{_METRICS_TAB}」を開く", type="primary", on_click=_open_metrics_tab)


def _show_evaluated_tracks() -> None:
    st.session_state[_ONLY_PENDING_KEY] = False


def _open_metrics_tab() -> None:
    st.session_state[_TABS_KEY] = _METRICS_TAB


def _show_notice(key: str) -> None:
    """前回の操作で持ち越した通知を表示し、再表示で繰り返さないよう消す。"""
    notice: str | None = st.session_state.pop(key, None)
    if notice is not None:
        st.success(notice)
        # 保存ボタンを押した位置のままスクロールして描き直すため、上の通知は画面外になりやすい。
        # スクロール位置によらず目に入るよう、同じ内容をトーストでも出す
        st.toast(notice, duration="long")


def _saved_notice(track: Track, labels: dict[int, EvaluationLabel], was_evaluated: bool, only_pending: bool) -> str:
    """評価を保存した後に表示する通知。件数は保存前の評価対象から、保存した曲を評価済みとして数える。"""
    remaining = sum(1 for i, lb in labels.items() if i != track.id and not lb.is_evaluated)
    if was_evaluated:
        # 評価済みの曲を直しても評価済みの件数は増えないことを、保存できたことと併せて示す
        notice = f"「{track_label(track)}」の評価を更新しました（評価済みの曲数は変わりません）。"
    else:
        notice = f"「{track_label(track)}」の評価を保存しました。"

    if not remaining:
        return notice

    notice += f"未評価は残り {remaining} 曲です。"
    if only_pending and not was_evaluated:
        notice += "「未評価の曲だけ表示」がオンのため、次の未評価の曲を表示しています。"

    return notice


def _label_form(
    ctx: PageContext,
    track: Track,
    labels: dict[int, EvaluationLabel],
    stored: StoredClassification | None,
    only_pending: bool,
) -> None:
    label = labels[track.id]
    predicted_genre = None if stored is None else stored.result.genre
    predicted_mood = None if stored is None else stored.result.mood
    # 評価済みの曲を開き直したときは、保存済みの評価を初期値にする
    genre_initial, genre_correction = initial_verdict(label.genre_verdict, label.genre_label, predicted_genre)
    mood_initial, mood_correction = initial_verdict(label.mood_verdict, label.mood_label, predicted_mood)
    moods: list[Mood] = list(_MOODS)
    genres = list(Genre)
    verdicts = list(Verdict)
    with st.form(f"label-{label.track_id}", enter_to_submit=False):
        st.markdown(f"判定ジャンル: **{genre_label(predicted_genre)}**")
        genre_verdict = st.radio(
            "ジャンルの判定は",
            verdicts,
            index=_index_or_none(verdicts, genre_initial),
            format_func=_VERDICT_LABELS.__getitem__,
            horizontal=True,
        )
        corrected_genre = st.selectbox(
            "誤りの場合、正しいジャンル",
            genres,
            index=_index_or_none(genres, genre_correction),
            format_func=genre_label,
            filter_mode=None,
        )
        st.markdown(f"判定ムード: **{mood_label(predicted_mood)}**")
        mood_verdict = st.radio(
            "ムードの判定は",
            verdicts,
            index=_index_or_none(verdicts, mood_initial),
            format_func=_VERDICT_LABELS.__getitem__,
            horizontal=True,
        )
        corrected_mood = st.selectbox(
            "誤りの場合、正しいムード",
            moods,
            index=_index_or_none(moods, mood_correction),
            format_func=mood_label,
            filter_mode=None,
        )

        # 属性の評価は任意で、項目が多く保存ボタンまでのスクロールが長くなるため、折りたたんでおく
        ratings: dict[Attribute, int] = {}
        with st.expander(f"属性の評価（任意。入力済み {len(label.ratings)} / {len(Attribute)}）"):
            st.caption("評価しない属性は「-」のままにします。")
            for attribute in Attribute:
                value = st.select_slider(
                    ATTRIBUTE_LABELS[attribute],
                    options=["-", *range(RATING_MIN, RATING_MAX + 1)],
                    value=label.ratings.get(attribute, "-"),
                )
                if isinstance(value, int):
                    ratings[attribute] = value

        note = st.text_input("メモ", value=label.note or "")
        submitted = st.form_submit_button("評価を保存", type="primary")

    if not submitted:
        return

    if genre_verdict is None or mood_verdict is None:
        st.error("ジャンルとムードの判定を選んでください。")
        return

    genre_value = _resolve_label(genre_verdict, predicted_genre, corrected_genre)
    mood_value = _resolve_label(mood_verdict, predicted_mood, corrected_mood)
    if genre_value is False or mood_value is False:
        st.error("「正しい」は判定結果がある場合だけ、「誤り」は正しい値を選んだ場合だけ保存できます。")
        return

    try:
        with transaction(ctx.conn):
            save_label(
                ctx.conn,
                EvaluationLabel(
                    track_id=label.track_id,
                    split=label.split,
                    classification_id=None if stored is None else stored.id,
                    classification_snapshot=None if stored is None else stored.result,
                    genre_verdict=genre_verdict,
                    genre_label=genre_value if isinstance(genre_value, Genre) else None,
                    mood_verdict=mood_verdict,
                    mood_label=mood_value if isinstance(mood_value, Mood) else None,
                    ratings=ratings,
                    note=note.strip() or None,
                ),
            )
    except sqlite3.Error:
        # 描き直さないため、入力と選択中の曲はそのまま残る
        logger.exception("evaluation label save failed: track_id=%d", label.track_id)
        st.error("評価を保存できませんでした。入力はそのまま残っています。時間をおいて、もう一度保存してください。")
        return

    st.session_state[_SAVED_NOTICE_KEY] = _saved_notice(track, labels, label.is_evaluated, only_pending)
    st.rerun()


def _index_or_none[T](options: list[T], value: T | None) -> int | None:
    return None if value is None else options.index(value)


def _resolve_label[T: (Genre, Mood)](verdict: Verdict, predicted: T | None, corrected: T | None) -> T | bool | None:
    """人手評価から正解の値を決める。入力が矛盾する場合は False を返す。"""
    if verdict == Verdict.CORRECT:
        return predicted if predicted is not None else False

    if verdict == Verdict.INCORRECT:
        return corrected if corrected is not None and corrected != predicted else False

    return None


def _metrics_section(ctx: PageContext, labels: dict[int, EvaluationLabel]) -> None:
    st.subheader("指標")
    split_choice = st.radio(
        "対象",
        [Split.HOLDOUT, Split.TUNING, None],
        format_func=lambda s: "全件" if s is None else _SPLIT_LABELS[s],
        horizontal=True,
    )
    metrics = [
        compute_engine_metrics(
            _ENGINE_LABELS[engine],
            labels,
            {k: v.result for k, v in analysis_store.load_classifications(ctx.conn, engine).items()},
            split_choice,
        )
        for engine in _ENGINE_LABELS
    ]
    st.dataframe([_metrics_row(m) for m in metrics], hide_index=True, width="stretch")
    st.caption(
        "一致率は分類エンジンが判定した曲のうち正解した割合、保留率は正解がある曲のうち判定保留にした割合です。"
        "誤差は人手の 5 段階評価を 0〜1 に換算したときの平均絶対誤差です。確信度は正解率ではありません。"
    )
    for m in metrics:
        confusions = m.genre.confusions + m.mood.confusions
        if confusions:
            st.markdown(f"**{m.engine} の誤判定の傾向**")
            st.dataframe(
                [{"正解": t, "判定": p, "件数": n} for t, p, n in confusions], hide_index=True, width="stretch"
            )


def _ratio(value: float | None) -> str:
    return "-" if value is None else f"{value:.0%}"


def _metrics_row(m: EngineMetrics) -> dict[str, object]:
    row: dict[str, object] = {
        "分類エンジン": m.engine,
        "評価曲数": m.evaluated,
        "ジャンル一致率": _ratio(m.genre.accuracy),
        "ジャンル保留率": _ratio(m.genre.pending_rate),
        "ムード一致率": _ratio(m.mood.accuracy),
        "ムード保留率": _ratio(m.mood.pending_rate),
    }
    for attribute in Attribute:
        mae = m.attribute_mae.get(attribute)
        row[f"{ATTRIBUTE_LABELS[attribute]} 誤差"] = "-" if mae is None else f"{mae[0]:.2f} (n={mae[1]})"

    return row


def _export_section(ctx: PageContext, tracks: dict[int, Track], labels: dict[int, EvaluationLabel]) -> None:
    classifications = {
        engine: {k: v.result for k, v in analysis_store.load_classifications(ctx.conn, engine).items()}
        for engine in _ENGINE_LABELS
    }
    st.download_button(
        "評価結果を CSV で保存",
        data=export_csv(tracks, labels, classifications).encode("utf-8-sig"),
        file_name="evaluation.csv",
        mime="text/csv",
    )


def _optional_track_label(track: Track | None) -> str:
    return "（不明）" if track is None else track_label(track)


def _playlist_feedback_section(ctx: PageContext) -> None:
    st.subheader("プレイリストの評価")
    _show_notice(_FEEDBACK_NOTICE_KEY)
    playlists = list_playlists(ctx.conn)
    if playlists:
        _playlist_feedback_form(ctx, playlists)
    else:
        st.caption("保存したプレイリストがありません。")

    # 削除したプレイリストの評価も、選曲の改善に使うため集計に含める
    feedback = playlist_feedback_metrics(list_playlists(ctx.conn, include_deleted=True))
    if feedback:
        st.dataframe(
            [
                {
                    "分類結果": f.source,
                    "作成方法": _method_label(f.method),
                    "プレイリスト数": f.playlists,
                    "不適切な曲の割合": _ratio(f.unsuitable_rate),
                    "平均満足度": "-" if f.mean_satisfaction is None else f"{f.mean_satisfaction:.1f}",
                }
                for f in feedback
            ],
            hide_index=True,
            width="stretch",
        )
        st.caption("削除したプレイリストの評価も集計に含めています。")

    _exclusion_section(ctx)


def _exclusion_section(ctx: PageContext) -> None:
    """プレイリストの作成中に理由を選んで除外した曲の集計を表示する。"""
    st.subheader("作成中に除外した曲")
    summaries = exclusion_summary(list_exclusions(ctx.conn))
    if not summaries:
        st.caption("プレイリスト作成画面の曲一覧で「ジャンル違い」「好みでない」を押して除外すると、ここに集計します。")
        return

    st.dataframe(
        [
            {
                "分類結果": s.source,
                "選曲に使ったジャンル": genre_label(s.genre),
                "ジャンル違い": s.genre_mismatch,
                "好みでない": s.preference,
            }
            for s in summaries
        ],
        hide_index=True,
        width="stretch",
    )
    st.caption(
        "「ジャンル違い」は分類の誤りとして、除外したときの分類結果（エンジン・バージョン）と一緒に記録しています。"
        "「好みでない」は記録するだけで、次回以降の選曲には影響しません。"
    )


def _playlist_feedback_form(ctx: PageContext, playlists: list[SavedPlaylist]) -> None:
    playlist = st.selectbox(
        "プレイリスト", playlists, format_func=lambda p: f"{p.name}（{p.created_at}）", filter_mode=None
    )
    if playlist is None:
        return

    tracks = [get_track(ctx.conn, e.track_id) for e in playlist.entries]
    options = list(range(len(tracks)))
    with st.form(f"feedback-{playlist.id}"):
        satisfaction = st.slider("満足度（1: 不満 〜 5: 満足）", RATING_MIN, RATING_MAX, playlist.satisfaction or 3)
        unsuitable = st.multiselect(
            "雰囲気に合わなかった曲",
            options,
            default=[i for i, e in enumerate(playlist.entries) if e.unsuitable],
            format_func=lambda i: f"{i + 1}. {_optional_track_label(tracks[i])}",
            placeholder="合わなかった曲を選択",
            filter_mode=None,
        )
        submitted = st.form_submit_button("評価を保存")

    if not submitted:
        return

    try:
        with transaction(ctx.conn):
            set_feedback(ctx.conn, playlist.id, satisfaction, set(unsuitable))
    except sqlite3.Error:
        logger.exception("playlist feedback save failed: playlist_id=%d", playlist.id)
        st.error(
            "プレイリストの評価を保存できませんでした。入力はそのまま残っています。時間をおいて、もう一度保存してください。"
        )
        return

    st.session_state[_FEEDBACK_NOTICE_KEY] = f"「{playlist.name}」の評価を保存しました。"
    st.rerun()


def _method_label(method: str) -> str:
    """作成方法の表示名。将来の版で保存した未知の値は、そのまま表示する。"""
    try:
        return CREATION_METHOD_LABELS[CreationMethod(method)]
    except ValueError:
        return method
