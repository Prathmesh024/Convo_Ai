import time

from app.core.ids import ID_LENGTH, is_valid_id, new_id


def test_ids_are_26_chars_and_valid() -> None:
    value = new_id()
    assert len(value) == ID_LENGTH == 26
    assert is_valid_id(value)


def test_ids_are_unique() -> None:
    assert len({new_id() for _ in range(10_000)}) == 10_000


def test_ids_sort_by_creation_time() -> None:
    first = new_id()
    time.sleep(0.002)
    second = new_id()
    assert first < second
