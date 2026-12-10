import copy
import json
import os
import re
import subprocess
import sys
import time
from dataclasses import dataclass
from pathlib import Path

import spack.builder as builder
import spack.cmd
import spack.compilers
import spack.compilers.config
import spack.deptypes as dt
import spack.environment as ev
import spack.environment.shell as ev_shell
import spack.repo
import spack.store
import spack.util.spack_yaml as syaml
from spack import traverse
from spack.spec import InstallStatus, Spec
from spack.util.environment import filter_system_paths

from .config import update
from .spack_compat import add_concrete_root, config_set, install_status, tty
from .util import bold, cyan, get_number, gray, make_yaml_file, runtime_library_dirs, yellow

SUBCOMMAND = "new-project"
ALIASES = ["n"]

CMAKE_CACHE_VARIABLE_PATTERN = re.compile(r"-D(.*):(.*)=(.*)")
SPACK_INJECTED_DEPENDENCIES = {"compiler-wrapper", "gcc-runtime"}


@dataclass(frozen=True)
class DependencyOrigin:
    developed_package: str
    recipe_constraint: Spec
    deptypes: frozenset[str]


@dataclass(frozen=True)
class PromotedDependency:
    constraint: Spec
    selected_spec: Spec
    origins: tuple[DependencyOrigin, ...]


def _run(cmd):
    """Run cmd, capturing output. On failure, print stderr then raise."""
    result = subprocess.run(cmd, capture_output=True, text=True)
    if result.returncode != 0:
        if result.stderr:
            # Write to stderr, not stdout: stdout is block-buffered when piped,
            # which lets our own error message overtake the child's explanation
            # of why it failed.
            print(result.stderr, end="", file=sys.stderr)
        result.check_returncode()
    return result


def all_available_compilers():
    # Pilfered from https://github.com/spack/spack/blob/182c615df98bda5d3c1e26513e3a52c40b4efbec/lib/spack/spack/cmd/compiler.py#L222
    supported_compilers = spack.compilers.config.supported_compilers()

    def _is_compiler(x):
        return x.name in supported_compilers and x.package.supported_languages and not x.external

    compilers_from_store = [x for x in spack.store.STORE.db.query() if _is_compiler(x)]
    compilers_from_yaml = spack.compilers.config.all_compilers(scope=None, init_config=False)
    return compilers_from_yaml + compilers_from_store


def preset_is(name: str):
    def preset_predicate(preset: dict):
        return preset["name"] == name

    return preset_predicate


def cmake_package_variables(name, cmake_args):
    if not cmake_args:
        return ""

    name_with_underscores = name.replace("-", "_").lower()
    contents = f"macro(set_{name_with_underscores}_variables)\n"
    for arg in cmake_args:
        match = CMAKE_CACHE_VARIABLE_PATTERN.match(arg)
        if match:
            variable, _, value = match.groups()
            # Preserve list separators in values while escaping CMake interpolation.
            value = cmake_string(value).replace("\\;", ";")
            contents += f"""  if(DEFINED _MPD_CACHE_{variable})
    set({variable} "${{_MPD_CACHE_{variable}}}")
  else()
    set({variable} "{value}")
  endif()
"""
    return contents + "endmacro()\n\n"


def cmake_string(value):
    return (
        str(value)
        .replace("\\", "\\\\")
        .replace('"', '\\"')
        .replace(";", "\\;")
        .replace("$", "\\$")
    )


def metadata_path(project_config):
    return Path(project_config["top"]) / ".mpd"


def cmake_develop(project_config, package_cmake_args, install_prefixes, dependencies):
    project_name = project_config["name"]
    output_path = metadata_path(project_config)
    output_path.mkdir(parents=True, exist_ok=True)
    file_dir = Path(__file__).resolve().parent
    with open(output_path / "develop.cmake", "w") as out:
        out.write(
            """# CMake's generated Darwin install_name_tool calls do not check their exit status.
# Install-time only: stop before MPD registers a package with broken load commands.
if(CMAKE_HOST_APPLE)
  install(CODE [==[
function(execute_process)
  cmake_parse_arguments(PARSE_ARGV 0 _mpd_install
    "OUTPUT_QUIET;ERROR_QUIET;OUTPUT_STRIP_TRAILING_WHITESPACE;ERROR_STRIP_TRAILING_WHITESPACE;ECHO_OUTPUT_VARIABLE;ECHO_ERROR_VARIABLE"
    "RESULT_VARIABLE;RESULTS_VARIABLE;OUTPUT_VARIABLE;ERROR_VARIABLE;COMMAND_ERROR_IS_FATAL;WORKING_DIRECTORY;TIMEOUT;INPUT_FILE;OUTPUT_FILE;ERROR_FILE;ENCODING;COMMAND_ECHO"
    "COMMAND")
  set(_mpd_install_call "_execute_process(")
  math(EXPR _mpd_install_last "${ARGC} - 1")
  if(ARGC GREATER 0)
    foreach(_mpd_install_index RANGE 0 ${_mpd_install_last})
      # ARGV expansion as a list would lose empty arguments and split semicolons.
      set(_mpd_install_argument "${ARGV${_mpd_install_index}}")
      set(_mpd_install_equals "=")
      string(FIND "${_mpd_install_argument}]" "]${_mpd_install_equals}]" _mpd_install_close)
      while(NOT _mpd_install_close EQUAL -1)
        string(APPEND _mpd_install_equals "=")
        string(FIND "${_mpd_install_argument}]" "]${_mpd_install_equals}]" _mpd_install_close)
      endwhile()
      string(APPEND _mpd_install_call
        " [${_mpd_install_equals}[\n${_mpd_install_argument}]${_mpd_install_equals}]")
    endforeach()
  endif()
  if(NOT DEFINED _mpd_install_RESULT_VARIABLE
     AND NOT DEFINED _mpd_install_RESULTS_VARIABLE
     AND NOT DEFINED _mpd_install_COMMAND_ERROR_IS_FATAL)
    string(APPEND _mpd_install_call " COMMAND_ERROR_IS_FATAL ANY")
  endif()
  string(APPEND _mpd_install_call ")")
  cmake_language(EVAL CODE "${_mpd_install_call}")
  # A function scope must not swallow the native command's output variables.
  foreach(_mpd_install_keyword RESULT_VARIABLE RESULTS_VARIABLE OUTPUT_VARIABLE ERROR_VARIABLE)
    if(DEFINED _mpd_install_${_mpd_install_keyword})
      set(_mpd_install_variable "${_mpd_install_${_mpd_install_keyword}}")
      if(DEFINED ${_mpd_install_variable})
        set("${_mpd_install_variable}" "${${_mpd_install_variable}}" PARENT_SCOPE)
      else()
        unset("${_mpd_install_variable}" PARENT_SCOPE)
      endif()
    endif()
  endforeach()
endfunction()
]==] ALL_COMPONENTS)
endif()

"""
        )
        out.write("# Snapshot incoming cache values before any developed package is configured.\n")
        variables = dict.fromkeys(
            match.group(1)
            for args in package_cmake_args.values()
            for arg in args
            if (match := CMAKE_CACHE_VARIABLE_PATTERN.match(arg))
        )
        for variable in variables:
            out.write(
                f"""if(DEFINED CACHE{{{variable}}})
  set(_MPD_CACHE_{variable} "$CACHE{{{variable}}}")
else()
  unset(_MPD_CACHE_{variable})
endif()
"""
            )
        out.write("\n")
        for name, args in package_cmake_args.items():
            source_name = project_config["srcs"].get(name, name)
            out.write(
                f"# {name} variables\n"
                + (cmake_package_variables(source_name, args) or "# (none)\n\n")
            )
        out.write("# RPATH prefixes for installation\n")
        for name, prefixes in install_prefixes.items():
            source_name = project_config["srcs"].get(name, name)
            out.write(f'set("{cmake_string(source_name)}_INSTALL_RPATH_PREFIXES"\n')
            for prefix in prefixes:
                out.write(f'  "{cmake_string(prefix)}"\n')
            out.write(")\n")
        out.write("set(_MPD_DEVELOPED_PREFIXES\n")
        for _, _, prefix in dependencies:
            out.write(f'  "{cmake_string(prefix)}"\n')
        out.write(")\n")
        for name, dag_hash, prefix in dependencies:
            source_name = project_config["srcs"].get(name, name)
            for suffix, value in (("HASH", dag_hash), ("INSTALL_PREFIX", prefix)):
                out.write(
                    f'set("{cmake_string(source_name)}_{suffix}" "{cmake_string(value)}"\n'
                    f'    CACHE STRING "MPD package {suffix.lower()}" FORCE)\n'
                )
        out.write(
            f"""set(CWD "{cmake_string(file_dir)}")
set(MPD_SOURCE_DIR "{cmake_string(project_config['source'])}")
function(_mpd_finalize_targets directory)
  get_property(targets DIRECTORY "${{directory}}" PROPERTY BUILDSYSTEM_TARGETS)
  foreach(target IN LISTS targets)
    get_target_property(type "${{target}}" TYPE)
    if(NOT type MATCHES "^(EXECUTABLE|SHARED_LIBRARY|MODULE_LIBRARY)$")
      continue()
    endif()
    # Subprojects may override the variable before creating their targets.
    set_property(TARGET "${{target}}" PROPERTY INSTALL_RPATH_USE_LINK_PATH OFF)
    if(APPLE)
      # max_install_names only reserves growth of existing load commands, not
      # space for new LC_RPATH commands. Reserve their full aligned footprint.
      get_target_property(rpaths "${{target}}" INSTALL_RPATH)
      set(headerpad 1024)
      if(rpaths)
        foreach(rpath IN LISTS rpaths)
          string(LENGTH "${{rpath}}" length)
          math(EXPR headerpad "${{headerpad}} + ((${{length}} + 12 + 1 + 7) / 8) * 8")
        endforeach()
      endif()
      math(EXPR headerpad "${{headerpad}}" OUTPUT_FORMAT HEXADECIMAL)
      target_link_options("${{target}}" PRIVATE "LINKER:-headerpad,${{headerpad}}")
    endif()
  endforeach()
  get_property(children DIRECTORY "${{directory}}" PROPERTY SUBDIRECTORIES)
  foreach(child IN LISTS children)
    _mpd_finalize_targets("${{child}}")
  endforeach()
endfunction()

function(develop pkg)
  # CMP0077: option() honors existing normal variables.
  cmake_policy(SET CMP0077 NEW)
  # CMP0126: set(... CACHE ...) preserves existing normal-variable bindings.
  cmake_policy(SET CMP0126 NEW)
  # Keep these behaviors when a subproject declares an older CMake minimum version.
  set(CMAKE_POLICY_DEFAULT_CMP0077 NEW)
  set(CMAKE_POLICY_DEFAULT_CMP0126 NEW)
  install(CODE "execute_process(COMMAND spack python ensure-install-directory.py\\
                                        {project_name} ${{${{pkg}}_HASH}}\\
                                WORKING_DIRECTORY ${{CWD}} COMMAND_ERROR_IS_FATAL ANY)")
  install(CODE "set(CMAKE_INSTALL_PREFIX ${{${{pkg}}_INSTALL_PREFIX}})")
  string(REPLACE "-" "_" pkg_with_underscores ${{pkg}})
  string(TOLOWER "${{pkg_with_underscores}}" pkg_with_underscores)
  if (COMMAND set_${{pkg_with_underscores}}_variables)
    cmake_language(CALL "set_${{pkg_with_underscores}}_variables")
  endif()
  # Inspect installations at configure time, after dependencies have been installed.
  set(CMAKE_INSTALL_RPATH "")
  set(CMAKE_INSTALL_RPATH_USE_LINK_PATH OFF)
  foreach(prefix IN LISTS ${{pkg}}_INSTALL_RPATH_PREFIXES)
    if(prefix IN_LIST _MPD_DEVELOPED_PREFIXES)
      # Only installed artifacts use these destinations. Do not inspect older
      # installations of developed packages: their libraries may have a stale ABI.
      list(APPEND CMAKE_INSTALL_RPATH "${{prefix}}/lib" "${{prefix}}/lib64")
      continue()
    endif()
    set(library_dirs "")
    set(pending_dirs "${{prefix}}")
    while(pending_dirs)
      list(POP_FRONT pending_dirs directory)
      if(NOT IS_DIRECTORY "${{directory}}")
        continue()
      endif()
      file(GLOB library_files LIST_DIRECTORIES false
           "${{directory}}/*.so" "${{directory}}/*.so.*"
           "${{directory}}/*.dylib" "${{directory}}/*.bundle")
      foreach(library IN LISTS library_files)
        get_filename_component(library_name "${{library}}" NAME)
        if(EXISTS "${{library}}" AND NOT IS_DIRECTORY "${{library}}"
           AND library_name MATCHES "[.](so([.][0-9]+)*|dylib|bundle)$")
          # Keep prefix-relative paths, including valid library-file symlinks.
          list(APPEND library_dirs "${{directory}}")
          break()
        endif()
      endforeach()
      # Inspect visible directory aliases directly, but never descend through them.
      # The selected prefix itself may be an alias; retain that spelling throughout.
      if(IS_SYMLINK "${{directory}}" AND NOT directory STREQUAL prefix)
        continue()
      endif()
      # Enumerate one directory at a time rather than globbing every installed file.
      file(GLOB children LIST_DIRECTORIES true "${{directory}}/*")
      foreach(child IN LISTS children)
        if(IS_DIRECTORY "${{child}}")
          list(APPEND pending_dirs "${{child}}")
        endif()
      endforeach()
    endwhile()
    list(SORT library_dirs)
    list(APPEND CMAKE_INSTALL_RPATH ${{library_dirs}})
  endforeach()
  list(REMOVE_DUPLICATES CMAKE_INSTALL_RPATH)
  # Keep the preset's dependency-view BUILD_RPATH separate from INSTALL_RPATH.
  # CMake adds linked build-tree library directories automatically; installed
  # developed-package paths could instead load incompatible older libraries.
  add_subdirectory("${{MPD_SOURCE_DIR}}/${{pkg}}" "${{CMAKE_BINARY_DIR}}/${{pkg}}")
  _mpd_finalize_targets("${{MPD_SOURCE_DIR}}/${{pkg}}")
  install(CODE "execute_process(COMMAND spack python add-to-database.py\\
                                        {project_name} ${{${{pkg}}_HASH}}\\
                                WORKING_DIRECTORY ${{CWD}} COMMAND_ERROR_IS_FATAL ANY)")
endfunction()
"""
        )


def cmake_lists_preamble(project_name, develop_cetmodules, cetmodules4):
    date = time.strftime("%Y-%m-%d")
    preamble = """cmake_minimum_required(VERSION 3.24...4.1 FATAL_ERROR)
enable_testing()
include(develop.cmake)

"""
    if develop_cetmodules:
        preamble += "develop(cetmodules)\n\n"

    if cetmodules4:
        preamble += """include(FetchContent)
FetchContent_Declare(
  cetmodules
  GIT_REPOSITORY https://github.com/FNALssi/cetmodules
  GIT_TAG 8269cc9 # v4.02.00
  EXCLUDE_FROM_ALL # Do not install
  FIND_PACKAGE_ARGS 4.02.00
  )

FetchContent_MakeAvailable(cetmodules)
find_package(cetmodules 4.02.00 REQUIRED)
"""

    preamble += f"project({project_name}-{date} LANGUAGES NONE)\n\n"
    return preamble


def cmake_lists(project_config, dependencies, cetmodules4):
    output_path = metadata_path(project_config)
    output_path.mkdir(parents=True, exist_ok=True)
    develop_cetmodules = any("cetmodules" in p for p in [d[0] for d in dependencies])
    with open(output_path / "CMakeLists.txt", "w") as f:
        f.write(
            cmake_lists_preamble(
                project_config["name"],
                develop_cetmodules=develop_cetmodules,
                cetmodules4=cetmodules4,
            )
        )
        for d, hash, prefix in dependencies:
            if d == "cetmodules":
                continue
            srcs_name = project_config["srcs"][d]
            f.write(f'\ndevelop("{cmake_string(srcs_name)}")')
        f.write("\n")


def cmake_presets(project_config, dependencies, cetmodules4, view_path):
    # Use the compiler that was already selected and validated in project_config_from_args
    compiler_paths = project_config["compiler_paths"]

    cxxstd = project_config["cxxstd"]["value"]
    view_lib_dirs = runtime_library_dirs(view_path)
    rpath_value = ";".join(view_lib_dirs)

    configure_presets = {
        "CMAKE_BUILD_TYPE": {"type": "STRING", "value": "RelWithDebInfo"},
        "CMAKE_CXX_EXTENSIONS": {"type": "BOOL", "value": "OFF"},
        "CMAKE_CXX_STANDARD_REQUIRED": {"type": "BOOL", "value": "ON"},
        "CMAKE_CXX_STANDARD": {"type": "STRING", "value": cxxstd},
        "CMAKE_BUILD_RPATH": {"type": "STRING", "value": rpath_value},
        "CMAKE_INSTALL_RPATH_USE_LINK_PATH": {"type": "BOOL", "value": "OFF"},
    }

    if cetmodules4:
        configure_presets["CMAKE_PROJECT_TOP_LEVEL_INCLUDES"] = "CetProvideDependency"

    # Set C/CXX compilers depending on which languages are needed
    languages = project_config["languages"]
    if "c" in languages:
        configure_presets["CMAKE_C_COMPILER"] = {"type": "PATH", "value": compiler_paths["c"]}
    if "cxx" in languages:
        configure_presets["CMAKE_CXX_COMPILER"] = {"type": "PATH", "value": compiler_paths["cxx"]}
    if "python" in languages:
        # It is sufficient to use the *local* view path for CMake to locate Python
        local_view_path = Path(project_config["local"]) / ".spack-env" / "view"
        configure_presets["Python_ROOT"] = {
            "type": "PATH",
            "value": local_view_path.resolve().as_posix(),
        }

    allCacheVariables = {"configurePresets": configure_presets}

    source_path = Path(project_config["source"])
    preset_types = [
        f"{item}Presets" for item in ("configure", "build", "test", "package", "workflow")
    ]
    cache_key = "cacheVariables"
    max_presets_version = 3

    # Pull project-specific presets from each dependency.
    for dep_name, dep_hash, dep_prefix in dependencies:
        allCacheVariables["configurePresets"][f"{dep_name}_HASH"] = dep_hash
        allCacheVariables["configurePresets"][f"{dep_name}_INSTALL_PREFIX"] = dep_prefix

        source_name = project_config["srcs"].get(dep_name, dep_name)
        pkg_presets_file = source_path / source_name / "CMakePresets.json"
        if not pkg_presets_file.exists():
            continue

        with open(pkg_presets_file, "r") as f:
            pkg_presets = json.load(f)
            input_presets_version = pkg_presets["version"]
            if input_presets_version > max_presets_version:
                max_presets_version = input_presets_version
            for preset_type in [s for s in preset_types if s in pkg_presets]:
                presets = pkg_presets[preset_type]
                preset = next(
                    filter(preset_is("from_product_deps"), presets),
                    next(filter(preset_is("default"), presets), None),
                )
                if not (preset and cache_key in preset):
                    continue
                for key, value in preset[cache_key].items():
                    if key.startswith(dep_name):
                        allCacheVariables[preset_type][key] = value

    presets = {"version": max_presets_version}
    for preset_type in [s for s in preset_types if s in allCacheVariables]:
        presets.update(
            {
                preset_type: [
                    {
                        cache_key: allCacheVariables[preset_type],
                        "description": "settings as created by 'spack mpd new-project'",
                        "displayName": "settings from mpd new-project",
                        "name": "default",
                    }
                ]
            }
        )

    output_path = metadata_path(project_config)
    output_path.mkdir(parents=True, exist_ok=True)
    with open(output_path / "CMakePresets.json", "w") as f:
        json.dump(presets, f, indent=4)


def make_cmake_files(
    project_config, cmake_args, dependencies, cetmodules4, view_path, install_prefixes
):
    source_path = Path(project_config["source"])
    legacy_files = [
        source_path / name for name in ("CMakeLists.txt", "develop.cmake", "CMakePresets.json")
    ]
    legacy_files = [path for path in legacy_files if path.exists()]
    if legacy_files:
        paths = "\n".join(f" - {path}" for path in legacy_files)
        tty.warn(
            "Files matching MPD's former generated-file locations were found. MPD no longer "
            f"uses them; inspect them before deciding whether to remove them:\n{paths}"
        )
    cmake_develop(project_config, cmake_args, install_prefixes, dependencies)
    cmake_lists(project_config, dependencies, cetmodules4)
    cmake_presets(project_config, dependencies, cetmodules4, view_path)


def no_dependents(packages):
    no_incoming_edges = []
    for pkg in packages.keys():
        found = False
        for deps in packages.values():
            if pkg in deps:
                found = True
                break

        if not found:
            no_incoming_edges.append(pkg)
    return no_incoming_edges


def toposort_packages(packages):
    # Stolen from https://en.wikipedia.org/wiki/Topological_sorting#Kahn's_algorithm
    #
    #   Kahn, Arthur B. (1962), "Topological sorting of large networks",
    #     Communications of the ACM, 5 (11): 558–562

    packages = copy.deepcopy(packages)

    L = []  # Empty list that will contain the sorted elements
    S = no_dependents(packages)  # Nodes with no incoming edges/dependents

    num_candidates = len(S)
    while num_candidates:
        n = S.pop()
        L.append(n)
        children = packages.pop(n)
        updated_no_incoming_edges = no_dependents(packages)
        for child in children:
            if child in updated_no_incoming_edges:
                S.append(child)
        num_candidates = len(S)

    assert not packages  # Spack will not allow a cycle
    return reversed(L)  # We want the lowest-level packages first


def ordered_roots(env, package_requirements):
    packages = list(package_requirements.keys())

    # Build comparison table with parent < child represented as the pair (parent, child)
    parent_children = {}
    install_prefixes = {}
    for s in env.all_specs():
        if s.name not in package_requirements:
            continue
        parent_children[s.name] = [
            d.name for d in s.traverse(order="topo", root=False) if d.name in packages
        ]
        install_prefixes[s.name] = (s.name, s.dag_hash(), s.prefix)

    sorted_packages = toposort_packages(parent_children)
    return [install_prefixes[p] for p in sorted_packages]


def installation_prefixes(env, packages):
    """Collect per-package prefixes covered by Spack's buildcache relocation."""
    result = {}
    for spec in env.all_specs():
        if spec.name not in packages:
            continue
        dependencies = list(spec.traverse(root=True, deptype="link", order="breadth"))
        dependencies.extend(spec.dependencies(deptype="run"))
        # Apple system recipes use SDK prefixes; their libraries are supplied by macOS.
        prefixes = [
            str(dep.prefix)
            for dep in dependencies
            if not (sys.platform == "darwin" and Path(dep.prefix).suffix == ".sdk")
        ]
        result[spec.name] = filter_system_paths(
            list(dict.fromkeys(prefixes))
        )
    return result


def verify_develop_versions(packages) -> None:
    """Verify that each developed package's recipe declares a "develop" version.

    MPD builds every cloned package from its checked-out sources, which it
    expresses as a hard ``require: ["@develop"]`` (see _DEVELOP_VARIANT in
    config.py).  A recipe that declares no develop version therefore cannot
    concretize.  Spack reports that as a failed version requirement, naming a
    version the user never typed and no recipe to fix, so check it up front
    where the offending recipe can be named instead.
    """
    missing_develop = {}

    for pkg_name in packages:
        try:
            pkg_cls = spack.repo.PATH.get_pkg_class(pkg_name)
        except spack.repo.UnknownPackageError:
            # Source directories that match no recipe are already reported when
            # the project's sources are scanned; nothing to add here.
            continue

        if not any(str(v) == "develop" for v in pkg_cls.versions):
            missing_develop[pkg_name] = spack.repo.PATH.filename_for_package_name(pkg_name)

    if not missing_develop:
        return

    indent = " " * len("==> Error: ")
    error_msg = (
        "MPD builds each cloned package from its checked-out sources, which\n"
        f"{indent}requires a {bold('develop')} version in the package's recipe.\n"
        f"{indent}The following recipes do not declare one:\n"
    )
    for pkg_name, recipe in sorted(missing_develop.items()):
        error_msg += "\n - " + bold(pkg_name)
        error_msg += f"\n     recipe: {yellow(recipe)}"
        error_msg += "\n     add:    " + yellow('version("develop", branch="develop")')
    error_msg += (
        f"\n\n{indent}Substitute the repository's actual development branch if it is\n"
        f"{indent}not named 'develop'.\n"
        f"\n\nYou may use {cyan('spack edit <package>')} to add this to the recipe."
        f"\nIf you do, please make a pull request for that repo."
    )

    print()
    tty.die(error_msg + "\n")


def verify_no_missing_intermediate_deps(env, packages, ignored_packages) -> None:
    direct_dependents = {}
    missing_intermediate_deps = {}

    for n in env.all_specs():
        all_dep_names = [p.name for p in n.dependencies()]
        if not all_dep_names:
            continue

        # Map to look up dependents from dependencies
        for d in all_dep_names:
            direct_dependents.setdefault(d, list()).append(n.name)

        # Skip the packages under development
        if n.name in packages:
            continue

        # Skip ignored packages (e.g. bundles)
        if n.name in ignored_packages:
            continue

        # Package that is not under development but should be
        checked_out_deps = [name for name in all_dep_names if name in packages]
        if checked_out_deps:
            missing_intermediate_deps[n.name] = checked_out_deps

    if missing_intermediate_deps:
        indent = " " * len("==> Error: ")
        error_msg = (
            "The following packages are intermediate dependencies of the\n"
            f"{indent}currently cloned packages and must also be cloned:\n"
        )
        for pkg_name, checked_out_deps in sorted(missing_intermediate_deps.items()):
            direct_dependents_str = ", ".join(direct_dependents.get(pkg_name, []))
            checked_out_deps_str = ", ".join(checked_out_deps)
            error_msg += "\n - " + bold(pkg_name)
            error_msg += f"\n     required by: {yellow(direct_dependents_str)}"
            error_msg += f"\n     depends on:  {yellow(checked_out_deps_str)}"
        print()
        tty.die(error_msg + "\n")


def absent_dependencies(env, packages, ignored_packages) -> list:
    absent = []
    for n in env.all_specs():
        # Skip the packages under development
        if n.name in packages:
            continue

        # Skip ignored packages (e.g. bundles)
        if n.name in ignored_packages:
            continue

        if install_status(n) == InstallStatus.absent:
            absent.append(n.cshort_spec)

    return sorted(set(absent))


def verify_required_reuse(env, packages, ignored_packages, proto_env):
    """Ensure all non-developed specs match concrete specs in proto_env."""
    source_env = ev.read(proto_env)
    reusable_hashes = {spec.dag_hash() for spec in source_env.all_specs()}
    missing = []
    for spec in env.all_specs():
        if spec.name in packages or spec.name in ignored_packages:
            continue
        if spec.dag_hash() not in reusable_hashes:
            missing.append(spec.cshort_spec)

    if missing:
        details = "\n".join(f" - {spec}" for spec in sorted(set(missing)))
        tty.die(
            "The following dependencies cannot be reused from the environment\n"
            f"specified by -E/--env ({proto_env}):\n\n{details}\n"
        )


def prepare_package_requirements(project_config):
    """Prepare package requirements for environment creation.

    Returns:
        tuple: (packages, package_requirements) where packages excludes ignored packages
    """
    packages = project_config["packages"]

    # Omit ignorable packages
    for ignore in project_config["ignored"]:
        if ignore in packages:
            del packages[ignore]

    # Make sure that all developed-package configurations override any inherited configurations
    packages_with_overrides = {f"{key}:": value for key, value in packages.items()}

    package_requirements = copy.deepcopy(packages_with_overrides)
    package_requirements.update(project_config["dependencies"])

    # Build the "all" configuration
    all_config = {
        "providers": {"libc": ["glibc"], "zlib-api:": ["zlib"]},
        "variants": ["generator=ninja"],
        "target": ["x86_64_v3"],
    }

    package_requirements["all"] = all_config
    return packages, package_requirements


def setup_environment_items(project_config):
    """Setup environment items from proto environment if specified.

    Returns:
        list: Environment reuse sources
    """
    from_items = []
    proto_env = project_config["env"]
    if proto_env:
        # If an external environment is used, we really, really want to use that one.
        from_items += [{"type": "environment", "path": proto_env}]
    else:
        from_items += [{"type": "local"}, {"type": "external"}]

    return from_items


def setup_compiler_symlinks(project_config):
    """Create compiler symlinks directory for the environment.

    Returns:
        Path: Path to the compiler symlinks directory
    """
    local_env_dir = project_config["local"]
    compiler_symlinks_dir = Path(local_env_dir) / "compilers"
    compiler_symlinks_dir.mkdir()

    for p in project_config["compiler_paths"].values():
        compiler_path = Path(p)
        compiler_symlink = compiler_symlinks_dir / compiler_path.name
        compiler_symlink.symlink_to(compiler_path)

    return compiler_symlinks_dir


def create_initial_environment(project_config, packages, package_requirements, from_items):
    """Create and concretize the initial Spack environment.

    Returns:
        ev.Environment: The concretized initial environment
    """
    name = project_config["name"]
    local_env_dir = project_config["local"]

    default_view_dict = dict(root=".spack-env/view", exclude=["gcc-runtime"])
    reuse_block = {"roots": False, "from": from_items}

    full_block = dict(
        config=dict(deprecated=True),
        specs=list(packages.keys()),
        concretizer=dict(unify=True, reuse=reuse_block),
        view=dict(default=default_view_dict),
        packages=package_requirements,
    )

    # Always start fresh
    env_file = make_yaml_file("spack", dict(spack=full_block), prefix=local_env_dir)

    tty.info(gray("Creating initial environment"))
    if ev.exists(name):
        ev.read(name).destroy()
    ev.create(name, init_file=env_file)
    update(project_config, status="created")

    tty.info(gray("Concretizing initial environment"))
    _run(["spack", "-e", name, "concretize"])

    return ev.read(name)


def extract_cmake_args(env, packages):
    """Extract package-specific CMake arguments from the environment.

    Returns:
        dict: Mapping of package names to their CMake arguments
    """
    cmake_args = {}
    for s in env.concrete_roots():
        if s.name not in packages:
            continue

        # Instead of receiving the CMake args directly from the package, we use the
        # builder interface, which also supports packages that provide a CMakeBuilder
        # class.
        pkg_builder = builder.create(s.package)
        cmake_args_method = getattr(pkg_builder, "cmake_args", False)
        if cmake_args_method:
            cmake_args[s.name] = cmake_args_method()

    return cmake_args


def _dependency_only_constraint(spec, recipe_dependencies):
    """Return the minimum root constraint that preserves a selected dependency."""
    constraint = Spec(spec.format("{name}{@versions}{ namespace=namespace_if_anonymous}"))

    for dependency in recipe_dependencies:
        if dependency.spec.name == spec.name:
            constraint.constrain(dependency.spec)

    # Recipe defaults are preferences and need not be repeated as hard constraints.
    # Keep non-default selections, while excluding synthetic variants such as patches.
    for name, selected in spec.variants.items():
        if not spec.package.has_variant(name):
            continue
        try:
            default = spec.package.get_variant(name).default
        except ValueError:
            # Reused specs can retain variants no longer defined for their version.
            continue
        if selected.value != default:
            constraint.constrain(Spec(str(selected)))

    return constraint


def _active_recipe_dependencies(parent, edge):
    """Return recipe requirements represented by a selected concrete edge."""
    names = {edge.spec.name, *edge.virtuals}
    matches = []
    dependencies = parent.package.dependencies_by_name(when=True)
    for name in names:
        for when, dependency_list in dependencies.get(name, {}).items():
            if not parent.satisfies(when):
                continue
            for dependency in dependency_list:
                if not dependency.depflag & edge.depflag:
                    continue
                if edge.spec.satisfies(dependency.spec):
                    matches.append(dependency)
    return matches


def _deptypes(depflag):
    return frozenset(dt.flag_to_tuple(depflag))


def collect_first_order_dependencies(env, packages, project_config):
    """Collect first-order dependencies for the development environment.

    Returns:
        tuple: (promoted dependencies, supplemental roots, cetmodules4 bool)
    """
    promoted_by_name = {}
    supplemental_roots = {"cmake"}

    chosen_compiler = None
    compiler = project_config.get("compiler")
    if compiler:
        found_compilers = spack.cmd.parse_specs(compiler["value"])
        if not found_compilers:
            indent = " " * len("==> Error: ")
            print()
            tty.die(
                f"The compiler {bold(compiler['value'])} is not available.\n"
                f"{indent}See {cyan('spack compiler list')} for available compilers.\n"
                f"{indent}Also see {cyan('spack compiler add --help')}.\n"
            )
        chosen_compiler = found_compilers[0]

    # Cetmodules 4 is used by default
    cetmodules4 = True
    developed_specs = [s for _, s in env.concretized_specs() if s.name in packages]
    for s in developed_specs:
        for depth, dep in traverse.traverse_edges([s], cover="edges", depth=True):
            if depth != 1:
                # Only the first-order dependencies are added to the development environment
                continue
            if dep.spec.name in packages:
                # Some packages under development may depend on other packages under development.
                # We remove such dependencies here.
                continue
            if dep.spec.satisfies(chosen_compiler):
                # The development environment should not include the compiler as a root spec.
                continue
            if dep.spec.name in SPACK_INJECTED_DEPENDENCIES:
                # Spack 1.x adds compiler infrastructure directly to concrete DAGs. These
                # edges do not originate from package recipes and should not become roots.
                continue
            if dep.spec.external:
                # We don't need to (and probably shouldn't) include things like glibc.
                continue

            if dep.spec.name == "cetmodules":
                # Do not use cetmodules4 if one of the dependencies does not use version 4.
                cetmodules4 = cetmodules4 and str(dep.spec.version.up_to(1)) == "4"

            recipe_dependencies = _active_recipe_dependencies(s, dep)
            if not recipe_dependencies:
                tty.die(
                    "Internal error: could not recover the active recipe dependency "
                    f"from {s.name} to {dep.spec.name}."
                )
            constraint = _dependency_only_constraint(dep.spec, recipe_dependencies)

            origins = tuple(
                DependencyOrigin(
                    developed_package=s.name,
                    recipe_constraint=recipe_dependency.spec.copy(),
                    deptypes=_deptypes(recipe_dependency.depflag & dep.depflag),
                )
                for recipe_dependency in recipe_dependencies
            )

            existing = promoted_by_name.get(dep.spec.name)
            if existing is None:
                promoted_by_name[dep.spec.name] = PromotedDependency(constraint, dep.spec, origins)
            elif (
                existing.constraint.intersects(constraint)
                and existing.selected_spec.dag_hash() == dep.spec.dag_hash()
            ):
                merged_constraint = existing.constraint.copy()
                merged_constraint.constrain(constraint)
                promoted_by_name[dep.spec.name] = PromotedDependency(
                    merged_constraint, existing.selected_spec, existing.origins + origins
                )
            else:
                tty.die(
                    "Internal error: unified concretization selected incompatible "
                    f"configurations for promoted dependency {dep.spec.name}:\n"
                    f" - {existing.constraint} /{existing.selected_spec.dag_hash()} "
                    f"from {', '.join(o.developed_package for o in existing.origins)}\n"
                    f" - {constraint} /{dep.spec.dag_hash()} from {s.name}"
                )

    promoted = tuple(promoted_by_name[name] for name in sorted(promoted_by_name))
    return promoted, supplemental_roots, cetmodules4


def verify_promoted_dependencies(env, promoted_dependencies):
    """Verify promoted roots against their selected and recipe constraints."""
    roots_by_name = {root.name: root for root in env.concrete_roots()}
    failures = []

    for promoted in promoted_dependencies:
        result = roots_by_name.get(promoted.constraint.name)
        for origin in promoted.origins:
            if (
                result is not None
                and result.satisfies(promoted.constraint)
                and result.satisfies(origin.recipe_constraint)
                and result.dag_hash() == promoted.selected_spec.dag_hash()
            ):
                continue

            details = (
                f" - dependency: {promoted.constraint.name}\n"
                f"   developed package: {origin.developed_package}\n"
                f"   dependency types: {', '.join(sorted(origin.deptypes))}\n"
                f"   promoted constraint: {promoted.constraint}\n"
                f"   recipe constraint: {origin.recipe_constraint}\n"
                f"   expected hash: {promoted.selected_spec.dag_hash()}\n"
                f"   actual hash: {result.dag_hash() if result is not None else '<missing>'}\n"
            )
            if result is None:
                details += "   result: missing promoted root"
            else:
                details += f"   result: {result}"
            failures.append(details)

    if failures:
        tty.die(
            "Finalized dependency roots do not match the concrete DAGs and constraints selected "
            "from the developed packages:\n\n" + "\n".join(failures)
        )


def enable_dependency_root_reuse(local_env_dir):
    """Allow promoted dependency roots to reuse compatible concrete specs."""
    env_yaml_path = Path(local_env_dir) / "spack.yaml"
    with open(env_yaml_path, "r") as f:
        env_config = syaml.load(f)

    env_config["spack"]["concretizer"]["reuse"]["roots"] = True

    with open(env_yaml_path, "w") as f:
        syaml.dump(env_config, stream=f, default_flow_style=False)


def finalize_environment(project_config, named_env, promoted_dependencies, supplemental_roots):
    """Project the named environment's selected dependencies into local roots.

    Returns:
        ev.Environment: The finalized environment
    """
    local_env_dir = project_config["local"]

    new_roots = "Adding the following packages as top-level dependencies:"
    promoted_roots = [str(dep.constraint) for dep in promoted_dependencies]
    promoted_by_name = {dep.constraint.name: dep for dep in promoted_dependencies}
    supplemental = []
    for root in sorted(supplemental_roots):
        requirement = Spec(root)
        promoted = promoted_by_name.get(requirement.name)
        if promoted is None:
            supplemental.append(root)
        elif not promoted.selected_spec.satisfies(requirement):
            tty.die(
                f"Supplemental requirement {root} conflicts with preserved dependency "
                f"{promoted.selected_spec}. Adjust the requirement and refresh the project."
            )
    sorted_first_order_deps = sorted(promoted_roots + supplemental)
    for dep in sorted_first_order_deps:
        new_roots += f"\n    - {dep}"
    tty.msg(gray(new_roots))

    enable_dependency_root_reuse(local_env_dir)
    local_env = ev.Environment(local_env_dir)
    for root in list(local_env.user_specs):
        local_env.remove(root, force=True)
    for promoted in promoted_dependencies:
        add_concrete_root(local_env, promoted.constraint, promoted.selected_spec)
    verify_promoted_dependencies(local_env, promoted_dependencies)

    unresolved = []
    for root in supplemental:
        requirement = Spec(root)
        selected = next((s for s in named_env.all_specs() if s.satisfies(requirement)), None)
        if selected is not None:
            add_concrete_root(local_env, requirement, selected)
        else:
            local_env.add(requirement)
            unresolved.append(root)

    if unresolved:
        try:
            with local_env:
                local_env.concretize(force=False)
        except Exception as error:
            # Spack's solver diagnostic suggests --force; that would break MPD's invariant.
            tty.die(
                f"Cannot resolve supplemental roots {', '.join(unresolved)} without changing "
                "the preserved dependency DAGs. Adjust the supplemental requirements or "
                "named-environment constraints and refresh the project. MPD will not force "
                f"reconcretization.\nSolver failure: {error}"
            )
        verify_promoted_dependencies(local_env, promoted_dependencies)

    tty.info(gray("Finalizing concretization"))
    local_env.write()

    final_env = ev.Environment(local_env_dir)
    verify_promoted_dependencies(final_env, promoted_dependencies)
    update(project_config, status="concretized")
    return final_env


def _cmake_workaround_for_python_package(
    development_env, local_env_dir, pkg_name, env_section, var_name, subpath=None
):
    """If pkg_name is a root spec, update env_vars in spack.yaml with its site-packages path.

    Args:
        pkg_name: Spack package name to look for among concrete roots.
        env_section: Key under env_vars to update (e.g. 'prepend_path' or 'set').
        var_name: Environment variable name to set.
        subpath: Optional subdirectory to append to the site-packages path.

    Returns:
        ev.Environment: The environment, reloaded from disk if spack.yaml was modified.
    """
    spec = next((s for s in development_env.concrete_roots() if s.name == pkg_name), None)
    if spec is None:
        return development_env

    try:
        py_ver = f"python{spec['python'].version.up_to(2)}"
        site_packages = Path(spec.prefix) / "lib" / py_ver / "site-packages"
    except KeyError:
        return development_env

    path_value = str(site_packages / subpath if subpath else site_packages)

    env_yaml_path = Path(local_env_dir) / "spack.yaml"
    with open(env_yaml_path, "r") as f:
        env_config = syaml.load(f)

    env_config["spack"]["env_vars"].setdefault(env_section, {})[var_name] = path_value

    with open(env_yaml_path, "w") as f:
        syaml.dump(env_config, stream=f, default_flow_style=False)

    return ev.Environment(local_env_dir)


def _add_compiler_env_vars(local_env_dir, compiler_symlinks_dir, compiler_paths):
    env_yaml_path = Path(local_env_dir) / "spack.yaml"
    with open(env_yaml_path, "r") as f:
        env_config = syaml.load(f)

    env_vars = env_config["spack"].setdefault("env_vars", {})
    env_vars.setdefault("prepend_path", {})["PATH"] = str(compiler_symlinks_dir)
    set_vars = env_vars.setdefault("set", {})
    for language, variable in (("c", "CC"), ("cxx", "CXX")):
        if language in compiler_paths:
            set_vars[variable] = str(compiler_symlinks_dir / Path(compiler_paths[language]).name)

    with open(env_yaml_path, "w") as f:
        syaml.dump(env_config, stream=f, default_flow_style=False)


def _add_env_var_prepend_paths(project_config):
    env_var_prepend = project_config.get("env_var_prepend", [])
    if not env_var_prepend:
        return

    env_yaml_path = Path(project_config["local"]) / "spack.yaml"
    with open(env_yaml_path, "r") as f:
        env_config = syaml.load(f)

    env_vars = env_config["spack"].setdefault("env_vars", {})
    prepend_path = env_vars.setdefault("prepend_path", {})

    build_dir = Path(project_config["build"])
    package_src_dirs = sorted(set(project_config.get("srcs", {}).values()))
    for prepend_spec in env_var_prepend:
        env_var, suffix = prepend_spec.split("=", 1)
        prepend_path[env_var] = ":".join(str(build_dir / pkg / suffix) for pkg in package_src_dirs)

    with open(env_yaml_path, "w") as f:
        syaml.dump(env_config, stream=f, default_flow_style=False)


def handle_installation(project_config, env, packages, yes_to_all, compiler_symlinks_dir):
    """Handle the installation process with user prompts and execution.

    Returns:
        None
    """
    name = project_config["name"]
    local_env_dir = project_config["local"]

    absent = absent_dependencies(env, packages, project_config["ignored"])
    if absent:

        def _parens_number(i):
            return f"({i})"

        msg = "The following packages will be installed:\n"
        width = len(_parens_number(len(absent)))
        for i, dep in enumerate(absent):
            num_str = _parens_number(i + 1)
            msg += f"\n {num_str:>{width}}  {dep}"
        msg += "\n\nPlease ensure you have adequate space for these installations.\n"
        print()
        tty.msg(msg)
    else:
        yes_to_all = True

    if not yes_to_all:
        should_install = tty.get_yes_or_no("Would you like to continue?", default=True)
    else:
        should_install = True

    if should_install is False:
        print()
        gray_gt = gray(">")
        tty.msg(
            f"To install the development environment later, invoke:\n\n"
            f"  {gray_gt} spack env activate {local_env_dir}\n"
            f"  {gray_gt} spack install -j<ncores>\n"
            f"  {gray_gt} spack env deactivate\n"
        )
        return

    ncores = os.cpu_count() // 2
    if not yes_to_all:
        ncores = get_number("Specify number of cores to use", default=ncores)

    tty.msg(gray("Installing development environment\n"))

    # As of Spack 0.23, an environment should be explicitly activated before invoking
    # install (i.e. don't use 'spack -e <env> install').  However, we have to do this without
    # using a shell-dependent activation and installation method (we don't know which shell
    # the user will use).
    result_code = 1
    development_env = ev.Environment(local_env_dir)

    try:
        ev_shell.activate(development_env).apply_modifications()
        config_set("config:build_jobs", ncores, scope="command_line")
        development_env.install_all()
        development_env.write()
        result_code = 0
    except Exception as error:
        tty.error(f"{type(error).__name__}: {error}")
        result_code = 1
    finally:
        ev_shell.deactivate().apply_modifications()

    print()
    if result_code == 0:
        _add_compiler_env_vars(
            local_env_dir, compiler_symlinks_dir, project_config["compiler_paths"]
        )
        _cmake_workaround_for_python_package(
            development_env, local_env_dir, "py-torch", "prepend_path", "CMAKE_PREFIX_PATH"
        )
        _cmake_workaround_for_python_package(
            development_env, local_env_dir, "py-tensorflow", "set", "TENSORFLOW_DIR", "tensorflow"
        )
        _add_env_var_prepend_paths(project_config)
        update(project_config, status="ready")
        tty.msg(
            f"{bold(name)} is ready for development (e.g type {cyan('spack mpd build ...')})\n"
        )
    else:
        tty.die("Installation failed. Please review the error messages above and try again.\n")


def concretize_project(project_config, yes_to_all):
    packages, package_requirements = prepare_package_requirements(project_config)

    # Fail before spending time in the solver--a package with no develop version
    # cannot satisfy the "@develop" requirement MPD imposes on cloned sources.
    verify_develop_versions(packages)

    print()
    tty.msg(cyan("Determining dependencies") + " (this may take a few minutes)")

    # Setup environment items from proto environment if specified
    from_items = setup_environment_items(project_config)

    compiler_symlinks_dir = setup_compiler_symlinks(project_config)

    # Create and concretize initial environment
    env = create_initial_environment(project_config, packages, package_requirements, from_items)

    if project_config.get("require_reuse"):
        verify_required_reuse(env, packages, project_config["ignored"], project_config["env"])

    verify_no_missing_intermediate_deps(env, packages, project_config["ignored"])

    cmake_args = extract_cmake_args(env, packages)

    tty.info(cyan("Creating local development environment"))

    developed_roots = ordered_roots(env, packages)
    install_prefixes = installation_prefixes(env, packages)
    promoted_dependencies, supplemental_roots, cetmodules4 = collect_first_order_dependencies(
        env, packages, project_config
    )

    env = finalize_environment(project_config, env, promoted_dependencies, supplemental_roots)
    make_cmake_files(
        project_config,
        cmake_args,
        developed_roots,
        cetmodules4,
        Path(env.view_path_default),
        install_prefixes,
    )
    handle_installation(project_config, env, packages, yes_to_all, compiler_symlinks_dir)
