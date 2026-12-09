"""タグの年に基づく年代の条件（issue #65）。

年代は音楽ファイルのタグから読んだ年（`Track.year`）で決める。タグの年は初出年か再発年かを区別できず、
CD の正確な発売日を表すとも限らないため、画面では「タグの年に基づく年代」として扱う。

- 「多めにする」: 曲数（または再生時間）の約 7 割を指定した年代から、残りをそれ以外から選ぶ（選ぶ順の組み立ては
  `playlist_selection.era_phases`）。年が不明な曲は指定した年代として扱わず、それ以外の候補に残す
- 「この年代だけ」: 指定した年代の曲だけに絞り込む。年が不明な曲は選ばない

年代は、10 年ごとの年代（1990 年代 = 1990〜1999 年）を複数選ぶか、開始年・終了年の範囲のどちらか一方で指定する。
"""

from collections import Counter
from collections.abc import Iterable
from dataclasses import dataclass
from enum import StrEnum

from volumio_playlist_studio.config import PlaylistDefaults
from volumio_playlist_studio.models import Track

_DECADE = 10


class EraMode(StrEnum):
    """年代の指定方法。指定しない場合は、条件そのものを None にする。"""

    PREFER = "prefer"
    ONLY = "only"


ERA_MODE_LABELS: dict[EraMode, str] = {
    EraMode.PREFER: "多めにする",
    EraMode.ONLY: "この年代だけ",
}


def decade_of(year: int) -> int:
    """年が属する年代（1994 年なら 1990）。"""
    return year // _DECADE * _DECADE


@dataclass(frozen=True)
class EraCondition:
    """年代の条件。

    Attributes:
        mode: 指定した年代を多めにするか、指定した年代だけにするか。
        decades: 指定した年代（各年代の最初の年。1990 年代なら 1990）。年の範囲で指定する場合は空。
        year_from: 年の範囲で指定する場合の開始年。年代で指定する場合は None。
        year_to: 年の範囲で指定する場合の終了年（この年を含む）。年代で指定する場合は None。
    """

    mode: EraMode
    decades: tuple[int, ...] = ()
    year_from: int | None = None
    year_to: int | None = None

    @property
    def by_range(self) -> bool:
        """年の範囲で指定したかどうか。"""
        return self.year_from is not None or self.year_to is not None

    def validate(self, defaults: PlaylistDefaults) -> None:
        """条件を検証する。年代と年の範囲は、どちらか一方だけを指定する。

        Raises:
            ValueError: 条件が不正な場合。
        """
        if self.by_range:
            if self.decades:
                raise ValueError("decades and year range must not be set together")

            if self.year_from is None or self.year_to is None:
                raise ValueError("both year_from and year_to must be set")

            if not defaults.min_era_year <= self.year_from <= self.year_to <= defaults.max_era_year:
                raise ValueError("year range is out of range or reversed")

            return

        if not self.decades:
            raise ValueError("decades or year range must be specified")

        if any(d % _DECADE or not defaults.min_era_year <= d <= defaults.max_era_year for d in self.decades):
            raise ValueError("decade is invalid")

    def matches(self, year: int | None) -> bool:
        """年が指定した年代に含まれるかどうか。年が不明なら False（どの年代としても扱わない）。"""
        if year is None:
            return False

        if self.year_from is not None and self.year_to is not None:
            return self.year_from <= year <= self.year_to

        return decade_of(year) in self.decades

    def to_dict(self) -> dict[str, object]:
        """保存用の辞書に変換する。"""
        return {
            "mode": self.mode.value,
            "decades": list(self.decades),
            "year_from": self.year_from,
            "year_to": self.year_to,
        }


def era_span_label(era: EraCondition) -> str:
    """指定した年代の短い表示（「1990・2000 年代」「1985〜1994 年」）。"""
    if era.year_from is not None and era.year_to is not None:
        if era.year_from == era.year_to:
            return f"{era.year_from} 年"

        return f"{era.year_from}〜{era.year_to} 年"

    return f"{'・'.join(str(d) for d in sorted(era.decades))} 年代"


def era_label(era: EraCondition) -> str:
    """年代の条件の短い表示（「1990・2000 年代を多め」「1985〜1994 年だけ」）。"""
    suffix = "を多め" if era.mode == EraMode.PREFER else "だけ"
    return f"{era_span_label(era)}{suffix}"


@dataclass(frozen=True)
class DecadeCounts:
    """年代ごとの曲数。

    Attributes:
        by_decade: 年代ごとの曲数。ライブラリに曲がある年代を、数える曲がない年代（0 曲）も含めて古い順に並べる。
        unknown: 年が不明な曲数。
    """

    by_decade: dict[int, int]
    unknown: int


def decade_counts(tracks: Iterable[Track], library: Iterable[Track], defaults: PlaylistDefaults) -> DecadeCounts:
    """曲を年代ごとに数える。

    条件に指定できない年（`PlaylistDefaults.min_era_year`〜`max_era_year` の外。タグの誤りなど）は、
    どの年代にも数えず、年代の選択肢にもしない。

    Args:
        tracks: 数える曲（ほかの条件に合う候補など）。
        library: 年代の選択肢を決める曲（ライブラリ全体）。ほかの条件を変えても選択肢が増減しないようにするため。
        defaults: 生成の制約。
    """
    decades = sorted({decade_of(t.year) for t in library if t.year is not None and _selectable(t.year, defaults)})
    counts: Counter[int] = Counter()
    unknown = 0
    for track in tracks:
        if track.year is None:
            unknown += 1
        else:
            counts[decade_of(track.year)] += 1

    return DecadeCounts({d: counts[d] for d in decades}, unknown)


def _selectable(year: int, defaults: PlaylistDefaults) -> bool:
    return defaults.min_era_year <= year <= defaults.max_era_year


@dataclass(frozen=True)
class EraBreakdown:
    """選んだ曲のうち、指定した年代の曲・それ以外の年代の曲・年が不明な曲の内訳。

    Attributes:
        matched: 指定した年代の曲数。
        others: 年が分かり、指定した年代以外の曲数。
        unknown: 年が不明な曲数。
        matched_sec: 指定した年代の曲の再生時間の合計（再生時間が不明な曲は 0 秒として数える）。
        total_sec: すべての曲の再生時間の合計（同上）。
    """

    matched: int
    others: int
    unknown: int
    matched_sec: float
    total_sec: float


def era_breakdown(tracks: Iterable[Track], era: EraCondition) -> EraBreakdown:
    """選んだ曲を、指定した年代・それ以外の年代・年が不明に分けて数える。"""
    matched = others = unknown = 0
    matched_sec = total_sec = 0.0
    for track in tracks:
        duration = track.duration_sec or 0.0
        total_sec += duration
        if track.year is None:
            unknown += 1
        elif era.matches(track.year):
            matched += 1
            matched_sec += duration
        else:
            others += 1

    return EraBreakdown(matched, others, unknown, matched_sec, total_sec)


def share_count(count: int, percent: int) -> int:
    """曲数のうち、割合（%）に当たる曲数を四捨五入で求める（15 曲の 70% は 11 曲）。"""
    # 浮動小数点の誤差で 0.5 の切り上げがずれないよう、整数で計算する
    return (count * percent + 50) // 100
