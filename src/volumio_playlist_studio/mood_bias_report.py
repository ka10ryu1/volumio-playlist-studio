"""確認用レポートの「Jev のムードの偏り」の節（#49）。

人手でムードの正解や属性の評価を入力した曲について、Jev とルールベースの判定を比べる。
曲を特定できないよう、件数と平均だけを出す。

#49 では、人手の属性評価からもムードの正解を再現できなかったため（#77）、改善の指標を属性の誤差にしている。
"""

import re
from collections import Counter
from collections.abc import Iterable

from volumio_playlist_studio.classify.base import MOOD_COMPONENTS, mood_scores
from volumio_playlist_studio.classify.descriptors import describe, descriptor_levels
from volumio_playlist_studio.classify.jev import ATTRIBUTE_QUESTIONS
from volumio_playlist_studio.config import RATING_MAX, RATING_MIN
from volumio_playlist_studio.evaluation import rating_to_unit
from volumio_playlist_studio.models import (
    ATTRIBUTE_LABELS,
    MOOD_LABELS,
    Attribute,
    AudioFeatures,
    ClassificationResult,
    Mood,
)
from volumio_playlist_studio.storage.evaluations import EvaluationLabel, Split, Verdict

# 人でも区別に迷うため、取り違えても誤りとして数えないムードの組（#36 の評価での判断）
_INTERCHANGEABLE_MOODS = frozenset({Mood.RELAX, Mood.CALM_NIGHT})
_HELD_MOOD_LABEL = "判定保留"
_NOT_ANALYZED_LABEL = "未解析"
_SPLIT_LABELS = {Split.TUNING: "調整用", Split.HOLDOUT: "検証用"}


def mood_bias_section(
    labels: dict[int, EvaluationLabel],
    rules: dict[int, ClassificationResult],
    jev: dict[int, ClassificationResult],
    features: dict[int, AudioFeatures],
) -> list[str]:
    """人手の評価を入力した曲について、Jev とルールベースのムード・属性を比べる（#49）。

    Jev のムードや属性が、人手の評価からどちらにずれているか、どの属性のどの段階に偏っているかを確かめるための集計。
    保存済みの結果だけを使い、Jev には問い合わせない。曲を特定できないよう、件数と平均だけを出す。

    質問や閾値を直す材料にするため、調整用の曲だけを対象にする。検証用の曲は、直した後の独立した確認に残す
    （docs/evaluation.md の「過学習を防ぐ」）。

    Args:
        labels: 楽曲 ID ごとの人手評価。
        rules: 楽曲 ID ごとの、現在のバージョンのルールベースの結果。
        jev: 楽曲 ID ごとの、現在の質問のバージョンの Jev の結果。
        features: 楽曲 ID ごとの音響特徴量。Jev に送った区分を作り直すために使う。
    """
    labeled = [label for label in labels.values() if _mood_truth(label) is not None]
    truths = {
        label.track_id: truth
        for label in labeled
        if label.split == Split.TUNING and (truth := _mood_truth(label)) is not None
    }
    lines = [
        "### Jev のムードの偏り（人手の評価との比較）",
        "",
        f"- ムードの正解がある調整用の曲: {len(truths)} 曲（人でも判断できないとした曲を除く）。"
        f"検証用の {len(labeled) - len(truths)} 曲は、質問や閾値を直した後の確認に残すため含めない",
    ]
    if truths:
        lines += [
            "- 現在のバージョンの判定結果と比べる（評価したときに表示していた判定とは異なる場合がある）。"
            "リラックスと穏やかな夜の取り違えは、人でも区別に迷うため誤りに含めない",
            _mood_accuracy_line("Jev", truths, jev),
            _mood_accuracy_line("ルールベース", truths, rules),
        ]

    rated = {track_id: label for track_id, label in labels.items() if label.split == Split.TUNING and label.ratings}
    if rated:
        lines += [
            "",
            f"属性ごとの人手の評価とのずれ（属性の評価がある調整用の {len(rated)} 曲。"
            "人手の 5 段階評価を 0〜1 に換算して曲ごとに比べ、判定保留・未判定・未入力の値は除く。"
            "ずれの平均はプラスなら人手より高い）:",
            "",
            *_attribute_error_table(rated, rules, jev),
            "",
            "人手のエネルギー感の評価ごとの、Jev に送った音響特徴量の区分の曲数（属性の評価がある調整用の曲。"
            "区分は現在の解析結果から作り直したもの。エネルギー感は Jev / ルールベースの平均）:",
            "",
            *_descriptor_table(rated, rules, jev, features),
        ]

    if not truths:
        return lines

    groups = _mood_groups(truths, jev)
    if not groups:
        return lines

    lines += [
        "",
        "正解（行）と Jev の判定（列）の曲数:",
        "",
        *_mood_confusion_table(truths, jev),
        "",
        "正解（行）とルールベースの判定（列）の曲数（Jev で判定済みの曲に限らない）:",
        "",
        *_mood_confusion_table(truths, rules),
        "",
        "以下は Jev で判定済みの曲を、正解と Jev の判定の組ごとに分けた平均。ルールベースと人手は同じ曲の値で、"
        "判定保留・未判定・未入力の値は平均に含めない（値がなければ「-」）。",
        "",
        "ムードの適合度（ムードを決める属性の平均。Jev / ルールベース）:",
        "",
        *_mood_score_table(groups, rules, jev),
        "",
        "属性の値（0〜1。Jev / ルールベース / 人手の 5 段階評価を 0〜1 に換算した値）:",
        "",
        *_attribute_value_table(groups, labels, rules, jev),
    ]
    for attribute, (_, criteria) in ATTRIBUTE_QUESTIONS.items():
        lines += [
            "",
            f"Jev の{ATTRIBUTE_LABELS[attribute]}（{attribute.value}）の段階ごとの確率の平均"
            f"（段階 0 が最も低く {len(criteria) - 1} が最も高い）:",
            "",
            *_probability_table(groups, jev, attribute, len(criteria)),
        ]

    return lines


def version_error_section(
    labels: dict[int, EvaluationLabel],
    rules: dict[int, ClassificationResult],
    jev_versions: dict[str, dict[int, ClassificationResult]],
) -> list[str]:
    """Jev の質問のバージョンごとに、人手の属性評価とのずれを調整用・検証用に分けて比べる（#49）。

    質問を直した効果を、直す前のバージョンと同じ曲で比べるための集計。検証用の曲は、質問を直した後に採否を
    判断するためにだけ使う。この結果を見て質問を直し直すと検証用の意味がなくなる（docs/evaluation.md の
    「過学習を防ぐ」）。

    Args:
        labels: 楽曲 ID ごとの人手評価。
        rules: 楽曲 ID ごとの、現在のバージョンのルールベースの結果。
        jev_versions: 質問のバージョンごとの、楽曲 ID ごとの Jev の結果。
    """
    versions = sorted(jev_versions, key=_natural_key)
    lines = [
        "### Jev の質問のバージョンごとの属性の誤差（人手の評価との比較）",
        "",
        "- 値はずれの平均（平均絶対誤差、比べた曲数）。人手の 5 段階評価を 0〜1 に換算して曲ごとに比べ、"
        "判定保留・未判定の値は除く。ずれの平均はプラスなら人手より高い",
        "- 検証用の曲は、質問を直した後に採否を判断するためにだけ使う。この結果を見て質問を直し直さない",
    ]
    for split in Split:
        rated = {i: label for i, label in labels.items() if label.split == split and label.ratings}
        name = _SPLIT_LABELS[split]
        if not rated:
            lines += ["", f"{name}: 属性の評価がある曲なし（精度評価で属性の評価を入力すると集計する）"]
            continue

        judged = "、".join(f"{v} {sum(1 for i in rated if i in jev_versions[v])} 曲" for v in versions)
        lines += [
            "",
            f"{name}（属性の評価がある {len(rated)} 曲。Jev で判定済み: {judged or 'なし'}）:",
            "",
            "| 属性 | " + " | ".join([*(f"Jev {v}" for v in versions), "ルールベース"]) + " |",
            "|---|" + "---:|" * (len(versions) + 1),
        ]
        for attribute in Attribute:
            cells = [_error_cell(_signed_errors(rated, jev_versions[v], attribute)) for v in versions]
            cells.append(_error_cell(_signed_errors(rated, rules, attribute)))
            lines.append(f"| {ATTRIBUTE_LABELS[attribute]} | " + " | ".join(cells) + " |")

    return lines


def _natural_key(version: str) -> list[int | str]:
    """バージョン名の数字を数値として並べる（例: jev-questions-2 を jev-questions-10 より前にする）。"""
    return [int(part) if part.isdigit() else part for part in re.split(r"(\d+)", version)]


def _error_cell(errors: list[float]) -> str:
    if not errors:
        return "-"

    return f"{_signed(sum(errors) / len(errors))}（{_mean(abs(e) for e in errors)}、{len(errors)} 曲）"


def _signed(value: float) -> str:
    """符号付きで小数 2 桁にする。丸めて 0 になる負の値は +0.00 にする。"""
    return f"{round(value, 2) + 0.0:+.2f}"


def _attribute_error_table(
    rated: dict[int, EvaluationLabel],
    rules: dict[int, ClassificationResult],
    jev: dict[int, ClassificationResult],
) -> list[str]:
    lines = [
        "| 属性 | Jev の曲数 | Jev のずれの平均 | Jev の平均絶対誤差 "
        "| ルールベースの曲数 | ルールベースのずれの平均 | ルールベースの平均絶対誤差 |",
        "|---|---:|---:|---:|---:|---:|---:|",
    ]
    for attribute in Attribute:
        cells = []
        for results in (jev, rules):
            errors = _signed_errors(rated, results, attribute)
            mean_abs = _mean(abs(e) for e in errors)
            signed = _signed(sum(errors) / len(errors)) if errors else "-"
            cells += [str(len(errors)), signed, mean_abs]

        lines.append(f"| {ATTRIBUTE_LABELS[attribute]} | " + " | ".join(cells) + " |")

    return lines


def _signed_errors(
    rated: dict[int, EvaluationLabel], results: dict[int, ClassificationResult], attribute: Attribute
) -> list[float]:
    """判定の値から人手の評価（0〜1 に換算）を引いた値。どちらかがない曲は除く。"""
    errors = []
    for track_id, label in rated.items():
        rating = label.ratings.get(attribute)
        result = results.get(track_id)
        value = None if result is None else result.attribute_value(attribute)
        if rating is not None and value is not None:
            errors.append(value - rating_to_unit(rating))

    return errors


def _descriptor_table(
    rated: dict[int, EvaluationLabel],
    rules: dict[int, ClassificationResult],
    jev: dict[int, ClassificationResult],
    features: dict[int, AudioFeatures],
) -> list[str]:
    """人手のエネルギー感の評価ごとに、Jev に送った音響特徴量の区分を数える。

    静かな曲を Jev が静かだと受け取れているかを確かめるため、区分ごとの曲数を低い順に並べる。
    区分の表現は括弧内の説明を省いて短くする。
    """
    levels = descriptor_levels()
    lines = [
        "| 人手のエネルギー感 | 曲数 | エネルギー感 | " + " | ".join(levels) + " |",
        "|---:|---:|---:|" + "---|" * len(levels),
    ]
    for rating in range(RATING_MIN, RATING_MAX + 1):
        ids = [i for i, label in rated.items() if label.ratings.get(Attribute.ENERGY) == rating]
        if not ids:
            continue

        energy = (
            f"{_mean(jev[i].attribute_value(Attribute.ENERGY) for i in ids if i in jev)} / "
            f"{_mean(rules[i].attribute_value(Attribute.ENERGY) for i in ids if i in rules)}"
        )
        described = [describe(features[i]) for i in ids if i in features]
        not_analyzed = len(ids) - len(described)
        cells = []
        for name, order in levels.items():
            counts = Counter(d[name] for d in described)
            parts = [f"{_short(level)} {counts[level]}" for level in order if counts[level]]
            if not_analyzed:
                parts.append(f"{_NOT_ANALYZED_LABEL} {not_analyzed}")

            cells.append("、".join(parts))

        lines.append(f"| {rating} | {len(ids)} | {energy} | " + " | ".join(cells) + " |")

    return lines


def _short(level: str) -> str:
    """区分の表現から括弧内の説明を除く（例: 「slow (70-95 BPM)」→「slow」）。"""
    return level.split(" (", 1)[0]


def _mood_truth(label: EvaluationLabel) -> Mood | None:
    """人手が正しいとしたムード。判定の正誤を「判断できない」とした曲や未評価の曲は None。"""
    if label.mood_verdict in {Verdict.CORRECT, Verdict.INCORRECT}:
        return label.mood_label

    return None


def _mood_matches(truth: Mood, predicted: Mood) -> bool:
    return truth == predicted or {truth, predicted} <= _INTERCHANGEABLE_MOODS


def _mood_accuracy_line(engine_label: str, truths: dict[int, Mood], results: dict[int, ClassificationResult]) -> str:
    pairs = [(truths[i], results[i].mood) for i in truths if i in results]
    decided = [(t, p) for t, p in pairs if p is not None]
    correct = sum(1 for t, p in decided if _mood_matches(t, p))
    swapped = sum(1 for t, p in decided if t != p and _mood_matches(t, p))
    errors = Counter(p for t, p in decided if not _mood_matches(t, p))
    breakdown = "、".join(f"{MOOD_LABELS[m]} {n}" for m, n in _by_mood_order(errors))
    breakdown = f"（判定の内訳: {breakdown}）" if breakdown else ""
    return (
        f"- {engine_label}: 判定済み {len(pairs)} 曲のうち判定保留 {len(pairs) - len(decided)} 曲、"
        f"正解 {correct} 曲（うちリラックスと穏やかな夜の取り違え {swapped} 曲）、誤り {sum(errors.values())} 曲"
        + breakdown
    )


def _mood_order(mood: Mood | None) -> int:
    """表の並び順。Mood の定義順で、判定保留（None）は最後。"""
    moods = list(Mood)
    return len(moods) if mood is None else moods.index(mood)


def _by_mood_order(counts: Counter[Mood]) -> list[tuple[Mood, int]]:
    return sorted(counts.items(), key=lambda item: _mood_order(item[0]))


def _mood_name(mood: Mood | None) -> str:
    return _HELD_MOOD_LABEL if mood is None else MOOD_LABELS[mood]


def _mood_groups(
    truths: dict[int, Mood], jev: dict[int, ClassificationResult]
) -> dict[tuple[Mood, Mood | None], list[int]]:
    """Jev で判定済みの曲を、（正解, Jev の判定）の組ごとに分ける。正解、判定の順に Mood の定義順で並べる。"""
    groups: dict[tuple[Mood, Mood | None], list[int]] = {}
    for track_id in sorted(truths.keys() & jev.keys()):
        groups.setdefault((truths[track_id], jev[track_id].mood), []).append(track_id)

    return dict(sorted(groups.items(), key=lambda item: (_mood_order(item[0][0]), _mood_order(item[0][1]))))


def _mood_confusion_table(truths: dict[int, Mood], results: dict[int, ClassificationResult]) -> list[str]:
    pairs = Counter((truths[i], results[i].mood) for i in truths if i in results)
    if not pairs:
        return ["- 判定済みの曲なし"]

    rows = sorted({t for t, _ in pairs}, key=_mood_order)
    # 判定に使うムードの候補は、該当する曲がなくても列に出す（偏りがないことも分かるように）
    columns = sorted({*MOOD_COMPONENTS, *(p for _, p in pairs)}, key=_mood_order)
    lines = [
        "| 正解 | " + " | ".join(_mood_name(c) for c in columns) + " |",
        "|---|" + "---:|" * len(columns),
    ]
    lines += [f"| {MOOD_LABELS[t]} | " + " | ".join(str(pairs[(t, c)]) for c in columns) + " |" for t in rows]
    return lines


def _group_label(truth: Mood, predicted: Mood | None) -> str:
    return f"{MOOD_LABELS[truth]} → {_mood_name(predicted)}"


def _mood_score_table(
    groups: dict[tuple[Mood, Mood | None], list[int]],
    rules: dict[int, ClassificationResult],
    jev: dict[int, ClassificationResult],
) -> list[str]:
    moods = list(MOOD_COMPONENTS)
    lines = [
        "| 正解 → Jev の判定 | 曲数 | " + " | ".join(MOOD_LABELS[m] for m in moods) + " |",
        "|---|---:|" + "---:|" * len(moods),
    ]
    for (truth, predicted), ids in groups.items():
        jev_scores = [mood_scores(jev[i].attributes) for i in ids]
        rule_scores = [mood_scores(rules[i].attributes) for i in ids if i in rules]
        cells = [
            f"{_mean([s[m] for s in jev_scores if m in s])} / {_mean([s[m] for s in rule_scores if m in s])}"
            for m in moods
        ]
        lines.append(f"| {_group_label(truth, predicted)} | {len(ids)} | " + " | ".join(cells) + " |")

    return lines


def _attribute_value_table(
    groups: dict[tuple[Mood, Mood | None], list[int]],
    labels: dict[int, EvaluationLabel],
    rules: dict[int, ClassificationResult],
    jev: dict[int, ClassificationResult],
) -> list[str]:
    attributes = list(Attribute)
    lines = [
        "| 正解 → Jev の判定 | 曲数 | " + " | ".join(ATTRIBUTE_LABELS[a] for a in attributes) + " |",
        "|---|---:|" + "---:|" * len(attributes),
    ]
    for (truth, predicted), ids in groups.items():
        cells = []
        for attribute in attributes:
            jev_values = [jev[i].attribute_value(attribute) for i in ids]
            rule_values = [rules[i].attribute_value(attribute) for i in ids if i in rules]
            ratings = [labels[i].ratings.get(attribute) for i in ids]
            human = [None if r is None else rating_to_unit(r) for r in ratings]
            cells.append(f"{_mean(jev_values)} / {_mean(rule_values)} / {_mean(human)}")

        lines.append(f"| {_group_label(truth, predicted)} | {len(ids)} | " + " | ".join(cells) + " |")

    return lines


def _probability_table(
    groups: dict[tuple[Mood, Mood | None], list[int]],
    jev: dict[int, ClassificationResult],
    attribute: Attribute,
    level_count: int,
) -> list[str]:
    """属性の段階ごとの確率の平均。判定保留の曲も確率は保存しているため平均に含め、件数を別の列に出す。"""
    levels = [str(level) for level in range(level_count)]
    lines = [
        "| 正解 → Jev の判定 | 曲数 | " + " | ".join(levels) + " | 判定保留 |",
        "|---|---:|" + "---:|" * (len(levels) + 1),
    ]
    for (truth, predicted), ids in groups.items():
        scores = [jev[i].attributes.get(attribute) for i in ids]
        probabilities = [s.probabilities for s in scores if s is not None and s.probabilities is not None]
        held = sum(1 for s in scores if s is not None and s.is_held)
        cells = [_mean([p.get(level, 0.0) for p in probabilities]) for level in levels]
        lines.append(f"| {_group_label(truth, predicted)} | {len(ids)} | " + " | ".join(cells) + f" | {held} |")

    return lines


def _mean(values: Iterable[float | None]) -> str:
    """値の平均を小数 2 桁で返す。None は除き、値がなければ「-」。"""
    known = [v for v in values if v is not None]
    return f"{sum(known) / len(known):.2f}" if known else "-"
