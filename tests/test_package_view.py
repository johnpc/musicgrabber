"""PackageView patches every module that holds a name, and undo puts every one back.

pytest 9.2 changed where monkeypatch looks for the value to restore, and a view
that failed the new lookup did not fail one test, it failed about 570 of them.
This is the one clear failure instead.
"""

import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from package_view import downloads

NAME = "_update_job"  # imported into most of the worker modules, so many holders


def test_patching_and_undoing_through_a_view_reaches_every_holder(monkeypatch):
    holders = [m for m in downloads._modules if NAME in vars(m)]
    assert len(holders) > 1, "needs a name held by several modules, or this proves nothing"
    original = vars(holders[0])[NAME]
    assert all(vars(m)[NAME] is original for m in holders)

    sentinel = object()
    with monkeypatch.context() as patch:
        patch.setattr(downloads, NAME, sentinel)
        assert all(vars(m)[NAME] is sentinel for m in holders)

    assert all(vars(m)[NAME] is original for m in holders)
