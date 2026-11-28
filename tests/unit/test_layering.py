"""Layering rules (ADR 0001), checked on the source with `ast`.

- providers/ imports no other gateway layer (api, generate, ledger, auth, db, config, main).
- api/ never imports providers: it reaches them only through generate.py.
- ledger (package or module, once it exists in 1.5) never imports providers.

Covered import forms: `import x`, `from x import y` and relative imports (`from . import y`,
`from ..x import y`). NOT covered: dynamic imports (`importlib.import_module`, `__import__`).
"""

from __future__ import annotations

import ast
from pathlib import Path

import pytest

from tests.conftest import REPO_ROOT

PKG = "llm_gateway"
SRC = REPO_ROOT / "src" / PKG

PROVIDER_FORBIDDEN = [f"{PKG}.{m}" for m in ("api", "generate", "ledger", "auth", "db", "config", "main")]
API_FORBIDDEN = [f"{PKG}.providers"]
LEDGER_FORBIDDEN = [f"{PKG}.providers"]
CONFIG_FORBIDDEN = [f"{PKG}.providers"]


def module_name(path: Path, root: Path = SRC) -> tuple[str, bool]:
    """(dotted module name, is_package) of a file under `root` (the package directory)."""
    parts = [PKG, *path.relative_to(root).with_suffix("").parts]
    is_package = parts[-1] == "__init__"
    return ".".join(parts[:-1] if is_package else parts), is_package


def imported_modules(source: str, module: str, is_package: bool) -> set[str]:
    """Every absolute module name this source may import (including `from x import y` -> x.y)."""
    package = module if is_package else module.rpartition(".")[0]
    found: set[str] = set()
    for node in ast.walk(ast.parse(source)):
        if isinstance(node, ast.Import):
            found.update(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom):
            if node.level:
                base_parts = package.split(".")
                base_parts = base_parts[: len(base_parts) - (node.level - 1)]
                base = ".".join(base_parts + ([node.module] if node.module else []))
            else:
                base = node.module or ""
            found.add(base)
            found.update(f"{base}.{alias.name}" for alias in node.names)
    return found


def violations(source: str, module: str, is_package: bool, forbidden: list[str]) -> list[str]:
    return sorted(
        name
        for name in imported_modules(source, module, is_package)
        if any(name == f or name.startswith(f + ".") for f in forbidden)
    )


def files_under(*relative: str) -> list[Path]:
    """Python files for a package directory or a single module, e.g. 'providers' or 'ledger'."""
    out = []
    for rel in relative:
        if (SRC / rel).is_dir():
            out += sorted((SRC / rel).rglob("*.py"))
        if (SRC / f"{rel}.py").is_file():
            out.append(SRC / f"{rel}.py")
    return out


def check(files: list[Path], forbidden: list[str]) -> list[str]:
    bad = []
    for path in files:
        module, is_pkg = module_name(path)
        for name in violations(path.read_text(encoding="utf-8"), module, is_pkg, forbidden):
            bad.append(f"{path.relative_to(SRC)} imports {name}")
    return bad


# --------------------------------------------------------------------------- the real rules


def test_the_rules_are_not_vacuous():
    assert files_under("providers"), "no provider files found"
    assert files_under("api"), "no api files found"
    # No ledger yet (it lands in 1.5): the ledger rule passes trivially until then.


def test_providers_import_no_other_gateway_layer():
    assert check(files_under("providers"), PROVIDER_FORBIDDEN) == []


def test_the_api_layer_does_not_import_providers():
    assert check(files_under("api"), API_FORBIDDEN) == []


def test_the_ledger_does_not_import_providers():
    assert check(files_under("ledger"), LEDGER_FORBIDDEN) == []


def test_config_does_not_import_providers():
    assert files_under("config") == [SRC / "config.py"], "config.py not found"
    assert check(files_under("config"), CONFIG_FORBIDDEN) == []


# --------------------------------------------------------------------------- the checker bites


@pytest.mark.parametrize(
    "source",
    [
        "import llm_gateway.providers",
        "import llm_gateway.providers.mock as m",
        "from llm_gateway.providers import MockProvider",
        "from llm_gateway.providers.mock import MockProvider",
        "from llm_gateway import providers",
        "from .. import providers",  # from llm_gateway/api/x.py
        "from ..providers import MockProvider",
        "from ..providers.mock import MockProvider",
        "def f():\n    from llm_gateway.providers import MockProvider",  # nested import
    ],
)
def test_the_checker_catches_every_import_form_from_an_api_module(source):
    assert violations(source, f"{PKG}.api.x", False, API_FORBIDDEN)


@pytest.mark.parametrize(
    "source",
    [
        "from . import providers",  # from llm_gateway/ledger.py (a top-level module)
        "from .providers import MockProvider",
        "from llm_gateway.providers import MockProvider",
        "import llm_gateway.providers",
    ],
)
def test_the_checker_catches_ledger_module_imports(source):
    assert violations(source, f"{PKG}.ledger", False, LEDGER_FORBIDDEN)


@pytest.mark.parametrize(
    "source",
    [
        "from .. import providers",  # from llm_gateway/ledger/pool.py -> llm_gateway.providers
        "from ..providers.mock import MockProvider",
        "from llm_gateway.providers import Outcome",
    ],
)
def test_the_checker_catches_ledger_package_imports(source):
    assert violations(source, f"{PKG}.ledger.pool", False, LEDGER_FORBIDDEN)


@pytest.mark.parametrize(
    "source",
    [
        "from llm_gateway.providers.mock import MockBehavior",  # the import this rule removed
        "import llm_gateway.providers",
        "from llm_gateway import providers",
        "from .providers import MockBehavior",  # llm_gateway/config.py is a top-level module
        "from .providers.mock import MockBehavior",
        "from . import providers",
    ],
)
def test_the_checker_catches_config_importing_providers(source):
    assert violations(source, f"{PKG}.config", False, CONFIG_FORBIDDEN)


def test_the_checker_catches_a_relative_import_in_a_package_init():
    # llm_gateway/ledger/__init__.py: `from . import x` means llm_gateway.ledger.x (allowed),
    # `from .. import providers` means llm_gateway.providers (forbidden).
    assert not violations("from . import store", f"{PKG}.ledger", True, LEDGER_FORBIDDEN)
    assert violations("from .. import providers", f"{PKG}.ledger", True, LEDGER_FORBIDDEN)


def test_the_checker_catches_a_provider_importing_a_forbidden_layer():
    for source in ("import llm_gateway.ledger", "from ..ledger import x", "from .. import generate"):
        assert violations(source, f"{PKG}.providers.mock", False, PROVIDER_FORBIDDEN), source


def test_the_checker_allows_unrelated_and_sibling_imports():
    ok = "import hashlib\nfrom llm_gateway.providers.base import Outcome\nfrom .base import Outcome"
    assert not violations(ok, f"{PKG}.providers.mock", False, PROVIDER_FORBIDDEN)
    assert not violations("from llm_gateway.generate import GenerateCommand", f"{PKG}.api.v1", False, API_FORBIDDEN)
