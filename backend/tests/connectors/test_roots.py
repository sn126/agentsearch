"""Operator-approved files roots (iter1 item 1): strict resolution, `..` and symlink escapes."""
import pytest

from agentsearch.config import settings
from agentsearch.connectors import roots


@pytest.fixture
def base(tmp_path, monkeypatch):
    b = tmp_path / "sources"
    b.mkdir()
    monkeypatch.setattr(settings(), "files_base_dir", b)
    return b


def test_workspace_dir_and_subdirs_are_allowed(base):
    d = roots.ensure_workspace_dir("acme")
    assert d == base / "acme" and d.is_dir()
    (d / "sub").mkdir()
    assert roots.validate_root(str(d), "acme", []) == d.resolve()
    assert roots.validate_root(str(d / "sub"), "acme", []) == (d / "sub").resolve()


def test_other_workspaces_and_unapproved_paths_are_rejected(base, tmp_path):
    roots.ensure_workspace_dir("acme")
    roots.ensure_workspace_dir("other")
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    for bad in (base / "other", base, elsewhere, "/", "/etc"):
        with pytest.raises(roots.RootNotAllowed):
            roots.validate_root(str(bad), "acme", [])


def test_dotdot_escape_is_rejected(base):
    d = roots.ensure_workspace_dir("acme")
    roots.ensure_workspace_dir("other")
    with pytest.raises(roots.RootNotAllowed):
        roots.validate_root(str(d / ".." / "other"), "acme", [])
    with pytest.raises(roots.RootNotAllowed):
        roots.validate_root(str(d / ".." / ".." / ".."), "acme", [])


def test_symlink_escape_is_rejected_but_inside_symlink_is_ok(base, tmp_path):
    d = roots.ensure_workspace_dir("acme")
    outside = tmp_path / "outside"
    outside.mkdir()
    (d / "evil").symlink_to(outside, target_is_directory=True)
    with pytest.raises(roots.RootNotAllowed):
        roots.validate_root(str(d / "evil"), "acme", [])
    (d / "real").mkdir()
    (d / "alias").symlink_to(d / "real", target_is_directory=True)
    assert roots.validate_root(str(d / "alias"), "acme", []) == (d / "real").resolve()


def test_operator_approved_extra_root(base, tmp_path):
    roots.ensure_workspace_dir("acme")
    docs = tmp_path / "docs"
    (docs / "team").mkdir(parents=True)
    assert roots.validate_root(str(docs / "team"), "acme", [str(docs)]) == (docs / "team").resolve()
    with pytest.raises(roots.RootNotAllowed):
        roots.validate_root(str(docs), "acme", [])  # not approved without the operator's entry


def test_missing_relative_and_odd_inputs_are_rejected(base):
    for bad in ("/does/not/exist", "relative/dir", "", "   ", None, 5, "a\x00b"):
        with pytest.raises(roots.RootNotAllowed):
            roots.validate_root(bad, "acme", [])


def test_file_is_not_a_root(base):
    d = roots.ensure_workspace_dir("acme")
    (d / "f.txt").write_text("x")
    with pytest.raises(roots.RootNotAllowed):
        roots.validate_root(str(d / "f.txt"), "acme", [])


def test_unsafe_workspace_names_get_no_default_dir(base):
    assert roots.workspace_dir("../x") is None and roots.workspace_dir("a/b") is None
    assert roots.workspace_dir("ok-name") == base / "ok-name"


def test_gdrive_config_is_untouched(base):
    cfg = {"folder_id": "abc", "service_account_json": "{}"}
    assert roots.validate_config("gdrive", cfg, "acme", []) == cfg
