import json
import os
import re
import shutil
import subprocess
import sys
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
    assert 'include("${CMAKE_CURRENT_LIST_DIR}/MPDDevelop.cmake")' in develop
    assert 'set(MPD_PROJECT_NAME "example")' in develop
    assert f'set(CWD "{Path(concretize.__file__).resolve().parent}")' in develop
    assert "function(develop pkg)" not in develop
    helper = metadata / "MPDDevelop.cmake"
    original = Path(concretize.__file__).resolve().parent / "MPDDevelop.cmake"
    assert helper.read_bytes() == original.read_bytes()
    assert (
        'add_subdirectory("${MPD_SOURCE_DIR}/${pkg}" "${CMAKE_BINARY_DIR}/${pkg}")'
    ) in helper.read_text()


def test_cmake_develop_refreshes_copied_helper(tmp_path):
    cfg = project(tmp_path)
    concretize.cmake_develop(cfg, {}, {}, [])
    helper = Path(cfg["top"]) / ".mpd" / "MPDDevelop.cmake"
    helper.write_text("stale helper")

    concretize.cmake_develop(cfg, {}, {}, [])

    original = Path(concretize.__file__).resolve().parent / "MPDDevelop.cmake"
    assert helper.read_bytes() == original.read_bytes()


def test_cache_snapshots_preserve_values_and_clear_missing_variables(tmp_path):
    cmake = shutil.which("cmake")
    if not cmake:
        pytest.skip("CMake is required to test cache snapshots")
    cfg = project(tmp_path)
    concretize.cmake_develop(
        cfg,
        {"first": ["-DSHARED:BOOL=ON", "-DEMPTY:STRING=default"],
         "second": ["-DSHARED:BOOL=OFF", "-DMISSING:STRING=default"]},
        {}, [],
    )
    metadata = Path(cfg["top"]) / ".mpd"
    develop = (metadata / "develop.cmake").read_text()
    assert 'mpd_snapshot_cache(\n  "SHARED"\n  "EMPTY"\n  "MISSING"\n)' in develop
    assert "if(DEFINED CACHE{" not in develop
    (metadata / "CMakeLists.txt").write_text(
        """cmake_minimum_required(VERSION 3.24)
project(example LANGUAGES NONE)
set(SHARED [==[a;b"${literal}]==] CACHE STRING "")
set(SHARED normal-shadow)
set(EMPTY "" CACHE STRING "")
set(MISSING normal-only)
set(_MPD_CACHE_MISSING stale)
include(develop.cmake)
if(NOT _MPD_CACHE_SHARED STREQUAL [==[a;b"${literal}]==])
  message(FATAL_ERROR "Cache value was not preserved")
endif()
if(NOT DEFINED _MPD_CACHE_EMPTY OR NOT _MPD_CACHE_EMPTY STREQUAL "")
  message(FATAL_ERROR "Empty cache value was not preserved")
endif()
if(DEFINED _MPD_CACHE_MISSING)
  message(FATAL_ERROR "Missing cache variable retained a stale snapshot")
endif()
mpd_snapshot_cache()
"""
    )
    result = subprocess.run(
        [cmake, "-S", str(metadata), "-B", cfg["build"]],
        capture_output=True, text=True, timeout=60,
    )
    assert result.returncode == 0, result.stdout + result.stderr


@pytest.mark.parametrize("args", [[], ["-DOPTION:BOOL=ON"]])
def test_develop_metadata_section_headers(tmp_path, args):
    cfg = project(tmp_path)
    concretize.cmake_develop(
        cfg, {"package": args, "empty-package": []},
        {"package": ["/install/prefix"]}, [],
    )
    develop = (Path(cfg["top"]) / ".mpd" / "develop.cmake").read_text()
    assert "# empty-package variables\n# (none)\n\n" in develop
    assert (
        '# RPATH prefixes for installation\nset("package_INSTALL_RPATH_PREFIXES"\n'
    ) in develop
    if args:
        assert "# package variables\nmacro(set_package_variables)\n" in develop
    else:
        assert "# package variables\n# (none)\n\n" in develop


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


def test_shared_library_directory_discovery(tmp_path):
    cmake = shutil.which("cmake")
    if not cmake:
        pytest.skip("CMake is required to test shared-library directory discovery")
    cfg = project(tmp_path)
    store = tmp_path / "store"
    developed = store / "developed"
    developed_dependency = store / "developed-dependency"
    headers = store / "headers"
    static = store / "static"
    missing = store / "missing"
    installed = store / "installed"
    alias_prefix = store / "alias-prefix"
    late = store / "late"
    prefixes = [
        developed, headers, static, missing, installed, alias_prefix,
        developed_dependency, late, installed,
    ]
    source = Path(cfg["source"]) / "package"
    source.mkdir()
    (source / "CMakeLists.txt").write_text(
        """cmake_minimum_required(VERSION 3.24)
project(package LANGUAGES NONE)
file(WRITE "${CMAKE_CURRENT_BINARY_DIR}/rpath.txt" "${CMAKE_INSTALL_RPATH}")
"""
    )
    concretize.cmake_develop(
        cfg, {}, {"package": [str(prefix) for prefix in prefixes]},
        [("package", "hash", str(developed)),
         ("other-package", "other-hash", str(developed_dependency))],
    )
    concretize.cmake_lists(cfg, [("package", "hash", str(developed))], False)
    # Stale installations must not influence discovery for developed packages.
    for prefix in (developed, developed_dependency):
        stale = prefix / "stale-plugins"
        stale.mkdir(parents=True)
        (stale / "libstale.dylib").touch()
    for path in [headers / "include" / "only.h", static / "lib" / "libonly.a",
                 static / "lib64" / "tool.py", static / "share" / "data.txt"]:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.touch()
    shared_dirs = [
        installed / "lib",
        installed / "lib" / "aarch64-linux-gnu",
        installed / "lib" / "intel64",
        installed / "lib" / "x86_64-linux-gnu",
        installed / "oneapi" / "tbb" / "lib",
        installed / "plugins",
    ]
    for directory, filename in zip(shared_dirs, [
        "libplain.so", "libversion.so.1.2", "libcustom.dylib",
        "libmultiarch.so.2", "libnested.so.12", "module.bundle",
    ]):
        directory.mkdir(parents=True, exist_ok=True)
        (directory / filename).touch()
    # Valid file aliases count; broken aliases and lookalike suffixes do not.
    file_alias = installed / "file-alias"
    file_alias.mkdir()
    (file_alias / "libalias.so").symlink_to(shared_dirs[0] / "libplain.so")
    rejected = installed / "not-libraries"
    rejected.mkdir()
    (rejected / "libbroken.so").symlink_to(rejected / "absent")
    (rejected / "libscript.so.py").touch()
    (rejected / "libbackup.so.1.bak").touch()
    # A visible directory symlink is inspected directly, retaining its alias path.
    external = tmp_path / "external"
    (external / "nested").mkdir(parents=True)
    (external / "libvisible.so.3").touch()
    (external / "nested" / "libhidden.so").touch()
    directory_alias = installed / "directory-alias"
    directory_alias.symlink_to(external, target_is_directory=True)
    (installed / "cycle").symlink_to(installed, target_is_directory=True)
    alias_prefix.symlink_to(external, target_is_directory=True)
    # Metadata must not require dependencies to exist when it is generated.
    (late / "lib64").mkdir(parents=True)
    (late / "lib64" / "liblate.so.5").touch()
    command = [cmake, "-S", str(Path(cfg["top"]) / ".mpd"), "-B", cfg["build"]]
    expected = [
        str(developed / "lib"), str(developed / "lib64"),
        *sorted(str(path) for path in [directory_alias, file_alias, *shared_dirs]),
        str(alias_prefix), str(alias_prefix / "nested"),
        str(developed_dependency / "lib"), str(developed_dependency / "lib64"),
        str(late / "lib64"),
    ]
    for _ in range(2):
        result = subprocess.run(command, capture_output=True, text=True, timeout=60)
        assert result.returncode == 0, result.stdout + result.stderr
        rpath = (Path(cfg["build"]) / "package" / "rpath.txt").read_text().split(";")
        assert rpath == expected


@pytest.mark.parametrize("many_rpaths", [False, True])
def test_install_rpaths_use_package_installations(tmp_path, many_rpaths):
    cmake = shutil.which("cmake")
    if not cmake or not shutil.which("cc"):
        pytest.skip("CMake and a C compiler are required to test target RPATH configuration")
    if sys.platform not in ("darwin", "linux"):
        pytest.skip("Runtime RPATH verification requires Mach-O or ELF")
    inspector = shutil.which("otool" if sys.platform == "darwin" else "readelf")
    if not inspector:
        pytest.skip("otool or readelf is required to inspect installed RPATHs")
    suffix = ".dylib" if sys.platform == "darwin" else ".so"
    cfg = project(tmp_path)
    cfg["srcs"] = {"first": "first-checkout", "second": "second"}
    first_prefix = tmp_path / "store" / "first"
    second_prefix = tmp_path / "store" / "second"
    dependency_prefix = tmp_path / "store" / "dependency"
    view = tmp_path / ".spack-env" / "view"
    (view / "lib").mkdir(parents=True)
    for name in cfg["srcs"].values():
        source = Path(cfg["source"]) / name
        source.mkdir()
        if name == "second":
            library = "int second(void) { return 20; }\n"
            extra = ""
        else:
            library = (
                "int second(void); int dependency(void);\n"
                "int example(void) { return second() + dependency(); }\n"
            )
            (source / "main.c").write_text(
                "int example(void); int main(void) { return example() != 42; }\n"
            )
            extra = f"""
add_library(dependency SHARED IMPORTED)
set_target_properties(dependency PROPERTIES
  IMPORTED_LOCATION "{view / 'lib' / ('libdependency' + suffix)}")
target_link_libraries(first-checkout PRIVATE second dependency)
add_executable(example main.c)
target_link_libraries(example PRIVATE first-checkout)
install(TARGETS example RUNTIME DESTINATION bin)
"""
        plugin_source = source / "plugins"
        plugin_source.mkdir()
        (plugin_source / "plugin.c").write_text("int plugin(void) { return 0; }\n")
        (plugin_source / "CMakeLists.txt").write_text(
            f"""add_library({name}-plugin MODULE plugin.c)
install(TARGETS {name}-plugin LIBRARY DESTINATION lib)
"""
        )
        extra += "\nadd_subdirectory(plugins)"
        (source / "library.c").write_text(library)
        (source / "CMakeLists.txt").write_text(
            """cmake_minimum_required(VERSION 3.24)
project(PACKAGE_NAME LANGUAGES C)
set(CMAKE_INSTALL_RPATH_USE_LINK_PATH ON)
add_library(${PROJECT_NAME} SHARED library.c)
EXTRA_TARGETS
install(TARGETS ${PROJECT_NAME} LIBRARY DESTINATION lib)
get_target_property(build_rpath ${PROJECT_NAME} BUILD_RPATH)
string(CONCAT rpath_contents "$<TARGET_PROPERTY:${PROJECT_NAME},INSTALL_RPATH>|"
       "$<TARGET_PROPERTY:${PROJECT_NAME},INSTALL_RPATH_USE_LINK_PATH>")
file(GENERATE OUTPUT "${CMAKE_CURRENT_BINARY_DIR}/rpath.txt"
     CONTENT "${rpath_contents}")
file(WRITE "${CMAKE_CURRENT_BINARY_DIR}/build-rpath.txt" "${build_rpath}")
""".replace("PACKAGE_NAME", name).replace("EXTRA_TARGETS", extra)
        )
    concretize.make_cmake_files(
        cfg,
        {},
        [
            ("second", "second-hash", str(second_prefix)),
            ("first", "first-hash", str(first_prefix)),
        ],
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
    dependency_source = tmp_path / "dependency-source"
    dependency_source.mkdir()
    (dependency_source / "library.c").write_text("int dependency(void) { return 22; }\n")
    (dependency_source / "CMakeLists.txt").write_text(
        """cmake_minimum_required(VERSION 3.24)
project(dependency LANGUAGES C)
add_library(dependency SHARED library.c)
install(TARGETS dependency LIBRARY DESTINATION oneapi/tbb/lib)
"""
    )
    dependency_build = tmp_path / "dependency-build"
    for command in [
        [cmake, "-S", str(dependency_source), "-B", str(dependency_build),
         f"-DCMAKE_INSTALL_PREFIX={dependency_prefix}"],
        [cmake, "--build", str(dependency_build)],
        [cmake, "--install", str(dependency_build)],
    ]:
        result = subprocess.run(command, capture_output=True, text=True)
        assert result.returncode == 0, result.stdout + result.stderr
    (view / "lib" / ("libdependency" + suffix)).symlink_to(nested / ("libdependency" + suffix))
    extra_library_dirs = []
    if many_rpaths:
        # Exceed max_install_names padding with dozens of new, long LC_RPATHs.
        for index in range(60):
            directory = dependency_prefix / (f"plugins-{index:02d}-" + "long-path-" * 8)
            directory.mkdir()
            (directory / ("libdependency" + suffix)).symlink_to(
                nested / ("libdependency" + suffix)
            )
            extra_library_dirs.append(directory)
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
    clean_environment = {
        key: value for key, value in os.environ.items()
        if not key.startswith("DYLD_") and key not in ("LD_LIBRARY_PATH", "LD_PRELOAD")
    }
    subprocess.run(
        [str(Path(cfg["build"]) / "first-checkout" / "example")],
        env=clean_environment, check=True,
    )
    for name, prefixes in [
        ("second", [second_prefix]),
        ("first-checkout", [first_prefix, second_prefix]),
    ]:
        rpath, augmentation = (Path(cfg["build"]) / name / "rpath.txt").read_text().split("|")
        expected = [str(prefix / lib) for prefix in prefixes for lib in ("lib", "lib64")]
        if name == "first-checkout":
            expected.extend(sorted(str(path) for path in [nested, *extra_library_dirs]))
        assert rpath.split(";") == expected
        assert augmentation == "OFF"
        assert str(view) not in rpath
        build_rpath = (Path(cfg["build"]) / name / "build-rpath.txt").read_text().split(";")
        assert build_rpath == [str(view / "lib")]
        # Inspect actual load commands too, including CMake's automatic RPATHs.
        build_binaries = [Path(cfg["build"]) / name / f"lib{name}{suffix}"]
        build_binaries.append(Path(cfg["build"]) / name / "plugins" / f"lib{name}-plugin.so")
        if name == "first-checkout":
            build_binaries.append(Path(cfg["build"]) / name / "example")
        for binary in build_binaries:
            commands = subprocess.run(
                [inspector, "-l" if sys.platform == "darwin" else "-d", str(binary)],
                capture_output=True, text=True, check=True,
            ).stdout
            assert str(first_prefix) not in commands
            assert str(second_prefix) not in commands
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
        binaries = [prefixes[0] / "lib" / f"lib{name}{suffix}"]
        binaries.append(prefixes[0] / "lib" / f"lib{name}-plugin.so")
        if name == "first-checkout":
            binaries.append(first_prefix / "bin" / "example")
        for binary in binaries:
            commands = subprocess.run(
                [inspector, "-l" if sys.platform == "darwin" else "-d", str(binary)],
                capture_output=True, text=True, check=True,
            ).stdout
            assert str(view) not in commands
            assert "._view" not in commands
            assert cfg["build"] not in commands
            if sys.platform == "darwin":
                actual = re.findall(r"cmd LC_RPATH\s+cmdsize \d+\s+path (.*?) \(offset", commands)
            else:
                paths = re.findall(r"\((?:RPATH|RUNPATH)\).*?\[(.*?)\]", commands)
                actual = [directory for path in paths for directory in path.split(":")]
            assert actual == expected
    # Installed code cannot accidentally use an automatically added build-tree path.
    Path(cfg["build"]).rename(Path(cfg["build"]).with_name("hidden-build"))
    dependency_build.rename(tmp_path / "hidden-dependency-build")
    subprocess.run([str(first_prefix / "bin" / "example")], env=clean_environment, check=True)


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
