#!/usr/bin/env python3
"""Check that a module's third-party imports made it into the last PyInstaller build.

Modules are loaded from disk at runtime, so PyInstaller never sees their imports;
anything they need must be listed in gui.spec. Run after a build:

    python installer/check_bundle.py spotify
    python installer/check_bundle.py            # every module

MISSING means the frozen app will fail to import that library: add it to
hiddenimports in gui.spec and rebuild. Exits 1 if anything is missing.
"""
import ast
import os
import re
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
# Shipped next to the exe or inside the app, not pip packages.
APP_LOCAL = {"modules", "utils", "orpheus", "key_emu_prod", "runtime_prod", "olipheus_patches"}


def third_party_imports(mod_dir):
    # Any file or folder inside the module can be imported by its bare name.
    local = set(APP_LOCAL)
    for dirpath, dirnames, filenames in os.walk(mod_dir):
        local.update(n.split(".")[0] for n in dirnames + filenames)
    found = {}
    for dirpath, dirnames, filenames in os.walk(mod_dir):
        dirnames[:] = [d for d in dirnames if d not in ("__pycache__", ".git", ".github")]
        for f in filenames:
            if not f.endswith(".py"):
                continue
            path = os.path.join(dirpath, f)
            try:
                tree = ast.parse(open(path, encoding="utf-8").read())
            except (SyntaxError, UnicodeDecodeError):
                continue
            for node in ast.walk(tree):
                if isinstance(node, ast.Import):
                    names = [a.name for a in node.names]
                elif isinstance(node, ast.ImportFrom) and node.level == 0 and node.module:
                    names = [node.module]
                else:
                    continue
                for name in names:
                    top = name.split(".")[0]
                    if top not in local and top not in sys.stdlib_module_names:
                        found.setdefault(top, set()).add(os.path.relpath(path, mod_dir))
    return found


def bundled_modules():
    text = ""
    for f in ("PYZ-00.toc", "Analysis-00.toc"):
        path = os.path.join(ROOT, "build", "gui", f)
        if os.path.isfile(path):
            text += open(path, encoding="utf-8", errors="ignore").read()
    if not text:
        sys.exit("No build found in build/gui. Run installer/build_installer.py first.")
    return set(re.findall(r"\('([A-Za-z0-9_]+)[.'\"]", text))


def main():
    modules_dir = os.path.join(ROOT, "modules")
    names = sys.argv[1:] or sorted(
        d for d in os.listdir(modules_dir)
        if os.path.isfile(os.path.join(modules_dir, d, "interface.py"))
    )
    bundled = bundled_modules()
    missing_any = False
    for name in names:
        print(f"== {name}")
        for top, files in sorted(third_party_imports(os.path.join(modules_dir, name)).items()):
            ok = top in bundled
            missing_any |= not ok
            print(f"  {'OK     ' if ok else 'MISSING'} {top:22} {', '.join(sorted(files))[:80]}")
    return 1 if missing_any else 0


if __name__ == "__main__":
    sys.exit(main())
