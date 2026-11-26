"""Counting metrics with explicit denominators.

Every rate is a Ratio: the count, the denominator and the value. A zero denominator
gives value None ("not defined"), never 0 or 1, so an empty class cannot look perfect
or hopeless in a report.
"""

from collections.abc import Hashable, Iterable, Sequence
from dataclasses import dataclass, field
from typing import Any


@dataclass(frozen=True)
class Ratio:
    numerator: int
    denominator: int

    def __post_init__(self) -> None:
        if self.numerator < 0 or self.denominator < 0 or self.numerator > self.denominator:
            raise ValueError("a ratio needs 0 <= numerator <= denominator")

    @property
    def value(self) -> float | None:
        return None if self.denominator == 0 else self.numerator / self.denominator

    def as_dict(self) -> dict[str, Any]:
        return {"count": self.numerator, "of": self.denominator, "value": self.value}

    def __str__(self) -> str:
        if self.value is None:
            return "n/a (0 of 0)"
        return f"{self.value:.0%} ({self.numerator}/{self.denominator})"


def accuracy(pairs: Iterable[tuple[Hashable, Hashable]]) -> Ratio:
    """Share of (expected, actual) pairs that are equal."""
    items = list(pairs)
    return Ratio(sum(1 for expected, actual in items if expected == actual), len(items))


@dataclass(frozen=True)
class BinaryCounts:
    """Counts for one positive class. Precision = tp / (tp + fp): of everything
    predicted positive, how much was right. Recall = tp / (tp + fn): of everything
    truly positive, how much was found."""

    tp: int = 0
    fp: int = 0
    fn: int = 0
    tn: int = 0

    @property
    def precision(self) -> Ratio:
        return Ratio(self.tp, self.tp + self.fp)

    @property
    def recall(self) -> Ratio:
        return Ratio(self.tp, self.tp + self.fn)

    @property
    def accuracy(self) -> Ratio:
        return Ratio(self.tp + self.tn, self.tp + self.fp + self.fn + self.tn)

    @property
    def f1(self) -> float | None:
        """Harmonic mean of precision and recall: 2tp / (2tp + fp + fn). None when there
        is nothing to measure (no true or predicted positives)."""
        denominator = 2 * self.tp + self.fp + self.fn
        return None if denominator == 0 else 2 * self.tp / denominator

    def as_dict(self) -> dict[str, Any]:
        return {
            "tp": self.tp,
            "fp": self.fp,
            "fn": self.fn,
            "tn": self.tn,
            "precision": self.precision.as_dict(),
            "recall": self.recall.as_dict(),
            "accuracy": self.accuracy.as_dict(),
            "f1": self.f1,
        }


def binary_counts(pairs: Iterable[tuple[bool, bool]]) -> BinaryCounts:
    """Counts from (truly positive, predicted positive) pairs."""
    tp = fp = fn = tn = 0
    for truth, predicted in pairs:
        if truth and predicted:
            tp += 1
        elif predicted:
            fp += 1
        elif truth:
            fn += 1
        else:
            tn += 1
    return BinaryCounts(tp=tp, fp=fp, fn=fn, tn=tn)


@dataclass(frozen=True)
class ConfusionMatrix:
    """counts[expected][actual]. labels fixes the row and column order; values seen in
    the data but missing from labels are appended, so nothing is dropped."""

    labels: tuple[str, ...]
    counts: dict[str, dict[str, int]] = field(default_factory=dict)

    @classmethod
    def build(cls, pairs: Iterable[tuple[str, str]], labels: Sequence[str]) -> "ConfusionMatrix":
        items = list(pairs)
        ordered = list(labels)
        for expected, actual in items:
            for label in (expected, actual):
                if label not in ordered:
                    ordered.append(label)
        counts = {row: {column: 0 for column in ordered} for row in ordered}
        for expected, actual in items:
            counts[expected][actual] += 1
        return cls(labels=tuple(ordered), counts=counts)

    @property
    def total(self) -> int:
        return sum(sum(row.values()) for row in self.counts.values())

    @property
    def accuracy(self) -> Ratio:
        return Ratio(sum(self.counts[label][label] for label in self.labels), self.total)

    def for_class(self, label: str) -> BinaryCounts:
        """One-vs-rest counts for one class."""
        tp = self.counts[label][label]
        fp = sum(self.counts[other][label] for other in self.labels if other != label)
        fn = sum(self.counts[label][other] for other in self.labels if other != label)
        return BinaryCounts(tp=tp, fp=fp, fn=fn, tn=self.total - tp - fp - fn)

    def as_dict(self) -> dict[str, Any]:
        return {
            "labels": list(self.labels),
            "counts": self.counts,
            "accuracy": self.accuracy.as_dict(),
            "per_class": {
                label: {
                    "support": sum(self.counts[label].values()),
                    "precision": self.for_class(label).precision.as_dict(),
                    "recall": self.for_class(label).recall.as_dict(),
                    "f1": self.for_class(label).f1,
                }
                for label in self.labels
            },
        }


def summary(values: Sequence[float]) -> dict[str, float | int | None]:
    """Count, mean, median and maximum; None for an empty sample."""
    if not values:
        return {"n": 0, "mean": None, "median": None, "max": None}
    ordered = sorted(values)
    middle = len(ordered) // 2
    median = ordered[middle] if len(ordered) % 2 else (ordered[middle - 1] + ordered[middle]) / 2
    return {
        "n": len(ordered),
        "mean": sum(ordered) / len(ordered),
        "median": median,
        "max": ordered[-1],
    }
