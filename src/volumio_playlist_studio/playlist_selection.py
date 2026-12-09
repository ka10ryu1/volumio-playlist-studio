"""分類結果からプレイリストの曲を選ぶ選曲エンジン。

プレイリストの生成では外部 API を呼ばず、保存済みの分類結果だけを使う。
同じ候補・条件・seed からは常に同じプレイリストを生成する。
条件に合う曲が足りない場合は自動で条件を緩めず、不足の内訳と緩和案を返して利用者に判断を委ねる。
同じアルバムの曲数の上限（issue #66）を指定した場合は、曲数・再生時間とは別の条件として、候補が足りなくても破らない。
年代の条件（issue #65、`eras.py`）は、「この年代だけ」なら候補の絞り込みとして、「多めにする」なら選ぶ順の組み立て
（`era_phases`）として扱う。どちらもアルバムの上限などほかの条件と併用し、両方を満たす候補から選ぶ。

`generate_playlist` は「雰囲気と長さで選ぶ」と「アーティストで選ぶ」（`artist_playlist.py`）で使う。
候補の条件の判定（除外の理由）・選ぶ順の組み立て・重複の判定・同じアルバムの曲数の数え役は、
「マップの円で選ぶ」（`mood_map.py`）でも使う。
選んだ曲の曲順は `playlist_arrange.py` で決める。
"""

from collections import Counter
from collections.abc import Mapping
from dataclasses import replace

import numpy as np

from volumio_playlist_studio.albums import AlbumQuota, album_work_disc_counts
from volumio_playlist_studio.config import PlaylistDefaults
from volumio_playlist_studio.eras import EraCondition, EraMode, share_count
from volumio_playlist_studio.models import Attribute, Genre, Track
from volumio_playlist_studio.playlist import (
    REASON_ALBUM_LIMIT,
    REASON_CHILDREN,
    REASON_DUPLICATE,
    REASON_ERA,
    REASON_GENRE,
    REASON_NO_DURATION,
    REASON_NO_YEAR,
    REASON_TOO_SHORT,
    REASON_UNCLASSIFIED,
    REASON_UNSUITABLE,
    Candidate,
    ChildrenMode,
    GenerationResult,
    GenreMode,
    PlaylistRequest,
    SelectedTrack,
    Shortfall,
    primary_attribute,
    suitability,
    total_duration,
)
from volumio_playlist_studio.playlist_arrange import arrange

# 意外性・ランダム性がスコアに与える影響の最大値
_NOVELTY_WEIGHT = 0.3
_RANDOMNESS_WEIGHT = 0.3
# この回数プレイリストに入った曲を「定番」とみなす
_FAMILIAR_USAGE = 3


def children_allowed(candidate: Candidate, mode: ChildrenMode) -> bool:
    """子供向けのアルバムの曲の扱いの条件に合うか。

    未判定の曲は子供向けではないものとして扱う。判定前でも、これまでどおり通常の選曲に使えるようにするため。
    """
    if mode == ChildrenMode.INCLUDE:
        return True

    is_children = candidate.for_children is True
    return is_children if mode == ChildrenMode.ONLY else not is_children


def album_quota(
    album_limit: int | None, library: list[Candidate], disc_counts: Mapping[str, int] | None = None
) -> AlbumQuota | None:
    """同じアルバムの曲数の上限を守るための数え役を作る。制限しない場合は None。

    Args:
        album_limit: CD 1 枚の場合の上限（N）。制限しない場合は None。
        library: 作品の枚数を求める曲。`disc_counts` を渡す場合は使わない。
        disc_counts: 求め済みの作品ごとの枚数。候補を絞り込んだ後に呼ぶ場合は、絞り込む前のライブラリ全体から
            求めた枚数を渡す（枚数はライブラリにあるディスクで数えるため）。
    """
    if album_limit is None:
        return None

    if disc_counts is None:
        disc_counts = album_work_disc_counts(c.track for c in library)

    return AlbumQuota(album_limit, disc_counts)


def era_exclusion(track: Track, era: EraCondition | None) -> str | None:
    """「この年代だけ」の条件で曲を除外する理由を返す。除外しない場合は None。

    「多めにする」は絞り込まず、選ぶ順（`era_phases`）でだけ扱うため、除外しない。
    """
    if era is None or era.mode != EraMode.ONLY or era.matches(track.year):
        return None

    return REASON_NO_YEAR if track.year is None else REASON_ERA


def era_phases(
    ranked: list[tuple[Candidate, float]], era: EraCondition | None, defaults: PlaylistDefaults
) -> list[tuple[list[tuple[Candidate, float]], int]]:
    """選ぶ順に並べた候補を、選ぶ段階ごとに（候補, その段階で埋める上限の割合（%））の組に分ける。

    年代を「多めにする」場合は、指定した年代の曲で上限の約 7 割（`PlaylistDefaults.era_prefer_percent`）まで、
    次にそれ以外の曲（年が不明な曲を含む）で上限まで選び、まだ足りなければ指定した年代の残りの曲で埋める。
    それ以外の場合は、すべての候補で上限まで選ぶ 1 段階だけにする。
    再生時間で選ぶ場合、各段階で 1 曲を加えたときに超えてよい長さは、作成方法ごとの規則を段階の割合に当てはめる
    （雰囲気・アーティストは段階の目標＋許容幅まで、円は上限の段階の割合まで）。最初の段階で長い曲を加えて、
    指定した年代の曲だけで上限全体を埋めないようにするため。
    各段階の中では、元の順（適合度順・中心に近い順。ジャンルを混ぜる場合はジャンルを交互に取り出した順）を保ち、
    段階の中でジャンルを交互に並べ直すことはしない。
    後の段階に同じ候補が再び現れるため、選ぶ側は一度判断した候補を飛ばす。

    Args:
        ranked: 選ぶ順に並べた（候補, スコア）。
        era: 年代の条件。指定しない場合は None。
        defaults: 生成の既定値。
    """
    if era is None or era.mode != EraMode.PREFER:
        return [(ranked, 100)]

    preferred = [item for item in ranked if era.matches(item[0].track.year)]
    others = [item for item in ranked if not era.matches(item[0].track.year)]
    return [(preferred, defaults.era_prefer_percent), (others, 100), (preferred, 100)]


def duration_exclusion(track: Track, *, min_track_sec: int, needs_duration: bool) -> str | None:
    """再生時間の条件で曲を除外する理由を返す。除外しない場合は None。

    短い曲を除外する設定では、再生時間が不明な曲は短いかどうか確かめられないため除外する。

    Args:
        track: 対象の曲。
        min_track_sec: この秒数より短い曲を除外する。0 なら除外しない。
        needs_duration: 再生時間で長さを決める場合など、再生時間が分からない曲を使えない場合 True。
    """
    if (needs_duration or min_track_sec > 0) and not track.duration_sec:
        return REASON_NO_DURATION

    if track.duration_sec is not None and track.duration_sec < min_track_sec:
        return REASON_TOO_SHORT

    return None


def duplicate_key(track: Track) -> str:
    """同じ曲とみなすためのキー。曲名とアーティストが分かればそれを、なければファイル内容のハッシュを使う。"""
    if track.title and track.artist:
        return f"meta:{track.title.casefold().strip()}|{track.artist.casefold().strip()}"

    return f"hash:{track.quick_hash or track.rel_path}"


def generate_playlist(
    candidates: list[Candidate],
    request: PlaylistRequest,
    defaults: PlaylistDefaults,
    *,
    disc_counts: Mapping[str, int] | None = None,
) -> GenerationResult[PlaylistRequest]:
    """条件に合う曲を選び、曲順を決める。

    Args:
        candidates: 選曲の候補。
        request: 生成条件。
        defaults: 生成の既定値と制約。
        disc_counts: 同じアルバムの曲数の上限に使う、作品ごとの枚数。None なら `candidates` から求める。
            候補をライブラリの一部に絞り込んで渡す場合は、ライブラリ全体から求めた枚数を渡す。

    Returns:
        生成結果。曲が足りない場合も、集まった曲と不足の説明を返す。

    Raises:
        ValueError: 条件が不正な場合。
    """
    request.validate(defaults)
    rng = np.random.default_rng(request.seed)
    excluded: Counter[str] = Counter()
    threshold = defaults.relaxed_suitability_threshold if request.relaxed else defaults.suitability_threshold

    scored = _score_candidates(candidates, request, threshold, rng, excluded)
    quota = album_quota(request.album_limit, candidates, disc_counts)
    chosen = _select(scored, request, defaults, excluded, quota)
    selected, warnings = arrange(
        [SelectedTrack(candidate=c, score=round(s, 4)) for c, s in chosen],
        request.mood,
        smooth_order=request.smooth_order,
        avoid_same_artist=request.avoid_same_artist,
    )
    return GenerationResult(
        request=request,
        tracks=selected,
        shortfall=_shortfall(selected, request, defaults, excluded),
        warnings=warnings,
    )


def eligible_candidates(
    candidates: list[Candidate], request: PlaylistRequest, defaults: PlaylistDefaults
) -> list[Candidate]:
    """年代の条件を除いた条件（雰囲気への適合度・ジャンル・子供向け・短い曲の除外など）に合う候補を返す。

    年代の入力欄に、年代ごとの候補の曲数を表示するために使う。条件の緩和は考えない（入力欄にないため）。
    曲数・再生時間の上限、同じアルバムの曲数の上限、重複は、選ぶときの条件のため考えない。

    Raises:
        ValueError: 条件が不正な場合。
    """
    request = replace(request, era=None)
    request.validate(defaults)
    # 乱数は並べ替え用のスコアにだけ使い、絞り込みには影響しない
    rng = np.random.default_rng(request.seed)
    scored = _score_candidates(candidates, request, defaults.suitability_threshold, rng, Counter())
    return [c for c, _, _ in scored]


def _score_candidates(
    candidates: list[Candidate],
    request: PlaylistRequest,
    threshold: float,
    rng: np.random.Generator,
    excluded: Counter[str],
) -> list[tuple[Candidate, float, float]]:
    """候補を絞り込み、（候補, 適合度, 並べ替え用のスコア）を返す。"""
    allowed_genres = set(request.genres)
    result: list[tuple[Candidate, float, float]] = []
    # 入力の順序によらず同じ結果になるよう、ID 順に乱数を割り当てる
    for candidate in sorted(candidates, key=lambda c: c.track.id):
        noise = float(rng.uniform(-1.0, 1.0))
        if request.genre_mode != GenreMode.ALL and candidate.genre not in allowed_genres:
            excluded[REASON_GENRE] += 1
            continue

        if not children_allowed(candidate, request.children_mode):
            excluded[REASON_CHILDREN] += 1
            continue

        fit = suitability(candidate.classification, request.mood)
        if fit is None:
            excluded[REASON_UNCLASSIFIED] += 1
            continue

        if fit < threshold:
            excluded[REASON_UNSUITABLE] += 1
            continue

        reason = duration_exclusion(
            candidate.track, min_track_sec=request.min_track_sec, needs_duration=request.duration_min is not None
        )
        if reason is not None:
            excluded[reason] += 1
            continue

        # ほかの条件に合う曲のうち年代が違う曲の数が分かるよう、年代は最後に判定する
        reason = era_exclusion(candidate.track, request.era)
        if reason is not None:
            excluded[reason] += 1
            continue

        rank = fit + preference_bonus(candidate, request.novelty, request.randomness, noise)
        result.append((candidate, fit, rank))

    return result


def preference_bonus(candidate: Candidate, novelty: float, randomness: float, noise: float) -> float:
    """選曲の意外性とランダム性による、並べ替え用のスコアへの加点を返す。

    Args:
        candidate: 対象の曲。
        novelty: 0 で定番中心、1 で新しい発見中心。
        randomness: 0 で乱数を使わない、1 で最もランダム。
        noise: -1〜1 の乱数。
    """
    familiarity = min(1.0, candidate.usage_count / _FAMILIAR_USAGE)
    novelty_bonus = novelty * (1 - familiarity) + (1 - novelty) * familiarity
    return _NOVELTY_WEIGHT * novelty_bonus + _RANDOMNESS_WEIGHT * randomness * noise


def ranked_order(
    scored: list[tuple[Candidate, float, float]], genre_mode: GenreMode, genres: tuple[Genre, ...]
) -> list[tuple[Candidate, float]]:
    """（候補, スコア, 並べ替え用のスコア）を並べ替え用のスコア順に並べ、（候補, スコア）を返す。

    ジャンル混合では、指定したジャンルの順に 1 曲ずつ交互に取り出す。
    """
    ordered = sorted(scored, key=lambda item: (-item[2], item[0].track.id))
    if genre_mode != GenreMode.MIX:
        return [(c, fit) for c, fit, _ in ordered]

    by_genre: dict[Genre | None, list[tuple[Candidate, float]]] = {}
    for c, fit, _ in ordered:
        by_genre.setdefault(c.genre, []).append((c, fit))

    queues = [by_genre[g] for g in genres if g in by_genre]
    interleaved: list[tuple[Candidate, float]] = []
    while any(queues):
        for queue in queues:
            if queue:
                interleaved.append(queue.pop(0))

    return interleaved


def _select(
    scored: list[tuple[Candidate, float, float]],
    request: PlaylistRequest,
    defaults: PlaylistDefaults,
    excluded: Counter[str],
    quota: AlbumQuota | None,
) -> list[tuple[Candidate, float]]:
    chosen: list[tuple[Candidate, float]] = []
    seen_keys: set[str] = set()
    # 年代を多めにする場合は同じ候補が後の段階に再び現れるため、一度判断した候補は飛ばす（除外の理由を二重に数えない）
    visited: set[int] = set()
    total = 0.0

    ranked = ranked_order(scored, request.genre_mode, request.genres)
    for phase, percent in era_phases(ranked, request.era, defaults):
        # 再生時間で選ぶ場合は、段階の目標に許容幅を加えた長さまでしか伸ばさない。最初の段階（目標の 7 割）で
        # 長い曲を加え、指定した年代の曲だけで目標全体に達してしまわないようにするため
        upper_sec = (
            None
            if request.duration_min is None
            else (request.duration_min * percent / 100 + defaults.duration_tolerance_min) * 60.0
        )
        for candidate, fit in phase:
            if candidate.track.id in visited:
                continue

            if _reached(request, percent, total, len(chosen)):
                break

            # 段階の長さに収まらない曲は、後の段階で収まりうるため、判断済みにしない
            if upper_sec is not None and total + (candidate.track.duration_sec or 0.0) > upper_sec:
                continue

            visited.add(candidate.track.id)

            key = duplicate_key(candidate.track)
            if request.avoid_duplicates and key in seen_keys:
                excluded[REASON_DUPLICATE] += 1
                continue

            if quota is not None and not quota.try_add(candidate.track):
                excluded[REASON_ALBUM_LIMIT] += 1
                continue

            seen_keys.add(key)
            chosen.append((candidate, fit))
            total += candidate.track.duration_sec or 0.0

    return chosen


def _reached(request: PlaylistRequest, percent: int, total_sec: float, count: int) -> bool:
    """選んだ曲が、目標の再生時間か曲数の割合（%）に達したかどうか。"""
    if request.duration_min is not None:
        return total_sec >= request.duration_min * 60.0 * percent / 100

    return request.track_count is not None and count >= share_count(request.track_count, percent)


def _shortfall(
    tracks: list[SelectedTrack], request: PlaylistRequest, defaults: PlaylistDefaults, excluded: Counter[str]
) -> Shortfall | None:
    if request.duration_min is not None:
        requested = request.duration_min * 60.0
        achieved = total_duration(tracks)
        if achieved >= requested - defaults.duration_tolerance_min * 60.0:
            return None

        unit = "seconds"
    else:
        requested = float(request.track_count or 0)
        achieved = float(len(tracks))
        if achieved >= requested:
            return None

        unit = "tracks"

    return Shortfall(requested, achieved, unit, dict(excluded), _suggestions(request, excluded, unit))


def _suggestions(request: PlaylistRequest, excluded: Counter[str], unit: str) -> list[str]:
    """曲が足りないときに提示する緩和案。"""
    suggestions: list[str] = []
    if excluded[REASON_GENRE]:
        suggestions.append("ジャンルの指定を「全ジャンル」にするか、ジャンルを追加する")

    if excluded[REASON_CHILDREN] and request.children_mode == ChildrenMode.ONLY:
        suggestions.append("音楽ライブラリ画面で、子供向けのアルバムを Jev で判定する")

    if excluded[REASON_TOO_SHORT]:
        suggestions.append("除外する短い曲の秒数を下げる")

    if excluded[REASON_ALBUM_LIMIT]:
        suggestions.append("詳細設定で、同じアルバムの曲数の上限を上げるか、制限をやめる")

    if excluded[REASON_ERA] or excluded[REASON_NO_YEAR]:
        suggestions.append(
            "年代を追加するか年の範囲を広げる。または年代を「多めにする」にする（指定外の年代の曲も選びます）"
        )

    if excluded[REASON_UNSUITABLE] and not request.relaxed:
        suggestions.append("条件を緩和して再生成する（雰囲気への適合度の基準を下げる）")

    if excluded[REASON_UNCLASSIFIED]:
        suggestions.append("未解析・未判定の曲を解析または判定する")
        if primary_attribute(request.mood) == Attribute.BRIGHTNESS:
            suggestions.append(
                "Jev で判定する（ルールベースは曲調の明るさを判定しないため、この雰囲気の候補にならない）"
            )

    if unit == "seconds":
        suggestions.append("再生時間を短くする")

    return suggestions
