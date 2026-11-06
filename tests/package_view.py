"""A split package, seen by the tests as the single module it used to be.

downloads.py and metadata.py became packages in v4.4.0, and app.py's routes moved
into routes/ with only the startup left behind. The code imports each name
from the submodule that owns it, so `_update_job` now lives in jobs.py and is
imported into a dozen siblings. A test that patched `downloads._update_job`
meant "wherever the code looks it up", and that is now every one of them.

    from package_view import downloads
    monkeypatch.setattr(downloads, "_update_job", fake)

reads a name from whichever submodule holds it, and patches it in all of them
(monkeypatch's undo goes through the same door, so it restores all of them too).
A test that wants one submodule only can still import that submodule directly.
"""

import importlib
import pkgutil
from collections.abc import Mapping

# Package -> modules in it that were never part of the old single module, and so
# have no business being patched as if they were.
_SPLIT_PACKAGES = {
    "downloads": (),
    "metadata": ("coverart",),
}


def _package_modules(package_name: str, leave_out: tuple = ()) -> list:
    package = importlib.import_module(package_name)
    return [
        importlib.import_module(f"{package_name}.{info.name}")
        for info in pkgutil.iter_modules(package.__path__)
        if info.name not in leave_out
    ]


class _ViewNames(Mapping):
    """What a PackageView's `__dict__` reports: every name its modules hold.

    pytest 9.2's monkeypatch reads the value to restore from `target.__dict__`
    rather than `getattr`, so a view whose `__dict__` held only its own
    bookkeeping looked like it had never owned the name, and undo() deleted
    the patch instead of putting the original back.
    """

    def __init__(self, view: "PackageView"):
        self._view = view

    def __getitem__(self, name: str):
        holders = self._view._holders(name)
        if not holders:
            raise KeyError(name)
        return vars(holders[0])[name]

    def __iter__(self):
        return iter({name for m in self._view._modules for name in vars(m)})

    def __len__(self) -> int:
        return sum(1 for _ in self)


class PackageView:
    def __init__(self, name: str):
        if name == "app":
            modules = [importlib.import_module("app"), *_package_modules("routes")]
        else:
            modules = _package_modules(name, _SPLIT_PACKAGES[name])
        object.__setattr__(self, "_name", name)
        object.__setattr__(self, "_modules", modules)

    @property
    def __dict__(self) -> Mapping:
        return _ViewNames(self)

    def _holders(self, name: str) -> list:
        return [m for m in self._modules if name in vars(m)]

    def __getattr__(self, name: str):
        holders = self._holders(name)
        if not holders:
            raise AttributeError(f"nothing in {self._name} has {name!r}")
        return vars(holders[0])[name]

    def __setattr__(self, name: str, value) -> None:
        holders = self._holders(name)
        if not holders:
            raise AttributeError(f"nothing in {self._name} has {name!r} to patch")
        current = {id(vars(m)[name]) for m in holders}
        # One namespace split in pieces never holds two different things under
        # one name; if it ever does, patching them all would trample one of them.
        assert len(current) == 1, f"{self._name} holds different objects called {name!r}"
        for module in holders:
            setattr(module, name, value)


def __getattr__(name: str) -> PackageView:
    if name not in _SPLIT_PACKAGES and name != "app":
        raise AttributeError(name)
    view = PackageView(name)
    globals()[name] = view
    return view
