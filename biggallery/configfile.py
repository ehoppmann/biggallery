"""The optional config file, ``~/Library/Preferences/biggallery/config.yaml``: command-line option values by name."""
import yaml


class ConfigError(ValueError):
    """Raised when the config file cannot be read as a YAML mapping of single values."""


class _Loader(yaml.BaseLoader):
    """Reads every value as text and refuses a key given twice (YAML would silently keep the last)."""

    def construct_mapping(self, node, deep=False):
        seen = set()
        for key_node, _ in node.value:
            key = self.construct_object(key_node, deep=deep)
            if isinstance(key, str) and key in seen:
                raise yaml.constructor.ConstructorError(None, None, f'{key!r} is set twice', key_node.start_mark)
            seen.add(key if isinstance(key, str) else id(key_node))
        return super().construct_mapping(node, deep=deep)


def load(path):
    """Read the config file. Every value is read as text, so YAML's number and boolean forms never surprise.

    :param str path: config file
    :return: the settings it holds; empty if the file is missing or empty
    :rtype: dict
    :raises ConfigError: if the file cannot be read, is not valid YAML, is not a mapping of single values or sets a
        key twice
    """
    try:
        with open(path, encoding='utf-8') as fp:
            data = yaml.load(fp, Loader=_Loader)
    except FileNotFoundError:
        return {}
    except (OSError, UnicodeDecodeError, yaml.YAMLError) as exc:
        raise ConfigError(f'{path}: {exc}') from exc
    if data is None:
        return {}
    if not isinstance(data, dict):
        raise ConfigError(f'{path}: expected settings such as "cache_max: 20G"')
    for key, value in data.items():
        if not isinstance(value, str):
            raise ConfigError(f'{path}: {key}: expected a single value')
    return data
