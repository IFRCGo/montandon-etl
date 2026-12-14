import pytest

from apps.etl.transform.sources.handler import BaseTransformerHandler


@pytest.mark.parametrize(
    ("failed_rows", "skipped_rows", "total_rows", "expected"),
    [
        # No rows at all
        (0, 0, 0, 0),
        # Every row skipped by a rule, none failed
        (0, 1, 1, 100),
        (0, 5, 5, 100),
        # No skipped rows
        (0, 0, 10, 100),
        (5, 0, 10, 50),
        (10, 0, 10, 0),
        # Skipped rows are left out of the rate
        (2, 6, 10, 50),
        (0, 6, 10, 100),
        (4, 6, 10, 0),
    ],
)
def test_get_success_percentage(failed_rows, skipped_rows, total_rows, expected):
    assert BaseTransformerHandler.get_success_percentage(failed_rows, skipped_rows, total_rows) == pytest.approx(expected)
