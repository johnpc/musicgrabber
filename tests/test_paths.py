"""The two path guards everything else leans on: inside() and clean_relative()."""

from pathlib import Path

import pytest

from core.paths import clean_relative, inside, resolve_inside


@pytest.fixture
def music(tmp_path):
    root = tmp_path / "music"
    (root / "Albums" / "Artist").mkdir(parents=True)
    return root


class TestInside:
    def test_a_descendant_is_inside(self, music):
        assert inside(music / "Albums" / "Artist", music)

    def test_a_path_that_does_not_exist_yet_is_judged_by_where_it_would_land(self, music):
        assert inside(music / "Singles" / "new.flac", music)

    def test_the_root_counts_unless_told_otherwise(self, music):
        assert inside(music, music)
        assert not inside(music, music, allow_root=False)
        assert inside(music / "Albums", music, allow_root=False)

    def test_dot_dot_out_of_the_root_is_caught(self, music):
        assert not inside(music / "Albums" / ".." / ".." / "etc", music)
        assert not inside(music / "Albums" / ".." / "..", music)

    def test_a_sibling_sharing_the_prefix_is_not_inside(self, music, tmp_path):
        """/music2 starts with /music; a string prefix check would wave it through."""
        (tmp_path / "music2").mkdir()
        assert not inside(tmp_path / "music2", music)

    def test_an_absolute_path_elsewhere_is_not_inside(self, music, tmp_path):
        assert not inside(tmp_path / "elsewhere", music)

    def test_a_symlink_pointing_out_is_not_inside(self, music, tmp_path):
        outside = tmp_path / "outside"
        outside.mkdir()
        (music / "escape").symlink_to(outside)
        assert not inside(music / "escape" / "secret.txt", music)

    def test_a_symlinked_root_still_contains_its_own_files(self, music, tmp_path):
        alias = tmp_path / "alias"
        alias.symlink_to(music)
        assert inside(alias / "Albums", alias)
        assert inside(music / "Albums", alias)
        assert resolve_inside(alias / "Albums", alias) == (music / "Albums", music)

    def test_strings_are_accepted(self, music):
        assert inside(str(music / "Albums"), str(music))

    def test_an_unresolvable_path_is_refused_rather_than_guessed(self, music):
        assert not inside(music / "bad\x00name", music)

    @pytest.mark.parametrize("error", [OSError, RuntimeError])
    def test_a_resolution_error_is_refused(self, monkeypatch, music, error):
        def fail_resolve(self):
            raise error("cannot resolve")

        monkeypatch.setattr(Path, "resolve", fail_resolve)
        assert not inside(music / "Albums", music)


class TestCleanRelative:
    @pytest.mark.parametrize("value, expected", [
        ("Singles", "Singles"),
        (" /Singles//./Rock/ ", "Singles/Rock"),
        ("Albums\\Artist\\Album", "Albums/Artist/Album"),
        ("/absolute/looking", "absolute/looking"),
        ("", ""),
        (None, ""),
        ("/", ""),
        ("./.", ""),
        ("a/ b", "a/ b"),
    ])
    def test_lenient_tidies(self, value, expected):
        assert clean_relative(value) == expected

    @pytest.mark.parametrize("value", ["..", "../etc", "a/../..", "a\\..\\..", " ../x ", "a/\x00b"])
    def test_lenient_still_refuses_traversal_and_nul(self, value):
        with pytest.raises(ValueError):
            clean_relative(value)

    @pytest.mark.parametrize("value, expected", [
        ("Albums/Artist/01.flac", "Albums/Artist/01.flac"),
        ("/Albums/Artist/", "Albums/Artist"),
        ("", ""),
        ("Odd\\name.flac", "Odd\\name.flac"),
        (" leading space.flac", " leading space.flac"),
    ])
    def test_strict_changes_nothing_but_the_edge_slashes(self, value, expected):
        assert clean_relative(value, strict=True) == expected

    @pytest.mark.parametrize("value", ["./a", "a/./b", "a//b", "..", "a/../b", "a/\x00"])
    def test_strict_refuses_anything_it_would_have_to_fix(self, value):
        with pytest.raises(ValueError):
            clean_relative(value, strict=True)
