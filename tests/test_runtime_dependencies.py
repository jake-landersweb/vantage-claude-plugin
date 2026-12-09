import ast
from pathlib import Path
import sys
import sysconfig
import unittest


ROOT = Path(__file__).resolve().parents[1]
SCRIPTS = ROOT / "plugins" / "vantage" / "scripts"


def stdlib_modules():
    if hasattr(sys, "stdlib_module_names"):
        return set(sys.stdlib_module_names)
    stdlib_dir = Path(sysconfig.get_paths()["stdlib"]).resolve()
    names = set(sys.builtin_module_names)
    for entry in stdlib_dir.iterdir():
        if entry.name == "site-packages":
            continue
        if entry.suffix == ".py":
            names.add(entry.stem)
        elif entry.is_dir() and (entry / "__init__.py").is_file():
            names.add(entry.name)
    return names


def imported_top_level_modules(path):
    tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    modules = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                modules.add(alias.name.split(".", 1)[0])
        elif isinstance(node, ast.ImportFrom) and node.level == 0 and node.module:
            modules.add(node.module.split(".", 1)[0])
    return modules


class RuntimeDependenciesTest(unittest.TestCase):
    def test_runtime_scripts_only_import_standard_library_and_local_modules(self):
        script_files = sorted(SCRIPTS.glob("*.py"))
        self.assertTrue(script_files)
        allowed = stdlib_modules() | {path.stem for path in script_files}
        for path in script_files:
            disallowed = imported_top_level_modules(path) - allowed
            self.assertEqual(disallowed, set(), f"{path.name} imports non-stdlib modules: {sorted(disallowed)}")


if __name__ == "__main__":
    unittest.main()
