"""Passwords survive the move from bcrypt 4.x to 5.x.

bcrypt reads 72 bytes at most. 4.x ignored the rest in silence; 5.x raises, so
without core.auth cutting them itself, anyone who set a long password under 4.x
would find the login screen permanently unimpressed with it.
"""

import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from core.auth import hash_password, verify_password

LONG = "correct horse battery staple, but considerably longer than anyone sensible types " * 2

# Made by bcrypt 4.3.0 from LONG (162 bytes), before the upgrade.
HASH_FROM_4X = "$2b$04$O.WQeTAeT/nEFtP13kE52eQkTdx.pa/5H5AXH0h.TUdsDJv/Kxbxu"


def test_long_password_hashed_by_4x_still_logs_in():
    assert len(LONG.encode()) > 72
    assert verify_password(LONG, HASH_FROM_4X)
    assert not verify_password(LONG.replace("c", "k", 1), HASH_FROM_4X)


def test_long_password_can_be_set_and_used():
    hashed = hash_password(LONG)
    assert verify_password(LONG, hashed)
    # Exactly as under 4.x: only the first 72 bytes count.
    assert verify_password(LONG.encode()[:72].decode(), hashed)


def test_short_password_round_trip():
    hashed = hash_password("hunter22")
    assert verify_password("hunter22", hashed)
    assert not verify_password("hunter23", hashed)
