import os
import subprocess
from datetime import datetime
from pathlib import Path
import json

import spack.environment as ev

from .config import selected_project_config, update
from .preconditions import State, activate_development_environment, preconditions
from .spack_compat import tty
from .util import bold, cyan, gray

SUBCOMMAND = "install"
ALIASES = ["i"]

# Written by Spack's create_install_directory; its presence means the full
# install has prepared the package's install directory
SPACK_SPEC_FILE = Path(".spack") / "spec.json"
CMAKE_INSTALLING_LINE = "-- Installing: "


def setup_subparser(subparsers):
    install = subparsers.add_parser(
        SUBCOMMAND,
        description="install (and build if necessary) repositories",
        aliases=ALIASES,
        help="install built repositories",
    )
    install.add_argument(
        "--incremental",
        action="store_true",
        help="install built packages without rerunning Spack installation steps "
        "(a full install is done instead if a package has not had one yet)",
    )


def packages_needing_full_install(packages, preset_obj):
    """Packages whose Spack install directory has not been prepared by a full install."""
    unprepared_packages = []
    for pkg in packages:
        install_prefix = preset_obj[pkg + "_INSTALL_PREFIX"]
        if preset_obj[pkg + "_HASH"] is None or install_prefix is None:
            continue
        if not (Path(install_prefix) / SPACK_SPEC_FILE).exists():
            unprepared_packages.append(pkg)
    return unprepared_packages


def newly_installed_files(cmake_output, install_prefix):
    """Files that CMake reported as installed (new or changed), relative to the install prefix."""
    relative_paths = []
    for line in cmake_output.splitlines():
        if not line.startswith(CMAKE_INSTALLING_LINE):
            continue
        installed_path = line[len(CMAKE_INSTALLING_LINE):].strip()
        if os.path.isdir(installed_path) and not os.path.islink(installed_path):
            continue
        relative_path = os.path.relpath(installed_path, install_prefix)
        if relative_path.startswith("..") or relative_path.startswith(".spack"):
            continue
        relative_paths.append(relative_path)
    return relative_paths


def link_new_files_into_view(project_name, installed_files):
    """Add view links for installed files that the environment view does not have yet.

    An incremental install does not regenerate the view, so a file installed for
    the first time (e.g. a new library) would otherwise not be reachable through it.
    """
    env = ev.read(project_name)
    if not env.has_view(ev.default_view_name):
        return
    view = env.default_view
    if view.projections:
        tty.warn(
            "The environment view uses projections; new files were not linked into it. "
            "Run a full 'spack mpd install' to make them available."
        )
        return

    for install_prefix, relative_path in installed_files:
        view_link = os.path.join(view.root, relative_path)
        if os.path.lexists(view_link):
            continue
        os.makedirs(os.path.dirname(view_link), exist_ok=True)
        os.symlink(os.path.join(install_prefix, relative_path), view_link)
        tty.msg(f"Linked new file into the environment view: {relative_path}")


def process(args):
    preconditions(State.INITIALIZED, State.SELECTED_PROJECT, State.PACKAGES_TO_DEVELOP)

    project_config = selected_project_config()
    activate_development_environment(project_config["local"])
    project_name = project_config["name"]
    file_dir = Path(__file__).resolve().parent
    stdout = None if args.verbose else subprocess.DEVNULL

    packages = [p for p in project_config["packages"]]

    presets = {}
    source_path = Path(project_config["source"])
    with open((source_path / "CMakePresets.json").absolute(), "r") as f:
        presets = json.load(f)
    preset_obj = presets["configurePresets"][0]["cacheVariables"]

    # sanity check: make sure all packages have been built
    for pkg in packages:
        if not Path(project_config["build"] + "/" + pkg + "/cmake_install.cmake").exists():
            tty.error(f"Package {pkg} has not been built yet. Please run 'spack mpd build' first.")
            return

    incremental = args.incremental
    if incremental:
        unprepared_packages = packages_needing_full_install(packages, preset_obj)
        if unprepared_packages:
            tty.warn(
                "Doing a full installation instead of an incremental one: no full install "
                "has been done yet for " + ", ".join(unprepared_packages) + "."
            )
            incremental = False

    if incremental:
        tty.warn(
            "Incremental installation skips Spack installation and view updates. "
            "Run a full 'spack mpd install' if this is the first install, packages or "
            "their Spack specifications have changed, or install directories or the "
            "environment view are missing or need to be rebuilt."
        )

    # Make sure install directories are created so add-to-database doesn't complain
    if not incremental:
        for pkg in packages:
            if preset_obj[pkg + "_HASH"] is not None:
                all_arguments = ["spack", "python", "ensure-install-directory.py", project_name, preset_obj[pkg + "_HASH"]]
                subprocess.run(all_arguments, stdout=stdout, cwd = file_dir)

    installed_files = []
    for pkg in packages:
        install_prefix = preset_obj[pkg + "_INSTALL_PREFIX"]
        all_arguments = ["cmake", "--install", project_config["build"] + "/" + pkg]
        if install_prefix is not None:
            all_arguments.append("--prefix")
            all_arguments.append(install_prefix)
        all_arguments_str = " ".join(all_arguments)

        print()
        tty.msg(f"Installing {pkg} with command:\n\n" + cyan(all_arguments_str) + "\n")

        if incremental and install_prefix is not None:
            # the output is needed to find files installed for the first time
            result = subprocess.run(all_arguments, stdout=subprocess.PIPE, text=True)
            cmake_output = result.stdout or ""
            if args.verbose:
                print(cmake_output, end="")
            installed_files.extend(
                (install_prefix, relative_path)
                for relative_path in newly_installed_files(cmake_output, install_prefix)
            )
        else:
            result = subprocess.run(all_arguments, stdout=stdout)
        if result.returncode != 0:
            tty.die(f"CMake installation of {pkg} failed with exit code {result.returncode}.")

        if not incremental and preset_obj[pkg + "_HASH"] is not None:
            all_arguments = ["spack", "python", "add-to-database.py", project_name, preset_obj[pkg + "_HASH"]]
            subprocess.run(all_arguments, stdout=stdout, cwd = file_dir)

    if not incremental:
        tty.msg(gray("Installing environment"))
        # Now install the environment
        env = ev.read(project_name)
        with env, env.write_transaction():
            env.install_all()
            env.write()
    elif installed_files:
        link_new_files_into_view(project_name, installed_files)

    update(project_config, installed_at=datetime.now().replace(microsecond=0).isoformat(" "))
    print()
    tty.msg(f"The {bold(project_name)} environment has been installed.\n")
