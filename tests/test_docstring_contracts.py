"""Docstring contract tests: every definition documented, Google sections match the signature.

Copy into ``tests/`` and edit the CONFIG block. Legacy gaps go in ``EXEMPT``; the
stale-entry test fails once a gap is fixed, so the list only shrinks.
"""

from __future__ import annotations

import ast
import re
from dataclasses import dataclass
from pathlib import Path

import pytest

# --- CONFIG -------------------------------------------------------------------

REPO_ROOT = Path(__file__).resolve().parents[1]
SRC_ROOT = REPO_ROOT / "src"
REQUIRE_MODULE_DOCSTRINGS = True
REQUIRE_ARGS_SECTION = True  # functions with parameters must have an Args: section
EXEMPT: frozenset[str] = frozenset()
"""Known gaps as ``"<module>:<qualname>"`` (``"<module>:<module>"`` for module docstrings)."""

PREDICATE_PREFIXES = ("Return whether", "Check whether")
VALUE_RETURN_PREFIXES = (
    "Return ",
    "Build ",
    "Compute ",
    "Parse ",
    "Resolve ",
    "Infer ",
    "Map ",
    "Create ",
    "Convert ",
    "Read ",
    "Load ",
    "Normalize ",
    "Normalise ",
    "Merge ",
    "Count ",
    "Classify ",
    "Assign ",
    "Simulate ",
    "Evaluate ",
    "Find ",
    "Select ",
    "Make ",
)

# --- INVENTORY ----------------------------------------------------------------

_SECTION_RE = re.compile(r"^(\w[\w\s]*):\s*$")
_PLACEHOLDER_RE = re.compile(r"^\s*(Args|Returns|Raises):\s*\n\s*None\.?\s*$", re.MULTILINE)


@dataclass(frozen=True)
class Definition:
    """One documented unit: module, class, function or method."""

    path: Path
    module: str
    qualname: str
    kind: str
    lineno: int
    docstring: str
    return_annotation: str | None
    parameter_names: tuple[str, ...]

    @property
    def ident(self) -> str:
        """Return the stable id used in test ids and the exemption list."""
        return f"{self.module}:{self.qualname}"

    @property
    def location(self) -> str:
        """Return a clickable ``path:line`` for failure messages."""
        return f"{self.path.relative_to(REPO_ROOT)}:{self.lineno}"

    @property
    def summary(self) -> str:
        """Return the first docstring line."""
        return self.docstring.strip().splitlines()[0].strip() if self.docstring.strip() else ""


def _module_name(path: Path) -> str:
    """Return the dotted module name of ``path`` relative to the source root's parent."""
    parts = path.relative_to(SRC_ROOT.parent).with_suffix("").parts
    return ".".join(parts[:-1] if parts[-1] == "__init__" else parts)


def _function(
    path: Path, module: str, node: ast.FunctionDef | ast.AsyncFunctionDef, qualname: str, kind: str
) -> Definition:
    """Build a Definition for a function or method node."""
    args = [*node.args.posonlyargs, *node.args.args, *node.args.kwonlyargs]
    names = [a.arg for a in args if a.arg not in {"self", "cls"}]
    names += [a.arg for a in (node.args.vararg, node.args.kwarg) if a is not None]
    return Definition(
        path=path,
        module=module,
        qualname=qualname,
        kind=kind,
        lineno=node.lineno,
        docstring=ast.get_docstring(node) or "",
        return_annotation=ast.unparse(node.returns) if node.returns is not None else None,
        parameter_names=tuple(names),
    )


def _inventory() -> tuple[Definition, ...]:
    """Collect every module, top-level class, function and method under SRC_ROOT."""
    found: list[Definition] = []
    for path in sorted(SRC_ROOT.rglob("*.py")):
        tree = ast.parse(path.read_text(encoding="utf-8"))
        module = _module_name(path)
        is_empty_init = path.name == "__init__.py" and not tree.body
        if not is_empty_init:
            found.append(
                Definition(
                    path, module, module, "module", 1, ast.get_docstring(tree) or "", None, ()
                )
            )
        for node in tree.body:
            if isinstance(node, ast.ClassDef):
                found.append(
                    Definition(
                        path,
                        module,
                        node.name,
                        "class",
                        node.lineno,
                        ast.get_docstring(node) or "",
                        None,
                        (),
                    )
                )
                for member in node.body:
                    if isinstance(member, (ast.FunctionDef, ast.AsyncFunctionDef)):
                        found.append(
                            _function(path, module, member, f"{node.name}.{member.name}", "method")
                        )
            elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                found.append(_function(path, module, node, node.name, "function"))
    return tuple(found)


def _section(docstring: str, name: str) -> str:
    """Return the body of a Google-style section, or an empty string."""
    lines = docstring.splitlines()
    try:
        start = next(i for i, line in enumerate(lines) if line.strip() == f"{name}:")
    except StopIteration:
        return ""
    body: list[str] = []
    for line in lines[start + 1 :]:
        if _SECTION_RE.match(line.strip()):
            break
        body.append(line)
    return "\n".join(body).strip()


DEFINITIONS = _inventory()
CHECKED = tuple(d for d in DEFINITIONS if d.ident not in EXEMPT)
FUNCTIONS = tuple(d for d in CHECKED if d.kind in {"function", "method"})


def _ids(definition: Definition) -> str:
    """Return the pytest id for a definition."""
    return definition.ident


# --- TESTS --------------------------------------------------------------------


def test_inventory_finds_source() -> None:
    """Guard against a misconfigured SRC_ROOT silently checking nothing."""
    assert DEFINITIONS, f"No Python definitions found under {SRC_ROOT}"


def test_exemptions_are_not_stale() -> None:
    """Fail when an exempted definition is gone or now documented, so the list only shrinks."""
    undocumented = {d.ident for d in DEFINITIONS if not d.summary}
    stale = EXEMPT - undocumented
    assert not stale, f"Remove stale docstring exemptions: {sorted(stale)}"


@pytest.mark.parametrize("definition", CHECKED, ids=_ids)
def test_definition_has_docstring(definition: Definition) -> None:
    """Every module, class, function and method has a docstring summary."""
    if definition.kind == "module" and not REQUIRE_MODULE_DOCSTRINGS:
        pytest.skip("module docstrings not required")
    assert definition.summary, f"{definition.ident} has no docstring ({definition.location})"


@pytest.mark.parametrize("definition", FUNCTIONS, ids=_ids)
def test_predicate_summary_returns_bool(definition: Definition) -> None:
    """A 'Return whether' / 'Check whether' summary promises a bool return."""
    if not definition.summary.startswith(PREDICATE_PREFIXES):
        return
    annotation = (definition.return_annotation or "").replace(" ", "").lower()
    assert "bool" in annotation, (
        f"{definition.ident} reads like a predicate but returns "
        f"{definition.return_annotation!r} ({definition.location})"
    )


@pytest.mark.parametrize("definition", FUNCTIONS, ids=_ids)
def test_value_summary_has_return_annotation(definition: Definition) -> None:
    """A 'Return/Build/Compute ...' summary promises an annotated return value."""
    if not definition.summary.startswith(VALUE_RETURN_PREFIXES):
        return
    if definition.qualname.endswith(".__init__"):
        return
    assert definition.return_annotation is not None, (
        f"{definition.ident} summary {definition.summary!r} but no return annotation "
        f"({definition.location})"
    )


@pytest.mark.parametrize("definition", FUNCTIONS, ids=_ids)
def test_args_section_covers_parameters(definition: Definition) -> None:
    """The Args section documents every declared parameter."""
    if not definition.parameter_names:
        return
    args = _section(definition.docstring, "Args")
    if not args:
        assert not REQUIRE_ARGS_SECTION, (
            f"{definition.ident} takes {list(definition.parameter_names)} but has no Args "
            f"section ({definition.location})"
        )
        return
    missing = [
        name
        for name in definition.parameter_names
        if not re.search(rf"^\s*\*{{0,2}}{re.escape(name)}\s*[:(]", args, re.MULTILINE)
    ]
    assert not missing, f"{definition.ident} Args misses {missing} ({definition.location})"


@pytest.mark.parametrize("definition", FUNCTIONS, ids=_ids)
def test_returns_section_matches_annotation(definition: Definition) -> None:
    """A non-None return annotation needs a Returns (or Yields) section."""
    annotation = (definition.return_annotation or "").replace(" ", "")
    if definition.qualname.endswith(".__init__") or annotation in {"", "None"}:
        return
    has_section = _section(definition.docstring, "Returns") or _section(
        definition.docstring, "Yields"
    )
    assert has_section, (
        f"{definition.ident} returns {definition.return_annotation!r} but has no Returns "
        f"section ({definition.location})"
    )


@pytest.mark.parametrize("definition", FUNCTIONS, ids=_ids)
def test_no_placeholder_sections(definition: Definition) -> None:
    """Empty sections are omitted, never written as 'Args: None.'."""
    assert not _PLACEHOLDER_RE.search(definition.docstring), (
        f"{definition.ident} has a placeholder section; omit it ({definition.location})"
    )
