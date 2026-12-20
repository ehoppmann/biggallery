"""The optional config file, ``~/Library/Preferences/biggallery/config.yaml``: command-line option values by name."""
import yaml


class ConfigError(ValueError):
    """Raised when the config file cannot be read as a YAML mapping."""


def load(path):
    """Read the config file. Every value is read as text, so YAML's number and boolean forms never surprise.

    :param str path: config file
    :return: the settings it holds; empty if the file is missing or empty
    :rtype: dict
    :raises ConfigError: if the file cannot be read, is not valid YAML or is not a mapping
    """
    try:
        with open(path, encoding='utf-8') as fp:
            data = yaml.load(fp, Loader=yaml.BaseLoader)
    except FileNotFoundError:
        return {}
    except (OSError, UnicodeDecodeError, yaml.YAMLError) as exc:
        raise ConfigError(f'{path}: {exc}') from exc
    if data is None:
        return {}
    if not isinstance(data, dict):
        raise ConfigError(f'{path}: expected settings such as "cache_max: 20G"')
    return data
