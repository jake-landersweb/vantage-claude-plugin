import ast
from pathlib import Path
import pkgutil
import sys
import sysconfig
import unittest

ROOT = Path(__file__).resolve().parents[1]
SCRIPTS = ROOT / "plugins" / "vantage" / "scripts"

def stdlib_modules():
    if hasattr(sys, "stdlib_module_names"):
        return set(sys.stdlib_module_names)
    paths = sysconfig.get_paths()
    stdlib_dirs = []
    candidates = [
        Path(paths["stdlib"]).resolve(),
        Path(paths["platstdlib"]).resolve(),
        Path(paths["platstdlib"]).resolve() / "lib-dynload",
        Path(paths["stdlib"]).resolve() / "lib-dynload",
        Path(sys.base_prefix).resolve() / "DLLs",
    ]
    for directory in candidates:
        if directory.is_dir() and directory not in stdlib_dirs:
            stdlib_dirs.append(directory)
    names = set(sys.builtin_module_names)
    for module in pkgutil.iter_modules([str(directory) for directory in stdlib_dirs]):
        if module.name != "site-packages":
            names.add(module.name)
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
