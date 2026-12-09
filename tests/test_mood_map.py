import json
import math
from collections.abc import Callable
from dataclasses import replace

import pytest
from conftest import ClassificationFactory, TrackFactory
from hypothesis import given, settings
from hypothesis import strategies as st

from volumio_playlist_studio.config import PlaylistDefaults
from volumio_playlist_studio.models import (
    Attribute,
    AttributeScore,
    ClassificationResult,
    CustomMood,
    Genre,
    Mood,
    TitleSource,
    Track,
)
from volumio_playlist_studio.mood_map import (
    MOOD_POSITIONS,
    CircleRequest,
    MapPoint,
    build_track_map,
    generate_circle_playlist,
    select_circle_tracks,
    track_point,
)
from volumio_playlist_studio.playlist import PLAYLIST_MOODS, Candidate, GenreMode

DEFAULTS = PlaylistDefaults()
# 円の中心にする雰囲気の位置。テストの曲はここからのずれで置く
CENTER = MOOD_POSITIONS[Mood.RELAX]

Placer = Callable[..., Candidate]


def custom_mood(x: float, y: float, mood_id: int = 1) -> CustomMood:
    """自由記述の雰囲気（架空）。"""
    return CustomMood(
        id=mood_id, name="雨の午後", description="雨の日曜の午後、本を読みながら", x=x, y=y,
        attributes={Attribute.BRIGHTNESS: AttributeScore(x, confidence=0.8), Attribute.ENERGY: AttributeScore(y)},
        expressible=0.9, question_version="jev-mood-test", model="jev-test", created_at="2026-11-11T00:00:00+00:00",
    )  # fmt: skip


def test_every_playlist_mood_except_omakase_has_position_within_map() -> None:
    assert set(MOOD_POSITIONS) == set(PLAYLIST_MOODS) - {Mood.OMAKASE}
    for point in MOOD_POSITIONS.values():
        assert 0.0 <= point.x <= 1.0
        assert 0.0 <= point.y <= 1.0


def test_mood_positions_follow_impression() -> None:
    # 横軸は明るさ、縦軸はエネルギー感
    assert MOOD_POSITIONS[Mood.MELLOW].x < MOOD_POSITIONS[Mood.MORNING].x
    assert MOOD_POSITIONS[Mood.SLEEP].y < MOOD_POSITIONS[Mood.WORKOUT].y
    # 緊迫・スリリングは暗く激しい（左上）、夜の街・クールは暗めで中くらいの勢い
    tense = MOOD_POSITIONS[Mood.TENSE]
    assert tense.x < MOOD_POSITIONS[Mood.ENERGETIC].x
    assert tense.y > MOOD_POSITIONS[Mood.DRIVE].y
    night_city = MOOD_POSITIONS[Mood.NIGHT_CITY]
    assert night_city.x < MOOD_POSITIONS[Mood.FOCUS].x
    assert MOOD_POSITIONS[Mood.MELLOW].y < night_city.y < tense.y


def test_track_is_placed_by_brightness_and_energy(
    make_track: TrackFactory, make_classification: ClassificationFactory
) -> None:
    classification = make_classification(engine="jev", brightness=0.2, energy=0.9, relaxation=0.1)
    candidate = Candidate(make_track(), classification, classification.genre)

    assert track_point(candidate) == MapPoint(0.2, 0.9)


def test_tracks_without_both_axes_are_counted_separately(
    make_track: TrackFactory, make_classification: ClassificationFactory
) -> None:
    placed = make_classification(engine="jev", brightness=0.8, energy=0.3)
    # ルールベースは明るさを判定しない
    brightness_held = make_classification(brightness=None, energy=0.5)
    brightness_missing = make_classification(energy=0.5)
    energy_held = make_classification(engine="jev", brightness=0.5, energy=None)
    candidates = [
        Candidate(make_track(), placed, placed.genre),
        Candidate(make_track(), brightness_held, brightness_held.genre),
        Candidate(make_track(), brightness_missing, brightness_missing.genre),
        Candidate(make_track(), energy_held, energy_held.genre),
        Candidate(make_track(), None, None),
    ]

    track_map = build_track_map(candidates)

    assert [p.candidate for p in track_map.points] == [candidates[0]]
    assert track_map.points[0].point == MapPoint(0.8, 0.3)
    assert track_map.held == 3
    assert track_map.unclassified == 1


def test_empty_library_has_empty_map() -> None:
    track_map = build_track_map([])

    assert track_map.points == []
    assert track_map.held == 0
    assert track_map.unclassified == 0


@pytest.fixture
def place(make_track: TrackFactory, make_classification: ClassificationFactory) -> Placer:
    """円の中心からのずれ（dx, dy）の位置に曲を置いた候補を作る。追加の引数は曲の項目を上書きする。"""

    def _place(dx: float, dy: float, genre: Genre = Genre.POP, **track_overrides: object) -> Candidate:
        classification = make_classification(genre=genre, engine="jev", brightness=CENTER.x + dx, energy=CENTER.y + dy)
        return Candidate(make_track(**track_overrides), classification, genre)

    return _place


def ids(candidates: list[Candidate]) -> set[int]:
    return {c.track.id for c in candidates}


def test_circle_selects_tracks_inside_circle_including_boundary(
    place: Placer, make_track: TrackFactory, make_classification: ClassificationFactory
) -> None:
    inside = place(0.1, 0.0)
    on_boundary = place(0.0, 0.25)
    outside = place(0.0, -0.26)
    held_classification = make_classification(engine="jev", brightness=None, energy=CENTER.y)
    held = Candidate(make_track(), held_classification, held_classification.genre)
    unclassified = Candidate(make_track(), None, None)
    request = CircleRequest(Mood.RELAX, radius=0.25)

    result = generate_circle_playlist([inside, on_boundary, outside, held, unclassified], request, DEFAULTS)

    assert {t.track.id for t in result.tracks} == ids([inside, on_boundary])
    # スコアは中心への近さ（中心で 1、円周で 0）
    scores = {t.track.id: t.score for t in result.tracks}
    assert scores[inside.track.id] == pytest.approx(0.6)
    assert scores[on_boundary.track.id] == pytest.approx(0.0)
    assert result.shortfall is None


def test_circle_without_cap_selects_all_regardless_of_seed_and_randomness(place: Placer) -> None:
    # 利用回数が違っても（意外性が効く条件でも）、円の中は全部選ぶ
    candidates = [replace(place(0.02 * i, 0.0), usage_count=i) for i in range(8)]

    sets = [
        {t.track.id for t in generate_circle_playlist(
            candidates, CircleRequest(Mood.RELAX, radius=0.25, seed=seed, randomness=1.0, novelty=1.0), DEFAULTS
        ).tracks}
        for seed in (1, 2, 3)
    ]  # fmt: skip

    assert sets == [ids(candidates)] * 3


def test_track_count_cap_picks_tracks_nearest_to_center(place: Placer) -> None:
    far = place(0.2, 0.0)
    nearest = place(0.0, 0.05)
    middle = place(-0.1, 0.0)
    request = CircleRequest(Mood.RELAX, radius=0.25, track_count=2, randomness=0.0)

    result = generate_circle_playlist([far, nearest, middle], request, DEFAULTS)

    assert {t.track.id for t in result.tracks} == ids([nearest, middle])


def test_duration_cap_is_never_exceeded_and_filled_with_shorter_tracks(place: Placer) -> None:
    unknown_duration = place(0.0, 0.0, duration_sec=None)
    first = place(0.01, 0.0, duration_sec=1200.0)
    too_long = place(0.02, 0.0, duration_sec=900.0)
    fits = place(0.03, 0.0, duration_sec=600.0)
    request = CircleRequest(Mood.RELAX, radius=0.25, duration_min=30, randomness=0.0)

    result = generate_circle_playlist([unknown_duration, first, too_long, fits], request, DEFAULTS)

    assert {t.track.id for t in result.tracks} == ids([first, fits])
    assert result.total_duration_sec == 1800.0


def test_track_without_duration_is_selected_when_cap_is_not_by_duration(place: Placer) -> None:
    unknown_duration = place(0.0, 0.0, duration_sec=None)

    result = generate_circle_playlist([unknown_duration], CircleRequest(Mood.RELAX, radius=0.25), DEFAULTS)

    assert [t.track.id for t in result.tracks] == [unknown_duration.track.id]


def test_circle_excludes_short_tracks_and_tracks_without_duration_when_requested(place: Placer) -> None:
    short = place(0.0, 0.0, duration_sec=30.0)
    exactly_min = place(0.01, 0.0, duration_sec=90.0)
    unknown = place(0.02, 0.0, duration_sec=None)
    request = CircleRequest(Mood.RELAX, radius=0.25, min_track_sec=90)

    result = generate_circle_playlist([short, exactly_min, unknown], request, DEFAULTS)

    assert [t.track.id for t in result.tracks] == [exactly_min.track.id]


def test_circle_applies_genre_filter_and_removes_duplicates(place: Placer) -> None:
    jazz = place(0.0, 0.0, genre=Genre.JAZZ, title="同じ曲", artist="同じ人")
    jazz_duplicate = place(0.05, 0.0, genre=Genre.JAZZ, title="同じ曲", artist="同じ人")
    pop = place(0.0, 0.05, genre=Genre.POP)
    request = CircleRequest(Mood.RELAX, radius=0.25, genre_mode=GenreMode.ONLY, genres=(Genre.JAZZ,))

    result = generate_circle_playlist([jazz, jazz_duplicate, pop], request, DEFAULTS)

    assert [t.track.id for t in result.tracks] == [jazz.track.id]


def test_circle_center_is_mood_position() -> None:
    assert CircleRequest(Mood.MELLOW, radius=0.25).center == MapPoint(0.0, 0.3)


def test_circle_center_can_be_custom_mood_position(
    make_track: TrackFactory, make_classification: ClassificationFactory
) -> None:
    def at(x: float, y: float) -> Candidate:
        classification = make_classification(engine="jev", brightness=x, energy=y)
        return Candidate(make_track(), classification, classification.genre)

    # 自由記述の雰囲気の位置（0.1, 0.9）の周りだけを選び、既存の雰囲気の位置は使わない
    near_custom = at(0.15, 0.85)
    near_relax = at(0.6, 0.25)
    request = CircleRequest(custom_mood(0.1, 0.9), radius=0.1)

    result = generate_circle_playlist([near_custom, near_relax], request, DEFAULTS)

    assert request.center == MapPoint(0.1, 0.9)
    assert [t.track.id for t in result.tracks] == [near_custom.track.id]


def test_custom_mood_circle_orders_from_low_energy_without_winding_down(
    make_track: TrackFactory, make_classification: ClassificationFactory
) -> None:
    # 自由記述の雰囲気は、リラックスなどのように終盤に向けて落ち着かせる並びにしない
    def at(energy: float) -> Candidate:
        classification = make_classification(engine="jev", brightness=0.5, energy=energy, relaxation=0.5)
        return Candidate(make_track(), classification, classification.genre)

    high, low, middle = at(0.6), at(0.4), at(0.5)
    custom = CircleRequest(custom_mood(0.5, 0.5), radius=0.25)
    unsmoothed = CircleRequest(custom_mood(0.5, 0.5), radius=0.25, smooth_order=False)

    ordered = generate_circle_playlist([high, low, middle], custom, DEFAULTS).tracks
    unordered = generate_circle_playlist([high, low, middle], unsmoothed, DEFAULTS).tracks

    assert [t.track.id for t in ordered] == ids_in_order([low, middle, high])
    # 曲順の調整をしない場合は中心に近い順
    assert unordered[0].track.id == middle.track.id


def ids_in_order(candidates: list[Candidate]) -> list[int]:
    return [c.track.id for c in candidates]


@pytest.mark.parametrize(
    ("request_", "message"),
    [
        (CircleRequest(Mood.OMAKASE, radius=0.25), "position on the map"),
        (CircleRequest(custom_mood(1.2, 0.5), radius=0.25), "custom mood position"),
        (CircleRequest(custom_mood(0.5, -0.1), radius=0.25), "custom mood position"),
        (CircleRequest(Mood.RELAX, radius=0.0), "radius"),
        (CircleRequest(Mood.RELAX, radius=0.8), "radius"),
        (CircleRequest(Mood.RELAX, radius=0.25, duration_min=60, track_count=10), "together"),
        (CircleRequest(Mood.RELAX, radius=0.25, duration_min=10), "duration_min"),
        (CircleRequest(Mood.RELAX, radius=0.25, track_count=0), "track_count"),
        (CircleRequest(Mood.RELAX, radius=0.25, genre_mode=GenreMode.ONLY), "genres"),
        (CircleRequest(Mood.RELAX, radius=0.25, novelty=1.5), "novelty"),
        (CircleRequest(Mood.RELAX, radius=0.25, min_track_sec=-1), "min_track_sec"),
        (CircleRequest(Mood.RELAX, radius=0.25, min_track_sec=DEFAULTS.max_min_track_sec + 1), "min_track_sec"),
        (CircleRequest(Mood.RELAX, radius=0.25, album_limit=0), "album_limit"),
        (CircleRequest(Mood.RELAX, radius=0.25, album_limit=DEFAULTS.max_album_limit + 1), "album_limit"),
    ],
)
def test_invalid_circle_request_is_rejected(request_: CircleRequest, message: str) -> None:
    with pytest.raises(ValueError, match=message):
        generate_circle_playlist([], request_, DEFAULTS)


def test_circle_request_records_method_center_and_radius() -> None:
    request = CircleRequest(Mood.SLEEP, radius=0.3, track_count=10, genre_mode=GenreMode.MIX, genres=(Genre.JAZZ,))

    data = json.loads(json.dumps(request.to_dict()))

    assert data["method"] == "circle"
    assert data["mood"] == "sleep"
    assert data["center"] == {"x": 0.5, "y": 0.0}
    assert data["radius"] == 0.3
    assert data["track_count"] == 10
    assert data["duration_min"] is None
    assert data["genre_mode"] == "mix"
    assert data["genres"] == ["jazz"]
    assert data["album_limit"] is None
    assert replace(request, album_limit=2).to_dict()["album_limit"] == 2


def test_custom_mood_circle_records_name_description_and_center_without_attributes() -> None:
    request = CircleRequest(custom_mood(0.25, 0.75, mood_id=7), radius=0.2)

    data = json.loads(json.dumps(request.to_dict(), ensure_ascii=False))

    assert data["method"] == "circle"
    # 自由記述の雰囲気は既存の雰囲気ではないため mood は空にし、削除後も再現できるよう名前・説明文・座標を残す
    assert data["mood"] is None
    assert data["custom_mood"] == {
        "id": 7,
        "name": "雨の午後",
        "description": "雨の日曜の午後、本を読みながら",
        "question_version": "jev-mood-test",
        "model": "jev-test",
    }
    assert data["center"] == {"x": 0.25, "y": 0.75}
    assert data["radius"] == 0.2
    # 属性の値などの判定結果は記録しない
    assert "attributes" not in json.dumps(data)


def _hypothesis_track(track_id: int, artist: int, duration: float | None) -> Track:
    return Track(
        id=track_id, library_root="/m", rel_path=f"{track_id}.flac", title=f"t{track_id}", artist=f"a{artist}",
        album=None, genre=None, year=None, track_number=None, duration_sec=duration, bitrate=None, sample_rate=None,
        channels=None, codec=None, file_size=1, mtime_ns=0, title_source=TitleSource.TAG, tags_repaired=False,
        quick_hash=None, status="active", tag_error=None,
    )  # fmt: skip


@st.composite
def placed_candidates(draw: st.DrawFn) -> list[Candidate]:
    candidates = []
    for i in range(draw(st.integers(min_value=0, max_value=40))):
        values = {
            Attribute.BRIGHTNESS: draw(st.one_of(st.none(), st.floats(min_value=0, max_value=1))),
            Attribute.ENERGY: draw(st.one_of(st.none(), st.floats(min_value=0, max_value=1))),
        }
        classification = ClassificationResult(
            engine="jev", engine_version="v", model=None, genre=None, genre_confidence=None,
            genre_probabilities=None, mood=None, attributes={a: AttributeScore(v) for a, v in values.items()},
        )  # fmt: skip
        duration = draw(st.one_of(st.none(), st.floats(min_value=30, max_value=900)))
        track = _hypothesis_track(i + 1, draw(st.integers(0, 3)), duration)
        candidates.append(Candidate(track, classification, None, draw(st.integers(0, 5))))

    return candidates


@st.composite
def circle_requests(draw: st.DrawFn) -> CircleRequest:
    cap = draw(st.sampled_from(["none", "duration", "count"]))
    mood: Mood | CustomMood = draw(
        st.one_of(
            st.sampled_from(sorted(MOOD_POSITIONS)),
            st.builds(custom_mood, st.floats(min_value=0, max_value=1), st.floats(min_value=0, max_value=1)),
        )
    )
    return CircleRequest(
        mood=mood,
        radius=draw(st.floats(min_value=DEFAULTS.min_circle_radius, max_value=DEFAULTS.max_circle_radius)),
        duration_min=draw(st.integers(DEFAULTS.min_duration_min, DEFAULTS.max_duration_min))
        if cap == "duration"
        else None,
        track_count=draw(st.integers(1, 20)) if cap == "count" else None,
        seed=draw(st.integers(min_value=0, max_value=1000)),
        randomness=draw(st.floats(min_value=0, max_value=1)),
        min_track_sec=draw(st.one_of(st.just(0), st.integers(min_value=1, max_value=DEFAULTS.max_min_track_sec))),
    )


@settings(max_examples=60)
@given(candidates=placed_candidates(), circle=circle_requests())
def test_circle_playlist_invariants(candidates: list[Candidate], circle: CircleRequest) -> None:
    result = generate_circle_playlist(candidates, circle, DEFAULTS)

    chosen = [t.track.id for t in result.tracks]
    assert len(chosen) == len(set(chosen))
    mood = circle.mood
    center = MapPoint(mood.x, mood.y) if isinstance(mood, CustomMood) else MOOD_POSITIONS[mood]
    radius = circle.radius
    for item in result.tracks:
        point = track_point(item.candidate)
        assert point is not None
        assert math.hypot(point.x - center.x, point.y - center.y) <= radius + 1e-6
        assert item.score is not None
        assert 0.0 <= item.score <= 1.0
        if circle.min_track_sec:
            assert item.track.duration_sec is not None
            assert item.track.duration_sec >= circle.min_track_sec

    if circle.duration_min is not None:
        assert result.total_duration_sec <= circle.duration_min * 60

    if circle.track_count is not None:
        assert len(chosen) <= circle.track_count

    if not circle.capped:
        # 上限がなければ、円の中の曲（重複を除く）はすべて選ぶ。テストの曲はすべて曲名が異なる
        inside = [
            c for c in candidates
            if (p := track_point(c)) is not None and math.hypot(p.x - center.x, p.y - center.y) < radius - 1e-6
            and (not circle.min_track_sec or (c.track.duration_sec or 0.0) >= circle.min_track_sec)
        ]  # fmt: skip
        assert ids(inside) <= set(chosen)

    assert generate_circle_playlist(candidates, circle, DEFAULTS).tracks == result.tracks
    # プレビュー用の選曲（曲順を決めない）も、選ばれる曲は同じ
    assert sorted(t.track.id for t in select_circle_tracks(candidates, circle, DEFAULTS).tracks) == sorted(chosen)


def _album_in_circle(place: Placer, folder: str, album: str | None, count: int, start: float = 0.0) -> list[Candidate]:
    """同じアルバムの曲を、中心から少しずつ離れた位置に置く（先の曲ほど中心に近い）。"""
    return [place(start + i * 0.01, 0.0, rel_path=f"{folder}/{i:02d}-{start}.flac", album=album) for i in range(count)]


def test_uncapped_circle_prefers_album_limit_and_keeps_tracks_nearest_to_center(place: Placer) -> None:
    single = _album_in_circle(place, "A/Single", "Single", 5)
    double = [
        *_album_in_circle(place, "A/Double/CD1", "Double", 3, start=0.05),
        *_album_in_circle(place, "A/Double/CD2", "Double", 3, start=0.1),
    ]
    request = CircleRequest(Mood.RELAX, radius=0.25, album_limit=3)

    result = generate_circle_playlist([*single, *double], request, DEFAULTS)

    # 上限なしでも、1 枚は 3 曲・2 枚組は 4 曲まで。中心に近い曲から選ぶ
    assert {t.track.id for t in result.tracks} == ids([*single[:3], *double[:4]])
    assert result.warnings[0] == (
        "同じアルバムの曲数の上限により、円の中の 4 曲を選びませんでした（詳細設定で変更できます）。"
    )


def test_circle_without_album_limit_selects_every_track_in_circle(place: Placer) -> None:
    tracks = _album_in_circle(place, "A/Single", "Single", 5)

    result = generate_circle_playlist(tracks, CircleRequest(Mood.RELAX, radius=0.25), DEFAULTS)

    assert {t.track.id for t in result.tracks} == ids(tracks)
    assert not any("アルバム" in w for w in result.warnings)


def test_circle_album_limit_ignores_tracks_without_album(place: Placer) -> None:
    loose = [place(i * 0.01, 0.0, rel_path=f"Loose/{i:02d}.flac", album=None) for i in range(4)]

    selection = select_circle_tracks(loose, CircleRequest(Mood.RELAX, radius=0.25, album_limit=1), DEFAULTS)

    assert {t.track.id for t in selection.tracks} == ids(loose)
    assert selection.album_limited == 0


def test_capped_circle_reports_album_limit_only_when_cap_is_not_reached(place: Placer) -> None:
    first = _album_in_circle(place, "A/First", "First", 4)
    second = _album_in_circle(place, "A/Second", "Second", 4, start=0.1)
    candidates = [*first, *second]

    # 曲数の上限まで選べた場合は、上限を超える曲をほかのアルバムの曲で埋めたため、選ばなかった曲数を示さない
    filled = select_circle_tracks(
        candidates, CircleRequest(Mood.RELAX, radius=0.25, track_count=4, randomness=0.0, album_limit=2), DEFAULTS
    )
    assert {t.track.id for t in filled.tracks} == ids([*first[:2], *second[:2]])
    assert filled.album_limited == 0

    short = generate_circle_playlist(
        candidates, CircleRequest(Mood.RELAX, radius=0.25, track_count=6, randomness=0.0, album_limit=2), DEFAULTS
    )
    assert len(short.tracks) == 4
    assert "円の中の 4 曲を選びませんでした" in short.warnings[0]


def test_circle_duration_cap_filled_does_not_report_album_limit(place: Placer) -> None:
    # 5 分の曲 10 曲ずつのアルバムが 8 枚。1 アルバム 2 曲までで 60 分（12 曲）ちょうどまで選べる
    candidates = [
        place(a * 0.02 + i * 0.001, 0.0, rel_path=f"A/Album {a}/{i:02d}.flac", album=f"Album {a}", duration_sec=300.0)
        for a in range(8)
        for i in range(10)
    ]
    request = CircleRequest(Mood.RELAX, radius=0.25, duration_min=60, randomness=0.0, album_limit=2)

    result = generate_circle_playlist(candidates, request, DEFAULTS)

    assert len(result.tracks) == 12
    assert result.total_duration_sec == 3600.0
    # 上限まで選べたため、アルバムの上限を緩めても曲は増えない。選ばなかった曲数は示さない
    assert select_circle_tracks(candidates, request, DEFAULTS).album_limited == 0
    assert not any("アルバム" in w for w in result.warnings)


def test_circle_album_limit_counts_only_tracks_fitting_remaining_duration(place: Placer) -> None:
    # 中心に近い順に、同じアルバムの 1 分・15 分・9 分の曲、続いて別々のアルバムの 10 分の曲が 5 曲
    album = [
        place(0.0, 0.0, rel_path="A/Album/01.flac", album="Album", duration_sec=60.0),
        place(0.001, 0.0, rel_path="A/Album/02.flac", album="Album", duration_sec=900.0),
        place(0.002, 0.0, rel_path="A/Album/03.flac", album="Album", duration_sec=540.0),
    ]
    others = [
        place(0.01 + i * 0.001, 0.0, rel_path=f"A/Long {i}/01.flac", album=f"Long {i}", duration_sec=600.0)
        for i in range(5)
    ]
    request = CircleRequest(Mood.RELAX, radius=0.25, duration_min=60, randomness=0.0, album_limit=1)

    selection = select_circle_tracks([*album, *others], request, DEFAULTS)

    # 1 分 + 50 分を選び、残りは 9 分。アルバムの上限で飛ばした 2 曲のうち、残りにちょうど収まる 9 分の曲だけを数える
    assert {t.track.id for t in selection.tracks} == ids([album[0], *others])
    assert selection.album_limited == 1


def test_circle_album_limit_with_duration_cap(place: Placer) -> None:
    tracks = [
        place(i * 0.01, 0.0, rel_path=f"A/Album/{i:02d}.flac", album="Album", duration_sec=300.0) for i in range(6)
    ]
    request = CircleRequest(Mood.RELAX, radius=0.25, duration_min=60, randomness=0.0, album_limit=2)

    selection = select_circle_tracks(tracks, request, DEFAULTS)

    # 再生時間の上限には余裕があっても、アルバムの上限は破らない
    assert {t.track.id for t in selection.tracks} == ids(tracks[:2])
    assert selection.album_limited == 4
