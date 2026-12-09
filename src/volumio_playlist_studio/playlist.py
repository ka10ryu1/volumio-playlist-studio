"""プレイリストの選曲の条件・候補・生成結果の型と、雰囲気ごとの適合度、生成後の編集操作。

各作成方法（雰囲気と長さ・アーティスト・マップの円）が共有する。曲の選び方は `playlist_selection.py`、
曲順の決め方は `playlist_arrange.py` にある。
"""

from dataclasses import asdict, dataclass, field
from enum import StrEnum

from volumio_playlist_studio.config import PlaylistDefaults
from volumio_playlist_studio.eras import EraCondition, EraMode
from volumio_playlist_studio.models import Attribute, ClassificationResult, Genre, Mood, Track


class GenreMode(StrEnum):
    """ジャンルの指定方法。"""

    ALL = "all"
    ONLY = "only"
    MIX = "mix"


GENRE_MODE_LABELS: dict[GenreMode, str] = {
    GenreMode.ALL: "全ジャンル",
    GenreMode.ONLY: "指定ジャンルのみ",
    GenreMode.MIX: "指定ジャンルを混ぜる",
}


class ChildrenMode(StrEnum):
    """子供向けのアルバムの曲の扱い。子供向けかどうかは、Jev でアルバム単位に判定した結果を使う。"""

    EXCLUDE = "exclude"
    INCLUDE = "include"
    ONLY = "only"


CHILDREN_MODE_LABELS: dict[ChildrenMode, str] = {
    ChildrenMode.EXCLUDE: "除外する",
    ChildrenMode.INCLUDE: "含める",
    ChildrenMode.ONLY: "子供向けだけ",
}


class CreationMethod(StrEnum):
    """プレイリストの作成方法。保存する条件に記録し、作成方法ごとの満足度を比べるのに使う。"""

    MOOD = "mood"
    CIRCLE = "circle"
    ARTIST = "artist"


CREATION_METHOD_LABELS: dict[CreationMethod, str] = {
    CreationMethod.MOOD: "雰囲気と長さで選ぶ",
    CreationMethod.CIRCLE: "マップの円で選ぶ",
    CreationMethod.ARTIST: "アーティストで選ぶ",
}

# 雰囲気ごとに（属性, 重み, 目標値）を定める。適合度は 1 - |値 - 目標値| の重み付き平均。
# 先頭の属性を主属性とし、主属性が判定保留の曲はその雰囲気の候補にしない。
# 穏やかな夜（分類結果のムードとしてだけ使う）は、リラックス・入眠と選ばれる曲の差が小さかったため選曲では選べない
_MOOD_PROFILES: dict[Mood, tuple[tuple[Attribute, float, float], ...]] = {
    Mood.RELAX: ((Attribute.RELAXATION, 2.0, 1.0), (Attribute.ENERGY, 1.0, 0.25), (Attribute.CALMNESS, 1.0, 1.0)),
    Mood.FOCUS: ((Attribute.WORK_BGM, 2.0, 1.0), (Attribute.ENERGY, 1.0, 0.4), (Attribute.CALMNESS, 1.0, 0.7)),
    Mood.ENERGETIC: ((Attribute.ENERGY, 2.0, 1.0), (Attribute.PARTY, 1.0, 1.0), (Attribute.BRIGHTNESS, 1.0, 0.8)),
    # 明るさが主属性の雰囲気は、明るさを判定しないルールベースの結果では候補が出ない
    Mood.MORNING: ((Attribute.BRIGHTNESS, 2.0, 1.0), (Attribute.ENERGY, 1.0, 0.55), (Attribute.CALMNESS, 1.0, 0.6)),
    Mood.CAFE: ((Attribute.RELAXATION, 2.0, 0.7), (Attribute.ENERGY, 1.0, 0.4), (Attribute.BRIGHTNESS, 1.0, 0.7)),
    Mood.DRIVE: ((Attribute.ENERGY, 2.0, 0.7), (Attribute.BRIGHTNESS, 1.0, 0.7), (Attribute.PARTY, 1.0, 0.6)),
    Mood.WORKOUT: ((Attribute.PARTY, 2.0, 1.0), (Attribute.ENERGY, 2.0, 1.0), (Attribute.RELAXATION, 1.0, 0.0)),
    Mood.MELLOW: ((Attribute.BRIGHTNESS, 2.0, 0.0), (Attribute.ENERGY, 1.0, 0.3), (Attribute.CALMNESS, 1.0, 0.8)),
    Mood.SLEEP: ((Attribute.CALMNESS, 2.0, 1.0), (Attribute.ENERGY, 1.5, 0.0), (Attribute.RELAXATION, 1.0, 1.0)),
    Mood.NIGHT_CITY: ((Attribute.BRIGHTNESS, 2.0, 0.2), (Attribute.ENERGY, 1.5, 0.5), (Attribute.CALMNESS, 1.0, 0.4)),
    Mood.TENSE: ((Attribute.BRIGHTNESS, 2.0, 0.1), (Attribute.ENERGY, 2.0, 0.95), (Attribute.CALMNESS, 1.0, 0.0)),
}
# プレイリスト生成で選べる雰囲気（画面に並べる順）
PLAYLIST_MOODS: tuple[Mood, ...] = (*_MOOD_PROFILES, Mood.OMAKASE)
# 「おまかせ」では雰囲気で絞り込まず、全曲を同じ適合度として扱う
_OMAKASE_SUITABILITY = 0.6


REASON_UNCLASSIFIED = "判定保留・未分類"
REASON_UNSUITABLE = "雰囲気に合わない"
REASON_GENRE = "ジャンル条件に合わない"
REASON_CHILDREN = "子供向けの条件に合わない"
REASON_NO_DURATION = "再生時間が不明"
REASON_TOO_SHORT = "再生時間が短い"
REASON_DUPLICATE = "重複"
REASON_ALBUM_LIMIT = "同じアルバムの曲数の上限"
REASON_ERA = "指定した年代以外"
REASON_NO_YEAR = "年が不明"


@dataclass(frozen=True)
class PlaylistRequest:
    """プレイリストの生成条件。

    Attributes:
        duration_min: 目標の再生時間（分）。曲数を指定する場合は None。
        track_count: 曲数。再生時間を指定する場合は None。
        novelty: 0 で定番（過去のプレイリストによく入った曲）中心、1 で新しい発見（入ったことのない曲）中心。
        randomness: 0 で適合度順、1 で最もランダム。
        relaxed: 利用者が条件の緩和を選んだ場合 True。適合度の基準を下げる。
        children_mode: 子供向けのアルバムの曲の扱い。
        min_track_sec: この秒数より短い曲を除外する。0 なら除外しない。
        album_limit: 同じアルバムから選ぶ曲数の、CD 1 枚の場合の上限（N）。複数枚組の上限は
            `albums.album_track_limit` で求める。制限しない場合は None。
        era: タグの年に基づく年代の条件。指定しない場合は None。
    """

    mood: Mood
    duration_min: int | None = 60
    track_count: int | None = None
    genre_mode: GenreMode = GenreMode.ALL
    genres: tuple[Genre, ...] = ()
    novelty: float = 0.3
    randomness: float = 0.3
    avoid_same_artist: bool = True
    avoid_duplicates: bool = True
    smooth_order: bool = True
    seed: int = 0
    relaxed: bool = False
    children_mode: ChildrenMode = ChildrenMode.EXCLUDE
    min_track_sec: int = 0
    album_limit: int | None = None
    era: EraCondition | None = None

    def validate(self, defaults: PlaylistDefaults) -> None:
        """条件を検証する。

        Raises:
            ValueError: 条件が不正な場合。
        """
        if self.mood not in PLAYLIST_MOODS:
            raise ValueError("mood is not available for playlists")

        if (self.duration_min is None) == (self.track_count is None):
            raise ValueError("exactly one of duration_min and track_count must be set")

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
        validate_era(self.era, defaults, capped=True)

    def to_dict(self) -> dict[str, object]:
        """保存用の辞書に変換する。"""
        data = asdict(self)
        data["method"] = CreationMethod.MOOD.value
        data["mood"] = self.mood.value
        data["genre_mode"] = self.genre_mode.value
        data["genres"] = [g.value for g in self.genres]
        data["children_mode"] = self.children_mode.value
        data["era"] = None if self.era is None else self.era.to_dict()
        return data


@dataclass(frozen=True)
class Candidate:
    """選曲の候補。

    Attributes:
        classification: 生成に使う分類結果。未分類なら None。
        genre: 選曲に使うジャンル。人手で修正したジャンルがあればそれを優先する。
        usage_count: 保存済みプレイリストに入った回数。
        for_children: 子供向けのアルバムの曲なら True。Jev で未判定なら None。
    """

    track: Track
    classification: ClassificationResult | None
    genre: Genre | None
    usage_count: int = 0
    for_children: bool | None = None


@dataclass(frozen=True)
class SelectedTrack:
    """プレイリストに選ばれた曲。score は雰囲気への適合度（手動で追加した曲は None）。"""

    candidate: Candidate
    score: float | None
    added_manually: bool = False

    @property
    def track(self) -> Track:
        """楽曲。"""
        return self.candidate.track


@dataclass(frozen=True)
class Shortfall:
    """条件に合う曲が足りなかった場合の説明。

    Attributes:
        requested: 要求した再生時間（秒）または曲数。
        achieved: 実際に集まった再生時間（秒）または曲数。
        unit: `seconds` または `tracks`。
        excluded: 除外した理由ごとの曲数。
        suggestions: 利用者に提示する緩和案。
    """

    requested: float
    achieved: float
    unit: str
    excluded: dict[str, int]
    suggestions: list[str]


@dataclass(frozen=True)
class GenerationResult[R]:
    """プレイリストの生成結果。R は生成条件の型（作成方法ごとに異なる）。"""

    request: R
    tracks: list[SelectedTrack]
    shortfall: Shortfall | None
    warnings: list[str] = field(default_factory=list)

    @property
    def total_duration_sec(self) -> float:
        """再生時間の合計（再生時間が不明な曲は 0 として数える）。"""
        return total_duration(self.tracks)


def total_duration(tracks: list[SelectedTrack]) -> float:
    """再生時間の合計を返す。再生時間が不明な曲は 0 として数える。"""
    return sum(t.track.duration_sec or 0.0 for t in tracks)


def validate_min_track_sec(min_track_sec: int, defaults: PlaylistDefaults) -> None:
    """除外する短い曲の秒数を検証する。

    Raises:
        ValueError: 範囲外の場合。
    """
    if not 0 <= min_track_sec <= defaults.max_min_track_sec:
        raise ValueError("min_track_sec is out of range")


def validate_album_limit(album_limit: int | None, defaults: PlaylistDefaults) -> None:
    """同じアルバムの曲数の、CD 1 枚の場合の上限を検証する。None（制限しない）は常に正しい。

    Raises:
        ValueError: 範囲外の場合。
    """
    if album_limit is not None and not defaults.min_album_limit <= album_limit <= defaults.max_album_limit:
        raise ValueError("album_limit is out of range")


def validate_era(era: EraCondition | None, defaults: PlaylistDefaults, *, capped: bool) -> None:
    """年代の条件を検証する。None（指定しない）は常に正しい。

    Args:
        era: 年代の条件。
        defaults: 生成の制約。
        capped: 曲数か再生時間の上限を付けたかどうか。「多めにする」は上限の一部を指定した年代に割り当てるため、
            上限がなければ指定できない。

    Raises:
        ValueError: 条件が不正な場合。
    """
    if era is None:
        return

    era.validate(defaults)
    if era.mode == EraMode.PREFER and not capped:
        raise ValueError("era preference requires a cap")


def suitability(classification: ClassificationResult | None, mood: Mood) -> float | None:
    """分類結果の、雰囲気への適合度（0〜1）を返す。主属性が判定保留なら None。"""
    if mood == Mood.OMAKASE:
        return _OMAKASE_SUITABILITY

    if classification is None:
        return None

    profile = _MOOD_PROFILES[mood]
    primary = classification.attribute_value(profile[0][0])
    if primary is None:
        return None

    weighted = total_weight = 0.0
    for attribute, weight, target in profile:
        value = classification.attribute_value(attribute)
        if value is not None:
            weighted += weight * (1.0 - abs(value - target))
            total_weight += weight

    return weighted / total_weight


def primary_attribute(mood: Mood) -> Attribute | None:
    """雰囲気の主属性。「おまかせ」は None。"""
    profile = _MOOD_PROFILES.get(mood)
    return None if profile is None else profile[0][0]


def move_item(tracks: list[SelectedTrack], index: int, offset: int) -> list[SelectedTrack]:
    """曲を前後に移動した新しいリストを返す。範囲外への移動は端で止める。"""
    if not 0 <= index < len(tracks):
        raise IndexError("index out of range")

    result = list(tracks)
    item = result.pop(index)
    result.insert(max(0, min(len(result), index + offset)), item)
    return result


def remove_item(tracks: list[SelectedTrack], index: int) -> list[SelectedTrack]:
    """曲を除外した新しいリストを返す。"""
    if not 0 <= index < len(tracks):
        raise IndexError("index out of range")

    return tracks[:index] + tracks[index + 1 :]


def add_item(tracks: list[SelectedTrack], candidate: Candidate) -> list[SelectedTrack]:
    """曲を末尾に手動で追加した新しいリストを返す。

    Raises:
        ValueError: 同じ曲が既に含まれている場合。
    """
    if any(t.track.id == candidate.track.id for t in tracks):
        raise ValueError("track is already in the playlist")

    return [*tracks, SelectedTrack(candidate=candidate, score=None, added_manually=True)]
