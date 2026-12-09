import itertools
from collections import Counter
from collections.abc import Callable
from dataclasses import replace
from typing import Any

import pytest
from conftest import ClassificationFactory, TrackFactory
from hypothesis import given, settings
from hypothesis import strategies as st

from volumio_playlist_studio.config import PlaylistDefaults
from volumio_playlist_studio.models import (
    Attribute,
    AttributeScore,
    ClassificationResult,
    Genre,
    Mood,
    TitleSource,
    Track,
)
from volumio_playlist_studio.playlist import (
    PLAYLIST_MOODS,
    REASON_ALBUM_LIMIT,
    REASON_DUPLICATE,
    REASON_GENRE,
    REASON_NO_DURATION,
    REASON_TOO_SHORT,
    REASON_UNCLASSIFIED,
    REASON_UNSUITABLE,
    Candidate,
    GenreMode,
    PlaylistRequest,
    SelectedTrack,
    add_item,
    move_item,
    remove_item,
    suitability,
    total_duration,
)
from volumio_playlist_studio.playlist_selection import duplicate_key, generate_playlist

DEFAULTS = PlaylistDefaults()


@pytest.fixture
def relaxing_library(make_track: TrackFactory, make_classification: ClassificationFactory) -> list[Candidate]:
    """リラックス向けの曲を 5 人のアーティストで 30 曲（各 4 分）用意する。"""
    candidates = []
    for i in range(30):
        track = make_track(artist=f"アーティスト{i % 5}", duration_sec=240.0)
        relaxation = 0.7 + (i % 4) * 0.1
        classification = make_classification(
            genre=[Genre.JAZZ, Genre.AMBIENT, Genre.CLASSICAL][i % 3],
            relaxation=relaxation,
            energy=0.2 + (i % 5) * 0.05,
            calmness=0.8,
        )
        candidates.append(Candidate(track, classification, classification.genre))

    return candidates


def test_duration_target_is_met_within_tolerance(relaxing_library: list[Candidate]) -> None:
    result = generate_playlist(relaxing_library, PlaylistRequest(Mood.RELAX, duration_min=60), DEFAULTS)

    assert result.shortfall is None
    assert 60 * 60 <= result.total_duration_sec <= (60 + DEFAULTS.duration_tolerance_min) * 60


def test_track_count_is_respected(relaxing_library: list[Candidate]) -> None:
    result = generate_playlist(
        relaxing_library, PlaylistRequest(Mood.RELAX, duration_min=None, track_count=7), DEFAULTS
    )

    assert len(result.tracks) == 7
    assert result.shortfall is None


def test_same_seed_reproduces_and_different_seed_varies(relaxing_library: list[Candidate]) -> None:
    def ids(seed: int) -> list[int]:
        request = PlaylistRequest(Mood.RELAX, duration_min=30, randomness=1.0, seed=seed)
        return [t.track.id for t in generate_playlist(relaxing_library, request, DEFAULTS).tracks]

    assert ids(1) == ids(1)
    # 入力の並び順にもよらない
    shuffled = list(reversed(relaxing_library))
    request = PlaylistRequest(Mood.RELAX, duration_min=30, randomness=1.0, seed=1)
    assert [t.track.id for t in generate_playlist(shuffled, request, DEFAULTS).tracks] == ids(1)
    assert len({tuple(ids(seed)) for seed in range(5)}) > 1


def test_same_artist_is_not_consecutive(relaxing_library: list[Candidate]) -> None:
    result = generate_playlist(relaxing_library, PlaylistRequest(Mood.RELAX, duration_min=90), DEFAULTS)

    artists = [t.track.artist for t in result.tracks]
    assert all(a != b for a, b in itertools.pairwise(artists))
    assert result.warnings == []


def test_warns_when_artist_repetition_cannot_be_avoided(
    make_track: TrackFactory, make_classification: ClassificationFactory
) -> None:
    candidates = [
        Candidate(make_track(artist="同じ人"), make_classification(relaxation=0.9, energy=0.2, calmness=0.9), None)
        for _ in range(5)
    ]

    result = generate_playlist(candidates, PlaylistRequest(Mood.RELAX, duration_min=None, track_count=5), DEFAULTS)

    assert len(result.tracks) == 5
    assert result.warnings


def test_artist_repetition_is_allowed_when_disabled(
    make_track: TrackFactory, make_classification: ClassificationFactory
) -> None:
    candidates = [
        Candidate(make_track(artist="同じ人"), make_classification(relaxation=0.9, energy=0.2, calmness=0.9), None)
        for _ in range(3)
    ]
    request = PlaylistRequest(Mood.RELAX, duration_min=None, track_count=3, avoid_same_artist=False)

    assert generate_playlist(candidates, request, DEFAULTS).warnings == []


def test_duplicates_are_avoided(make_track: TrackFactory, make_classification: ClassificationFactory) -> None:
    fit = make_classification(relaxation=0.9, energy=0.2, calmness=0.9)
    original = make_track(title="同じ曲", artist="A")
    copy = make_track(title="同じ曲", artist="a", rel_path="copy/同じ曲.flac")
    other = make_track(title="別の曲", artist="B")
    candidates = [Candidate(t, fit, None) for t in (original, copy, other)]

    result = generate_playlist(candidates, PlaylistRequest(Mood.RELAX, duration_min=None, track_count=3), DEFAULTS)

    assert len(result.tracks) == 2
    assert result.shortfall is not None
    assert result.shortfall.excluded[REASON_DUPLICATE] == 1
    allowed = PlaylistRequest(Mood.RELAX, duration_min=None, track_count=3, avoid_duplicates=False)
    assert len(generate_playlist(candidates, allowed, DEFAULTS).tracks) == 3


def test_duplicate_key_falls_back_to_file_hash(make_track: TrackFactory) -> None:
    assert duplicate_key(make_track(title=None, quick_hash="abc")) == "hash:abc"
    assert duplicate_key(make_track(title=" Song ", artist="ARTIST")) == "meta:song|artist"


def test_shortfall_is_explained_without_relaxing_conditions(
    make_track: TrackFactory, make_classification: ClassificationFactory
) -> None:
    candidates = [
        Candidate(make_track(), make_classification(relaxation=0.9, energy=0.2, calmness=0.9), Genre.JAZZ),
        Candidate(make_track(), make_classification(relaxation=0.4, energy=0.6, calmness=0.4), Genre.JAZZ),
        Candidate(make_track(), make_classification(relaxation=0.9, energy=0.1, calmness=0.9), Genre.ROCK),
        Candidate(make_track(), None, Genre.JAZZ),
        Candidate(make_track(duration_sec=None), make_classification(relaxation=0.9, energy=0.1), Genre.JAZZ),
    ]
    request = PlaylistRequest(Mood.RELAX, duration_min=60, genre_mode=GenreMode.ONLY, genres=(Genre.JAZZ,))

    result = generate_playlist(candidates, request, DEFAULTS)

    assert [c.track.id for c in (t.candidate for t in result.tracks)] == [candidates[0].track.id]
    assert result.shortfall is not None
    assert result.shortfall.unit == "seconds"
    assert result.shortfall.requested == 3600
    assert result.shortfall.achieved == 240
    assert result.shortfall.excluded == {
        REASON_GENRE: 1,
        REASON_UNSUITABLE: 1,
        REASON_UNCLASSIFIED: 1,
        REASON_NO_DURATION: 1,
    }
    assert any("全ジャンル" in s for s in result.shortfall.suggestions)
    assert any("緩和" in s for s in result.shortfall.suggestions)
    assert any("解析" in s for s in result.shortfall.suggestions)


@pytest.mark.parametrize(("duration_min", "track_count"), [(30, None), (None, 10)])
def test_short_tracks_and_tracks_without_duration_are_excluded_when_requested(
    make_track: TrackFactory,
    make_classification: ClassificationFactory,
    duration_min: int | None,
    track_count: int | None,
) -> None:
    relaxing = make_classification(relaxation=0.9, energy=0.2, calmness=0.9)
    short = Candidate(make_track(duration_sec=59.9), relaxing, Genre.JAZZ)
    exactly_min = Candidate(make_track(duration_sec=60.0), relaxing, Genre.JAZZ)
    long = Candidate(make_track(duration_sec=300.0), relaxing, Genre.JAZZ)
    unknown = Candidate(make_track(duration_sec=None), relaxing, Genre.JAZZ)
    request = PlaylistRequest(Mood.RELAX, duration_min=duration_min, track_count=track_count, min_track_sec=60)

    result = generate_playlist([short, exactly_min, long, unknown], request, DEFAULTS)

    # 指定した秒数ちょうどの曲は短い曲として扱わない
    assert {t.track.id for t in result.tracks} == {exactly_min.track.id, long.track.id}
    assert result.shortfall is not None
    assert result.shortfall.excluded == {REASON_TOO_SHORT: 1, REASON_NO_DURATION: 1}
    assert any("短い曲の秒数を下げる" in s for s in result.shortfall.suggestions)


def test_short_tracks_are_kept_by_default(make_track: TrackFactory, make_classification: ClassificationFactory) -> None:
    relaxing = make_classification(relaxation=0.9, energy=0.2, calmness=0.9)
    short = Candidate(make_track(duration_sec=10.0), relaxing, Genre.JAZZ)
    unknown = Candidate(make_track(duration_sec=None), relaxing, Genre.JAZZ)

    result = generate_playlist(
        [short, unknown], PlaylistRequest(Mood.RELAX, duration_min=None, track_count=2), DEFAULTS
    )

    assert {t.track.id for t in result.tracks} == {short.track.id, unknown.track.id}
    assert result.shortfall is None


def test_relaxed_request_accepts_less_suitable_tracks(
    make_track: TrackFactory, make_classification: ClassificationFactory
) -> None:
    # 適合度 (2 * 0.4 + 0.65 + 0.4) / 4 = 0.4625 の曲は、通常の基準（0.55）では除外され、緩和後の基準（0.4）では選ばれる
    candidates = [Candidate(make_track(), make_classification(relaxation=0.4, energy=0.6, calmness=0.4), None)]
    strict = PlaylistRequest(Mood.RELAX, duration_min=None, track_count=1)

    assert generate_playlist(candidates, strict, DEFAULTS).tracks == []
    relaxed = generate_playlist(candidates, replace(strict, relaxed=True), DEFAULTS)
    assert len(relaxed.tracks) == 1
    assert relaxed.shortfall is None


def test_mixed_genres_are_interleaved(relaxing_library: list[Candidate]) -> None:
    request = PlaylistRequest(
        Mood.RELAX,
        duration_min=None,
        track_count=6,
        genre_mode=GenreMode.MIX,
        genres=(Genre.JAZZ, Genre.AMBIENT),
        smooth_order=False,
        avoid_same_artist=False,
    )

    result = generate_playlist(relaxing_library, request, DEFAULTS)

    assert Counter(t.candidate.genre for t in result.tracks) == {Genre.JAZZ: 3, Genre.AMBIENT: 3}


def test_omakase_uses_unclassified_tracks(make_track: TrackFactory) -> None:
    candidates = [Candidate(make_track(), None, None) for _ in range(3)]

    result = generate_playlist(candidates, PlaylistRequest(Mood.OMAKASE, duration_min=None, track_count=3), DEFAULTS)

    assert len(result.tracks) == 3


def test_energetic_playlist_starts_low_and_relaxing_playlist_ends_low(
    make_track: TrackFactory, make_classification: ClassificationFactory
) -> None:
    energies = [0.6, 0.95, 0.7, 0.85, 0.75]
    energetic = [
        Candidate(make_track(), make_classification(energy=e, party=0.9, brightness=0.8), None) for e in energies
    ]
    result = generate_playlist(energetic, PlaylistRequest(Mood.ENERGETIC, duration_min=None, track_count=5), DEFAULTS)
    ordered = [
        t.candidate.classification.attribute_value(Attribute.ENERGY)
        for t in result.tracks
        if t.candidate.classification
    ]
    assert ordered == sorted(energies)

    calm = [
        Candidate(make_track(), make_classification(relaxation=0.9, energy=e / 4, calmness=0.9), None) for e in energies
    ]
    result = generate_playlist(calm, PlaylistRequest(Mood.RELAX, duration_min=None, track_count=5), DEFAULTS)
    ordered = [
        t.candidate.classification.attribute_value(Attribute.ENERGY)
        for t in result.tracks
        if t.candidate.classification
    ]
    assert ordered == sorted((e / 4 for e in energies), reverse=True)


def test_playlist_moods_exclude_calm_night_but_include_new_moods() -> None:
    # 穏やかな夜は分類結果のムードとしてだけ使い、プレイリスト生成では選べない
    assert Mood.CALM_NIGHT not in PLAYLIST_MOODS
    assert {Mood.NIGHT_CITY, Mood.TENSE, Mood.OMAKASE} <= set(PLAYLIST_MOODS)
    assert PLAYLIST_MOODS[-1] == Mood.OMAKASE


def test_calm_night_playlist_request_is_rejected(make_track: TrackFactory) -> None:
    candidates = [Candidate(make_track(), None, None)]

    with pytest.raises(ValueError, match="mood is not available"):
        generate_playlist(candidates, PlaylistRequest(Mood.CALM_NIGHT, duration_min=None, track_count=1), DEFAULTS)


@pytest.mark.parametrize(
    ("mood", "attributes", "expected"),
    [
        (Mood.RELAX, {"relaxation": 1.0, "energy": 0.25, "calmness": 1.0}, 1.0),
        (Mood.RELAX, {"relaxation": 0.0, "energy": 1.0, "calmness": 0.0}, (0 + 0.25 + 0) / 4),
        # 主属性以外が判定保留なら、判定できた属性だけで求める
        (Mood.FOCUS, {"work_bgm": 0.5}, 0.5),
        # 主属性が判定保留なら候補にしない
        (Mood.ENERGETIC, {"party": 1.0, "brightness": 1.0}, None),
        (Mood.OMAKASE, {}, 0.6),
        (Mood.MORNING, {"brightness": 1.0, "energy": 0.55, "calmness": 0.6}, 1.0),
        (Mood.MORNING, {"brightness": 0.0, "energy": 0.55, "calmness": 0.6}, (0 + 1 + 1) / 4),
        (Mood.CAFE, {"relaxation": 0.7, "energy": 0.4, "brightness": 0.7}, 1.0),
        (Mood.DRIVE, {"energy": 0.7, "brightness": 0.7, "party": 0.6}, 1.0),
        (Mood.DRIVE, {"energy": 0.2, "party": 0.6}, (2 * 0.5 + 1) / 3),
        (Mood.WORKOUT, {"party": 1.0, "energy": 1.0, "relaxation": 0.0}, 1.0),
        (Mood.WORKOUT, {"party": 0.5, "energy": 0.5, "relaxation": 1.0}, (2 * 0.5 + 2 * 0.5 + 0) / 5),
        (Mood.MELLOW, {"brightness": 0.0, "energy": 0.3, "calmness": 0.8}, 1.0),
        (Mood.SLEEP, {"calmness": 1.0, "energy": 0.0, "relaxation": 1.0}, 1.0),
        (Mood.SLEEP, {"calmness": 0.0, "energy": 1.0, "relaxation": 0.0}, 0.0),
        (Mood.NIGHT_CITY, {"brightness": 0.2, "energy": 0.5, "calmness": 0.4}, 1.0),
        (Mood.NIGHT_CITY, {"brightness": 0.7, "energy": 0.2, "calmness": 0.4}, (2 * 0.5 + 1.5 * 0.7 + 1) / 4.5),
        (Mood.TENSE, {"brightness": 0.1, "energy": 0.95, "calmness": 0.0}, 1.0),
        (Mood.TENSE, {"brightness": 0.9, "energy": 0.15, "calmness": 1.0}, (2 * 0.2 + 2 * 0.2 + 0) / 5),
        # 明るさが主属性の雰囲気は、明るさを判定しないルールベースの結果では候補にならない
        (Mood.MORNING, {"energy": 0.55, "calmness": 0.6}, None),
        (Mood.MELLOW, {"energy": 0.3, "calmness": 0.8}, None),
        (Mood.TENSE, {"energy": 0.95, "calmness": 0.0}, None),
    ],
)
def test_suitability(
    make_classification: ClassificationFactory, mood: Mood, attributes: dict[str, float], expected: float | None
) -> None:
    value = suitability(make_classification(**attributes), mood)

    if expected is None:
        assert value is None
    else:
        assert value == pytest.approx(expected)


@given(
    mood=st.sampled_from(PLAYLIST_MOODS),
    values=st.dictionaries(st.sampled_from(list(Attribute)), st.floats(min_value=0.0, max_value=1.0)),
)
def test_suitability_is_within_unit_range_for_every_mood(mood: Mood, values: dict[Attribute, float]) -> None:
    classification = ClassificationResult(
        engine="test", engine_version="1", model=None, genre=None, genre_confidence=None,
        genre_probabilities=None, mood=None, attributes={a: AttributeScore(v) for a, v in values.items()},
    )  # fmt: skip

    value = suitability(classification, mood)

    assert value is None or 0.0 <= value <= 1.0


def test_sleep_playlist_ends_with_lowest_energy(
    make_track: TrackFactory, make_classification: ClassificationFactory
) -> None:
    energies = [0.2, 0.05, 0.15, 0.0, 0.1]
    candidates = [
        Candidate(make_track(), make_classification(calmness=0.95, energy=e, relaxation=0.9), None) for e in energies
    ]

    result = generate_playlist(candidates, PlaylistRequest(Mood.SLEEP, duration_min=None, track_count=5), DEFAULTS)

    ordered = [
        t.candidate.classification.attribute_value(Attribute.ENERGY)
        for t in result.tracks
        if t.candidate.classification
    ]
    assert ordered == sorted(energies, reverse=True)


@pytest.mark.parametrize(
    ("mood", "suggests_jev"), [(Mood.MORNING, True), (Mood.MELLOW, True), (Mood.NIGHT_CITY, True), (Mood.DRIVE, False)]
)
def test_shortfall_suggests_jev_for_brightness_moods(
    make_track: TrackFactory, make_classification: ClassificationFactory, mood: Mood, suggests_jev: bool
) -> None:
    # どの雰囲気でも主属性が判定保留になる（リラックス度だけ判定済みの）曲を用意する
    candidates = [Candidate(make_track(), make_classification(relaxation=0.5), None) for _ in range(3)]

    result = generate_playlist(candidates, PlaylistRequest(mood, duration_min=None, track_count=3), DEFAULTS)

    assert result.shortfall is not None
    assert any("Jev" in s for s in result.shortfall.suggestions) is suggests_jev


def test_suitability_of_unclassified_track_is_none() -> None:
    assert suitability(None, Mood.RELAX) is None


@pytest.mark.parametrize(
    "request_kwargs",
    [
        {"duration_min": None, "track_count": None},
        {"duration_min": 60, "track_count": 10},
        {"duration_min": 10},
        {"duration_min": 200},
        {"duration_min": None, "track_count": 0},
        {"genre_mode": GenreMode.ONLY, "genres": ()},
        {"novelty": 1.5},
        {"randomness": -0.1},
        {"min_track_sec": -1},
        {"min_track_sec": DEFAULTS.max_min_track_sec + 1},
        {"album_limit": 0},
        {"album_limit": DEFAULTS.max_album_limit + 1},
    ],
)
def test_invalid_requests_are_rejected(request_kwargs: dict[str, Any]) -> None:
    request = replace(PlaylistRequest(Mood.RELAX), **request_kwargs)

    with pytest.raises(ValueError, match=r"must|range|exactly"):
        generate_playlist([], request, DEFAULTS)


def test_request_to_dict_is_json_friendly() -> None:
    data = PlaylistRequest(Mood.FOCUS, genre_mode=GenreMode.ONLY, genres=(Genre.JAZZ,)).to_dict()

    assert data["mood"] == "focus"
    assert data["genre_mode"] == "only"
    assert data["genres"] == ["jazz"]
    assert data["min_track_sec"] == 0
    assert data["album_limit"] is None
    assert PlaylistRequest(Mood.FOCUS, album_limit=3).to_dict()["album_limit"] == 3


def test_novelty_prefers_tracks_never_used_before(
    make_track: TrackFactory, make_classification: ClassificationFactory
) -> None:
    fit = make_classification(relaxation=0.9, energy=0.25, calmness=0.9)
    familiar = Candidate(make_track(), fit, None, usage_count=5)
    fresh = Candidate(make_track(), fit, None, usage_count=0)

    def first(novelty: float) -> int:
        request = PlaylistRequest(Mood.RELAX, duration_min=None, track_count=1, novelty=novelty, randomness=0.0)
        return generate_playlist([familiar, fresh], request, DEFAULTS).tracks[0].track.id

    assert first(1.0) == fresh.track.id
    assert first(0.0) == familiar.track.id


def test_edit_operations(relaxing_library: list[Candidate]) -> None:
    tracks = generate_playlist(
        relaxing_library, PlaylistRequest(Mood.RELAX, duration_min=None, track_count=3), DEFAULTS
    ).tracks
    ids = [t.track.id for t in tracks]

    assert [t.track.id for t in move_item(tracks, 0, 1)] == [ids[1], ids[0], ids[2]]
    assert [t.track.id for t in move_item(tracks, 0, -5)] == ids
    assert [t.track.id for t in move_item(tracks, 2, 10)] == ids
    assert [t.track.id for t in remove_item(tracks, 1)] == [ids[0], ids[2]]
    extra = next(c for c in relaxing_library if c.track.id not in ids)
    added = add_item(tracks, extra)
    assert added[-1].added_manually
    assert added[-1].score is None
    assert total_duration(added) == 4 * 240
    assert [t.track.id for t in tracks] == ids  # 元のリストは変更しない
    with pytest.raises(ValueError, match="already"):
        add_item(tracks, tracks[0].candidate)

    with pytest.raises(IndexError):
        move_item(tracks, 3, 1)

    with pytest.raises(IndexError):
        remove_item(tracks, -1)


def _hypothesis_track(track_id: int, artist: int, duration: float | None) -> Track:
    return Track(
        id=track_id, library_root="/m", rel_path=f"{track_id}.flac", title=f"t{track_id}", artist=f"a{artist}",
        album=None, genre=None, year=None, track_number=None, duration_sec=duration, bitrate=None, sample_rate=None,
        channels=None, codec=None, file_size=1, mtime_ns=0, title_source=TitleSource.TAG, tags_repaired=False,
        quick_hash=None, status="active", tag_error=None,
    )  # fmt: skip


@st.composite
def random_candidates(draw: st.DrawFn) -> list[Candidate]:
    count = draw(st.integers(min_value=0, max_value=40))
    candidates = []
    for i in range(count):
        duration = draw(st.one_of(st.none(), st.floats(min_value=30, max_value=900)))
        values = {
            attr: draw(st.one_of(st.none(), st.floats(min_value=0, max_value=1)))
            for attr in (Attribute.RELAXATION, Attribute.ENERGY, Attribute.CALMNESS)
        }
        classification = ClassificationResult(
            engine="rules", engine_version="v", model=None, genre=None, genre_confidence=None,
            genre_probabilities=None, mood=None, attributes={a: AttributeScore(v) for a, v in values.items()},
        )  # fmt: skip
        track = _hypothesis_track(i + 1, draw(st.integers(0, 3)), duration)
        candidates.append(Candidate(track, classification, None, draw(st.integers(0, 5))))

    return candidates


@settings(max_examples=60)
@given(
    candidates=random_candidates(),
    duration=st.integers(min_value=30, max_value=180),
    seed=st.integers(min_value=0, max_value=1000),
    randomness=st.floats(min_value=0, max_value=1),
    min_track_sec=st.one_of(st.just(0), st.integers(min_value=1, max_value=DEFAULTS.max_min_track_sec)),
)
def test_generated_playlist_invariants(
    candidates: list[Candidate], duration: int, seed: int, randomness: float, min_track_sec: int
) -> None:
    request = PlaylistRequest(
        Mood.RELAX, duration_min=duration, seed=seed, randomness=randomness, min_track_sec=min_track_sec
    )

    result = generate_playlist(candidates, request, DEFAULTS)

    ids = [t.track.id for t in result.tracks]
    assert len(ids) == len(set(ids))
    assert result.total_duration_sec <= (duration + DEFAULTS.duration_tolerance_min) * 60
    for item in result.tracks:
        assert item.score is not None
        assert item.score >= DEFAULTS.suitability_threshold
        assert item.track.duration_sec is not None
        assert item.track.duration_sec >= min_track_sec

    if result.shortfall is None:
        assert result.total_duration_sec >= (duration - DEFAULTS.duration_tolerance_min) * 60

    assert generate_playlist(candidates, request, DEFAULTS).tracks == result.tracks


AlbumTrackFactory = Callable[..., Candidate]


@pytest.fixture
def album_track(make_track: TrackFactory, make_classification: ClassificationFactory) -> AlbumTrackFactory:
    """フォルダとアルバムタグを指定した、リラックスに合う曲の候補を作る。fit が大きいほど適合度が高い。"""
    counter = itertools.count(1)

    def _make(folder: str, album: str | None, fit: float = 0.9, **track_overrides: object) -> Candidate:
        number = next(counter)
        classification = make_classification(relaxation=fit, energy=0.25, calmness=fit)
        track = make_track(rel_path=f"{folder}/{number:03d}.flac", album=album, **track_overrides)
        return Candidate(track, classification, classification.genre)

    return _make


def _album_library(album_track: AlbumTrackFactory) -> list[Candidate]:
    """1 枚・2 枚組・3 枚組のアルバムを、どれも上限より多い 12 曲ずつ用意する。"""
    single = [album_track("A/Single", "Single") for _ in range(12)]
    double = [album_track(f"A/Double/CD{1 + i % 2}", "Double") for i in range(12)]
    triple = [album_track(f"A/Triple/Disc {1 + i % 3}", "Triple") for i in range(12)]
    return [*single, *double, *triple]


def _per_album(tracks: list[SelectedTrack]) -> dict[str | None, int]:
    return dict(Counter(t.track.album for t in tracks))


@pytest.mark.parametrize(
    ("per_disc", "expected"),
    # issue #66 の表。N + (枚数 - 1) × floor(N / 2)
    [(1, (1, 1, 1)), (2, (2, 3, 4)), (3, (3, 4, 5)), (4, (4, 6, 8))],
)
def test_album_limit_caps_tracks_per_album_by_disc_count(
    album_track: AlbumTrackFactory, per_disc: int, expected: tuple[int, int, int]
) -> None:
    request = PlaylistRequest(Mood.RELAX, duration_min=None, track_count=30, album_limit=per_disc)

    result = generate_playlist(_album_library(album_track), request, DEFAULTS)

    assert _per_album(result.tracks) == dict(zip(("Single", "Double", "Triple"), expected, strict=True))
    # 候補が足りなくても上限は破らず、不足の理由と緩和案にアルバムの上限を含める
    assert result.shortfall is not None
    assert result.shortfall.excluded[REASON_ALBUM_LIMIT] == 36 - sum(expected)
    assert any("同じアルバムの曲数の上限" in s for s in result.shortfall.suggestions)


def test_album_limit_counts_only_discs_in_library(album_track: AlbumTrackFactory) -> None:
    # 2 枚組の 1 枚目のフォルダだけがある場合は 1 枚として数える
    first_disc_only = [album_track("A/Double/CD1", "Double", disc_number=1) for _ in range(6)]
    request = PlaylistRequest(Mood.RELAX, duration_min=None, track_count=6, album_limit=3)

    assert len(generate_playlist(first_disc_only, request, DEFAULTS).tracks) == 3


def test_album_limit_with_single_album_and_shortfall(album_track: AlbumTrackFactory) -> None:
    candidates = [album_track("A/Only", "Only") for _ in range(10)]
    request = PlaylistRequest(Mood.RELAX, duration_min=None, track_count=5, album_limit=2)

    result = generate_playlist(candidates, request, DEFAULTS)

    assert len(result.tracks) == 2
    assert result.shortfall is not None
    assert (result.shortfall.requested, result.shortfall.achieved) == (5, 2)
    assert result.shortfall.excluded == {REASON_ALBUM_LIMIT: 8}


def test_album_limit_without_candidates() -> None:
    request = PlaylistRequest(Mood.RELAX, duration_min=None, track_count=5, album_limit=2)

    result = generate_playlist([], request, DEFAULTS)

    assert result.tracks == []
    assert result.shortfall is not None
    assert result.shortfall.excluded == {}
    assert not any("同じアルバム" in s for s in result.shortfall.suggestions)


def test_album_limit_selects_most_suitable_tracks_of_each_album(album_track: AlbumTrackFactory) -> None:
    # どのディスクから選ぶかは決めず、適合度の高い順に選ぶ（2 枚組でも 1 枚目に偏ってよい）
    disc1 = [album_track("A/Double/CD1", "Double", fit=0.95) for _ in range(5)]
    disc2 = [album_track("A/Double/CD2", "Double", fit=0.7) for _ in range(5)]
    request = PlaylistRequest(Mood.RELAX, duration_min=None, track_count=10, album_limit=3, randomness=0.0)

    result = generate_playlist([*disc2, *disc1], request, DEFAULTS)

    assert {t.track.id for t in result.tracks} == {c.track.id for c in disc1[:4]}


def test_album_limit_treats_same_album_name_in_other_folders_as_other_albums(
    album_track: AlbumTrackFactory,
) -> None:
    first = [album_track("Artist A/Best", "Best") for _ in range(4)]
    second = [album_track("Artist B/Best", "Best") for _ in range(4)]
    request = PlaylistRequest(Mood.RELAX, duration_min=None, track_count=8, album_limit=2)

    result = generate_playlist([*first, *second], request, DEFAULTS)

    folders = Counter(t.track.rel_path.rpartition("/")[0] for t in result.tracks)
    assert folders == {"Artist A/Best": 2, "Artist B/Best": 2}


def test_album_limit_does_not_apply_to_tracks_without_album(album_track: AlbumTrackFactory) -> None:
    # アルバム情報がない曲は「不明なアルバム」にまとめず、上限の対象外にする
    loose = [album_track("Loose", album) for album in [None, "", "  "] * 3]
    request = PlaylistRequest(Mood.RELAX, duration_min=None, track_count=9, album_limit=1)

    result = generate_playlist(loose, request, DEFAULTS)

    assert len(result.tracks) == 9
    assert result.shortfall is None


def test_album_limit_with_duration_target(album_track: AlbumTrackFactory) -> None:
    # 4 分の曲を 1 アルバム 2 曲まで。30 分には 8 曲（4 アルバム）が必要
    candidates = [album_track(f"A/Album {a}", f"Album {a}") for a in range(5) for _ in range(6)]
    request = PlaylistRequest(Mood.RELAX, duration_min=30, album_limit=2)

    result = generate_playlist(candidates, request, DEFAULTS)

    assert result.shortfall is None
    assert max(_per_album(result.tracks).values()) == 2
    assert 30 * 60 <= result.total_duration_sec <= (30 + DEFAULTS.duration_tolerance_min) * 60


def test_album_limit_shortfall_in_duration(album_track: AlbumTrackFactory) -> None:
    # 2 アルバム × 2 曲 × 4 分 = 16 分しか選べない
    candidates = [album_track(f"A/Album {a}", f"Album {a}") for a in range(2) for _ in range(6)]
    request = PlaylistRequest(Mood.RELAX, duration_min=30, album_limit=2)

    result = generate_playlist(candidates, request, DEFAULTS)

    assert result.total_duration_sec == 16 * 60
    assert result.shortfall is not None
    assert result.shortfall.unit == "seconds"
    assert result.shortfall.excluded == {REASON_ALBUM_LIMIT: 8}


def test_album_limit_counts_duplicates_as_duplicates(album_track: AlbumTrackFactory) -> None:
    original = album_track("A/Album", "Album", fit=0.95, title="同じ曲", artist="X")
    duplicate = album_track("A/Album", "Album", fit=0.9, title="同じ曲", artist="X")
    other = album_track("A/Album", "Album", fit=0.85)
    request = PlaylistRequest(Mood.RELAX, duration_min=None, track_count=3, album_limit=2, randomness=0.0)

    result = generate_playlist([original, duplicate, other], request, DEFAULTS)

    # 重複で除いた曲はアルバムの曲数に数えず、次の曲を選べる
    assert {t.track.id for t in result.tracks} == {original.track.id, other.track.id}
    assert result.shortfall is not None
    assert result.shortfall.excluded == {REASON_DUPLICATE: 1}


def test_album_limit_that_does_not_bind_keeps_selection(album_track: AlbumTrackFactory) -> None:
    # どの曲も別のアルバムなら、上限 1 曲でも制限なしと同じ曲・同じ曲順になる
    candidates = [album_track(f"A/Album {i}", f"Album {i}", fit=0.6 + i * 0.01) for i in range(30)]
    request = PlaylistRequest(Mood.RELAX, duration_min=60, seed=7)

    unlimited = generate_playlist(candidates, request, DEFAULTS)
    limited = generate_playlist(candidates, replace(request, album_limit=1), DEFAULTS)

    assert [t.track.id for t in limited.tracks] == [t.track.id for t in unlimited.tracks]
    assert limited.shortfall == unlimited.shortfall


@settings(max_examples=40)
@given(
    albums=st.lists(st.tuples(st.integers(1, 3), st.integers(1, 8)), min_size=1, max_size=6),
    per_disc=st.integers(DEFAULTS.min_album_limit, DEFAULTS.max_album_limit),
    count=st.integers(1, 40),
    seed=st.integers(0, 1000),
)
def test_album_limit_is_never_exceeded(albums: list[tuple[int, int]], per_disc: int, count: int, seed: int) -> None:
    candidates: list[Candidate] = []
    for album_index, (discs, per_disc_tracks) in enumerate(albums):
        for disc in range(1, discs + 1):
            for number in range(per_disc_tracks):
                track = replace(
                    _hypothesis_track(len(candidates) + 1, number, 240.0),
                    rel_path=f"A/Album {album_index}/CD{disc}/{number:02d}.flac",
                    album=f"Album {album_index}",
                )
                candidates.append(Candidate(track, None, None))

    request = PlaylistRequest(
        Mood.OMAKASE, duration_min=None, track_count=count, album_limit=per_disc, randomness=0.5, seed=seed
    )

    result = generate_playlist(candidates, request, DEFAULTS)

    per_album = _per_album(result.tracks)
    for album_index, (discs, _) in enumerate(albums):
        # 1 枚目は N 曲まで、2 枚目以降は 1 枚につき N の半分（切り捨て）まで加えられる
        assert per_album.get(f"Album {album_index}", 0) <= per_disc + (discs - 1) * (per_disc // 2)

    assert len(result.tracks) <= count
