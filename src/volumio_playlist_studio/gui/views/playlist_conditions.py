"""プレイリスト作成画面で、曲一覧を生成した条件を説明し、入力中の条件と比べる。

比べるのは選曲結果に影響する値だけにする。無効にした入力欄の値（全ジャンルでのジャンル選択など）や、
選曲に使われない値（上限なしの円での意外性・ランダム性など）だけが違う場合は、反映済みとして扱う。
"""

from dataclasses import replace

from volumio_playlist_studio.albums import album_track_limit
from volumio_playlist_studio.artist_playlist import ArtistRequest, artist_key
from volumio_playlist_studio.eras import EraCondition, era_label
from volumio_playlist_studio.gui.widgets import genre_label
from volumio_playlist_studio.models import (
    CLASSIFICATION_SOURCE_LABELS,
    MOOD_LABELS,
    ClassificationSource,
    CustomMood,
    Mood,
)
from volumio_playlist_studio.mood_map import DISPLAY_SCALE, CircleRequest
from volumio_playlist_studio.playlist import (
    CHILDREN_MODE_LABELS,
    CREATION_METHOD_LABELS,
    GENRE_MODE_LABELS,
    CreationMethod,
    GenreMode,
    PlaylistRequest,
)

# ArtistRequest は PlaylistRequest の派生のため、型で分岐するときは ArtistRequest を先に判定する
type Request = PlaylistRequest | CircleRequest | ArtistRequest

# プレイリスト名に並べるアーティストの数。残りは「ほか N 組」とする
_TITLE_ARTISTS = 2


def center_label(mood: Mood | CustomMood) -> str:
    """円の中心にする雰囲気の表示名。"""
    return mood.name if isinstance(mood, CustomMood) else MOOD_LABELS[mood]


def playlist_title(request: Request) -> str:
    """プレイリストの既定の名前と見出しに使う、条件の短い説明。"""
    if isinstance(request, CircleRequest):
        return f"{center_label(request.mood)}周辺"

    if isinstance(request, ArtistRequest):
        return _artist_title(request)

    return MOOD_LABELS[request.mood]


def _artist_title(request: ArtistRequest) -> str:
    """アーティストで選ぶ場合の短い説明。3 組以上は先頭の 2 組と残りの数で表す。"""
    names = list(request.artists)
    shown = names[:_TITLE_ARTISTS]
    title = "・".join(shown)
    if len(names) > len(shown):
        title += f" ほか {len(names) - len(shown)} 組"

    if request.mood != Mood.OMAKASE:
        title += f"（{MOOD_LABELS[request.mood]}）"

    return title


def condition_summary(request: Request) -> str:
    """作成方法・主な条件・長さ・ジャンルを 1 行で表す。"""
    items = dict(condition_items(request, None))
    parts = [items["作成方法"], playlist_title(request)]
    if isinstance(request, CircleRequest):
        parts.append(f"半径 {items['円の大きさ（半径）']}")
        parts.append(f"上限 {items['上限']}")
    else:
        parts.append(items["長さ"])

    if request.era is not None:
        parts.append(era_label(request.era))

    parts.append(items["ジャンル"])
    if request.album_limit is not None:
        parts.append(f"同じアルバムは CD 1 枚 {request.album_limit} 曲まで")

    if isinstance(request, PlaylistRequest) and request.relaxed:
        parts.append("条件を緩和")

    return "・".join(parts)


def condition_items(request: Request, source: ClassificationSource | None) -> list[tuple[str, str]]:
    """選曲結果に影響する条件を、（項目名, 表示する値）の組で画面の入力順に返す。

    Args:
        request: 生成条件。
        source: 候補の読み込みに使う分類結果の種類。None なら項目に含めない。
    """
    items: list[tuple[str, str]] = []
    if isinstance(request, CircleRequest):
        items += [
            ("作成方法", CREATION_METHOD_LABELS[CreationMethod.CIRCLE]),
            ("円の中心", center_label(request.mood)),
            ("円の大きさ（半径）", f"{request.radius * DISPLAY_SCALE:.1f}"),
            ("上限", _length_label(request.duration_min, request.track_count)),
        ]
    elif isinstance(request, ArtistRequest):
        items += [
            ("作成方法", CREATION_METHOD_LABELS[CreationMethod.ARTIST]),
            ("アーティスト", "、".join(request.artists)),
            ("雰囲気", MOOD_LABELS[request.mood]),
            ("長さ", _length_label(request.duration_min, request.track_count)),
        ]
    else:
        items += [
            ("作成方法", CREATION_METHOD_LABELS[CreationMethod.MOOD]),
            ("雰囲気", MOOD_LABELS[request.mood]),
            ("長さ", _length_label(request.duration_min, request.track_count)),
        ]

    genres = GENRE_MODE_LABELS[request.genre_mode]
    if request.genre_mode != GenreMode.ALL:
        genres += f"（{'、'.join(genre_label(g) for g in request.genres)}）"

    items += [
        ("年代", _era_item(request.era)),
        ("ジャンル", genres),
        ("子供向けの曲", CHILDREN_MODE_LABELS[request.children_mode]),
        ("短い曲を除外", f"{request.min_track_sec} 秒未満" if request.min_track_sec else "しない"),
        ("同じアルバムの曲数の上限", _album_limit_label(request.album_limit)),
    ]
    if _uses_preferences(request):
        items += [("選曲の意外性", f"{request.novelty:.1f}"), ("ランダム性", f"{request.randomness:.1f}")]

    if _uses_same_artist(request):
        items.append(("同じアーティストの連続を避ける", _yes_no(request.avoid_same_artist)))

    items += [
        ("同じ曲の重複を避ける", _yes_no(request.avoid_duplicates)),
        ("曲順を自然につなぐ", _yes_no(request.smooth_order)),
    ]
    if _uses_seed(request):
        items.append(("seed", str(request.seed)))

    if source is not None:
        items.append(("分類結果", CLASSIFICATION_SOURCE_LABELS[source]))

    return items


def unapplied_changes(
    generated: Request,
    generated_source: ClassificationSource,
    current: Request | None,
    current_source: ClassificationSource,
) -> list[str] | None:
    """入力中の条件で生成し直すと選曲結果が変わり得る場合に、生成時から変わった項目名を返す。

    条件の緩和は利用者が生成後に選ぶ操作で、入力欄にはないため比べない。

    Args:
        generated: 今の曲一覧を生成した条件。
        generated_source: 今の曲一覧の候補の読み込みに使った分類結果の種類。
        current: 入力中の条件。雰囲気・アーティスト・ジャンルが足りず条件を組み立てられない場合は None。
        current_source: 現在の設定の分類結果の種類。

    Returns:
        違いがなければ None。違う場合は変わった項目名（入力が足りない場合など、項目を特定できなければ空）。
    """
    if current is not None and generated_source == current_source and _effective(generated) == _effective(current):
        return None

    if current is None:
        return []

    before = dict(condition_items(generated, generated_source))
    after = dict(condition_items(current, current_source))
    # 片方にしかない項目（上限を外して使わなくなった意外性など）は、使うかどうかを決めた項目（上限・作成方法など）の
    # 違いとして表れるため挙げない
    return [label for label, value in after.items() if label in before and before[label] != value]


def unapplied_message(changes: list[str]) -> str:
    """`unapplied_changes` で見つかった違いを、未反映であることを伝える文にする。"""
    detail = f"（{'、'.join(changes)}）" if changes else ""
    return f"変更した条件はまだ曲一覧に反映されていません{detail}。"


def _effective(request: Request) -> Request:
    """選曲結果に影響しない値を固定値に置き換えた条件。比較だけに使う。"""
    if request.genre_mode == GenreMode.ALL:
        request = replace(request, genres=())
    elif request.genre_mode != GenreMode.MIX:
        # ジャンルの順序は、混ぜる場合に交互に取り出す順としてだけ使う（`playlist_selection.ranked_order`）
        request = replace(request, genres=tuple(sorted(set(request.genres))))

    if request.era is not None:
        # 年代の選択の順序は、選ばれる曲に影響しない
        request = replace(request, era=replace(request.era, decades=tuple(sorted(set(request.era.decades)))))

    if not _uses_preferences(request):
        request = replace(request, novelty=0.0, randomness=0.0)

    if not _uses_seed(request):
        request = replace(request, seed=0)

    if isinstance(request, ArtistRequest):
        # 選択の順序や大文字・小文字の違いは、選ばれる曲に影響しない（見出しの並びだけが変わる）
        request = replace(
            request,
            artists=tuple(sorted({artist_key(a) for a in request.artists})),
            avoid_same_artist=request.avoid_same_artist and _uses_same_artist(request),
        )

    if isinstance(request, PlaylistRequest):
        request = replace(request, relaxed=False)

    return request


def _uses_preferences(request: Request) -> bool:
    """意外性・ランダム性を使うかどうか。上限なしの円では円の中を全部選ぶため使わない。"""
    return not isinstance(request, CircleRequest) or request.capped


def _uses_seed(request: Request) -> bool:
    """乱数の seed を使うかどうか。seed はランダム性の乱数だけに使うため、ランダム性が効かなければ使わない。"""
    return _uses_preferences(request) and request.randomness > 0


def _uses_same_artist(request: Request) -> bool:
    """同じアーティストの連続を避ける設定を使うかどうか。アーティストが 1 組だけなら避けようがないため使わない。"""
    return not isinstance(request, ArtistRequest) or len({artist_key(a) for a in request.artists}) > 1


def _length_label(duration_min: int | None, track_count: int | None) -> str:
    if duration_min is not None:
        return f"再生時間 {duration_min} 分"

    if track_count is not None:
        return f"{track_count} 曲"

    return "なし"


def _era_item(era: EraCondition | None) -> str:
    return "指定しない" if era is None else f"{era_label(era)}（タグの年）"


def _album_limit_label(album_limit: int | None) -> str:
    if album_limit is None:
        return "制限しない"

    return (
        f"CD 1 枚 {album_track_limit(album_limit, 1)} 曲（2 枚組 {album_track_limit(album_limit, 2)} 曲・"
        f"3 枚組 {album_track_limit(album_limit, 3)} 曲）"
    )


def _yes_no(value: bool) -> str:
    return "する" if value else "しない"
