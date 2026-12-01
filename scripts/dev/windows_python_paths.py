"""Windows path support for an installed product's private Python environment."""

from functools import wraps
from importlib import machinery, resources
from pathlib import Path
import sys


_original = resources.files
_loaders = (
    (machinery.ExtensionFileLoader, machinery.EXTENSION_SUFFIXES),
    (machinery.SourceFileLoader, machinery.SOURCE_SUFFIXES),
    (machinery.SourcelessFileLoader, machinery.BYTECODE_SUFFIXES),
)


class ProductFileFinder(machinery.FileFinder):
    def __init__(self, directory, extended, packages):
        super().__init__(directory, *_loaders)
        self._packages = packages
        self._extended = machinery.FileFinder(str(extended), *_loaders)

    def find_spec(self, fullname, target=None):
        normal = super().find_spec(fullname, target)
        if normal is not None and normal.loader is not None:
            # The installation verifier compares package origins with the
            # logical site-packages directory reported by the virtualenv.
            if normal.submodule_search_locations is not None or fullname.partition(".")[0] not in self._packages:
                return normal
        extended = self._extended.find_spec(fullname, target)
        # A normal lookup may see a package directory but miss its long
        # __init__.py and mistakenly describe it as a namespace package.
        # Plain modules in affected packages may open sibling resources via
        # their own __file__, so give them a usable filesystem path.
        if extended is not None and (normal is None or extended.loader is not None):
            # Late imports must leave the verified private payload intact.
            sys.dont_write_bytecode = True
            return extended
        return normal

    def invalidate_caches(self):
        super().invalidate_caches()
        self._extended.invalidate_caches()


def packages_needing_extended_paths(site, extended):
    packages = set()
    for path in extended.rglob("*"):
        relative = path.relative_to(extended)
        package = relative.parts[0]
        if package in packages or not package.isidentifier() or "__pycache__" in relative.parts:
            continue
        logical_path = site / relative
        if len(str(logical_path).encode("utf-16-le")) >= 520 and not logical_path.exists():
            packages.add(package)
    return sorted(packages)


def install(site, extended, packages):
    site, extended = Path(site), Path(extended)
    packages = frozenset(packages)

    def find_in_product(path):
        directory = Path(path)
        if directory.is_relative_to(site):
            private_path = extended / directory.relative_to(site)
            if private_path.is_dir():
                return ProductFileFinder(path, private_path, packages)
        raise ImportError(path=path)

    sys.path_hooks.insert(0, find_in_product)
    for path in list(sys.path_importer_cache):
        if Path(path).is_relative_to(site):
            del sys.path_importer_cache[path]

    # Python 3.12 caller inference skips frames named wrapper.
    @wraps(_original)
    def wrapper(*args, **kwargs):
        path = _original(*args, **kwargs)
        if isinstance(path, Path) and path.is_relative_to(site):
            return extended / path.relative_to(site)
        return path

    resources.files = wrapper
