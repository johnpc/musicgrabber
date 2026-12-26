"""Track and disc numbers, as the three tag layouts spell them."""

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from library.audio_probe import _read_number


class _Frame:
    def __init__(self, text):
        self.text = [text]


class _Id3(dict):
    def getall(self, key):
        return []


def test_vorbis_numbers_with_and_without_a_total():
    assert _read_number({"TRACKNUMBER": ["3"]}, "TRACKNUMBER", "trkn", "TRCK") == 3
    assert _read_number({"tracknumber": ["07/12"]}, "TRACKNUMBER", "trkn", "TRCK") == 7


def test_mp4_numbers_are_pairs():
    assert _read_number({"trkn": [(4, 11)]}, "TRACKNUMBER", "trkn", "TRCK") == 4
    assert _read_number({"disk": [(2, 2)]}, "DISCNUMBER", "disk", "TPOS") == 2


def test_id3_numbers():
    assert _read_number(_Id3(TRCK=_Frame("5/10")), "TRACKNUMBER", "trkn", "TRCK") == 5


def test_absent_or_silly_numbers_are_none():
    assert _read_number({}, "TRACKNUMBER", "trkn", "TRCK") is None
    assert _read_number({"TRACKNUMBER": ["A1"]}, "TRACKNUMBER", "trkn", "TRCK") is None
    assert _read_number({"TRACKNUMBER": ["0"]}, "TRACKNUMBER", "trkn", "TRCK") is None
    assert _read_number({"trkn": [(0, 0)]}, "TRACKNUMBER", "trkn", "TRCK") is None
