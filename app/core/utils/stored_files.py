"""Removing an uploaded file from disk."""

from pathlib import Path

from app.observability import get_logger

logger = get_logger(__name__)


def remove_stored_file(root: Path, path: Path) -> bool:
    """Whether ``path``, a file kept under ``root``, is gone: removed now, or already missing.

    False means it may still be there. That includes a folder this process may not look into, which can't tell us
    the file is missing. A path that leads outside ``root`` is not a stored file, and is left alone.
    """
    try:
        path.resolve().relative_to(root.resolve())
    except ValueError:
        logger.warning("Stored file not removed: %s is outside %s", path, root)
        return True
    except (OSError, RuntimeError) as exc:
        logger.warning("Stored file not removed: %s", exc)
        return False
    try:
        path.unlink()
    except (FileNotFoundError, NotADirectoryError):
        return True
    except OSError as exc:
        logger.warning("Stored file not removed: %s", exc)
        return False
    logger.info("Stored file removed: %s", path)
    return True
