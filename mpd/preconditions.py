from enum import Flag, auto

import spack.environment as ev
import spack.environment.shell as ev_shell
from spack.util.environment import EnvironmentModifications

from . import config, init
from .spack_compat import active_environment, tty
from .util import bold, cyan, gray, green


class State(Flag):
    INITIALIZED = auto()
    SELECTED_PROJECT = auto()
    PACKAGES_TO_DEVELOP = auto()
    ACTIVE_ENVIRONMENT = auto()


def test_bit(conditions, state):
    if state in conditions:
        return True
    if ~state in conditions:
        return False
    return None


def sign(flag):
    return "" if flag else bold(" not")


def check_initialized(conditions):
    should_be_initialized = test_bit(conditions, State.INITIALIZED)
    if should_be_initialized is None:
        return None
    if init.initialized() == should_be_initialized:
        return None
    if should_be_initialized is True:
        return f"MPD not initialized--invoke {bold('spack mpd init')}"
    return "MPD must not be initialized"


def check_selected(conditions):
    should_be_selected = test_bit(conditions, State.SELECTED_PROJECT)
    if should_be_selected is None:
        return None

    selected_project = config.selected_project()
    project_is_selected = selected_project is not None
    if project_is_selected and not should_be_selected:
        return (
            f"An MPD project must {bold('not')} be selected "
            f"({cyan(selected_project)} currently selected)"
        )
    if not project_is_selected and should_be_selected:
        return "An MPD project must be selected"
    return None


def check_packages(conditions):
    should_be_packages = test_bit(conditions, State.PACKAGES_TO_DEVELOP)
    if should_be_packages is None:
        return None

    selected_project = config.selected_project(missing_ok=True)
    selected_config = config.project_config(selected_project)
    if not selected_config:
        return None  # This will be handled by a different check

    packages = selected_config["packages"]
    if packages and not should_be_packages:
        return f"There {bold('cannot')} be any repositories in {selected_config['source']}"
    if not packages and should_be_packages:
        return f"Repositories to develop must exist in {cyan(selected_config['source'])}"
    return None


def check_active(conditions):
    should_be_active = test_bit(conditions, State.ACTIVE_ENVIRONMENT)
    if should_be_active is None:
        return None

    active_env = active_environment()
    active_env_name = active_env.name if active_env else ""
    selected_project = config.selected_project(missing_ok=True)
    selected_project_config = None
    if selected_project:
        selected_project_config = config.project_config(selected_project, missing_ok=True)

    if not selected_project_config:
        if should_be_active:
            return f"Cannot find configuration for selected project ({selected_project})."
        return None

    project_env_name = selected_project_config["local"]

    if not active_env_name:
        if should_be_active:
            if selected_project:
                return f"The Spack environment {cyan(project_env_name)} must be active"
            return "A Spack environment must be active"
        return None

    # In this case, an active environment is allowed so long as it's different
    # from the development environment of the selected project.
    if not should_be_active and active_env_name == project_env_name:
        return (
            f"The Spack environment {cyan(active_environment().name)} must {bold('not')} be active"
        )

    # In this case, the active environment must be the same as the development
    # environment of the project.
    if should_be_active and active_env_name != project_env_name:
        return f"The Spack environment {cyan(project_env_name)} must be active."

    return None


def require_safe_project_mutation(project_names=None):
    if project_names is None:
        selected = config.selected_project(missing_ok=True)
        project_names = [selected] if selected else []
    elif isinstance(project_names, str):
        project_names = [project_names]

    affected = set(project_names)
    if not affected:
        return
    cfg = config.mpd_config()
    conflicts = config.layout_conflicts((cfg or {}).get("projects", {}))
    relevant = [
        conflict
        for conflict in conflicts
        if affected.intersection((conflict.first_project, conflict.second_project))
    ]
    if relevant:
        print()
        tty.die(
            "Cannot mutate an MPD project with an unsafe path layout.\n"
            + config.format_conflicts(relevant)
            + "\n"
        )


def preconditions(*conditions):
    errors = []
    initialization_precondition = check_initialized(conditions)
    if initialization_precondition:
        errors.append(initialization_precondition)

    selected_precondition = check_selected(conditions)
    if selected_precondition:
        errors.append(selected_precondition)
    else:
        packages_precondition = check_packages(conditions)
        if packages_precondition:
            errors.append(packages_precondition)

    active_precondition = check_active(conditions)
    if active_precondition:
        errors.append(active_precondition)

    if errors:
        msg = "To execute the above command, the following preconditions must be met:"
        for e in errors:
            msg += f"\n - {e}"
        print()
        tty.die(msg + "\n")


def activate_development_environment(env_dir):
    development_env = ev.Environment(env_dir)
    active = active_environment()
    print()
    if active and active.name == development_env.name:
        tty.msg(green("Using active development environment ") + gray(f"({development_env.name})"))
        return

    tty.msg(green("Activating development environment ") + gray(f"({development_env.name})"))
    env_mods = EnvironmentModifications()
    env_mods.set("SPACK_ENV", development_env.path)
    if development_env.has_view("default"):
        env_mods.set("CMAKE_PREFIX_PATH", development_env.default_view.root)
    env_mods.apply_modifications()
    tty.debug(f"environment modifications: {env_mods.shell_modifications(explicit=True)}")
    env_mods.extend(ev_shell.activate(development_env))
    tty.debug(f"environment modifications: {env_mods.shell_modifications(explicit=True)}")
    env_mods.apply_modifications()

    tty.msg(green("Environment modifications applied."))
