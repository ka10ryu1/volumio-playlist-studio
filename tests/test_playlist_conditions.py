"""プレイリスト作成画面で、生成時の条件の説明と、入力中の条件との比較のテスト。"""

from collections.abc import Callable
from dataclasses import replace

import pytest
from conftest import ClassificationFactory, TrackFactory
from hypothesis import HealthCheck, given, settings
from hypothesis import strategies as st

from volumio_playlist_studio.artist_playlist import ArtistRequest
from volumio_playlist_studio.config import PlaylistDefaults
from volumio_playlist_studio.eras import EraCondition, EraMode
from volumio_playlist_studio.gui.views.playlist_conditions import (
    Request,
    condition_items,
    condition_summary,
    unapplied_changes,
)
from volumio_playlist_studio.models import ClassificationSource, Genre, Mood
from volumio_playlist_studio.mood_map import CircleRequest
from volumio_playlist_studio.playlist import Candidate, ChildrenMode, GenreMode, PlaylistRequest
from volumio_playlist_studio.playlist_selection import generate_playlist

DEFAULTS = PlaylistDefaults()
SOURCE = ClassificationSource.JEV_THEN_RULES


def changes(
    generated: Request, current: Request | None, current_source: ClassificationSource = SOURCE
) -> list[str] | None:
    return unapplied_changes(generated, SOURCE, current, current_source)


def test_same_conditions_are_applied() -> None:
    request = PlaylistRequest(Mood.RELAX, duration_min=60, seed=5)
    assert changes(request, replace(request)) is None


@pytest.mark.parametrize(
    ("change", "expected"),
    [
        (lambda r: replace(r, mood=Mood.FOCUS), ["雰囲気"]),
        (lambda r: replace(r, duration_min=None, track_count=10), ["長さ"]),
        (lambda r: replace(r, duration_min=90), ["長さ"]),
        (lambda r: replace(r, genre_mode=GenreMode.ONLY, genres=(Genre.ROCK,)), ["ジャンル"]),
        (lambda r: replace(r, children_mode=ChildrenMode.INCLUDE), ["子供向けの曲"]),
        (lambda r: replace(r, min_track_sec=30), ["短い曲を除外"]),
        (lambda r: replace(r, album_limit=2), ["同じアルバムの曲数の上限"]),
        (lambda r: replace(r, era=EraCondition(EraMode.PREFER, decades=(1990,))), ["年代"]),
        (lambda r: replace(r, novelty=0.8), ["選曲の意外性"]),
        (lambda r: replace(r, randomness=0.9), ["ランダム性"]),
        (lambda r: replace(r, avoid_same_artist=False), ["同じアーティストの連続を避ける"]),
        (lambda r: replace(r, avoid_duplicates=False), ["同じ曲の重複を避ける"]),
        (lambda r: replace(r, smooth_order=False), ["曲順を自然につなぐ"]),
        (lambda r: replace(r, seed=6), ["seed"]),
    ],
)
def test_each_condition_that_affects_selection_is_reported(
    change: Callable[[PlaylistRequest], PlaylistRequest], expected: list[str]
) -> None:
    generated = PlaylistRequest(Mood.RELAX, duration_min=60, seed=5)

    assert changes(generated, change(generated)) == expected


def test_classification_source_change_is_reported() -> None:
    request = PlaylistRequest(Mood.RELAX)
    assert changes(request, request, ClassificationSource.RULES) == ["分類結果"]


def test_genres_are_ignored_when_all_genres_are_used() -> None:
    generated = PlaylistRequest(Mood.RELAX, genre_mode=GenreMode.ALL, genres=(Genre.ROCK,))
    # 「全ジャンル」では無効にしたジャンル選択の値は使われない
    assert changes(generated, replace(generated, genres=())) is None
    assert changes(generated, replace(generated, genres=(Genre.JAZZ,))) is None
    # ジャンルを使う設定にすると、選んだジャンルの違いも選曲に効く
    only = replace(generated, genre_mode=GenreMode.MIX)
    assert changes(only, replace(only, genres=(Genre.JAZZ,))) == ["ジャンル"]


def test_genre_order_matters_only_when_mixing() -> None:
    only = PlaylistRequest(Mood.RELAX, genre_mode=GenreMode.ONLY, genres=(Genre.ROCK, Genre.JAZZ))
    # 指定ジャンルのみでは、選び直して順序が変わっても選ばれる曲は同じ
    assert changes(only, replace(only, genres=(Genre.JAZZ, Genre.ROCK))) is None
    # 混ぜる場合は、指定した順に交互に取り出すため順序も選曲に効く
    mix = replace(only, genre_mode=GenreMode.MIX)
    assert changes(mix, replace(mix, genres=(Genre.JAZZ, Genre.ROCK))) == ["ジャンル"]
    circle = CircleRequest(Mood.RELAX, radius=0.25, genre_mode=GenreMode.ONLY, genres=(Genre.ROCK, Genre.JAZZ))
    assert changes(circle, replace(circle, genres=(Genre.JAZZ, Genre.ROCK))) is None


def test_seed_is_ignored_without_randomness() -> None:
    generated = PlaylistRequest(Mood.RELAX, randomness=0.0, seed=5)
    assert changes(generated, replace(generated, seed=6)) is None
    assert "seed" not in dict(condition_items(generated, SOURCE))
    # ランダム性を上げると seed も使うが、変えた項目として挙げるのはランダム性
    assert changes(generated, replace(generated, randomness=0.1, seed=6)) == ["ランダム性"]


@settings(max_examples=20, deadline=None, suppress_health_check=[HealthCheck.function_scoped_fixture])
@given(seed_a=st.integers(0, 1_000_000), seed_b=st.integers(0, 1_000_000), novelty=st.sampled_from([0.0, 0.3, 1.0]))
def test_seed_does_not_change_selection_without_randomness(
    make_track: TrackFactory, make_classification: ClassificationFactory, seed_a: int, seed_b: int, novelty: float
) -> None:
    # 比較で seed を無視する根拠: ランダム性 0 なら seed によらず同じ曲・同じ順序になる
    candidates = [
        Candidate(
            make_track(),
            make_classification(relaxation=0.5 + i * 0.02, energy=0.2, calmness=0.8),
            Genre.POP,
            usage_count=i % 3,
        )
        for i in range(20)
    ]
    request = PlaylistRequest(Mood.RELAX, duration_min=None, track_count=8, novelty=novelty, randomness=0.0)

    tracks_a = generate_playlist(candidates, replace(request, seed=seed_a), DEFAULTS).tracks
    tracks_b = generate_playlist(candidates, replace(request, seed=seed_b), DEFAULTS).tracks

    assert len(tracks_a) == 8
    assert [t.track.id for t in tracks_a] == [t.track.id for t in tracks_b]
    assert changes(replace(request, seed=seed_a), replace(request, seed=seed_b)) is None


def test_relaxation_is_not_compared_but_shown_in_summary() -> None:
    generated = PlaylistRequest(Mood.RELAX, duration_min=60, relaxed=True)
    # 条件の緩和は生成後に選ぶ操作で、入力欄にはないため未反映として扱わない
    assert changes(generated, replace(generated, relaxed=False)) is None
    assert condition_summary(generated) == "雰囲気と長さで選ぶ・リラックス・再生時間 60 分・全ジャンル・条件を緩和"


def test_circle_without_cap_ignores_preferences_and_seed() -> None:
    generated = CircleRequest(Mood.RELAX, radius=0.25, novelty=0.3, randomness=0.3, seed=1)
    current = replace(generated, novelty=0.9, randomness=0.0, seed=2)

    # 上限がなければ円の中を全部選ぶため、意外性・ランダム性・seed は選曲に使われない
    assert changes(generated, current) is None
    labels = [label for label, _ in condition_items(generated, SOURCE)]
    assert not {"選曲の意外性", "ランダム性", "seed"} & set(labels)
    assert condition_summary(generated) == "マップの円で選ぶ・リラックス周辺・半径 2.5・上限 なし・全ジャンル"


def test_circle_with_cap_compares_preferences() -> None:
    generated = CircleRequest(Mood.RELAX, radius=0.25, track_count=5, novelty=0.3, seed=1)
    assert changes(generated, replace(generated, novelty=0.9)) == ["選曲の意外性"]
    assert changes(generated, replace(generated, radius=0.3)) == ["円の大きさ（半径）"]
    assert changes(generated, replace(generated, mood=Mood.FOCUS)) == ["円の中心"]
    # 上限を外して意外性などを使わなくなった場合は、上限の変更として挙げる
    assert changes(generated, replace(generated, track_count=None)) == ["上限"]


def test_artist_order_and_case_do_not_matter() -> None:
    generated = ArtistRequest(artists=("Alpha", "Beta"), duration_min=60)
    assert changes(generated, replace(generated, artists=("Beta", "Alpha"))) is None
    assert changes(generated, replace(generated, artists=("beta ", "ALPHA"))) is None
    assert changes(generated, replace(generated, artists=("Alpha", "Gamma"))) == ["アーティスト"]


def test_single_artist_ignores_same_artist_setting() -> None:
    generated = ArtistRequest(artists=("Alpha",), duration_min=60, avoid_same_artist=True)
    # アーティストが 1 組なら連続は避けようがないため、設定の違いは選曲に影響しない
    assert changes(generated, replace(generated, avoid_same_artist=False)) is None
    assert "同じアーティストの連続を避ける" not in dict(condition_items(generated, SOURCE))
    assert changes(generated, replace(generated, artists=("Alpha", "Beta"))) == ["アーティスト"]


def test_method_switch_and_incomplete_input_are_reported() -> None:
    generated = PlaylistRequest(Mood.RELAX, duration_min=60)
    switched = ArtistRequest(artists=("Alpha",), mood=Mood.RELAX, duration_min=60)

    assert changes(generated, switched) == ["作成方法"]
    # 入力が足りず条件を組み立てられない場合も、反映済みとは扱わない（変わった項目は特定しない）
    assert changes(generated, None) == []


def test_condition_items_describe_generation() -> None:
    request = ArtistRequest(
        artists=("Alpha", "Beta", "Gamma"),
        mood=Mood.FOCUS,
        duration_min=None,
        track_count=12,
        genre_mode=GenreMode.ONLY,
        genres=(Genre.ROCK, Genre.JAZZ),
        min_track_sec=30,
        seed=42,
    )

    assert dict(condition_items(request, ClassificationSource.RULES)) == {
        "作成方法": "アーティストで選ぶ",
        "アーティスト": "Alpha、Beta、Gamma",
        "雰囲気": "集中・作業",
        "長さ": "12 曲",
        "年代": "指定しない",
        "ジャンル": "指定ジャンルのみ（ロック、ジャズ）",
        "子供向けの曲": "除外する",
        "短い曲を除外": "30 秒未満",
        "同じアルバムの曲数の上限": "制限しない",
        "選曲の意外性": "0.3",
        "ランダム性": "0.3",
        "同じアーティストの連続を避ける": "する",
        "同じ曲の重複を避ける": "する",
        "曲順を自然につなぐ": "する",
        "seed": "42",
        "分類結果": "ルールベースのみ（タグ＋音響特徴量）",
    }
    assert (
        condition_summary(request)
        == "アーティストで選ぶ・Alpha・Beta ほか 1 組（集中・作業）・12 曲・指定ジャンルのみ（ロック、ジャズ）"
    )


@pytest.mark.parametrize(
    ("album_limit", "expected"),
    [
        (3, "CD 1 枚 3 曲（2 枚組 4 曲・3 枚組 5 曲）"),
        (1, "CD 1 枚 1 曲（2 枚組 1 曲・3 枚組 1 曲）"),
        (4, "CD 1 枚 4 曲（2 枚組 6 曲・3 枚組 8 曲）"),
    ],
)
def test_album_limit_is_described_with_multi_disc_totals(album_limit: int, expected: str) -> None:
    request = CircleRequest(Mood.RELAX, radius=0.25, album_limit=album_limit)

    assert dict(condition_items(request, None))["同じアルバムの曲数の上限"] == expected
    assert condition_summary(request) == (
        "マップの円で選ぶ・リラックス周辺・半径 2.5・上限 なし・全ジャンル・"
        f"同じアルバムは CD 1 枚 {album_limit} 曲まで"
    )


def test_album_limit_change_is_reported_for_each_method() -> None:
    requests: list[Request] = [
        PlaylistRequest(Mood.RELAX, duration_min=60, album_limit=2),
        CircleRequest(Mood.RELAX, radius=0.25, album_limit=2),
        ArtistRequest(artists=("Alpha",), duration_min=60, album_limit=2),
    ]
    for generated in requests:
        assert changes(generated, replace(generated)) is None
        assert changes(generated, replace(generated, album_limit=3)) == ["同じアルバムの曲数の上限"]
        assert changes(generated, replace(generated, album_limit=None)) == ["同じアルバムの曲数の上限"]


def test_era_is_described_and_compared_for_each_method() -> None:
    era = EraCondition(EraMode.PREFER, decades=(1990, 2000))
    requests: list[Request] = [
        PlaylistRequest(Mood.RELAX, duration_min=60, era=era),
        CircleRequest(Mood.RELAX, radius=0.25, track_count=10, era=era),
        ArtistRequest(artists=("Alpha",), duration_min=60, era=era),
    ]
    for generated in requests:
        assert dict(condition_items(generated, None))["年代"] == "1990・2000 年代を多め（タグの年）"
        assert "・1990・2000 年代を多め・全ジャンル" in condition_summary(generated)
        # 年代の選択の順序だけの違いは、選ばれる曲に影響しないため反映済みとする
        assert changes(generated, replace(generated, era=replace(era, decades=(2000, 1990)))) is None
        assert changes(generated, replace(generated, era=replace(era, mode=EraMode.ONLY))) == ["年代"]
        assert changes(
            generated, replace(generated, era=EraCondition(EraMode.PREFER, year_from=1990, year_to=2009))
        ) == ["年代"]
        assert changes(generated, replace(generated, era=None)) == ["年代"]


@pytest.mark.parametrize(
    ("era", "expected"),
    [
        (EraCondition(EraMode.ONLY, decades=(1980,)), "1980 年代だけ（タグの年）"),
        (EraCondition(EraMode.ONLY, year_from=1985, year_to=1994), "1985〜1994 年だけ（タグの年）"),
        (EraCondition(EraMode.PREFER, year_from=1999, year_to=1999), "1999 年を多め（タグの年）"),
    ],
)
def test_era_labels(era: EraCondition, expected: str) -> None:
    assert dict(condition_items(PlaylistRequest(Mood.RELAX, era=era), None))["年代"] == expected
