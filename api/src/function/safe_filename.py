import os


def safe_component(name):
    """Return a single safe path component or raise ValueError. Preserves Unicode; blocks traversal."""
    if not isinstance(name, str):
        raise ValueError('unsafe filename')
    name = name.replace('\x00', '').strip()
    # reject separators, parent refs and empties
    if name in ('', '.', '..') or '/' in name or '\\' in name or os.path.basename(name) != name:
        raise ValueError('unsafe filename')
    return name


def is_safe_component(name):
    try:
        safe_component(name)
    except ValueError:
        return False
    return True


def within(base, path):
    """True if path resolves to somewhere inside base."""
    return os.path.realpath(path).startswith(os.path.realpath(base) + os.sep)
