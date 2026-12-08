# Copyright 2013-2023 Lawrence Livermore National Security, LLC and other
# Spack Project Developers. See the top-level COPYRIGHT file for details.
#
# SPDX-License-Identifier: (Apache-2.0 OR MIT)
import contextlib
import re
from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

import spack.cmd
import spack.environment as ev
import spack.store
import spack.util.spack_yaml as syaml
from spack.extensions.mpd import concretize, config, install, refresh
from spack.extensions.mpd.spack_compat import add_concrete_root, fs
from spack.main import SpackCommand, SpackCommandError
from spack.spec import Spec

pytest_plugins = ["spack.test.conftest"]


# The default value of the top-level directory changes depending on the working
# directory.  For that reason, we cannot simply declare mpd to be an instance of
# SpackCommand("mpd") that can be used everywhere.
def mpd(*args):
    return SpackCommand("mpd")(*args)


class _FakeSpec:
    def __init__(self, name, dag_hash, cshort_spec):
        self.name = name
        self._dag_hash = dag_hash
        self.cshort_spec = cshort_spec

    def dag_hash(self):
        return self._dag_hash


class _FakeEnvironment:
    def __init__(self, specs):
        self._specs = specs

    def all_specs(self):
        return self._specs


@contextlib.contextmanager
def new_project(name=None, top=None, srcs=None, cwd=None, extra_args=None):
    arguments = []
    if name:
        arguments += ["--name", name]
    if top:
        arguments += ["-T", str(top)]
    if srcs:
        arguments += ["-S", str(srcs)]
    if extra_args:
        arguments += extra_args

    cm = contextlib.nullcontext()
    if cwd:
        cm = fs.working_dir(cwd, create=True)

    with cm:
        old_project = config.selected_project()
        new_project_name = None
        try:
            yield mpd("new-project", *arguments)
            new_project_name = config.selected_project_config()["name"]
        finally:
            if new_project_name:
                mpd("rm-project", "--force", new_project_name)
            if old_project:
                mpd("select", "-p", old_project)


def test_new_project_all_defaults(with_mpd_init, tmp_path):
    # Specify nothing
    cwd_z = tmp_path / "z"
    mpd("ls")
    with new_project(cwd=cwd_z) as out:
        assert "Creating project: z" in out
        assert f"top     {cwd_z}" in out
        assert f"build   {cwd_z}/build" in out
        assert f"local   {cwd_z}/local" in out
        assert f"sources {cwd_z}/srcs" in out
        assert "z" == config.selected_project()


def test_new_project_all_default_paths(with_mpd_init, tmp_path):
    # Specify only --name
    cwd_a = tmp_path / "a"
    mpd("ls")
    with new_project(name="a", cwd=cwd_a) as out:
        assert f"top     {cwd_a}" in out
        assert f"build   {cwd_a}/build" in out
        assert f"local   {cwd_a}/local" in out
        assert f"sources {cwd_a}/srcs" in out
        assert "a" == config.selected_project()

        out = mpd("status")
        assert re.search(r"Selected project:\s+a", out, re.DOTALL)
        assert "Development status: not concretized" in out


def test_new_project_top_dot_uses_current_directory_name(with_mpd_init, tmp_path):
    project_dir = tmp_path / "dot-project"

    with new_project(top=".", cwd=project_dir) as out:
        assert "Creating project: dot-project" in out
        assert config.selected_project() == "dot-project"
        assert config.selected_project_config()["name"] == "dot-project"

        status = mpd("status")
        assert re.search(r"Selected project:\s+dot-project", status, re.DOTALL)


def test_new_project_top_dot_slash_uses_current_directory_name(with_mpd_init, tmp_path):
    project_dir = tmp_path / "slash-project"

    with new_project(top="./", cwd=project_dir):
        assert config.selected_project() == "slash-project"


def test_new_project_relative_top_uses_resolved_directory_name(with_mpd_init, tmp_path):
    working_dir = tmp_path / "working-dir"
    project_dir = tmp_path / "relative-project"

    with new_project(top="../relative-project", cwd=working_dir):
        assert config.selected_project() == "relative-project"
        assert config.selected_project_config()["top"] == str(project_dir)


def test_new_project_explicit_name_overrides_top_directory_name(with_mpd_init, tmp_path):
    project_dir = tmp_path / "directory-name"

    with new_project(name="explicit-name", top=".", cwd=project_dir):
        assert config.selected_project() == "explicit-name"


def test_new_project_root_top_requires_name(with_mpd_init):
    with pytest.raises(SpackCommandError):
        mpd("new-project", "--top", "/")


def test_new_project_only_top_path(with_mpd_init, tmp_path):
    # Specify --name and -T
    mpd("ls")
    top_level_b = tmp_path / "b"
    with new_project(name="b", top=top_level_b) as out:
        mpd("ls")
        assert f"top     {top_level_b}" in out
        assert f"build   {top_level_b}/build" in out
        assert f"local   {top_level_b}/local" in out
        assert f"sources {top_level_b}/srcs" in out


def test_new_project_only_srcs_path(with_mpd_init, tmp_path):
    # Specify --name and -S
    cwd_c = tmp_path / "c"
    srcs_c = tmp_path / "c_srcs"
    with new_project(name="c", srcs=srcs_c, cwd=cwd_c) as out:
        assert f"top     {cwd_c}" in out
        assert f"build   {cwd_c}/build" in out
        assert f"local   {cwd_c}/local" in out
        assert f"sources {srcs_c}" in out


def test_new_project_no_default_paths(with_mpd_init, tmp_path):
    # Specify --name, -T and -S
    top_level_d = tmp_path / "d"
    srcs_d = tmp_path / "d_srcs"
    with new_project(name="d", top=top_level_d, srcs=srcs_d) as out:
        assert f"top     {top_level_d}" in out
        assert f"build   {top_level_d}/build" in out
        assert f"local   {top_level_d}/local" in out
        assert f"sources {srcs_d}" in out


def test_new_project_rejects_collision_before_creating_directories(
    with_mpd_init, tmp_path, monkeypatch
):
    existing_top = tmp_path / "existing"
    config.update(
        {
            "name": "existing",
            "top": str(existing_top),
            "source": str(tmp_path / "shared"),
            "build": str(existing_top / "build"),
            "local": str(existing_top / "local"),
            "packages": {},
        }
    )
    candidate_top = existing_top / "nested"
    monkeypatch.setattr(config, "select_compiler", lambda _: pytest.fail("compiler selected"))

    command = SpackCommand("mpd")
    output = command(
        "new-project", "--name", "candidate", "--top", str(candidate_top), fail_on_error=False
    )

    assert command.returncode == 1
    assert "Unsafe MPD project path conflicts" in output
    assert not candidate_top.exists()
    assert config.selected_project() is None


def test_new_project_allows_external_shared_source(with_mpd_init, tmp_path):
    shared = tmp_path / "shared"
    first_top = tmp_path / "first"
    second_top = tmp_path / "second"
    with new_project(name="first", top=first_top, srcs=shared):
        with new_project(name="second", top=second_top, srcs=shared):
            assert config.shared_source_peers("first") == ("second",)


def test_new_project_rejects_sharing_source_inside_project_top(with_mpd_init, tmp_path):
    first_top = tmp_path / "first"
    shared = first_top / "srcs"
    with new_project(name="first", top=first_top):
        command = SpackCommand("mpd")
        output = command(
            "new-project",
            "--name",
            "second",
            "--top",
            str(tmp_path / "second"),
            "--srcs",
            str(shared),
            fail_on_error=False,
        )
        assert command.returncode == 1
        assert "Unsafe MPD project path conflicts" in output


def test_new_project_rejects_top_around_existing_shared_source(with_mpd_init, tmp_path):
    shared = tmp_path / "shared"
    first = {
        "name": "first",
        "top": str(tmp_path / "first"),
        "source": str(shared),
        "build": str(tmp_path / "first" / "build"),
        "local": str(tmp_path / "first" / "local"),
    }
    second = {
        "name": "second",
        "top": str(tmp_path / "second"),
        "source": str(shared),
        "build": str(tmp_path / "second" / "build"),
        "local": str(tmp_path / "second" / "local"),
    }
    config.update(first)
    config.update(second)

    command = SpackCommand("mpd")
    output = command(
        "new-project",
        "--name",
        "third",
        "--top",
        str(tmp_path),
        "--srcs",
        str(tmp_path / "third-source"),
        fail_on_error=False,
    )

    assert command.returncode == 1
    assert "Unsafe MPD project path conflicts" in output
    assert not (tmp_path / "build").exists()


def test_new_project_force_rejects_replacement_with_different_paths(with_mpd_init, tmp_path):
    top = tmp_path / "original"
    project = {
        "name": "existing",
        "top": str(top),
        "source": str(top / "srcs"),
        "build": str(top / "build"),
        "local": str(top / "local"),
    }
    config.update(project)
    replacement = tmp_path / "replacement"

    command = SpackCommand("mpd")
    output = command(
        "new-project",
        "--name",
        "existing",
        "--top",
        str(replacement),
        "--force",
        fail_on_error=False,
    )

    assert command.returncode == 1
    assert "Cannot replace MPD project existing using different directories" in output
    assert f"top: {top} -> {replacement}" in output
    assert "does not move its build files or Spack environment" in output
    assert "Run 'spack mpd rm-project --force existing'" in output
    assert not replacement.exists()


def test_mpd_refresh(with_mpd_init, tmp_path, monkeypatch):
    with new_project(name="e", cwd=tmp_path):
        # Update the cached configuration
        mpd("ls")

        cfg = config.selected_project_config()
        prompts = []

        def decline(question, default):
            prompts.append((question, default))
            return False

        monkeypatch.setattr(refresh.tty, "get_yes_or_no", decline)
        config_file = config.mpd_config_file()
        before = config_file.read_bytes()
        out = mpd("refresh")
        new_cfg = config.selected_project_config()
        assert "Project e configuration is unchanged" in out
        assert "Project e was not refreshed" in out
        assert prompts == [("Force reconcretization anyway?", False)]
        assert cfg == new_cfg
        assert config_file.read_bytes() == before
        assert new_cfg["cxxstd"]["value"] == "17"

        out = mpd("refresh", "cxxstd=20")
        assert "Refreshing project: e" in out
        assert len(prompts) == 1
        new_cfg = config.selected_project_config()
        assert new_cfg["cxxstd"]["value"] == "20"


@pytest.mark.parametrize("options", [(), ("--force",), ("--yes-to-all",)])
def test_refresh_unchanged_can_reconcretize(with_mpd_init, tmp_path, monkeypatch, options):
    with new_project(name="refresh-unchanged", cwd=tmp_path):
        prompts = []

        def accept(question, default):
            prompts.append((question, default))
            return True

        monkeypatch.setattr(refresh.tty, "get_yes_or_no", accept)
        refreshed = []
        monkeypatch.setattr(refresh, "refresh_project", lambda *args: refreshed.append(args))

        out = mpd("refresh", *options)

        if not options:
            assert "Project refresh-unchanged configuration is unchanged" in out
        assert prompts == ([("Force reconcretization anyway?", False)] if not options else [])
        assert len(refreshed) == 1
        assert refreshed[0][0] == "refresh-unchanged"
        assert refreshed[0][2] == ("--yes-to-all" in options)


def test_refresh_failure_suggests_force(tmp_path, monkeypatch, capsys):
    local = tmp_path / "local"

    def fail(*args):
        raise RuntimeError("concretization failed")

    monkeypatch.setattr(refresh, "print_config_info", lambda _: None)
    monkeypatch.setattr(refresh, "concretize_project", fail)

    with pytest.raises(RuntimeError, match="concretization failed"):
        refresh.refresh_project("project", {"packages": {"pkg": {}}, "local": str(local)}, False)

    warning = capsys.readouterr().err
    assert "Fix the underlying problem" in warning
    assert "spack mpd refresh --force" in warning
    assert local.exists()


def test_new_project_accepts_env_var_prepend(with_mpd_init, tmp_path):
    with new_project(
        name="test-env-arg",
        cwd=tmp_path,
        extra_args=["--env-var-prepend", "MY_ENVIRONMENT_VARIABLE=my_string"],
    ) as out:
        assert "Creating project: test-env-arg" in out
        project_cfg = config.selected_project_config()
        assert project_cfg["env_var_prepend"] == ["MY_ENVIRONMENT_VARIABLE=my_string"]


def test_new_project_require_reuse_requires_env(with_mpd_init, tmp_path):
    command = SpackCommand("mpd")
    out = command(
        "new-project",
        "--name",
        "require-reuse",
        "-T",
        str(tmp_path),
        "--require-reuse",
        fail_on_error=False,
    )

    assert command.returncode == 1
    assert "--require-reuse requires -E/--env" in out


def test_new_project_persists_require_reuse(with_mpd_init, tmp_path):
    with new_project(
        name="require-reuse",
        cwd=tmp_path,
        extra_args=["-E", "test-environment", "--require-reuse"],
    ):
        assert config.selected_project_config()["require_reuse"] is True


def test_verify_required_reuse_accepts_matching_specs(monkeypatch):
    # Test the post-concretization reuse check directly; no Spack concretization is performed here.
    shared_spec = _FakeSpec("dependency", "abc123", "dependency@1.0/abc123")
    monkeypatch.setattr(concretize.ev, "read", lambda _: _FakeEnvironment([shared_spec]))

    concretize.verify_required_reuse(
        _FakeEnvironment([shared_spec]), packages={}, ignored_packages=[], proto_env="source-env"
    )


def test_verify_required_reuse_reports_missing_specs(monkeypatch, capsys):
    # Test the post-concretization reuse check directly; no Spack concretization is performed here.
    missing_spec = _FakeSpec("dependency", "abc123", "dependency@1.0/abc123")
    monkeypatch.setattr(concretize.ev, "read", lambda _: _FakeEnvironment([]))

    with pytest.raises(SystemExit):
        concretize.verify_required_reuse(
            _FakeEnvironment([missing_spec]),
            packages={},
            ignored_packages=[],
            proto_env="source-env",
        )
    assert "dependency@1.0/abc123" in capsys.readouterr().err


@pytest.mark.parametrize(
    "from_items",
    [[{"type": "local"}, {"type": "external"}], [{"type": "environment", "path": "source-env"}]],
)
def test_create_initial_environment_does_not_reuse_roots(monkeypatch, tmp_path, from_items):
    captured = {}
    expected_env = object()

    def capture_yaml(_, contents, prefix):
        captured["contents"] = contents
        captured["prefix"] = prefix
        return tmp_path / "initial.yaml"

    monkeypatch.setattr(concretize, "make_yaml_file", capture_yaml)
    monkeypatch.setattr(concretize, "_run", lambda _: None)
    monkeypatch.setattr(concretize, "update", lambda *args, **kwargs: None)
    monkeypatch.setattr(concretize.ev, "exists", lambda _: False)
    monkeypatch.setattr(concretize.ev, "create", lambda *args, **kwargs: None)
    monkeypatch.setattr(concretize.ev, "read", lambda _: expected_env)

    result = concretize.create_initial_environment(
        {"name": "test", "local": str(tmp_path)}, {"developed": {}}, {}, from_items
    )

    assert result is expected_env
    assert captured["contents"]["spack"]["concretizer"]["reuse"] == {
        "roots": False,
        "from": from_items,
    }


def test_dependency_only_constraint_preserves_only_required_configuration(monkeypatch):
    selected = Spec(
        "dependency@=1.2+required+selected+defaulted patches:=abc "
        "platform=linux os=ubuntu22.04 target=x86_64 %cxx=gcc@=10 ^transitive@=3"
    )
    variant_defaults = {"required": False, "selected": False, "defaulted": True}
    package = SimpleNamespace(
        has_variant=lambda name: name in variant_defaults,
        get_variant=lambda name: SimpleNamespace(default=variant_defaults[name]),
    )
    monkeypatch.setattr(type(selected), "package", property(lambda _: package))
    recipe_dependency = SimpleNamespace(spec=Spec("dependency@1:+required"))

    constraint = concretize._dependency_only_constraint(selected, [recipe_dependency])

    assert str(constraint) == "dependency@=1.2+required+selected"
    assert selected.satisfies(constraint)
    assert constraint.architecture is None
    assert not constraint.dependencies(virtuals=("c", "cxx", "fortran"))
    assert "patches" not in constraint.variants
    assert "defaulted" not in constraint.variants
    assert not constraint.edges_to_dependencies()
    assert constraint.abstract_hash is None


@pytest.mark.parametrize("inactive_variant", ["+coroutine", "~coroutine"])
def test_dependency_only_constraint_skips_inactive_variants(monkeypatch, inactive_variant):
    selected = Spec(f"boost@=1.90.0 {inactive_variant} +shared")

    def get_variant(name):
        if name == "coroutine":
            raise ValueError(f"No variant '{name}' on spec: {selected}")
        return SimpleNamespace(default=False)

    package = SimpleNamespace(has_variant=lambda name: True, get_variant=get_variant)
    monkeypatch.setattr(type(selected), "package", property(lambda _: package))
    recipe_dependency = SimpleNamespace(spec=Spec("boost@1.90:"))

    constraint = concretize._dependency_only_constraint(selected, [recipe_dependency])

    assert str(constraint) == "boost@=1.90.0+shared"
    assert selected.satisfies(constraint)


def test_collect_first_order_dependencies_merges_origins(monkeypatch, default_mock_concretization):
    dependency = default_mock_concretization("libelf")
    dependency.external_path = None
    edge = SimpleNamespace(
        spec=dependency, virtuals=(), depflag=concretize.dt.LINK | concretize.dt.RUN
    )
    injected_edges = []
    for name in ("compiler-wrapper", "gcc-runtime"):
        spec = Spec(name)
        spec.external_path = None
        injected_edges.append(SimpleNamespace(spec=spec, virtuals=(), depflag=concretize.dt.BUILD))
    parents = [SimpleNamespace(name=name) for name in ("developed-a", "developed-b")]
    recipe_dependency = SimpleNamespace(
        spec=Spec("libelf"), depflag=concretize.dt.LINK | concretize.dt.RUN
    )

    class Environment:
        def concretized_specs(self):
            return [(parent.name, parent) for parent in parents]

    original_traverse_edges = concretize.traverse.traverse_edges

    def traverse_edges(roots, *args, **kwargs):
        if roots and any(roots[0] is parent for parent in parents):
            return [(1, injected) for injected in injected_edges] + [(1, edge)]
        return original_traverse_edges(roots, *args, **kwargs)

    monkeypatch.setattr(concretize.traverse, "traverse_edges", traverse_edges)
    monkeypatch.setattr(
        concretize, "_active_recipe_dependencies", lambda parent, selected: [recipe_dependency]
    )
    monkeypatch.setattr(
        concretize,
        "_dependency_only_constraint",
        lambda selected, dependencies: Spec("libelf"),
    )
    monkeypatch.setattr(spack.cmd, "parse_specs", lambda _: [Spec("gcc@=12")])

    promoted, supplemental, cetmodules4 = concretize.collect_first_order_dependencies(
        Environment(), {parent.name: {} for parent in parents}, {"compiler": {"value": "gcc@=12"}}
    )

    assert len(promoted) == 1
    assert promoted[0].constraint == Spec("libelf")
    assert promoted[0].selected_spec is dependency
    assert [origin.developed_package for origin in promoted[0].origins] == [
        "developed-a",
        "developed-b",
    ]
    assert all(
        origin.recipe_constraint.satisfies("libelf") for origin in promoted[0].origins
    )
    assert all(origin.deptypes == frozenset({"link", "run"}) for origin in promoted[0].origins)
    assert supplemental == {"cmake"}
    assert cetmodules4 is True


def test_verify_promoted_dependencies_accepts_satisfying_root(default_mock_concretization):
    root = default_mock_concretization("libelf")
    promoted = concretize.PromotedDependency(
        Spec("libelf"),
        root,
        (
            concretize.DependencyOrigin(
                "developed", Spec("libelf"), frozenset({"link", "run"})
            ),
        ),
    )

    class Environment:
        def concrete_roots(self):
            return [root]

    concretize.verify_promoted_dependencies(Environment(), (promoted,))


def test_verify_promoted_dependencies_reports_recipe_violation(capsys, default_mock_concretization):
    root = default_mock_concretization("libelf@0.8.13")
    promoted = concretize.PromotedDependency(
        Spec("libelf@0.8.13"),
        root,
        (concretize.DependencyOrigin("developed", Spec("libelf@1:"), frozenset({"link"})),),
    )

    class Environment:
        def concrete_roots(self):
            return [root]

    with pytest.raises(SystemExit):
        concretize.verify_promoted_dependencies(Environment(), (promoted,))

    error = capsys.readouterr().err
    assert "developed package: developed" in error
    assert "dependency types: link" in error
    assert "recipe constraint: libelf@1:" in error
    assert "result: libelf@0.8.13" in error


@pytest.mark.parametrize("apis", ["public", "private", "both"])
def test_add_concrete_root_supports_spack_registration_apis(apis):
    constraint = Spec("callpath@=1.0")
    selected = Mock(concrete=True)
    selected.satisfies.return_value = True
    calls = []
    environment = SimpleNamespace(add=lambda root: calls.append(("add", root)))
    public = Mock(side_effect=lambda *args: calls.append(("public", *args)))
    private = Mock(side_effect=lambda *args: calls.append(("private", *args)))
    if apis in ("public", "both"):
        environment.add_concrete_spec = public
    if apis in ("private", "both"):
        environment._add_concrete_spec = private

    add_concrete_root(environment, constraint, selected)

    expected_api = "private" if apis == "private" else "public"
    assert calls == [
        ("add", constraint),
        (expected_api, constraint, selected.copy.return_value),
    ]
    selected.satisfies.assert_called_once_with(constraint)
    selected.copy.assert_called_once_with()
    if apis == "both":
        private.assert_not_called()


@pytest.fixture
def dependency_projection(tmp_path, monkeypatch, default_mock_concretization):
    # ROOT-shaped regression: identical root configuration, compatible but distinct DAGs.
    developed = default_mock_concretization("mpileaks ^callpath@1.0 %c=gcc@9.4.0 ^dyninst@8.1.1")
    selected = developed["callpath"]
    alternative = default_mock_concretization("callpath@1.0 %c=gcc@10.2.1 ^dyninst@8.2")
    constraint = Spec("callpath@=1.0")
    promoted = concretize.PromotedDependency(
        constraint,
        selected,
        (concretize.DependencyOrigin("mpileaks", Spec("callpath"), frozenset({"link", "run"})),),
    )
    local = tmp_path / "local"
    local.mkdir()
    concretize.make_yaml_file(
        "spack",
        {
            "spack": {
                "specs": ["mpileaks"],
                "view": False,
                "concretizer": {"unify": True, "reuse": {"roots": False, "from": []}},
            }
        },
        prefix=str(local),
    )
    named = ev.create_in_dir(str(tmp_path / "named"))
    named.update_default_view(False)
    add_concrete_root(named, Spec("mpileaks"), developed)
    named.write()
    updates = []
    monkeypatch.setattr(concretize, "update", lambda *args, **kwargs: updates.append(kwargs))
    return SimpleNamespace(
        config={"local": str(local)},
        named=named,
        promoted=promoted,
        selected=selected,
        alternative=alternative,
        updates=updates,
    )


def test_verify_promoted_dependencies_reports_missing_root(dependency_projection, capsys):
    case = dependency_projection
    environment = SimpleNamespace(concrete_roots=lambda: [])
    with pytest.raises(SystemExit):
        concretize.verify_promoted_dependencies(environment, (case.promoted,))
    error = capsys.readouterr().err
    assert "dependency: callpath" in error
    assert f"expected hash: {case.selected.dag_hash()}" in error
    assert "actual hash: <missing>" in error


def test_collect_rejects_equal_constraints_with_different_selected_hashes(
    dependency_projection, monkeypatch, capsys
):
    case = dependency_projection
    parents = [SimpleNamespace(name=name) for name in ("developed-a", "developed-b")]
    selections = dict(zip((p.name for p in parents), (case.selected, case.alternative)))
    environment = SimpleNamespace(concretized_specs=lambda: [(p.name, p) for p in parents])
    recipe = SimpleNamespace(spec=Spec("callpath"), depflag=concretize.dt.LINK)
    original_traverse = concretize.traverse.traverse_edges

    def edges(roots, *args, **kwargs):
        if roots and any(roots[0] is parent for parent in parents):
            return [(1, SimpleNamespace(
                spec=selections[roots[0].name], virtuals=(), depflag=concretize.dt.LINK,
            ))]
        return original_traverse(roots, *args, **kwargs)

    monkeypatch.setattr(concretize.traverse, "traverse_edges", edges)
    monkeypatch.setattr(concretize, "_active_recipe_dependencies", lambda *args: [recipe])
    with pytest.raises(SystemExit):
        concretize.collect_first_order_dependencies(
            environment, {p.name: {} for p in parents}, {"compiler": {"value": "gcc@99"}}
        )
    error = capsys.readouterr().err
    assert "incompatible configurations for promoted dependency callpath" in error
    for spec, parent in zip((case.selected, case.alternative), parents):
        assert spec.dag_hash() in error
        assert parent.name in error


def test_finalize_projects_uninstalled_selected_dag_without_database_lookup(
    dependency_projection, monkeypatch
):
    case = dependency_projection
    assert not case.selected.installed
    assert case.selected.satisfies(case.promoted.constraint)
    assert case.alternative.satisfies(case.promoted.constraint)
    assert case.selected.variants == case.alternative.variants
    assert case.selected["gcc"].dag_hash() != case.alternative["gcc"].dag_hash()
    assert case.selected["dyninst"].version != case.alternative["dyninst"].version
    assert case.selected.dag_hash() != case.alternative.dag_hash()
    before = case.named._to_lockfile_dict()
    for method in ("query", "query_by_spec_hash", "get_by_hash"):
        if hasattr(spack.store.STORE.db, method):
            monkeypatch.setattr(
                spack.store.STORE.db, method,
                lambda *args, **kwargs: pytest.fail("database lookup during projection"),
            )
    monkeypatch.setattr(
        ev.Environment, "concretize",
        lambda *args, **kwargs: pytest.fail("independent dependency solve"),
    )
    result = concretize.finalize_environment(case.config, case.named, (case.promoted,), set())
    root = next(iter(result.concrete_roots()))
    assert root.dag_hash() == case.selected.dag_hash()
    assert root.dag_hash() != case.alternative.dag_hash()
    assert list(result.user_specs) == [case.promoted.constraint]
    assert case.named._to_lockfile_dict() == before
    assert case.updates == [{"status": "concretized"}]


def test_finalize_roundtrip_preserves_all_dependency_edges(dependency_projection):
    case = dependency_projection
    result = concretize.finalize_environment(case.config, case.named, (case.promoted,), set())
    reloaded = ev.Environment(case.config["local"])

    def edges(spec):
        return {
            (node.dag_hash(), edge.spec.dag_hash(), edge.depflag, tuple(edge.virtuals))
            for node in spec.traverse(deptype="all")
            for edge in node.edges_to_dependencies()
        }

    expected = edges(case.selected)
    assert any(flag == concretize.dt.BUILD for _, _, flag, _ in expected)
    assert any("mpi" in virtuals for _, _, _, virtuals in expected)
    assert any(node.external for node in case.selected.traverse())
    for environment in (result, reloaded):
        root = next(iter(environment.concrete_roots()))
        assert root.eq_dag(case.selected, deptypes=True)
        assert edges(root) == expected


def test_finalize_reuses_supplemental_from_named_dag(
    dependency_projection, default_mock_concretization, monkeypatch
):
    case = dependency_projection
    client = default_mock_concretization("vtk-m")
    cmake = client["cmake"]
    add_concrete_root(case.named, Spec("vtk-m"), client)
    assert "cmake" not in {s.name for s in case.named.concrete_roots()}
    monkeypatch.setattr(
        ev.Environment, "concretize",
        lambda *args, **kwargs: pytest.fail("supplemental already selected"),
    )
    result = concretize.finalize_environment(case.config, case.named, (case.promoted,), {"cmake"})
    assert {s.name: s.dag_hash() for s in result.concrete_roots()} == {
        "callpath": case.selected.dag_hash(), "cmake": cmake.dag_hash(),
    }


def test_finalize_omits_duplicate_supplemental_root(dependency_projection, monkeypatch):
    case = dependency_projection
    monkeypatch.setattr(
        ev.Environment, "concretize",
        lambda *args, **kwargs: pytest.fail("duplicate supplemental solve"),
    )
    result = concretize.finalize_environment(
        case.config, case.named, (case.promoted,), {"callpath"},
    )
    assert list(result.user_specs) == [case.promoted.constraint]
    assert len(list(result.concrete_roots())) == 1


def test_finalize_incremental_supplemental_preserves_promoted_dag(
    dependency_projection, monkeypatch
):
    case = dependency_projection
    calls = []
    original = ev.Environment.concretize

    def incremental(environment, *args, **kwargs):
        calls.append(kwargs)
        assert next(iter(environment.concrete_roots())).dag_hash() == case.selected.dag_hash()
        return original(environment, *args, **kwargs)

    monkeypatch.setattr(ev.Environment, "concretize", incremental)
    result = concretize.finalize_environment(case.config, case.named, (case.promoted,), {"cmake"})
    assert calls == [{"force": False}]
    assert {s.name for s in result.concrete_roots()} == {"callpath", "cmake"}
    concretize.verify_promoted_dependencies(result, (case.promoted,))


def test_finalize_rejects_conflicting_supplemental(dependency_projection, capsys):
    case = dependency_projection
    with pytest.raises(SystemExit):
        concretize.finalize_environment(case.config, case.named, (case.promoted,), {"callpath@2:"})
    assert "conflicts with preserved dependency" in capsys.readouterr().err
    assert not case.updates


def test_finalize_incremental_solver_failure_does_not_force(
    dependency_projection, monkeypatch, capsys
):
    case = dependency_projection
    calls = []

    def fail(environment, **kwargs):
        calls.append(kwargs)
        raise RuntimeError("try --force")

    monkeypatch.setattr(ev.Environment, "concretize", fail)
    with pytest.raises(SystemExit):
        concretize.finalize_environment(case.config, case.named, (case.promoted,), {"cmake"})
    error = capsys.readouterr().err
    assert calls == [{"force": False}]
    assert "Cannot resolve supplemental roots cmake" in error
    assert "MPD will not force reconcretization" in error
    assert "refresh the project" in error
    assert not case.updates


def test_finalize_rejects_incremental_promoted_hash_mutation(
    dependency_projection, monkeypatch, capsys
):
    case = dependency_projection

    def mutate(environment, **kwargs):
        assert kwargs == {"force": False}
        environment.remove(case.promoted.constraint, force=True)
        add_concrete_root(environment, case.promoted.constraint, case.alternative)

    monkeypatch.setattr(ev.Environment, "concretize", mutate)
    with pytest.raises(SystemExit):
        concretize.finalize_environment(case.config, case.named, (case.promoted,), {"cmake"})
    error = capsys.readouterr().err
    assert "dependency: callpath" in error
    assert "developed package: mpileaks" in error
    assert f"expected hash: {case.selected.dag_hash()}" in error
    assert f"actual hash: {case.alternative.dag_hash()}" in error
    assert not case.updates


def test_finalize_real_incremental_conflict_reports_preserved_dags(dependency_projection, capsys):
    case = dependency_projection
    with pytest.raises(SystemExit):
        concretize.finalize_environment(case.config, case.named, (case.promoted,), {"cmake@999:"})
    error = capsys.readouterr().err
    assert "Cannot resolve supplemental roots cmake@999:" in error
    assert "MPD will not force reconcretization" in error
    assert not case.updates


def test_finalize_rejects_hash_mutation_after_write_reload(
    dependency_projection, monkeypatch, capsys
):
    case = dependency_projection
    original = ev.Environment.write

    def write_wrong_root(environment, *args, **kwargs):
        environment.remove(case.promoted.constraint, force=True)
        add_concrete_root(environment, case.promoted.constraint, case.alternative)
        return original(environment, *args, **kwargs)

    monkeypatch.setattr(ev.Environment, "write", write_wrong_root)
    with pytest.raises(SystemExit):
        concretize.finalize_environment(case.config, case.named, (case.promoted,), set())
    error = capsys.readouterr().err
    assert f"expected hash: {case.selected.dag_hash()}" in error
    assert f"actual hash: {case.alternative.dag_hash()}" in error
    assert not case.updates


def test_refresh_reprojects_new_authoritative_named_selection(dependency_projection, monkeypatch):
    case = dependency_projection
    concretize.finalize_environment(case.config, case.named, (case.promoted,), set())
    cfg = dict(case.config, name="project", packages={"mpileaks": {}}, ignored=[])
    new_named = ev.create_in_dir(str(case.named.path) + "-refreshed")
    new_named.update_default_view(False)
    add_concrete_root(new_named, case.promoted.constraint, case.alternative)
    new_promoted = replace(case.promoted, selected_spec=case.alternative)
    solves = []
    projected = []
    monkeypatch.setattr(refresh, "print_config_info", lambda _: None)
    monkeypatch.setattr(concretize, "prepare_package_requirements", lambda _: (cfg["packages"], {}))
    monkeypatch.setattr(concretize, "verify_develop_versions", lambda _: None)
    monkeypatch.setattr(concretize, "setup_environment_items", lambda _: [])
    monkeypatch.setattr(concretize, "setup_compiler_symlinks", lambda _: None)

    def fresh_named(*args):
        solves.append(args)
        assert not ev.is_env_dir(case.config["local"])
        concretize.make_yaml_file(
            "spack",
            {
                "spack": {
                    "specs": ["mpileaks"],
                    "view": False,
                    "concretizer": {"reuse": {"roots": False, "from": []}},
                }
            },
            prefix=case.config["local"],
        )
        return new_named

    monkeypatch.setattr(concretize, "create_initial_environment", fresh_named)
    monkeypatch.setattr(concretize, "verify_no_missing_intermediate_deps", lambda *args: None)
    monkeypatch.setattr(concretize, "extract_cmake_args", lambda *args: {})
    monkeypatch.setattr(concretize, "ordered_roots", lambda *args: [])
    monkeypatch.setattr(concretize, "installation_prefixes", lambda *args: {})
    monkeypatch.setattr(
        concretize, "collect_first_order_dependencies",
        lambda env, *args: ((new_promoted,), set(), True),
    )
    monkeypatch.setattr(concretize, "make_cmake_files", lambda *args: None)
    monkeypatch.setattr(
        concretize, "handle_installation", lambda cfg, env, *args: projected.append(env)
    )
    refresh.refresh_project("project", cfg, True)
    assert len(solves) == 1
    assert len(projected) == 1
    root = next(iter(projected[0].concrete_roots()))
    assert root.dag_hash() == case.alternative.dag_hash()
    assert root.dag_hash() != case.selected.dag_hash()


def test_install_still_calls_named_environment_install_all(
    dependency_projection, tmp_path, monkeypatch
):
    case = dependency_projection
    calls = []
    developed = next(s for s in case.named.concrete_roots() if s.name == "mpileaks")
    (tmp_path / "CMakeCache.txt").write_text(
        f"mpileaks_HASH:STRING={developed.dag_hash()}\n"
        f"mpileaks_INSTALL_PREFIX:STRING={developed.prefix}\n"
    )
    monkeypatch.setattr(Spec, "installed", property(lambda _: True))
    monkeypatch.setattr(ev.Environment, "install_all", lambda _: calls.append("install_all"))
    monkeypatch.setattr(ev.Environment, "write", lambda _: calls.append("write"))
    monkeypatch.setattr(install, "preconditions", lambda *args: None)
    monkeypatch.setattr(install, "require_safe_project_mutation", lambda: None)
    monkeypatch.setattr(
        install, "selected_project_config", lambda: {
            "name": "project", "build": str(tmp_path), "local": case.config["local"],
            "packages": {"mpileaks": {}}, "srcs": {"mpileaks": "mpileaks"},
        },
    )
    monkeypatch.setattr(install.ev, "read", lambda name: case.named)
    monkeypatch.setattr(install, "activate_development_environment", lambda _: None)
    monkeypatch.setattr(
        install.subprocess, "run", lambda *args, **kwargs: SimpleNamespace(returncode=0)
    )
    monkeypatch.setattr(install, "update", lambda *args, **kwargs: calls.append("update"))
    install.process(SimpleNamespace(verbose=False))
    assert calls == ["install_all", "write", "update"]


def test_enable_dependency_root_reuse_preserves_sources(tmp_path):
    env_yaml = tmp_path / "spack.yaml"
    reuse_sources = [{"type": "local"}, {"type": "external"}]
    with open(env_yaml, "w") as f:
        syaml.dump(
            {
                "spack": {
                    "specs": ["developed"],
                    "concretizer": {
                        "unify": True,
                        "reuse": {"roots": False, "from": reuse_sources},
                    },
                }
            },
            stream=f,
            default_flow_style=False,
        )

    concretize.enable_dependency_root_reuse(tmp_path)

    with open(env_yaml, "r") as f:
        config = syaml.load(f)
    assert config["spack"]["concretizer"]["reuse"] == {"roots": True, "from": reuse_sources}


def test_add_compiler_env_vars_sets_selected_compilers_and_preserves_settings(tmp_path):
    env_yaml = tmp_path / "spack.yaml"
    compiler_symlinks_dir = tmp_path / "compilers"
    with open(env_yaml, "w") as f:
        syaml.dump(
            {
                "spack": {
                    "env_vars": {
                        "prepend_path": {"PYTHONPATH": "/existing/python"},
                        "set": {"CUSTOM_SETTING": "existing"},
                    }
                }
            },
            stream=f,
            default_flow_style=False,
        )

    concretize._add_compiler_env_vars(
        tmp_path, compiler_symlinks_dir, {"c": "/usr/bin/clang", "cxx": "/usr/bin/clang++"}
    )

    with open(env_yaml, "r") as f:
        config = syaml.load(f)
    env_vars = config["spack"]["env_vars"]
    assert env_vars["prepend_path"] == {
        "PYTHONPATH": "/existing/python",
        "PATH": str(compiler_symlinks_dir),
    }
    assert env_vars["set"] == {
        "CUSTOM_SETTING": "existing",
        "CC": str(compiler_symlinks_dir / "clang"),
        "CXX": str(compiler_symlinks_dir / "clang++"),
    }


def test_add_compiler_env_vars_only_sets_available_language(tmp_path):
    env_yaml = tmp_path / "spack.yaml"
    with open(env_yaml, "w") as f:
        syaml.dump({"spack": {}}, stream=f, default_flow_style=False)

    compiler_symlinks_dir = tmp_path / "compilers"
    concretize._add_compiler_env_vars(tmp_path, compiler_symlinks_dir, {"cxx": "/usr/bin/clang++"})

    with open(env_yaml, "r") as f:
        config = syaml.load(f)
    assert config["spack"]["env_vars"]["set"] == {"CXX": str(compiler_symlinks_dir / "clang++")}


def test_refresh_accepts_env_var_prepend(with_mpd_init, tmp_path):
    with new_project(name="refresh-env-arg", cwd=tmp_path):
        out = mpd("refresh", "--env-var-prepend", "MY_ENVIRONMENT_VARIABLE=my_string")
        assert "Refreshing project: refresh-env-arg" in out
        project_cfg = config.selected_project_config()
        assert project_cfg["env_var_prepend"] == ["MY_ENVIRONMENT_VARIABLE=my_string"]


def test_add_env_var_prepend_paths(tmp_path):
    local_dir = tmp_path / "local"
    local_dir.mkdir()
    env_yaml = local_dir / "spack.yaml"

    with open(env_yaml, "w") as f:
        syaml.dump(
            {"spack": {"env_vars": {"prepend_path": {"PATH": "/tmp/compilers"}}}},
            stream=f,
            default_flow_style=False,
        )

    build_dir = tmp_path / "build"
    project_config = {
        "local": str(local_dir),
        "build": str(build_dir),
        "srcs": {"pkg2": "pkg2", "pkg1": "pkg1"},
        "env_var_prepend": ["MY_ENVIRONMENT_VARIABLE=my_string"],
    }

    concretize._add_env_var_prepend_paths(project_config)

    with open(env_yaml, "r") as f:
        loaded = syaml.load(f)

    expected = ":".join(
        [str(build_dir / "pkg1" / "my_string"), str(build_dir / "pkg2" / "my_string")]
    )
    prepend_path = loaded["spack"]["env_vars"]["prepend_path"]
    assert prepend_path["PATH"] == "/tmp/compilers"
    assert prepend_path["MY_ENVIRONMENT_VARIABLE"] == expected


@pytest.mark.parametrize("failure_stage", ["activate", "install", "write"])
def test_handle_installation_reports_exception_and_deactivates(monkeypatch, capsys, failure_stage):
    calls = []

    def run_stage(stage):
        calls.append(stage)
        if stage == failure_stage:
            raise RuntimeError(f"test {stage} failure")

    environment = SimpleNamespace(
        install_all=lambda: run_stage("install"), write=lambda: run_stage("write")
    )
    monkeypatch.setattr(concretize, "absent_dependencies", lambda *args: [])
    monkeypatch.setattr(concretize.ev, "Environment", lambda path: environment)
    monkeypatch.setattr(concretize, "config_set", lambda *args, **kwargs: None)
    monkeypatch.setattr(
        concretize.ev_shell,
        "activate",
        lambda env: SimpleNamespace(apply_modifications=lambda: run_stage("activate")),
    )
    monkeypatch.setattr(
        concretize.ev_shell,
        "deactivate",
        lambda: SimpleNamespace(apply_modifications=lambda: run_stage("deactivate")),
    )

    with pytest.raises(SystemExit) as error:
        concretize.handle_installation(
            {"name": "test", "local": "/unused", "ignored": []}, environment, {}, True, None
        )

    assert error.value.code == 1
    assert calls[-1] == "deactivate"
    output = capsys.readouterr().err
    assert f"RuntimeError: test {failure_stage} failure" in output
    assert "Installation failed" in output


def test_parse_dependency_spec_preserves_dependency_constraints_spacing():
    pkg_name, constraints = config.parse_dependency_spec(
        "py-llvmlite ^llvm libcxx=none libunwind=none"
    )

    assert pkg_name == "py-llvmlite"
    assert constraints == ["^llvm libcxx=none libunwind=none"]


def test_parse_general_variants_preserves_propagated_variants():
    general, packages, virtuals = config.parse_general_variants(
        ["cxxstd==23", "++shared", "~~debug", "root", "@6.32", "+python"]
    )

    assert general == {
        "cxxstd": {"value": "23", "variant": "cxxstd==23"},
        "shared": {"value": True, "variant": "++shared"},
        "debug": {"value": False, "variant": "~~debug"},
    }
    assert packages == {
        "root": {
            "version": {"value": "6.32", "variant": "@6.32"},
            "python": {"value": True, "variant": "+python"},
        }
    }
    assert virtuals == {}


@pytest.mark.parametrize("variants", [["^mpich"], ["^[virtuals=mpi]", "mpich"]])
def test_parse_general_variants_rejects_dependency_syntax(capsys, variants):
    with pytest.raises(SystemExit):
        config.parse_general_variants(variants)
    error = capsys.readouterr().err
    assert "Using '^' in variants to specify dependencies is not supported." in error
    assert "Please use the --dependency flag instead" in error


def test_categorize_constraints_parses_dependency_name_with_space_separated_constraints():
    constraint_map = config.categorize_constraints(["^llvm libcxx=none libunwind=none"])

    assert "llvm" in constraint_map
    assert constraint_map["llvm"] == {
        "value": "llvm",
        "variant": "^llvm libcxx=none libunwind=none",
    }


def test_select_compiler_defaults_to_first_available(available_compilers):
    assert config.select_compiler(None) is available_compilers[0]


@pytest.mark.parametrize("desired, index", [("gcc", 1), ("gcc@12", 0), ("clang", 2)])
def test_select_compiler_matches_requested_spec(available_compilers, desired, index):
    chosen = config.select_compiler({"value": desired, "variant": "%" + desired})
    assert chosen is available_compilers[index]


def test_select_compiler_reports_unavailable_request(available_compilers, capsys):
    with pytest.raises(SystemExit):
        config.select_compiler({"value": "gcc@99", "variant": "%gcc@99"})
    error = capsys.readouterr().err
    assert "No compiler found that corresponds to '%gcc@99'" in error
    assert "Available compilers:" in error


def test_select_compiler_reports_no_compilers(available_compilers, capsys):
    available_compilers.clear()
    with pytest.raises(SystemExit):
        config.select_compiler(None)
    assert "No compilers are configured" in capsys.readouterr().err


def test_format_compiler_help_message_empty_compiler_list():
    msg = config._format_compiler_help_message([])

    assert msg == (
        "No compilers are configured in this Spack instance. "
        "Configure one manually or run `spack compiler find`."
    )


def test_format_compiler_help_message_lists_known_compilers_sorted_and_unique():
    class FakeCompiler:
        def __init__(self, spec):
            self.spec = spec

        def __str__(self):
            return self.spec

    msg = config._format_compiler_help_message(
        [FakeCompiler("gcc@12.2.0"), FakeCompiler("clang@16.0.0"), FakeCompiler("gcc@12.2.0")]
    )

    assert msg == "Available compilers:\n  clang@16.0.0\n  gcc@12.2.0"
