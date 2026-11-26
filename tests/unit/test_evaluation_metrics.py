"""Metric functions, checked against hand-calculated values."""

import pytest

from leadops.evaluation.metrics import (
    BinaryCounts,
    ConfusionMatrix,
    Ratio,
    accuracy,
    binary_counts,
    summary,
)


def test_a_zero_denominator_is_undefined_not_zero() -> None:
    ratio = Ratio(0, 0)
    assert ratio.value is None
    assert str(ratio) == "n/a (0 of 0)"
    assert ratio.as_dict() == {"count": 0, "of": 0, "value": None}


def test_a_ratio_shows_its_counts() -> None:
    assert str(Ratio(2, 3)) == "67% (2/3)"
    assert Ratio(2, 3).value == pytest.approx(2 / 3)


@pytest.mark.parametrize(("numerator", "denominator"), [(-1, 2), (3, 2), (0, -1)])
def test_impossible_ratios_are_refused(numerator: int, denominator: int) -> None:
    with pytest.raises(ValueError):
        Ratio(numerator, denominator)


def test_accuracy_counts_equal_pairs() -> None:
    assert accuracy([("a", "a"), ("a", "b"), ("b", "b"), ("c", "a")]) == Ratio(2, 4)
    assert accuracy([]) == Ratio(0, 0)


def test_binary_counts_hand_example() -> None:
    # truth, predicted: 2 true positives, 1 false positive, 1 false negative, 2 true negatives
    pairs = [(True, True), (True, True), (True, False), (False, True), (False, False)] + [
        (False, False)
    ]
    counts = binary_counts(pairs)
    assert counts == BinaryCounts(tp=2, fp=1, fn=1, tn=2)
    assert counts.precision == Ratio(2, 3)  # 2 / (2 + 1)
    assert counts.recall == Ratio(2, 3)  # 2 / (2 + 1)
    assert counts.accuracy == Ratio(4, 6)


def test_precision_and_recall_differ_when_errors_differ() -> None:
    counts = BinaryCounts(tp=3, fp=1, fn=2, tn=4)
    assert counts.precision.value == pytest.approx(0.75)  # 3 / 4
    assert counts.recall.value == pytest.approx(0.6)  # 3 / 5


def test_no_predicted_positives_leaves_precision_undefined() -> None:
    counts = binary_counts([(True, False), (False, False)])
    assert counts.precision.value is None
    assert counts.recall == Ratio(0, 1)


def test_confusion_matrix_hand_example() -> None:
    pairs = [("A", "A"), ("A", "A"), ("A", "B"), ("B", "B"), ("B", "C"), ("C", "C"), ("C", "A")]
    matrix = ConfusionMatrix.build(pairs, ["A", "B", "C"])
    assert matrix.counts["A"] == {"A": 2, "B": 1, "C": 0}
    assert matrix.counts["C"] == {"A": 1, "B": 0, "C": 1}
    assert matrix.accuracy == Ratio(4, 7)
    a = matrix.for_class("A")
    assert (a.tp, a.fp, a.fn, a.tn) == (2, 1, 1, 3)
    assert a.precision == Ratio(2, 3)  # A predicted 3 times, right twice
    assert a.recall == Ratio(2, 3)  # A expected 3 times, found twice
    b = matrix.for_class("B")
    assert (b.precision, b.recall) == (Ratio(1, 2), Ratio(1, 2))


def test_confusion_matrix_keeps_unlisted_labels_and_empty_classes() -> None:
    matrix = ConfusionMatrix.build([("A", "Z")], ["A", "B"])
    assert matrix.labels == ("A", "B", "Z")
    assert matrix.for_class("B").precision.value is None
    assert matrix.for_class("B").recall.value is None
    assert matrix.as_dict()["per_class"]["A"]["support"] == 1


def test_summary() -> None:
    assert summary([3.0, 1.0, 2.0]) == {"n": 3, "mean": 2.0, "median": 2.0, "max": 3.0}
    assert summary([1.0, 2.0, 3.0, 10.0])["median"] == 2.5
    assert summary([]) == {"n": 0, "mean": None, "median": None, "max": None}


def test_f1_hand_examples() -> None:
    # P = R = 2/3 -> F1 = 2/3; 2tp / (2tp + fp + fn) = 4 / 6
    assert BinaryCounts(tp=2, fp=1, fn=1, tn=2).f1 == pytest.approx(2 / 3)
    # P = 0.75, R = 0.6 -> F1 = 2PR / (P + R) = 0.9 / 1.35 = 6 / 9
    assert BinaryCounts(tp=3, fp=1, fn=2, tn=4).f1 == pytest.approx(6 / 9)
    assert BinaryCounts(tp=0, fp=0, fn=0, tn=5).f1 is None
    assert BinaryCounts(tp=0, fp=1, fn=1).f1 == 0.0
