import subprocess
from datetime import datetime
from pathlib import Path

import spack.environment as ev

from .config import selected_project_config, update
from .preconditions import (
    State,
    activate_development_environment,
    preconditions,
    require_safe_project_mutation,
)
from .spack_compat import tty
from .util import bold, cyan, gray

SUBCOMMAND = "install"
ALIASES = ["i"]


def setup_subparser(subparsers):
    subparsers.add_parser(
        SUBCOMMAND,
        description="install (and build if necessary) repositories",
        aliases=ALIASES,
        help="install built repositories",
    )


def process(args):
    preconditions(State.INITIALIZED, State.SELECTED_PROJECT, State.PACKAGES_TO_DEVELOP)
    require_safe_project_mutation()

    project_config = selected_project_config()
    name = project_config["name"]
    env = ev.read(name)
    developed_specs = [s for s in env.all_specs() if s.name in project_config["packages"]]
    cache_path = Path(project_config["build"]) / "CMakeCache.txt"
    cache = {}
    if cache_path.exists():
        for line in cache_path.read_text().splitlines():
            if "=" in line and not line.startswith(("#", "//")):
                key, value = line.split("=", 1)
                cache[key.split(":", 1)[0]] = value
    for spec in developed_specs:
        source_name = project_config["srcs"].get(spec.name, spec.name)
        if (
            cache.get(f"{source_name}_HASH") != spec.dag_hash()
            or cache.get(f"{source_name}_INSTALL_PREFIX") != str(spec.prefix)
        ):
            tty.die(
                "The build configuration does not match the current MPD environment. "
                "Run 'spack mpd build --configure-only' and 'spack mpd build' before installing."
            )
    activate_development_environment(project_config["local"])

    all_arguments = ["cmake", "--install", project_config["build"]]
    all_arguments_str = " ".join(all_arguments)

    print()
    tty.msg("Installing developed packages with command:\n\n" + cyan(all_arguments_str) + "\n")

    stdout = None if args.verbose else subprocess.DEVNULL
    result = subprocess.run(all_arguments, stdout=stdout)
    if result.returncode != 0:
        tty.die("CMake installation failed. The environment has not been installed.")

    missing = [spec.name for spec in developed_specs if not spec.installed]
    if missing:
        tty.die(
            "CMake did not register the developed packages: "
            + ", ".join(missing)
            + ". Refusing to rebuild them with Spack."
        )

    tty.msg(gray("Installing environment"))
    # Now install the environment
    with env, env.write_transaction():
        env.install_all()
        env.write()

    update(project_config, installed_at=datetime.now().replace(microsecond=0).isoformat(" "))
    print()
    tty.msg(f"The {bold(name)} environment has been installed.\n")
