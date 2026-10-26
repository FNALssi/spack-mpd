import types

import pytest

from spack.extensions.mpd import build


def test_build_targets_from_packages_accepts_repo_or_package_name(tmp_path):
    source_path = tmp_path / "srcs"
    source_path.mkdir()
    (source_path / "phlex").mkdir()
    (source_path / "phlex-examples").mkdir()

    project_config = {
        "source": str(source_path),
        "generator": {"value": "ninja"},
        "srcs": {"phlex": "phlex", "phlex_examples": "phlex-examples"},
    }

    targets = build.build_targets_from_packages(project_config, ["phlex_examples", "phlex"])

    assert targets == ["phlex-examples/all", "phlex/all"]


def test_build_includes_targets_before_generator_options(monkeypatch):
    captured = {}

    def fake_run(args):
        captured["args"] = args
        return types.SimpleNamespace(returncode=0)

    monkeypatch.setattr(build.subprocess, "run", fake_run)

    build.build(
        project_config={"build": "/tmp/build"},
        parallel="8",
        generator_options=["VERBOSE=1"],
        targets=["phlex/all", "phlex-examples/all"],
    )

    assert captured["args"] == [
        "cmake",
        "--build",
        "/tmp/build",
        "--target",
        "phlex/all",
        "phlex-examples/all",
        "--",
        "-j8",
        "VERBOSE=1",
    ]


@pytest.mark.parametrize("has_cache", [False, True])
@pytest.mark.parametrize("defines", [None, ["CELERITAS_BUILD_TESTS:BOOL=ON"]])
@pytest.mark.parametrize("configure_only", [False, True])
def test_process_configures_when_requested(
    monkeypatch, tmp_path, has_cache, defines, configure_only
):
    cfg = {"build": str(tmp_path), "local": "/local"}
    if has_cache:
        (tmp_path / "CMakeCache.txt").touch()
    calls = []
    monkeypatch.setattr(build, "preconditions", lambda *args: None)
    monkeypatch.setattr(build, "require_safe_project_mutation", lambda: None)
    monkeypatch.setattr(build, "selected_project_config", lambda: cfg)
    monkeypatch.setattr(build, "activate_development_environment", lambda _: None)
    monkeypatch.setattr(build, "configure", lambda config, values: calls.append((config, values)))
    monkeypatch.setattr(build, "build_targets_from_packages", lambda *args: [])
    builds = []
    monkeypatch.setattr(
        build,
        "build",
        lambda *args: builds.append(args) or types.SimpleNamespace(returncode=0),
    )
    build.process(
        types.SimpleNamespace(
            clean=False,
            cmake_defines=defines,
            configure_only=configure_only,
            packages=None,
            parallel=None,
            generator_options=[],
        )
    )
    assert calls == ([(cfg, defines)] if defines or configure_only or not has_cache else [])
    assert len(builds) == (0 if configure_only else 1)
