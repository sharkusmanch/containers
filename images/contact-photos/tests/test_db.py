from contact_photos.db import large_enough


def rows(big, small):
    return [{"px": 400.0}] * big + [{"px": 399.9}] * small


def test_smaller_faces_only_when_there_are_few_large_ones():
    assert len(large_enough(rows(19, 7))) == 26
    assert len(large_enough(rows(20, 7))) == 20
    assert large_enough([]) == []
