"""選んだ曲の曲順を決める。

エネルギー感とリラックス度が急に変わらないよう近い曲を順につなぎ、同じアーティストの連続を避ける。
作成方法によらず、選び終えた曲の並べ替えにだけ使う（雰囲気と長さ・アーティストは `playlist_selection.py`、
マップの円は `mood_map.py` から呼ぶ）。
"""

import numpy as np

from volumio_playlist_studio.models import Attribute, Mood
from volumio_playlist_studio.playlist import SelectedTrack

# 曲順を決めるとき、判定保留の属性はこの値とみなす
_NEUTRAL_VALUE = 0.5
# 最後に向けて落ち着かせる雰囲気
_WIND_DOWN_MOODS = frozenset({Mood.RELAX, Mood.SLEEP})


def arrange(
    tracks: list[SelectedTrack], mood: Mood | None, *, smooth_order: bool, avoid_same_artist: bool
) -> tuple[list[SelectedTrack], list[str]]:
    """選んだ曲の曲順を決め、（曲順, 警告）を返す。

    Args:
        tracks: 選んだ曲。
        mood: 雰囲気。最後に向けて落ち着かせるかどうかの判断に使う。None なら落ち着かせない。
        smooth_order: エネルギー感などが急に変わらないよう並べるかどうか。
        avoid_same_artist: 同じアーティストの連続を避けるかどうか。
    """
    warnings: list[str] = []
    ordered = _smooth_order(tracks, mood) if smooth_order else list(tracks)
    if avoid_same_artist and not _separate_artists(ordered):
        warnings.append("同じアーティストの曲が多く、連続を避けきれない箇所があります。")

    return ordered, warnings


def _smooth_order(tracks: list[SelectedTrack], mood: Mood | None) -> list[SelectedTrack]:
    """エネルギー感とリラックス度が急に変わらないよう、近い曲を順につなぐ。

    エネルギー感が最も低い曲から始めて、まだ使っていない最も近い曲を次に選ぶ（最近傍法）。
    これにより全体としてエネルギー感が徐々に上がる並びになる。リラックス・入眠では逆順にし、
    終盤に向けて落ち着いていく並びにする。
    """
    if len(tracks) <= 1:
        return list(tracks)

    def point(t: SelectedTrack) -> tuple[float, float]:
        c = t.candidate.classification
        energy = None if c is None else c.attribute_value(Attribute.ENERGY)
        relaxation = None if c is None else c.attribute_value(Attribute.RELAXATION)
        return (_NEUTRAL_VALUE if energy is None else energy, _NEUTRAL_VALUE if relaxation is None else relaxation)

    # 円で選ぶ場合は数千曲になり得るため、距離の計算は numpy でまとめて行う（曲数の 2 乗の計算量は変わらない）
    points = np.array([point(t) for t in tracks], dtype=np.float64)
    track_ids = np.array([t.track.id for t in tracks])
    used = np.zeros(len(tracks), dtype=bool)
    current = min(range(len(tracks)), key=lambda i: (points[i, 0], track_ids[i]))
    order = [current]
    used[current] = True
    for _ in range(len(tracks) - 1):
        gaps = np.abs(points[:, 0] - points[current, 0]) + np.abs(points[:, 1] - points[current, 1])
        gaps[used] = np.inf
        # 距離が同じ曲が複数あれば、ID の小さい曲を選ぶ
        nearest = np.flatnonzero(gaps == gaps.min())
        current = int(nearest[np.argmin(track_ids[nearest])])
        order.append(current)
        used[current] = True

    ordered = [tracks[i] for i in order]
    if mood in _WIND_DOWN_MOODS:
        ordered.reverse()

    return ordered


def _same_artist(a: SelectedTrack, b: SelectedTrack) -> bool:
    # アーティスト不明の曲どうしは同じアーティストとみなさない
    return (
        a.track.artist is not None
        and b.track.artist is not None
        and (a.track.artist.casefold() == b.track.artist.casefold())
    )


def _separate_artists(tracks: list[SelectedTrack]) -> bool:
    """同じアーティストが連続する箇所を、後ろの曲と入れ替えて解消する。

    Returns:
        連続をすべて解消できたら True。
    """
    for i in range(1, len(tracks)):
        if not _same_artist(tracks[i - 1], tracks[i]):
            continue

        for j in range(i + 1, len(tracks)):
            if not _same_artist(tracks[i - 1], tracks[j]):
                tracks.insert(i, tracks.pop(j))
                break

    return all(not _same_artist(tracks[i - 1], tracks[i]) for i in range(1, len(tracks)))
