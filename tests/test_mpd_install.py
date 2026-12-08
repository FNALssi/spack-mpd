import argparse
import json
import subprocess
from unittest.mock import MagicMock

import pytest

from spack.extensions.mpd import install


@pytest.fixture
def install_project(monkeypatch, tmp_path):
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
    run.return_value.returncode = 0
    monkeypatch.setattr(install.subprocess, "run", run)
    environment = MagicMock()
    read = MagicMock(return_value=environment)
    monkeypatch.setattr(install.ev, "read", read)
    update = MagicMock()
    monkeypatch.setattr(install, "update", update)
    warn = MagicMock()
    monkeypatch.setattr(install.tty, "warn", warn)
    return config, run, environment, read, update, warn


def install_args(incremental):
    parser = argparse.ArgumentParser()
    install.setup_subparser(parser.add_subparsers(dest="command"))
    args = parser.parse_args(["install"] + (["--incremental"] if incremental else []))
    args.verbose = False
    return args


@pytest.mark.parametrize("incremental", [False, True])
def test_install_spack_steps(install_project, incremental):
    config, run, environment, read, update, warn = install_project
    build = config["build"]

    install.process(install_args(incremental))

    commands = [call.args[0] for call in run.call_args_list]
    cmake_commands = [
        ["cmake", "--install", build + "/first", "--prefix", "/install/first"],
        ["cmake", "--install", build + "/second"],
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


@pytest.mark.parametrize("incremental", [False, True])
@pytest.mark.parametrize("failed_package", ["first", "second"])
def test_install_stops_on_cmake_failure(install_project, incremental, failed_package, capsys):
    config, run, environment, read, update, _ = install_project

    def run_command(command, **kwargs):
        failed = command[:2] == ["cmake", "--install"] and command[2].endswith(
            "/" + failed_package
        )
        return subprocess.CompletedProcess(command, 7 if failed else 0)

    run.side_effect = run_command
    with pytest.raises(SystemExit) as exc:
        install.process(install_args(incremental))

    assert exc.value.code != 0
    assert f"CMake installation of {failed_package} failed with exit code 7" in capsys.readouterr().err
    commands = [call.args[0] for call in run.call_args_list]
    cmake_commands = [command for command in commands if command[0] == "cmake"]
    expected_packages = ["first"] if failed_package == "first" else ["first", "second"]
    assert [command[2] for command in cmake_commands] == [
        config["build"] + "/" + package for package in expected_packages
    ]
    registrations = [command for command in commands if "add-to-database.py" in command]
    assert len(registrations) == (1 if failed_package == "second" and not incremental else 0)
    read.assert_not_called()
    environment.install_all.assert_not_called()
    environment.write.assert_not_called()
    update.assert_not_called()
