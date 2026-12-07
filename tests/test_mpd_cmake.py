import json
import shutil
import subprocess
from pathlib import Path
from types import SimpleNamespace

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
        install_prefixes={},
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
        install_prefixes={},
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

    concretize.make_cmake_files(
        cfg, {}, [], cetmodules4=False, view_path=tmp_path / "view", install_prefixes={}
    )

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


def test_installation_prefixes_follow_runtime_dependencies(monkeypatch):
    monkeypatch.setattr(concretize.sys, "platform", "darwin")
    link = SimpleNamespace(name="link", prefix="/store/link")
    run = SimpleNamespace(name="run", prefix="/store/run")
    system = SimpleNamespace(name="glibc", prefix="/usr")
    sdk = SimpleNamespace(name="apple-gl", prefix="/SDKs/MacOSX.sdk")
    first = SimpleNamespace(name="first", prefix="/store/first")
    second = SimpleNamespace(name="second", prefix="/store/second")

    def traverse(**kwargs):
        assert kwargs == {"root": True, "deptype": "link", "order": "breadth"}
        return [first, second, link, system, sdk]

    def dependencies(**kwargs):
        assert kwargs == {"deptype": "run"}
        return [link, run]

    first.traverse = traverse
    first.dependencies = dependencies
    second.traverse = lambda **kwargs: [second, link]
    second.dependencies = lambda **kwargs: []
    env = SimpleNamespace(all_specs=lambda: [first, second, link, run, system])
    assert concretize.installation_prefixes(env, {"first", "second"}) == {
        "first": ["/store/first", "/store/second", "/store/link", "/store/run"],
        "second": ["/store/second", "/store/link"],
    }


def test_install_rpaths_use_package_installations(tmp_path):
    cmake = shutil.which("cmake")
    if not cmake or not shutil.which("cc"):
        pytest.skip("CMake and a C compiler are required to test target RPATH configuration")
    cfg = project(tmp_path)
    cfg["srcs"] = {"first": "first-checkout", "second": "second"}
    first_prefix = tmp_path / "store" / "first"
    second_prefix = tmp_path / "store" / "second"
    dependency_prefix = tmp_path / "store" / "dependency"
    view = tmp_path / "view"
    (view / "lib").mkdir(parents=True)
    for name in cfg["srcs"].values():
        source = Path(cfg["source"]) / name
        source.mkdir()
        (source / "library.c").write_text("int example(void) { return 0; }\n")
        (source / "CMakeLists.txt").write_text(
            """cmake_minimum_required(VERSION 3.24)
project(PACKAGE_NAME LANGUAGES C)
add_library(${PROJECT_NAME} SHARED library.c)
install(TARGETS ${PROJECT_NAME} LIBRARY DESTINATION lib)
get_target_property(rpath ${PROJECT_NAME} INSTALL_RPATH)
get_target_property(augmentation ${PROJECT_NAME} INSTALL_RPATH_USE_LINK_PATH)
get_target_property(build_rpath ${PROJECT_NAME} BUILD_RPATH)
file(WRITE "${CMAKE_CURRENT_BINARY_DIR}/rpath.txt"
     "${rpath}|${augmentation}")
file(WRITE "${CMAKE_CURRENT_BINARY_DIR}/build-rpath.txt" "${build_rpath}")
""".replace("PACKAGE_NAME", name)
        )
    concretize.make_cmake_files(
        cfg,
        {},
        [("first", "first-hash", str(first_prefix)), ("second", "second-hash", str(second_prefix))],
        cetmodules4=False,
        view_path=view,
        install_prefixes={
            "first": [str(first_prefix), str(second_prefix), str(dependency_prefix)],
            "second": [str(second_prefix)],
        },
    )
    # Dependencies can be installed after metadata generation.
    develop = (Path(cfg["top"]) / ".mpd" / "develop.cmake").read_text()
    assert (
        'set("first-checkout_INSTALL_RPATH_PREFIXES"\n'
        f'  "{first_prefix}"\n'
        f'  "{second_prefix}"\n'
        f'  "{dependency_prefix}"\n'
        ")\n"
    ) in develop
    nested = dependency_prefix / "oneapi" / "tbb" / "lib"
    nested.mkdir(parents=True)
    (nested / "libdependency.so").write_text("")
    (view / "lib" / "libdependency.so").symlink_to(nested / "libdependency.so")
    metadata = Path(cfg["top"]) / ".mpd"
    presets = json.loads((metadata / "CMakePresets.json").read_text())
    cache = presets["configurePresets"][0]["cacheVariables"]
    assert cache["CMAKE_BUILD_RPATH"]["value"] == str(view / "lib")
    assert cache["CMAKE_INSTALL_RPATH_USE_LINK_PATH"]["value"] == "OFF"
    assert "CMAKE_INSTALL_RPATH" not in cache
    result = subprocess.run(
        [
            cmake, "--preset", "default", "-S", str(metadata), "-B", cfg["build"],
            "-Dfirst-checkout_HASH=stale", "-Dfirst-checkout_INSTALL_PREFIX=/stale",
        ],
        capture_output=True,
        text=True,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    cache_text = (Path(cfg["build"]) / "CMakeCache.txt").read_text()
    assert "first-checkout_HASH:STRING=first-hash" in cache_text
    assert f"first-checkout_INSTALL_PREFIX:STRING={first_prefix}" in cache_text
    result = subprocess.run([cmake, "--build", cfg["build"]], capture_output=True, text=True)
    assert result.returncode == 0, result.stdout + result.stderr
    for name, prefixes in [
        ("first-checkout", [first_prefix, second_prefix, dependency_prefix]),
        ("second", [second_prefix]),
    ]:
        rpath, augmentation = (Path(cfg["build"]) / name / "rpath.txt").read_text().split("|")
        expected = [str(prefix / lib) for prefix in prefixes for lib in ("lib", "lib64")]
        if name == "first-checkout":
            expected.append(str(nested))
        assert rpath.split(";") == expected
        assert augmentation == "OFF"
        assert str(view) not in rpath
        build_rpath = (Path(cfg["build"]) / name / "build-rpath.txt").read_text().split(";")
        assert build_rpath == [str(view / "lib"), *expected]
        # Install the subdirectory directly, without MPD's Spack registration hooks.
        result = subprocess.run(
            [
                cmake, f"-DCMAKE_INSTALL_PREFIX={prefixes[0]}", "-P",
                str(Path(cfg["build"]) / name / "cmake_install.cmake"),
            ],
            capture_output=True,
            text=True,
        )
        assert result.returncode == 0, result.stdout + result.stderr
        if shutil.which("otool"):
            dylib = prefixes[0] / "lib" / f"lib{name}.dylib"
            commands = subprocess.run(
                ["otool", "-l", str(dylib)], capture_output=True, text=True, check=True
            ).stdout
            assert str(view) not in commands
            for directory in expected:
                assert f"path {directory} (offset" in commands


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
    concretize.cmake_develop(cfg, args, {}, [])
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
    concretize.cmake_develop(
        cfg, {"first": ["-DSHARED:BOOL=ON"], "second": ["-DSHARED:BOOL=OFF"]}, {}, []
    )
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
