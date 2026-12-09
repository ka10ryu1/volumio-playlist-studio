"""タグの年に基づく年代の条件（issue #65）のテスト。

条件そのもの（`eras.py`）と、雰囲気・マップの円・アーティストの各作成方法の選曲での扱いを検証する。
"""

import json
from collections import Counter
from collections.abc import Callable
from dataclasses import replace
from typing import Any

import pytest
from conftest import ClassificationFactory, TrackFactory
from hypothesis import given, settings
from hypothesis import strategies as st

from volumio_playlist_studio.artist_playlist import ArtistRequest, eligible_artist_candidates, generate_artist_playlist
from volumio_playlist_studio.config import PlaylistDefaults
from volumio_playlist_studio.eras import (
    EraCondition,
    EraMode,
    decade_counts,
    era_breakdown,
    era_label,
    share_count,
)
from volumio_playlist_studio.models import Genre, Mood, TitleSource, Track
from volumio_playlist_studio.mood_map import (
    MOOD_POSITIONS,
    CircleRequest,
    circle_candidates,
    generate_circle_playlist,
    select_circle_tracks,
)
from volumio_playlist_studio.playlist import (
    REASON_ERA,
    REASON_NO_YEAR,
    Candidate,
    GenreMode,
    PlaylistRequest,
    SelectedTrack,
)
from volumio_playlist_studio.playlist_selection import eligible_candidates, generate_playlist

DEFAULTS = PlaylistDefaults()
NINETIES = EraCondition(EraMode.PREFER, decades=(1990,))
NINETIES_ONLY = EraCondition(EraMode.ONLY, decades=(1990,))

Maker = Callable[..., Candidate]


@pytest.fixture
def song(make_track: TrackFactory, make_classification: ClassificationFactory) -> Maker:
    """年と、リラックスへの適合度（fit が大きいほど高い）を指定した曲の候補を作る。"""

    def _make(year: int | None, fit: float = 0.9, **track_overrides: object) -> Candidate:
        classification = make_classification(relaxation=fit, energy=0.25, calmness=fit)
        return Candidate(make_track(year=year, **track_overrides), classification, classification.genre)

    return _make


@pytest.fixture
def placed(make_track: TrackFactory, make_classification: ClassificationFactory) -> Maker:
    """リラックスの位置から、中心からのずれ（gap）だけ明るさをずらした位置に、年を指定した曲を置く。"""
    center = MOOD_POSITIONS[Mood.RELAX]

    def _make(year: int | None, gap: float = 0.0, **track_overrides: object) -> Candidate:
        classification = make_classification(engine="jev", brightness=center.x + gap, energy=center.y)
        return Candidate(make_track(year=year, **track_overrides), classification, Genre.POP)

    return _make


def years(tracks: list[SelectedTrack]) -> list[int | None]:
    return [t.track.year for t in tracks]


def in_nineties(tracks: list[SelectedTrack]) -> int:
    return sum(1 for t in tracks if t.track.year is not None and 1990 <= t.track.year <= 1999)


# --- 条件そのもの ---


@pytest.mark.parametrize(
    ("year", "expected"),
    [(1989, False), (1990, True), (1999, True), (2000, False), (None, False)],
)
def test_decade_includes_its_ten_years_and_unknown_year_never_matches(year: int | None, expected: bool) -> None:
    assert NINETIES.matches(year) is expected


@pytest.mark.parametrize(
    ("year", "expected"),
    [(1984, False), (1985, True), (1994, True), (1995, False), (None, False)],
)
def test_year_range_includes_both_ends(year: int | None, expected: bool) -> None:
    assert EraCondition(EraMode.ONLY, year_from=1985, year_to=1994).matches(year) is expected


@pytest.mark.parametrize(
    ("kwargs", "message"),
    [
        ({}, "decades or year range must be specified"),
        ({"decades": (1990,), "year_from": 1990, "year_to": 1999}, "must not be set together"),
        ({"year_from": 1990}, "both year_from and year_to must be set"),
        ({"year_to": 1999}, "both year_from and year_to must be set"),
        ({"year_from": 2000, "year_to": 1999}, "out of range or reversed"),
        ({"decades": (1995,)}, "decade is invalid"),
        ({"decades": (990,)}, "decade is invalid"),
        ({"year_from": 999, "year_to": 1999}, "out of range or reversed"),
        ({"year_from": 1990, "year_to": 10000}, "out of range or reversed"),
    ],
)
def test_invalid_era_is_rejected(kwargs: dict[str, Any], message: str) -> None:
    with pytest.raises(ValueError, match=message):
        EraCondition(EraMode.PREFER, **kwargs).validate(DEFAULTS)


@pytest.mark.parametrize(
    "era",
    [
        EraCondition(EraMode.PREFER, decades=(1000, 9990)),
        EraCondition(EraMode.ONLY, year_from=1999, year_to=1999),
        EraCondition(EraMode.ONLY, year_from=1000, year_to=9999),
    ],
)
def test_valid_era_is_accepted(era: EraCondition) -> None:
    era.validate(DEFAULTS)


def test_era_labels() -> None:
    assert era_label(EraCondition(EraMode.PREFER, decades=(2000, 1990))) == "1990・2000 年代を多め"
    assert era_label(EraCondition(EraMode.ONLY, year_from=1985, year_to=1994)) == "1985〜1994 年だけ"


@pytest.mark.parametrize(("count", "expected"), [(15, 11), (10, 7), (3, 2), (2, 1), (1, 1), (200, 140)])
def test_share_count_rounds_half_up(count: int, expected: int) -> None:
    assert share_count(count, 70) == expected


def test_decade_counts_list_library_decades_including_empty_ones(make_track: TrackFactory) -> None:
    library = [make_track(year=y) for y in (1975, 1979, 1994, 2003, None, 0)]
    counted = [library[0], library[3], library[4]]

    counts = decade_counts(counted, library, DEFAULTS)

    # 1990 年代は数える曲がないが、ライブラリにあるため 0 曲として残す。指定できない年（0 年）は選択肢にしない。
    # ライブラリにない 1980 年代は選択肢にしない
    assert counts.by_decade == {1970: 1, 1990: 0, 2000: 1}
    assert counts.unknown == 1


def test_era_breakdown_separates_unknown_years(make_track: TrackFactory) -> None:
    tracks = [
        make_track(year=1991, duration_sec=100.0),
        make_track(year=1999, duration_sec=None),
        make_track(year=2001, duration_sec=200.0),
        make_track(year=None, duration_sec=100.0),
    ]

    counts = era_breakdown(tracks, NINETIES)

    assert (counts.matched, counts.others, counts.unknown) == (2, 1, 1)
    assert (counts.matched_sec, counts.total_sec) == (100.0, 400.0)


def test_era_is_saved_in_conditions() -> None:
    request = PlaylistRequest(Mood.RELAX, era=EraCondition(EraMode.ONLY, year_from=1985, year_to=1994))

    data = json.loads(json.dumps(request.to_dict()))

    assert data["era"] == {"mode": "only", "decades": [], "year_from": 1985, "year_to": 1994}
    assert json.loads(json.dumps(PlaylistRequest(Mood.RELAX).to_dict()))["era"] is None
    circle = CircleRequest(Mood.RELAX, radius=0.25, track_count=5, era=NINETIES).to_dict()
    assert json.loads(json.dumps(circle))["era"] == {
        "mode": "prefer",
        "decades": [1990],
        "year_from": None,
        "year_to": None,
    }


def test_request_with_invalid_era_is_rejected(song: Maker) -> None:
    request = PlaylistRequest(Mood.RELAX, era=EraCondition(EraMode.ONLY))

    with pytest.raises(ValueError, match="decades or year range"):
        generate_playlist([song(1990)], request, DEFAULTS)


# --- 雰囲気と長さで選ぶ ---


def test_only_selects_tracks_of_era_and_explains_shortfall(song: Maker) -> None:
    library = [song(1995), song(1992), song(1988), song(2001), song(None)]
    request = PlaylistRequest(Mood.RELAX, duration_min=None, track_count=4, era=NINETIES_ONLY)

    result = generate_playlist(library, request, DEFAULTS)

    # 範囲外の曲を自動で混ぜず、不足を説明する
    assert Counter(years(result.tracks)) == Counter([1992, 1995])
    assert result.shortfall is not None
    assert result.shortfall.excluded[REASON_ERA] == 2
    assert result.shortfall.excluded[REASON_NO_YEAR] == 1
    assert any("年代を追加するか" in s and "多めにする" in s for s in result.shortfall.suggestions)


def test_only_with_year_range(song: Maker) -> None:
    library = [song(1984), song(1985), song(1994), song(1995)]
    era = EraCondition(EraMode.ONLY, year_from=1985, year_to=1994)
    request = PlaylistRequest(Mood.RELAX, duration_min=None, track_count=2, era=era)

    assert Counter(years(generate_playlist(library, request, DEFAULTS).tracks)) == Counter([1985, 1994])


def test_only_counts_tracks_failing_other_conditions_by_their_own_reason(song: Maker) -> None:
    # 雰囲気に合わない年代外の曲は、雰囲気の理由で数える（年代の理由は、ほかの条件に合う曲だけ）
    library = [song(1995), song(2001, fit=0.1)]
    request = PlaylistRequest(Mood.RELAX, duration_min=None, track_count=2, era=NINETIES_ONLY)

    shortfall = generate_playlist(library, request, DEFAULTS).shortfall

    assert shortfall is not None
    assert REASON_ERA not in shortfall.excluded


def test_prefer_takes_about_seventy_percent_from_era_in_suitability_order(song: Maker) -> None:
    nineties = [song(1990 + i, fit=0.95 - i * 0.02) for i in range(10)]
    others = [song(2000 + i, fit=0.99 - i * 0.01) for i in range(10)]
    request = PlaylistRequest(
        Mood.RELAX, duration_min=None, track_count=10, randomness=0.0, novelty=0.5, smooth_order=False, era=NINETIES
    )

    result = generate_playlist([*nineties, *others], request, DEFAULTS)

    # 10 曲の 7 割（7 曲）を 1990 年代から、残りをそれ以外から、それぞれ適合度の高い順に選ぶ
    assert len(result.tracks) == 10
    assert sorted(y for y in years(result.tracks) if y is not None and y < 2000) == list(range(1990, 1997))
    assert sorted(y for y in years(result.tracks) if y is not None and y >= 2000) == [2000, 2001, 2002]
    assert result.shortfall is None


def test_prefer_treats_unknown_year_as_other_candidate(song: Maker) -> None:
    library = [*(song(1995) for _ in range(10)), *(song(None, fit=0.99) for _ in range(10))]
    request = PlaylistRequest(Mood.RELAX, duration_min=None, track_count=10, randomness=0.0, era=NINETIES)

    tracks = generate_playlist(library, request, DEFAULTS).tracks

    assert in_nineties(tracks) == 7
    assert years(tracks).count(None) == 3


def test_prefer_fills_shortage_of_era_with_other_tracks(song: Maker) -> None:
    library = [song(1995), song(1996), *(song(2005) for _ in range(10))]
    request = PlaylistRequest(Mood.RELAX, duration_min=None, track_count=10, era=NINETIES)

    result = generate_playlist(library, request, DEFAULTS)

    assert len(result.tracks) == 10
    assert in_nineties(result.tracks) == 2
    assert result.shortfall is None


def test_prefer_fills_shortage_of_other_tracks_with_era(song: Maker) -> None:
    library = [*(song(1995) for _ in range(10)), song(2005)]
    request = PlaylistRequest(Mood.RELAX, duration_min=None, track_count=10, era=NINETIES)

    result = generate_playlist(library, request, DEFAULTS)

    assert len(result.tracks) == 10
    assert in_nineties(result.tracks) == 9


def test_prefer_by_duration_takes_about_seventy_percent_of_time(song: Maker) -> None:
    library = [*(song(1995) for _ in range(20)), *(song(2005, fit=0.99) for _ in range(20))]
    request = PlaylistRequest(Mood.RELAX, duration_min=60, era=NINETIES)

    tracks = generate_playlist(library, request, DEFAULTS).tracks

    # 1 曲 4 分。60 分の 7 割（42 分）に達するまで 1990 年代から 11 曲（44 分）、残りの 16 分をそれ以外から 4 曲
    assert in_nineties(tracks) == 11
    assert len(tracks) == 15


def test_prefer_by_duration_does_not_fill_whole_target_with_long_era_track(song: Maker) -> None:
    # 30 分の 7 割（21 分）の手前で 14 分の曲を加えると、1990 年代だけで目標（許容幅 5 分を含めて 35 分まで）に
    # 達してしまう。最初の段階は 21 分＋許容幅 5 分（26 分）までにし、その曲はほかの年代を選んだ後に残りへ回す
    long_era = [song(1995, fit=0.99, duration_sec=20 * 60.0), song(1996, fit=0.98, duration_sec=14 * 60.0)]
    others = [song(2005, fit=0.9 - i * 0.01, duration_sec=3 * 60.0) for i in range(10)]
    request = PlaylistRequest(Mood.RELAX, duration_min=30, randomness=0.0, era=NINETIES)

    tracks = generate_playlist([*long_era, *others], request, DEFAULTS).tracks

    # 20 分の後、ほかの年代の 3 分の曲を 4 曲（32 分）で目標に達する。14 分の曲は目標に達したため選ばない
    assert Counter(years(tracks)) == Counter({1995: 1, 2005: 4})


def test_prefer_by_duration_uses_long_era_track_skipped_in_first_phase(song: Maker) -> None:
    # 最初の段階に収まらなかった 1990 年代の曲も、ほかの年代の曲が足りなければ最後の段階で選ぶ
    library = [
        song(1995, fit=0.99, duration_sec=20 * 60.0),
        song(1996, fit=0.98, duration_sec=12 * 60.0),
        song(2005, duration_sec=3 * 60.0),
    ]
    request = PlaylistRequest(Mood.RELAX, duration_min=30, randomness=0.0, era=NINETIES)

    tracks = generate_playlist(library, request, DEFAULTS).tracks

    assert Counter(years(tracks)) == Counter({1995: 1, 1996: 1, 2005: 1})


def test_prefer_with_mixed_genres_keeps_overall_order_within_each_phase(
    make_track: TrackFactory, make_classification: ClassificationFactory
) -> None:
    def make(genre: Genre, year: int, fit: float) -> Candidate:
        classification = make_classification(genre=genre, relaxation=fit, energy=0.25, calmness=fit)
        return Candidate(make_track(year=year), classification, genre)

    # ロックは上位 10 曲がすべて 1990 年代。ジャズは上位 5 曲が 2000 年代で、6 位以降が 1990 年代
    rock = [make(Genre.ROCK, 1995, 0.99 - i * 0.01) for i in range(10)]
    jazz = [make(Genre.JAZZ, 2005 if i < 5 else 1995, 0.99 - i * 0.01) for i in range(10)]
    request = PlaylistRequest(
        Mood.RELAX,
        duration_min=None,
        track_count=10,
        genre_mode=GenreMode.MIX,
        genres=(Genre.ROCK, Genre.JAZZ),
        randomness=0.0,
        era=NINETIES,
    )

    tracks = generate_playlist([*rock, *jazz], request, DEFAULTS).tracks

    # 段階ごとにジャンルを交互に並べ直さず、ジャンルを交互に取り出した全体の順から年代で振り分ける。
    # 最初の段階（7 曲）はロック 1〜6 位とジャズ 6 位、次の段階（3 曲）はジャズ 1〜3 位
    expected = [*rock[:6], jazz[5], *jazz[:3]]
    assert {t.track.id for t in tracks} == {c.track.id for c in expected}


def test_prefer_and_album_limit_are_both_satisfied(song: Maker) -> None:
    nineties = [song(1995, rel_path=f"A/{i:02d}.flac", album="A") for i in range(10)]
    nineties += [song(1996, rel_path=f"B/{i:02d}.flac", album="B") for i in range(10)]
    others = [song(2005, rel_path=f"C{i}/01.flac", album=f"C{i}") for i in range(10)]
    request = PlaylistRequest(Mood.RELAX, duration_min=None, track_count=10, album_limit=2, era=NINETIES)

    result = generate_playlist([*nineties, *others], request, DEFAULTS)

    # 1990 年代の曲は 2 枚のアルバムに 2 曲ずつの 4 曲までしか選べず、足りない分はほかの年代で埋める
    assert in_nineties(result.tracks) == 4
    assert len(result.tracks) == 10


def test_eligible_candidates_ignore_era(song: Maker) -> None:
    library = [song(1995), song(2005), song(None), song(1995, fit=0.1)]
    request = PlaylistRequest(Mood.RELAX, era=NINETIES_ONLY)

    assert eligible_candidates(library, request, DEFAULTS) == library[:3]


def test_without_era_selection_is_unchanged_by_years(song: Maker) -> None:
    library = [song(1990 + i, fit=0.6 + i * 0.01) for i in range(30)]
    request = PlaylistRequest(Mood.RELAX, duration_min=None, track_count=10, seed=3)
    with_years = generate_playlist(library, request, DEFAULTS)
    without_years = generate_playlist(
        [Candidate(_without_year(c.track), c.classification, c.genre) for c in library], request, DEFAULTS
    )

    assert [t.track.id for t in with_years.tracks] == [t.track.id for t in without_years.tracks]


def _without_year(track: Track) -> Track:
    return replace(track, year=None)


# --- アーティストで選ぶ ---


def test_artist_playlist_applies_era(song: Maker) -> None:
    library = [song(1995, artist="A"), song(2005, artist="A"), song(1996, artist="B")]
    request = ArtistRequest(artists=("A",), duration_min=None, track_count=2, era=NINETIES_ONLY)

    result = generate_artist_playlist(library, request, DEFAULTS)

    assert years(result.tracks) == [1995]
    assert result.shortfall is not None
    assert result.shortfall.excluded == {REASON_ERA: 1}
    # 指定外のアーティストの曲は、年代ごとの曲数にも数えない
    assert eligible_artist_candidates(library, request, DEFAULTS) == library[:2]


# --- マップの円で選ぶ ---


def test_uncapped_circle_only_selects_era_and_counts_skipped(placed: Maker) -> None:
    library = [placed(1995), placed(1998, 0.05), placed(2005, 0.1), placed(None, 0.1), placed(1995, -0.5)]
    request = CircleRequest(Mood.RELAX, radius=0.25, era=NINETIES_ONLY)

    selection = select_circle_tracks(library, request, DEFAULTS)
    result = generate_circle_playlist(library, request, DEFAULTS)

    assert Counter(years(selection.tracks)) == Counter([1995, 1998])
    assert selection.era_limited == 2
    assert any("円の中の 2 曲を選びませんでした（年が不明な曲も選びません" in w for w in result.warnings)
    assert circle_candidates(library, request, DEFAULTS) == library[:4]


def test_capped_circle_only_does_not_report_era_when_cap_is_reached(placed: Maker) -> None:
    library = [placed(1995), placed(1998, 0.05), placed(2005, 0.1)]
    request = CircleRequest(Mood.RELAX, radius=0.25, track_count=2, era=NINETIES_ONLY)

    selection = select_circle_tracks(library, request, DEFAULTS)

    assert len(selection.tracks) == 2
    assert selection.era_limited == 0


def test_circle_prefer_requires_cap() -> None:
    with pytest.raises(ValueError, match="era preference requires a cap"):
        CircleRequest(Mood.RELAX, radius=0.25, era=NINETIES).validate(DEFAULTS)

    CircleRequest(Mood.RELAX, radius=0.25, era=NINETIES_ONLY).validate(DEFAULTS)


def test_capped_circle_prefer_takes_about_seventy_percent_nearest_first(placed: Maker) -> None:
    nineties = [placed(1995, 0.01 * (i + 1)) for i in range(10)]
    others = [placed(2005, 0.005 * (i + 1)) for i in range(10)]
    request = CircleRequest(Mood.RELAX, radius=0.25, track_count=10, randomness=0.0, era=NINETIES)

    chosen = select_circle_tracks([*nineties, *others], request, DEFAULTS).tracks

    # それぞれ中心に近い順に、1990 年代から 7 曲、それ以外から 3 曲
    assert {t.track.id for t in chosen} == {c.track.id for c in [*nineties[:7], *others[:3]]}


def test_capped_circle_prefer_by_duration_retries_tracks_skipped_in_first_phase(placed: Maker) -> None:
    # 60 分の 7 割（42 分）に収まらない長い 1990 年代の曲も、ほかの曲を選んだ後に残りの時間に収まれば選ぶ
    nineties = [placed(1995, 0.01, duration_sec=40 * 60.0), placed(1996, 0.02, duration_sec=15 * 60.0)]
    others = [placed(2005, 0.03, duration_sec=3 * 60.0)]
    request = CircleRequest(Mood.RELAX, radius=0.25, duration_min=60, randomness=0.0, era=NINETIES)

    chosen = select_circle_tracks([*nineties, *others], request, DEFAULTS).tracks

    assert {t.track.id for t in chosen} == {nineties[0].track.id, nineties[1].track.id, others[0].track.id}


def test_capped_circle_prefer_does_not_select_same_track_twice_without_duplicate_check(placed: Maker) -> None:
    # 1990 年代の曲が目標（5 曲の 7 割 = 4 曲）より少なく、ほかの曲もない場合、最後の段階で同じ曲を選び直さない
    library = [placed(1995), placed(1996, 0.01)]
    request = CircleRequest(Mood.RELAX, radius=0.25, track_count=5, avoid_duplicates=False, era=NINETIES)

    chosen = select_circle_tracks(library, request, DEFAULTS).tracks

    assert sorted(t.track.id for t in chosen) == sorted(c.track.id for c in library)


# --- 性質 ---


def _hypothesis_track(track_id: int, year: int | None) -> Track:
    return Track(
        id=track_id, library_root="/music", rel_path=f"a/{track_id:03d}.flac", title=f"t{track_id}",
        artist=f"artist{track_id % 4}", album=None, genre=None, year=year, track_number=None, duration_sec=200.0,
        bitrate=None, sample_rate=None, channels=None, codec="flac", file_size=1, mtime_ns=0,
        title_source=TitleSource.TAG, tags_repaired=False, quick_hash=f"h{track_id}", status="active", tag_error=None,
    )  # fmt: skip


@settings(max_examples=60, deadline=None)
@given(
    years_=st.lists(st.one_of(st.none(), st.integers(1975, 2014)), min_size=0, max_size=40),
    count=st.integers(1, 30),
    seed=st.integers(0, 100),
    randomness=st.sampled_from([0.0, 0.5, 1.0]),
    avoid_duplicates=st.booleans(),
)
def test_prefer_selects_share_of_era_and_fills_shortage_with_the_other_group(
    years_: list[int | None], count: int, seed: int, randomness: float, avoid_duplicates: bool
) -> None:
    candidates = [Candidate(_hypothesis_track(i + 1, y), None, None) for i, y in enumerate(years_)]
    request = PlaylistRequest(
        Mood.OMAKASE,
        duration_min=None,
        track_count=count,
        seed=seed,
        randomness=randomness,
        era=NINETIES,
        avoid_duplicates=avoid_duplicates,
    )

    tracks = generate_playlist(candidates, request, DEFAULTS).tracks

    matched = sum(1 for c in candidates if NINETIES.matches(c.track.year))
    others = len(candidates) - matched
    target = share_count(count, DEFAULTS.era_prefer_percent)
    assert len({t.track.id for t in tracks}) == len(tracks)
    # 候補が足りる限り、曲数は指定どおり。指定した年代は目標まで、足りなければその分をほかで埋める
    assert len(tracks) == min(count, len(candidates))
    expected_matched = min(matched, max(target, count - others))
    assert in_nineties(tracks) == expected_matched
