import pytest

from spack.extensions.mpd import config, init, preconditions


def test_packages_precondition_is_skipped_without_selected_project(monkeypatch, capsys):
    monkeypatch.setattr(init, "initialized", lambda: True)
    monkeypatch.setattr(config, "selected_project", lambda missing_ok=True: None)
    monkeypatch.setattr(
        config,
        "project_config",
        lambda *args, **kwargs: pytest.fail("project config checked without a selection"),
    )

    with pytest.raises(SystemExit):
        preconditions.preconditions(
            preconditions.State.INITIALIZED,
            preconditions.State.SELECTED_PROJECT,
            preconditions.State.PACKAGES_TO_DEVELOP,
        )

    assert "An MPD project must be selected" in capsys.readouterr().err
