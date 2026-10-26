import json
import shutil
import subprocess
from pathlib import Path

import pytest

from spack.extensions.mpd import build, concretize


def project(tmp_path):
    top = tmp_path / "project"
    source = tmp_path / "shared sources"
    top.mkdir()
    source.mkdir()
    return {
        "name": "example",
        "top": str(top),
        "source": str(source),
        "build": str(top / "build"),
        "local": str(top / "local"),
        "srcs": {"package": "package"},
        "compiler_paths": {},
        "cxxstd": {"value": "17"},
        "languages": [],
    }


def test_cmake_files_are_written_to_metadata(monkeypatch, tmp_path):
    cfg = project(tmp_path)
    package_source = Path(cfg["source"]) / "package"
    package_source.mkdir()
    package_presets = {"version": 3, "configurePresets": []}
    (package_source / "CMakePresets.json").write_text(json.dumps(package_presets))
    monkeypatch.setattr(concretize, "runtime_library_dirs", lambda _: [])

    concretize.make_cmake_files(
        cfg,
        {},
        [("package", "hash", "/install/prefix")],
        cetmodules4=False,
        view_path=tmp_path / "view",
    )

    metadata = Path(cfg["top"]) / ".mpd"
    assert (metadata / "CMakeLists.txt").exists()
    assert (metadata / "develop.cmake").exists()
    assert (metadata / "CMakePresets.json").exists()
    assert not (Path(cfg["source"]) / "CMakeLists.txt").exists()
    develop = (metadata / "develop.cmake").read_text()
    assert 'add_subdirectory("${MPD_SOURCE_DIR}/${pkg}" "${CMAKE_BINARY_DIR}/${pkg}")' in develop


def test_package_presets_use_checkout_directory_name(monkeypatch, tmp_path):
    cfg = project(tmp_path)
    cfg["srcs"] = {"package": "checkout-name"}
    checkout = Path(cfg["source"]) / "checkout-name"
    checkout.mkdir()
    (checkout / "CMakePresets.json").write_text(
        json.dumps(
            {
                "version": 3,
                "configurePresets": [
                    {"name": "default", "cacheVariables": {"package_OPTION": "ON"}}
                ],
            }
        )
    )
    monkeypatch.setattr(concretize, "runtime_library_dirs", lambda _: [])

    concretize.make_cmake_files(
        cfg,
        {},
        [("package", "hash", "/install/prefix")],
        cetmodules4=False,
        view_path=tmp_path / "view",
    )

    presets = json.loads((Path(cfg["top"]) / ".mpd" / "CMakePresets.json").read_text())
    assert presets["configurePresets"][0]["cacheVariables"]["package_OPTION"] == "ON"
    lists = (Path(cfg["top"]) / ".mpd" / "CMakeLists.txt").read_text()
    assert 'develop("checkout-name")' in lists


def test_legacy_cmake_files_are_preserved_and_warned(monkeypatch, tmp_path, capsys):
    cfg = project(tmp_path)
    legacy = Path(cfg["source"]) / "CMakeLists.txt"
    legacy.write_text("user-owned")
    monkeypatch.setattr(concretize, "runtime_library_dirs", lambda _: [])

    concretize.make_cmake_files(cfg, {}, [], cetmodules4=False, view_path=tmp_path / "view")

    assert legacy.read_text() == "user-owned"
    assert str(legacy) in capsys.readouterr().err


def test_configure_uses_metadata_as_source(monkeypatch, tmp_path):
    cfg = project(tmp_path)
    cfg["generator"] = {"value": "ninja"}
    captured = {}
    monkeypatch.setattr(
        build.subprocess, "run", lambda command: captured.setdefault("command", command)
    )

    build.configure_cmake_project(cfg, ["CELERITAS_BUILD_TESTS:BOOL=ON"])

    assert captured["command"][3] == str(Path(cfg["top"]) / ".mpd")
    assert captured["command"][5] == cfg["build"]
    assert captured["command"][-1] == "-DCELERITAS_BUILD_TESTS:BOOL=ON"


def test_cmake_string_escapes_significant_characters():
    assert concretize.cmake_string('a b\\c;d"${HOME}') == 'a b\\\\c\\;d\\"\\${HOME}'


@pytest.mark.parametrize("override", [None, "ON", "OFF", ""])
def test_package_defaults_and_cache_overrides(tmp_path, override):
    cmake = shutil.which("cmake")
    if not cmake:
        pytest.skip("CMake is required to test generated package configuration")
    cfg = project(tmp_path)
    cfg["srcs"] = {"first": "first-checkout", "second": "second"}
    args = {
        "first": ["-DSHARED:BOOL=ON", '-DTEXT:STRING=a;b"${literal}'],
        "second": ["-DSHARED:BOOL=OFF", "-DTEXT:STRING=second"],
    }
    for name in cfg["srcs"].values():
        source = Path(cfg["source"]) / name
        source.mkdir()
        (source / "CMakeLists.txt").write_text(
            """cmake_minimum_required(VERSION 3.10)
project(child LANGUAGES NONE)
option(SHARED "Shared option" ON)
set(SHARED ON CACHE BOOL "Shared option" FORCE)
file(WRITE "${CMAKE_CURRENT_BINARY_DIR}/value.txt" "${SHARED}|${TEXT}")
cmake_language(DEFER CALL deferred_value)
function(deferred_value)
  file(WRITE "${CMAKE_CURRENT_BINARY_DIR}/deferred.txt" "${SHARED}")
endfunction()
"""
        )
    concretize.cmake_develop(cfg, args)
    metadata = Path(cfg["top"]) / ".mpd"
    (metadata / "CMakeLists.txt").write_text(
        """cmake_minimum_required(VERSION 3.24)
project(example LANGUAGES NONE)
set(SHARED parent-shadow)
include(develop.cmake)
develop(first-checkout)
develop(second)
file(WRITE "${CMAKE_BINARY_DIR}/parent.txt" "${SHARED}")
"""
    )
    command = [cmake, "-S", str(metadata), "-B", cfg["build"]]
    if override is not None:
        command.append(f"-DSHARED:BOOL={override}")
    result = subprocess.run(command, capture_output=True, text=True)
    assert result.returncode == 0, result.stdout + result.stderr
    for name, default, text in [
        ("first-checkout", "ON", 'a;b"${literal}'),
        ("second", "OFF", "second"),
    ]:
        expected = default if override is None else override
        binary = Path(cfg["build"]) / name
        assert (binary / "value.txt").read_text() == f"{expected}|{text}"
        assert (binary / "deferred.txt").read_text() == expected
    assert (Path(cfg["build"]) / "parent.txt").read_text() == "parent-shadow"


def test_defaults_survive_reconfiguration_and_presets_can_be_overridden(tmp_path):
    cmake = shutil.which("cmake")
    if not cmake:
        pytest.skip("CMake is required to test generated package configuration")
    cfg = project(tmp_path)
    cfg["srcs"] = {"first": "first", "second": "second"}
    for name in cfg["srcs"]:
        source = Path(cfg["source"]) / name
        source.mkdir()
        (source / "CMakeLists.txt").write_text(
            """cmake_minimum_required(VERSION 3.24)
project(child LANGUAGES NONE)
option(SHARED "Shared option" ON)
file(WRITE "${CMAKE_CURRENT_BINARY_DIR}/value.txt" "${SHARED}")
"""
        )
    concretize.cmake_develop(cfg, {"first": ["-DSHARED:BOOL=ON"], "second": ["-DSHARED:BOOL=OFF"]})
    concretize.cmake_lists(cfg, [(name, "hash", "/prefix") for name in cfg["srcs"]], False)
    metadata = Path(cfg["top"]) / ".mpd"
    command = [cmake, "-S", str(metadata), "-B", cfg["build"]]
    for _ in range(2):
        result = subprocess.run(command, capture_output=True, text=True)
        assert result.returncode == 0, result.stdout + result.stderr
        assert (Path(cfg["build"]) / "first" / "value.txt").read_text() == "ON"
        assert (Path(cfg["build"]) / "second" / "value.txt").read_text() == "OFF"
        assert "SHARED:BOOL=" not in (Path(cfg["build"]) / "CMakeCache.txt").read_text()

    (metadata / "CMakePresets.json").write_text(
        json.dumps(
            {
                "version": 3,
                "configurePresets": [{"name": "default", "cacheVariables": {"SHARED": "OFF"}}],
            }
        )
    )
    for defines, expected in [([], "OFF"), (["-DSHARED:BOOL=ON"], "ON")]:
        result = subprocess.run(
            command + ["--preset", "default"] + defines, capture_output=True, text=True
        )
        assert result.returncode == 0, result.stdout + result.stderr
        for name in cfg["srcs"]:
            assert (Path(cfg["build"]) / name / "value.txt").read_text() == expected

    # Without a preset, the existing cache override remains user configuration.
    result = subprocess.run(command, capture_output=True, text=True)
    assert result.returncode == 0, result.stdout + result.stderr
    assert (Path(cfg["build"]) / "second" / "value.txt").read_text() == "ON"
