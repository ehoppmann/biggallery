"""User preferences kept across runs: a small YAML mapping (``~/Library/Preferences/biggallery/config.yaml``)."""
import yaml

from biggallery.utils import write_atomic


class PrefsError(ValueError):
    """Raised when the preferences file cannot be read as a YAML mapping."""


def load(path):
    """Read the stored preferences.

    :param str path: preferences file
    :return: the preferences; empty if the file is missing or empty
    :rtype: dict
    :raises PrefsError: if the file cannot be read, is not valid YAML or is not a mapping
    """
    try:
        with open(path, encoding='utf-8') as fp:
            data = yaml.safe_load(fp)
    except FileNotFoundError:
        return {}
    except (OSError, UnicodeDecodeError, yaml.YAMLError) as exc:
        raise PrefsError(f'{path}: {exc}') from exc
    if data is None:
        return {}
    if not isinstance(data, dict):
        raise PrefsError(f'{path}: expected a mapping such as "cache_max: 20G"')
    return data


def save(path, updates):
    """Merge ``updates`` into the stored preferences, keeping every other setting in the file.

    :param str path: preferences file
    :param dict updates: settings to store
    :raises PrefsError: if the existing file cannot be read
    :raises OSError: if the file cannot be written
    """
    data = load(path)
    data.update(updates)
    write_atomic(path, yaml.safe_dump(data, default_flow_style=False).encode())
