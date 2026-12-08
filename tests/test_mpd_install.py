import argparse
import json
from unittest.mock import MagicMock

import pytest

from spack.extensions.mpd import install


@pytest.mark.parametrize("incremental", [False, True])
def test_install_spack_steps(monkeypatch, tmp_path, incremental):
    parser = argparse.ArgumentParser()
    install.setup_subparser(parser.add_subparsers(dest="command"))
    args = parser.parse_args(["install"] + (["--incremental"] if incremental else []))
    args.verbose = False

    source = tmp_path / "source"
    source.mkdir()
    build = tmp_path / "build"
    for package in ("first", "second"):
        package_build = build / package
        package_build.mkdir(parents=True)
        (package_build / "cmake_install.cmake").touch()
    (source / "CMakePresets.json").write_text(json.dumps({
        "configurePresets": [{"cacheVariables": {
            "first_HASH": "hash",
            "first_INSTALL_PREFIX": "/install/first",
            "second_HASH": None,
            "second_INSTALL_PREFIX": None,
        }}]
    }))
    config = {
        "name": "project",
        "local": str(tmp_path / "local"),
        "source": str(source),
        "build": str(build),
        "packages": ["first", "second"],
    }
    monkeypatch.setattr(install, "preconditions", MagicMock())
    monkeypatch.setattr(install, "activate_development_environment", MagicMock())
    monkeypatch.setattr(install, "selected_project_config", lambda: config)
    run = MagicMock()
    monkeypatch.setattr(install.subprocess, "run", run)
    environment = MagicMock()
    read = MagicMock(return_value=environment)
    monkeypatch.setattr(install.ev, "read", read)
    update = MagicMock()
    monkeypatch.setattr(install, "update", update)
    warn = MagicMock()
    monkeypatch.setattr(install.tty, "warn", warn)

    install.process(args)

    commands = [call.args[0] for call in run.call_args_list]
    cmake_commands = [
        ["cmake", "--install", str(build / "first"), "--prefix", "/install/first"],
        ["cmake", "--install", str(build / "second")],
    ]
    if incremental:
        assert commands == cmake_commands
        read.assert_not_called()
        warn.assert_called_once()
        warning = warn.call_args.args[0]
        assert "first install" in warning
        assert "packages or their Spack specifications have changed" in warning
        assert "install directories or the environment view are missing" in warning
        assert "spack mpd install" in warning
    else:
        assert commands == [
            ["spack", "python", "ensure-install-directory.py", "project", "hash"],
            cmake_commands[0],
            ["spack", "python", "add-to-database.py", "project", "hash"],
            cmake_commands[1],
        ]
        read.assert_called_once_with("project")
        environment.install_all.assert_called_once_with()
        environment.write.assert_called_once_with()
        warn.assert_not_called()
    update.assert_called_once()
    assert update.call_args.args[0] is config
    assert "installed_at" in update.call_args.kwargs
