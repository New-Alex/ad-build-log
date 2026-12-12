import pytest

from progress import progress_label


@pytest.mark.parametrize(
    ("fraction", "expected"),
    [(0.0, "0%"), (None, "no data")],
    ids=["zero", "missing"],
)
def test_progress_label_cases(fraction, expected):
    assert progress_label(fraction) == expected
