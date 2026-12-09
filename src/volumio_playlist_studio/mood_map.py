"""雰囲気と曲を、明るさ × エネルギー感の 2 軸のマップに配置し、マップ上の円で選曲する。

横軸は明るさ（0: 暗い・切ない 〜 1: 明るい・楽しい）、縦軸はエネルギー感（0: 静か 〜 1: 激しい）。
感情の円環モデル（快・不快 × 覚醒度）に当たる。
円の中心には、既存の雰囲気のほか、説明文から Jev が位置を決めた自由記述の雰囲気（`custom_mood.py`）も使える。

円で選ぶときは、マップで見たとおりに選ばれることを優先し、円の内外を 2 軸の位置だけで判定する。
作業BGM適性など他の属性は使わないため、同じ雰囲気でも「雰囲気と長さで選ぶ」とは選ばれる曲が変わる。
同じアルバムの曲数の上限（issue #66）を指定した場合は、上限を付けない円でも優先し、円の中の曲から上限を超える分を除く。
年代の条件（issue #65）は、「この年代だけ」なら上限の有無によらず円の中の曲を絞り込む。「多めにする」は上限の一部を
指定した年代に割り当てる条件のため、上限（再生時間か曲数）を付けた場合だけ使える。
"""

import math
from dataclasses import dataclass, fields, replace

import numpy as np

from volumio_playlist_studio.albums import AlbumQuota
from volumio_playlist_studio.config import PlaylistDefaults
from volumio_playlist_studio.eras import EraCondition, share_count
from volumio_playlist_studio.models import Attribute, CustomMood, Genre, Mood
from volumio_playlist_studio.playlist import (
    Candidate,
    ChildrenMode,
    CreationMethod,
    GenerationResult,
    GenreMode,
    SelectedTrack,
    validate_album_limit,
    validate_era,
    validate_min_track_sec,
)
from volumio_playlist_studio.playlist_arrange import arrange
from volumio_playlist_studio.playlist_selection import (
    album_quota,
    children_allowed,
    duplicate_key,
    duration_exclusion,
    era_exclusion,
    era_phases,
    preference_bonus,
    ranked_order,
)

X_ATTRIBUTE = Attribute.BRIGHTNESS
Y_ATTRIBUTE = Attribute.ENERGY
# 画面では、位置と円の半径をこの倍率で表示する（0〜10）。目盛りを読みやすくするためで、計算と保存は 0〜1 のまま行う
DISPLAY_SCALE = 10


@dataclass(frozen=True)
class MapPoint:
    """マップ上の位置。x は明るさ、y はエネルギー感（いずれも 0〜1）。"""

    x: float
    y: float


# 明るさ・エネルギー感の目標値を持つ雰囲気は、選曲エンジン（playlist.py）の目標値と同じ位置に置く。
# 明るさの目標値を持たない雰囲気は、エネルギー感の目標値を縦の位置とし、横の位置は雰囲気の印象から定めた。
# 「おまかせ」は雰囲気で絞り込まないため、マップには置かない（円の中心にもできない）。
# 穏やかな夜はプレイリスト生成で選べない（`playlist.PLAYLIST_MOODS`）ため、マップにも置かない
MOOD_POSITIONS: dict[Mood, MapPoint] = {
    Mood.RELAX: MapPoint(0.6, 0.25),
    Mood.FOCUS: MapPoint(0.5, 0.4),
    Mood.ENERGETIC: MapPoint(0.8, 1.0),
    Mood.MORNING: MapPoint(1.0, 0.55),
    Mood.CAFE: MapPoint(0.7, 0.4),
    Mood.DRIVE: MapPoint(0.7, 0.7),
    Mood.WORKOUT: MapPoint(0.6, 1.0),
    Mood.MELLOW: MapPoint(0.0, 0.3),
    Mood.SLEEP: MapPoint(0.5, 0.0),
    Mood.NIGHT_CITY: MapPoint(0.2, 0.5),
    Mood.TENSE: MapPoint(0.1, 0.95),
}


# 円周上の曲を、浮動小数点の誤差で円の外と判定しないための許容幅
_BOUNDARY_TOLERANCE = 1e-9


@dataclass(frozen=True)
class CircleRequest:
    """マップの円で選ぶ作成方法の条件。

    円の中の曲をすべて選ぶ。上限（再生時間か曲数）を付けた場合は、中心に近い順に上限まで選ぶ。
    同じアルバムの曲数の上限を指定した場合は、上限を付けなくても、選ぶ順（中心に近い順。ジャンルを混ぜる場合は
    ジャンルを交互に取り出す順）に作品の上限まで選ぶ。

    Attributes:
        mood: 円の中心にする雰囲気（既存の雰囲気か、自由記述の雰囲気）。中心はこの雰囲気のマップ上の位置。
        radius: 円の半径（マップの座標での長さ）。
        duration_min: 再生時間の上限（分）。上限を付けない場合は None。
        track_count: 曲数の上限。上限を付けない場合は None。再生時間の上限と同時には指定できない。
        novelty: 上限を付けたときだけ使う。0 で定番中心、1 で新しい発見中心。
        randomness: 上限を付けたときだけ使う。0 で中心に近い順、1 で最もランダム。
        children_mode: 子供向けのアルバムの曲の扱い。
        min_track_sec: この秒数より短い曲を除外する。0 なら除外しない。
        album_limit: 同じアルバムから選ぶ曲数の、CD 1 枚の場合の上限（N）。制限しない場合は None。
        era: タグの年に基づく年代の条件。指定しない場合は None。「多めにする」は上限を付けた場合だけ指定できる。
    """

    mood: Mood | CustomMood
    radius: float
    duration_min: int | None = None
    track_count: int | None = None
    genre_mode: GenreMode = GenreMode.ALL
    genres: tuple[Genre, ...] = ()
    novelty: float = 0.3
    randomness: float = 0.3
    avoid_same_artist: bool = True
    avoid_duplicates: bool = True
    smooth_order: bool = True
    seed: int = 0
    children_mode: ChildrenMode = ChildrenMode.EXCLUDE
    min_track_sec: int = 0
    album_limit: int | None = None
    era: EraCondition | None = None

    @property
    def center(self) -> MapPoint:
        """円の中心。"""
        if isinstance(self.mood, CustomMood):
            return MapPoint(self.mood.x, self.mood.y)

        return MOOD_POSITIONS[self.mood]

    @property
    def capped(self) -> bool:
        """上限を付けたかどうか。"""
        return self.duration_min is not None or self.track_count is not None

    def validate(self, defaults: PlaylistDefaults) -> None:
        """条件を検証する。

        Raises:
            ValueError: 条件が不正な場合。
        """
        if isinstance(self.mood, CustomMood):
            if not (0.0 <= self.mood.x <= 1.0 and 0.0 <= self.mood.y <= 1.0):
                raise ValueError("custom mood position is out of range")

        elif self.mood not in MOOD_POSITIONS:
            raise ValueError("mood must have a position on the map")

        if not defaults.min_circle_radius <= self.radius <= defaults.max_circle_radius:
            raise ValueError("radius is out of range")

        if self.duration_min is not None and self.track_count is not None:
            raise ValueError("duration_min and track_count must not be set together")

        if self.duration_min is not None and not (
            defaults.min_duration_min <= self.duration_min <= defaults.max_duration_min
        ):
            raise ValueError("duration_min is out of range")

        if self.track_count is not None and not 1 <= self.track_count <= defaults.max_track_count:
            raise ValueError("track_count is out of range")

        if self.genre_mode != GenreMode.ALL and not self.genres:
            raise ValueError("genres must be specified unless genre_mode is all")

        if not (0.0 <= self.novelty <= 1.0 and 0.0 <= self.randomness <= 1.0):
            raise ValueError("novelty and randomness must be between 0 and 1")

        validate_min_track_sec(self.min_track_sec, defaults)
        validate_album_limit(self.album_limit, defaults)
        # 上限がなければ円の中を全部選ぶため、指定した年代を多めにする余地がない
        validate_era(self.era, defaults, capped=self.capped)

    def to_dict(self) -> dict[str, object]:
        """保存用の辞書に変換する。

        雰囲気の位置を後から変えたり、自由記述の雰囲気を削除したりしても条件を再現できるよう、中心の座標も記録する。
        自由記述の雰囲気は、`mood` を None とし、名前・説明文・質問定義のバージョンを `custom_mood` に記録する。
        """
        # 自由記述の雰囲気は属性の値などを含むため、asdict で丸ごと変換せず、必要な項目だけを記録する
        data: dict[str, object] = {f.name: getattr(self, f.name) for f in fields(self) if f.name != "mood"}
        data["method"] = CreationMethod.CIRCLE.value
        if isinstance(self.mood, CustomMood):
            data["mood"] = None
            data["custom_mood"] = {
                "id": self.mood.id,
                "name": self.mood.name,
                "description": self.mood.description,
                "question_version": self.mood.question_version,
                "model": self.mood.model,
            }
        else:
            data["mood"] = self.mood.value

        data["center"] = {"x": self.center.x, "y": self.center.y}
        data["genre_mode"] = self.genre_mode.value
        data["genres"] = [g.value for g in self.genres]
        data["children_mode"] = self.children_mode.value
        data["era"] = None if self.era is None else self.era.to_dict()
        return data


@dataclass(frozen=True)
class CircleSelection:
    """円の中から選んだ曲。

    Attributes:
        tracks: 選んだ曲（中心に近い順。曲順は決めていない）。
        album_limited: 同じアルバムの曲数の上限のために選ばなかった、円の中の曲数。選び終えた時点の上限
            （曲数の残り・再生時間の残り）に収まる曲だけを数える。曲数の上限まで選べた場合や、再生時間の残りに
            収まらない曲は、アルバムの上限を緩めても選ばれないため数えない。
        era_limited: 「この年代だけ」の条件のために選ばなかった、円の中の曲数（年が不明な曲を含む）。
            `album_limited` と同じく、選び終えた時点の上限に収まる曲だけを数える。
    """

    tracks: list[SelectedTrack]
    album_limited: int = 0
    era_limited: int = 0


@dataclass(frozen=True)
class TrackPoint:
    """マップに描く曲。"""

    candidate: Candidate
    point: MapPoint


@dataclass(frozen=True)
class TrackMap:
    """マップに描く曲と、描けなかった曲の内訳。

    Attributes:
        points: 明るさとエネルギー感がともに判定済みの曲。
        held: 分類済みだが、明るさかエネルギー感が判定保留（または未判定）の曲数。
        unclassified: 分類結果がない曲数。
    """

    points: list[TrackPoint]
    held: int
    unclassified: int


def track_point(candidate: Candidate) -> MapPoint | None:
    """曲のマップ上の位置を返す。明るさかエネルギー感が判定保留・未分類なら None。"""
    classification = candidate.classification
    if classification is None:
        return None

    x = classification.attribute_value(X_ATTRIBUTE)
    y = classification.attribute_value(Y_ATTRIBUTE)
    if x is None or y is None:
        return None

    return MapPoint(x, y)


def build_track_map(candidates: list[Candidate]) -> TrackMap:
    """候補の曲をマップに配置する。"""
    points = []
    held = 0
    unclassified = 0
    for candidate in candidates:
        if candidate.classification is None:
            unclassified += 1
            continue

        point = track_point(candidate)
        if point is None:
            held += 1
            continue

        points.append(TrackPoint(candidate, point))

    return TrackMap(points, held, unclassified)


def distance(a: MapPoint, b: MapPoint) -> float:
    """マップ上の 2 点の距離。"""
    return math.dist((a.x, a.y), (b.x, b.y))


def generate_circle_playlist(
    candidates: list[Candidate], request: CircleRequest, defaults: PlaylistDefaults
) -> GenerationResult[CircleRequest]:
    """円の中の曲を選び、曲順を決める。

    円の中の曲が少なくても条件は緩めない（円の大きさで利用者が調整する）。上限は超えない。
    同じアルバムの曲数の上限のために選ばなかった曲があれば（`CircleSelection.album_limited`）、その曲数を警告に含める。

    Args:
        candidates: 選曲の候補。
        request: 生成条件。
        defaults: 生成の制約。

    Returns:
        生成結果。各曲のスコアは中心への近さ（中心で 1、円周で 0）。

    Raises:
        ValueError: 条件が不正な場合。
    """
    selection = select_circle_tracks(candidates, request, defaults)
    selected, warnings = arrange(
        selection.tracks,
        # 自由記述の雰囲気では、終盤に向けて落ち着かせるかを決められないため、既存の雰囲気の扱いを使わない
        None if isinstance(request.mood, CustomMood) else request.mood,
        smooth_order=request.smooth_order,
        avoid_same_artist=request.avoid_same_artist,
    )
    if selection.album_limited:
        warnings.insert(0, album_limited_message(selection.album_limited))

    if selection.era_limited:
        warnings.insert(0, era_limited_message(selection.era_limited))

    return GenerationResult(request=request, tracks=selected, shortfall=None, warnings=warnings)


def album_limited_message(count: int) -> str:
    """同じアルバムの曲数の上限のために、円の中の曲を選ばなかったことを伝える文。"""
    return f"同じアルバムの曲数の上限により、円の中の {count} 曲を選びませんでした（詳細設定で変更できます）。"


def era_limited_message(count: int) -> str:
    """「この年代だけ」の条件のために、円の中の曲を選ばなかったことを伝える文。"""
    return (
        f"年代の条件（この年代だけ）により、円の中の {count} 曲を選びませんでした"
        "（年が不明な曲も選びません。年代の欄で変更できます）。"
    )


def circle_candidates(
    candidates: list[Candidate], request: CircleRequest, defaults: PlaylistDefaults
) -> list[Candidate]:
    """年代の条件を除いた条件（円の中・ジャンル・子供向け・短い曲の除外など）に合う候補を返す。

    年代の入力欄に、年代ごとの候補の曲数を表示するために使う。上限・同じアルバムの曲数の上限・重複は、
    選ぶときの条件のため考えない。

    Raises:
        ValueError: 条件が不正な場合。
    """
    request = replace(request, era=None)
    request.validate(defaults)
    return [c for c, _, _ in _score_in_circle(candidates, request)]


def select_circle_tracks(
    candidates: list[Candidate], request: CircleRequest, defaults: PlaylistDefaults
) -> CircleSelection:
    """円の中から選ぶ曲だけを決める。曲順は決めない（中心に近い順に並ぶ）。

    円の大きさを変えるたびに描くプレビュー用。上限がなければ数千曲になり得るため、曲数の 2 乗の時間が
    かかる曲順の調整（`arrange`）は行わない。選ばれる曲の集合は `generate_circle_playlist` と同じ。

    Args:
        candidates: 選曲の候補（ライブラリ全体）。同じアルバムの曲数の上限に使う作品の枚数も、ここから求める。
        request: 生成条件。
        defaults: 生成の制約。

    Raises:
        ValueError: 条件が不正な場合。
    """
    request.validate(defaults)
    scored: list[tuple[Candidate, float, float]] = []
    era_rejected: list[float] = []
    for item in _score_in_circle(candidates, request):
        if era_exclusion(item[0].track, request.era) is not None:
            era_rejected.append(item[0].track.duration_sec or 0.0)
        else:
            scored.append(item)

    quota = album_quota(request.album_limit, candidates)
    ranked = ranked_order(scored, request.genre_mode, request.genres)
    chosen, limited_durations = _select_within_cap(ranked, request, quota, defaults)
    total = sum(c.track.duration_sec or 0.0 for c, _ in chosen)
    return CircleSelection(
        [SelectedTrack(candidate=c, score=round(s, 4)) for c, s in chosen],
        album_limited=_count_fitting(limited_durations, request, len(chosen), total),
        era_limited=_count_fitting(era_rejected, request, len(chosen), total),
    )


def _score_in_circle(candidates: list[Candidate], request: CircleRequest) -> list[tuple[Candidate, float, float]]:
    """年代の条件を除いた条件で円の中の曲を絞り込み、（候補, 中心への近さ, 並べ替え用のスコア）を返す。"""
    rng = np.random.default_rng(request.seed)
    allowed_genres = set(request.genres)
    scored: list[tuple[Candidate, float, float]] = []
    # 入力の順序によらず同じ結果になるよう、ID 順に乱数を割り当てる
    for candidate in sorted(candidates, key=lambda c: c.track.id):
        noise = float(rng.uniform(-1.0, 1.0))
        if request.genre_mode != GenreMode.ALL and candidate.genre not in allowed_genres:
            continue

        if not children_allowed(candidate, request.children_mode):
            continue

        point = track_point(candidate)
        if point is None:
            continue

        gap = distance(point, request.center)
        if gap > request.radius + _BOUNDARY_TOLERANCE:
            continue

        # 短い曲を除く。再生時間の上限を付けた場合、再生時間が不明な曲は上限を守れるか分からないため選ばない
        if (
            duration_exclusion(
                candidate.track, min_track_sec=request.min_track_sec, needs_duration=request.duration_min is not None
            )
            is not None
        ):
            continue

        closeness = max(0.0, 1.0 - gap / request.radius)
        # 上限がなければ円の中を全部選ぶため、意外性・ランダム性は効かない
        bonus = preference_bonus(candidate, request.novelty, request.randomness, noise) if request.capped else 0.0
        scored.append((candidate, closeness, closeness + bonus))

    return scored


def _select_within_cap(
    ranked: list[tuple[Candidate, float]], request: CircleRequest, quota: AlbumQuota | None, defaults: PlaylistDefaults
) -> tuple[list[tuple[Candidate, float]], list[float]]:
    """上限と同じアルバムの曲数の上限を守って選び、（選んだ曲, アルバムの上限で選ばなかった曲の再生時間）を返す。

    年代を「多めにする」場合は、`playlist_selection.era_phases` の段階ごとに、上限のうちその段階の割合まで選ぶ。
    """
    cap_sec = None if request.duration_min is None else request.duration_min * 60.0
    chosen: list[tuple[Candidate, float]] = []
    seen_keys: set[str] = set()
    # 同じ候補が後の段階に再び現れるため、一度判断した候補は飛ばす。上限に収まらずに飛ばした曲は、
    # 後の段階で上限の残りが増えると収まるため、判断済みにしない
    visited: set[int] = set()
    total = 0.0
    limited_durations: list[float] = []
    for phase, percent in era_phases(ranked, request.era, defaults):
        phase_cap = None if cap_sec is None else cap_sec * percent / 100
        phase_count = None if request.track_count is None else share_count(request.track_count, percent)
        for candidate, closeness in phase:
            if candidate.track.id in visited:
                continue

            if phase_count is not None and len(chosen) >= phase_count:
                break

            duration = candidate.track.duration_sec or 0.0
            # 上限を超える曲は飛ばし、後ろの短い曲で埋められるか試す
            if phase_cap is not None and total + duration > phase_cap:
                continue

            visited.add(candidate.track.id)
            key = duplicate_key(candidate.track)
            if request.avoid_duplicates and key in seen_keys:
                continue

            if quota is not None and not quota.try_add(candidate.track):
                limited_durations.append(duration)
                continue

            seen_keys.add(key)
            chosen.append((candidate, closeness))
            total += duration

    return chosen, limited_durations


def _count_fitting(durations: list[float], request: CircleRequest, chosen: int, total: float) -> int:
    """条件のために選ばなかった曲のうち、選び終えた時点の上限にまだ収まる曲数を返す。

    曲数の上限まで選べた場合や、再生時間の残りに収まらない曲は、その条件を緩めても選ばれないため数えない。

    Args:
        durations: 選ばなかった曲の再生時間（不明な曲は 0 秒）。
        request: 生成条件。
        chosen: 選んだ曲数。
        total: 選んだ曲の再生時間の合計。
    """
    if request.track_count is not None and chosen >= request.track_count:
        return 0

    cap_sec = None if request.duration_min is None else request.duration_min * 60.0
    return sum(1 for d in durations if cap_sec is None or total + d <= cap_sec)
