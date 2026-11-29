"""scripts/dev-env.sh --check-dockerignore: .dockerignore must hold EXACTLY the approved rules.

The check is a plain, ordered string comparison (no glob parsing), so these tests feed it
synthetic files and look at the exit status. Each case runs a COPY of the script inside tmp_path
with an absolute path to a synthetic file in tmp_path: the repository's real .env and .env.example
are never opened, created or modified (the real .dockerignore is only read, in one test).

APPROVED below is deliberately a second, independent copy of DOCKERIGNORE_RULES in the script.
If either copy or .dockerignore changes alone, at least one test here fails.
"""

from __future__ import annotations

import shutil
import subprocess

import pytest

from tests.conftest import REPO_ROOT

APPROVED = [
    "*",
    "!pyproject.toml",
    "!constraints.txt",
    "!src",
    "!alembic.ini",
    "!migrations",
    "!config",
    "**/__pycache__",
    "**/*.pyc",
    "**/*.egg-info",
    "**/.env*",
    "**/*.pem",
    "**/*.key",
]
assert len(APPROVED) == 13

REFUSED = "does not match the approved rules"


def _text(rules: list[str], eol: str = "\n", final_newline: bool = True) -> bytes:
    body = eol.join(rules)
    return (body + (eol if final_newline else "")).encode()


@pytest.fixture
def run(tmp_path):
    """run(*args) -> CompletedProcess of the script copy; afterwards no .env exists in tmp_path."""
    scripts = tmp_path / "scripts"
    scripts.mkdir()
    script = scripts / "dev-env.sh"
    shutil.copyfile(REPO_ROOT / "scripts" / "dev-env.sh", script)

    def _run(*args: str) -> subprocess.CompletedProcess[str]:
        proc = subprocess.run(
            ["bash", str(script), *args],
            cwd=tmp_path,
            capture_output=True,
            text=True,
            stdin=subprocess.DEVNULL,
            timeout=30,
        )
        assert not (tmp_path / ".env").exists()  # the check mode never creates one
        return proc

    return _run


@pytest.fixture
def ctx(tmp_path):
    """A directory for the synthetic .dockerignore (and a neighbouring Dockerfile.dockerignore)."""
    d = tmp_path / "ctx"
    d.mkdir()
    return d


def _check(run, ctx, content: bytes | None):
    target = ctx / ".dockerignore"
    if content is not None:
        target.write_bytes(content)
    return run("--check-dockerignore", str(target))


def _assert_accepted(proc) -> None:
    assert proc.returncode == 0, proc.stderr
    assert "matches the approved rules" in proc.stdout


def _assert_refused(proc) -> None:
    assert proc.returncode == 1
    assert proc.stdout == ""
    assert REFUSED in proc.stderr


# --------------------------------------------------------------------------- accepted


@pytest.mark.parametrize(
    "content",
    [
        _text(APPROVED),
        _text(
            ["# header", "", *APPROVED[:3], "   ", "# note", *APPROVED[3:], "#trailer"],
        ),
        _text(APPROVED, eol="\r\n"),
        _text([f"  {r} \t" for r in APPROVED]),
        _text(APPROVED, final_newline=False),
    ],
    ids=["exact", "comments_and_blank_lines", "crlf", "padded_whitespace", "no_final_newline"],
)
def test_valid_file_is_accepted(run, ctx, content):
    _assert_accepted(_check(run, ctx, content))


def test_the_real_dockerignore_is_accepted(run):
    """Validate the actual repository build-context policy."""
    _assert_accepted(run("--check-dockerignore", str(REPO_ROOT / ".dockerignore")))


# --------------------------------------------------------------------------- refused


@pytest.mark.parametrize(
    "content",
    [None, b"", b"\n  \n\t\n", b"# only\n# comments\n"],
    ids=["missing_file", "empty_file", "blank_lines_only", "comments_only"],
)
def test_file_without_rules_is_refused(run, ctx, content):
    _assert_refused(_check(run, ctx, content))


@pytest.mark.parametrize("index", range(len(APPROVED)), ids=[f"without_{r}" for r in APPROVED])
def test_a_missing_rule_is_refused(run, ctx, index):
    rules = APPROVED[:index] + APPROVED[index + 1 :]
    _assert_refused(_check(run, ctx, _text(rules)))


def _star_last() -> list[str]:
    return [*APPROVED[1:], APPROVED[0]]


def _env_exclude_before_config() -> list[str]:
    rules = list(APPROVED)
    env_rule = rules.pop(rules.index("**/.env*"))
    rules.insert(rules.index("!config"), env_rule)
    return rules


def _swap_adjacent_reincludes() -> list[str]:
    rules = list(APPROVED)
    rules[1], rules[2] = rules[2], rules[1]
    return rules


@pytest.mark.parametrize(
    "rules",
    [_star_last(), _env_exclude_before_config(), _swap_adjacent_reincludes()],
    ids=["star_last", "env_exclude_before_config", "adjacent_reincludes_swapped"],
)
def test_reordered_rules_are_refused(run, ctx, rules):
    assert sorted(rules) == sorted(APPROVED) and rules != APPROVED
    _assert_refused(_check(run, ctx, _text(rules)))


@pytest.mark.parametrize("rule", ["!src", "**/.env*"])
def test_a_duplicated_rule_is_refused(run, ctx, rule):
    rules = list(APPROVED)
    rules.insert(rules.index(rule) + 1, rule)
    _assert_refused(_check(run, ctx, _text(rules)))


UNAPPROVED = [
    # broad wildcard re-inclusions
    "!*",
    "!.*",
    "!**",
    # root-level env re-inclusions
    "!.env",
    "!.env*",
    "!.env.secret",
    "!/.env",
    "!./.env",
    # nested env re-inclusions
    "!config/.env",
    "!src/.env.local",
    "!**/.env",
    # unexpected directory re-inclusions
    "!tests",
    "!docs",
    "!.git",
]


@pytest.mark.parametrize("extra", UNAPPROVED, ids=UNAPPROVED)
def test_an_unapproved_extra_rule_is_refused(run, ctx, extra):
    """Appended last, where it would win under Docker's last-match-wins rule."""
    _assert_refused(_check(run, ctx, _text([*APPROVED, extra])))


OLD_DENYLIST = [
    ".env",
    ".env.*",
    "!.env.example",
    "*.pem",
    "*.key",
    ".git/",
    "docs/",
    "tests/",
]


@pytest.mark.parametrize(
    "content",
    [
        _text(OLD_DENYLIST),
        _text(["*  # everything", *APPROVED[1:]]),
        _text([*APPROVED[:3], "  # indented, so a rule to Docker", *APPROVED[3:]]),
    ],
    ids=["old_denylist", "trailing_comment_on_a_rule", "indented_comment_is_a_rule"],
)
def test_other_content_is_refused(run, ctx, content):
    _assert_refused(_check(run, ctx, content))


@pytest.mark.parametrize("kind", ["file", "dangling_symlink"])
def test_a_dockerfile_specific_ignore_file_is_refused(run, ctx, kind):
    """BuildKit would use it instead of .dockerignore, bypassing the allowlist."""
    sibling = ctx / "Dockerfile.dockerignore"
    if kind == "file":
        sibling.write_bytes(b"")
    else:
        sibling.symlink_to(ctx / "does-not-exist")
        assert sibling.is_symlink() and not sibling.exists()
    _assert_refused(_check(run, ctx, _text(APPROVED)))


@pytest.mark.parametrize(
    "args",
    [["--check-dockerignore"], ["--check-dockerignore", "a", "b"]],
    ids=["no_file", "two_files"],
)
def test_wrong_usage_exits_2(run, args):
    proc = run(*args)
    assert proc.returncode == 2
    assert "usage:" in proc.stderr
