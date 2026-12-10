import json
import os
import shutil
import subprocess
import sys

import pytest

from spack.extensions.mpd import concretize


def install_project(
    tmp_path, monkeypatch, install_code, darwin=True, configure_code="",
    prefix_name="installed with spaces", failing_hook=None,
):
    cmake = shutil.which("cmake")
    if not cmake:
        pytest.skip("CMake >= 3.24 is required to test install failure safety")
    top = tmp_path / "project with spaces"
    source = tmp_path / "shared sources"
    child = source / "package"
    child.mkdir(parents=True)
    cfg = {
        "name": "example",
        "top": str(top),
        "source": str(source),
        "srcs": {"package": "package"},
    }
    prefix = str(tmp_path / prefix_name)
    dependencies = [("package", "hash", prefix)]
    concretize.cmake_develop(cfg, {}, {"package": [prefix]}, dependencies)
    concretize.cmake_lists(cfg, {}, dependencies, False)
    metadata = top / ".mpd"
    scripts = tmp_path / 'extension scripts with spaces;"${literal}]=] ]==] ]===] ]='
    scripts.mkdir()
    for name in ("ensure-install-directory.py", "add-to-database.py"):
        shutil.copyfile(os.path.join(os.path.dirname(concretize.__file__), name), scripts / name)
    develop = metadata / "develop.cmake"
    script_directory = concretize.cmake_string(scripts).replace("\\;", ";")
    develop.write_text(
        develop.read_text() + f'\nset(CWD "{script_directory}")\n'
    )
    lists = metadata / "CMakeLists.txt"
    lists.write_text(
        lists.read_text().replace(
            "include(develop.cmake)",
            f"set(CMAKE_HOST_APPLE {'TRUE' if darwin else 'FALSE'})\ninclude(develop.cmake)",
        )
    )
    # An unchecked failure during configuration must remain nonfatal.
    (child / "CMakeLists.txt").write_text(
        """cmake_minimum_required(VERSION 3.24)
project(package LANGUAGES NONE)
execute_process(COMMAND "${CMAKE_COMMAND}" -E false)
CONFIGURE_CODE
install(CODE [======[
INSTALL_CODE
]======])
""".replace("CONFIGURE_CODE", configure_code).replace("INSTALL_CODE", install_code)
    )
    tools = tmp_path / "tools with spaces"
    tools.mkdir()
    hooks = tmp_path / "hooks.jsonl"
    spack = tools / "spack"
    spack.write_text(
        f"#!{sys.executable}\n"
        "import json, os, sys\n"
        f"assert os.getcwd() == {str(scripts)!r}\n"
        "assert os.path.isfile(sys.argv[2])\n"
        "with open(os.environ['MPD_TEST_HOOKS'], 'a') as out:\n"
        "    out.write(json.dumps(sys.argv[1:]) + '\\n')\n"
        f"sys.exit(1 if sys.argv[2] == {failing_hook!r} else 0)\n"
    )
    spack.chmod(0o755)
    monkeypatch.setenv("PATH", str(tools) + os.pathsep + os.environ.get("PATH", ""))
    monkeypatch.setenv("MPD_TEST_HOOKS", str(hooks))
    build = top / "build with spaces"
    configure = subprocess.run(
        [cmake, "-S", str(metadata), "-B", str(build)],
        capture_output=True, text=True, timeout=60,
    )
    assert configure.returncode == 0, configure.stdout + configure.stderr
    if configure_code:
        built = subprocess.run(
            [cmake, "--build", str(build)], capture_output=True, text=True, timeout=60,
        )
        assert built.returncode == 0, built.stdout + built.stderr
    result = subprocess.run(
        [cmake, "--install", str(build)], capture_output=True, text=True, timeout=60,
    )
    assert hooks.exists(), result.stdout + result.stderr
    calls = [json.loads(line) for line in hooks.read_text().splitlines()]
    assert calls[0] == ["python", "ensure-install-directory.py", "example", "hash"]
    return result, calls, build


@pytest.mark.parametrize(
    "prefix_name", ["installed with spaces", 'installed;"${literal}]=] ]==] ]===] ]=']
)
def test_install_prefix_preserves_significant_characters(tmp_path, monkeypatch, prefix_name):
    result, calls, _ = install_project(
        tmp_path, monkeypatch,
        'file(WRITE "${CMAKE_INSTALL_PREFIX}/installed.txt" "installed")',
        prefix_name=prefix_name,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    assert (tmp_path / prefix_name / "installed.txt").read_text() == "installed"
    assert calls == [
        ["python", "ensure-install-directory.py", "example", "hash"],
        ["python", "add-to-database.py", "example", "hash"],
    ]


@pytest.mark.parametrize("failing_hook", ["ensure-install-directory.py", "add-to-database.py"])
def test_mpd_hook_failures_are_fatal_without_darwin_wrapper(tmp_path, monkeypatch, failing_hook):
    result, calls, _ = install_project(
        tmp_path, monkeypatch,
        'file(WRITE "${CMAKE_INSTALL_PREFIX}/installed.txt" "installed")',
        darwin=False, failing_hook=failing_hook,
    )
    assert result.returncode != 0, result.stdout + result.stderr
    installed = (tmp_path / "installed with spaces" / "installed.txt").exists()
    assert installed == (failing_hook == "add-to-database.py")
    assert len(calls) == (2 if installed else 1)


@pytest.mark.parametrize(
    "code",
    [
        'execute_process(COMMAND "${CMAKE_COMMAND}" -E false)',
        'execute_process(COMMAND "${CMAKE_COMMAND}" -E false\n'
        '                COMMAND "${CMAKE_COMMAND}" -E true)',
        'execute_process(COMMAND "/does/not/exist/install_name_tool")',
        'execute_process(COMMAND "${CMAKE_COMMAND}" -E false COMMAND_ERROR_IS_FATAL ANY)',
    ],
)
def test_unchecked_child_install_failure_prevents_registration(tmp_path, monkeypatch, code):
    result, calls, _ = install_project(tmp_path, monkeypatch, code)
    assert result.returncode != 0, result.stdout + result.stderr
    assert "execute_process" in result.stderr
    assert len(calls) == 1  # add-to-database.py was never reached.


@pytest.mark.parametrize(
    "code",
    [
        'execute_process(COMMAND "${CMAKE_COMMAND}" -E true)',
        '''execute_process(COMMAND "${CMAKE_COMMAND}" -E false RESULT_VARIABLE status)
if(NOT status STREQUAL "1")
  message(FATAL_ERROR "RESULT_VARIABLE was not propagated: ${status}")
endif()''',
        '''execute_process(COMMAND "${CMAKE_COMMAND}" -E false
                        COMMAND "${CMAKE_COMMAND}" -E true RESULTS_VARIABLE statuses)
if(NOT statuses STREQUAL "1;0")
  message(FATAL_ERROR "RESULTS_VARIABLE was not propagated: ${statuses}")
endif()''',
        'execute_process(COMMAND "${CMAKE_COMMAND}" -E false\n'
        '                COMMAND "${CMAKE_COMMAND}" -E true COMMAND_ERROR_IS_FATAL LAST)',
    ],
)
def test_success_or_explicit_result_handling_allows_registration(tmp_path, monkeypatch, code):
    result, calls, _ = install_project(tmp_path, monkeypatch, code)
    assert result.returncode == 0, result.stdout + result.stderr
    assert calls[1:] == [["python", "add-to-database.py", "example", "hash"]]


def test_forwarding_preserves_arguments_and_output_variables(tmp_path, monkeypatch):
    script = tmp_path / "argument checker with spaces.py"
    script.write_text(
        "import json, sys\n"
        "print(json.dumps(sys.argv[1:]))\n"
        "print('stderr value', file=sys.stderr)\n"
    )
    arguments = [
        "two words", "a;b", "", 'quote"backslash\\${literal}', "]===]", "\nleading", "]=",
    ]
    command = " ".join("[====[\n" + value + "]====]" for value in arguments)
    code = f'''execute_process(COMMAND "{sys.executable}" "{script}" {command}
  OUTPUT_VARIABLE output ERROR_VARIABLE error
  OUTPUT_STRIP_TRAILING_WHITESPACE ERROR_STRIP_TRAILING_WHITESPACE)
file(WRITE "${{CMAKE_CURRENT_LIST_DIR}}/arguments.json" "${{output}}")
if(NOT error STREQUAL "stderr value")
  message(FATAL_ERROR "ERROR_VARIABLE was not propagated: ${{error}}")
endif()'''
    result, calls, build = install_project(tmp_path, monkeypatch, code)
    assert result.returncode == 0, result.stdout + result.stderr
    assert len(calls) == 2
    assert json.loads((build / "package" / "arguments.json").read_text()) == arguments


def test_non_darwin_install_retains_native_unchecked_behavior(tmp_path, monkeypatch):
    result, calls, _ = install_project(
        tmp_path, monkeypatch,
        'execute_process(COMMAND "${CMAKE_COMMAND}" -E false)', darwin=False,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    assert len(calls) == 2


@pytest.mark.parametrize("tool_status", [0, 1])
def test_generated_darwin_install_name_tool_status(tmp_path, monkeypatch, tool_status):
    if sys.platform != "darwin" or not shutil.which("cc"):
        pytest.skip("Generated Mach-O installation requires Darwin and a C compiler")
    tool = tmp_path / "install name tool with spaces"
    marker = tmp_path / "tool-invoked"
    tool.write_text(
        f"#!{sys.executable}\n"
        "import sys\n"
        f"with open({str(marker)!r}, 'w') as out:\n"
        "    out.write(repr(sys.argv[1:]))\n"
        f"sys.exit({tool_status})\n"
    )
    tool.chmod(0o755)
    code = f'''enable_language(C)
file(WRITE "${{CMAKE_CURRENT_BINARY_DIR}}/library.c" "int example(void) {{ return 0; }}")
add_library(example SHARED "${{CMAKE_CURRENT_BINARY_DIR}}/library.c")
# CMake emits this variable verbatim, so include quotes for a tool path with spaces.
set(CMAKE_INSTALL_NAME_TOOL [==["{tool}"]==])
install(TARGETS example LIBRARY DESTINATION lib)'''
    result, calls, build = install_project(tmp_path, monkeypatch, "", configure_code=code)
    generated = (build / "package" / "cmake_install.cmake").read_text()
    assert f'execute_process(COMMAND "{tool}"' in generated
    assert marker.exists(), result.stdout + result.stderr
    assert str(tmp_path / "installed with spaces" / "lib" / "libexample.dylib") in marker.read_text()
    if tool_status:
        assert result.returncode != 0, result.stdout + result.stderr
        assert len(calls) == 1
    else:
        assert result.returncode == 0, result.stdout + result.stderr
        assert len(calls) == 2
