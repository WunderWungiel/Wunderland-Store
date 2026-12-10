"""Create the store's Meilisearch API keys with the master key, and hand each one to its process.

    python -m wunderland.search_keys [ROLE=PATH ...]

Reads MEILISEARCH_URL and MEILI_MASTER_KEY from the environment. For each role (search, index,
rebuild; search.KEY_DEFINITIONS) it creates the key if the engine lacks it, then writes its value
to PATH, or with no arguments prints every key as a line for an env file. Running it again changes
nothing: the keys have fixed UIDs, so their values stay the same, even after the engine loses its
data and the keys are made again. Compose runs it as the one-shot search-keys service, the only
store container that gets the master key. Like search.py, it needs no config.yaml or database.
"""

import os
import sys

from .search import KEY_DEFINITIONS, ROLE_KEYS, WRITER_TIMEOUT, MeiliClient, SearchConfigError, \
    SearchUnavailable, read_settings


def write_key(path, key):
    """Write key to path, readable by the user the consuming container runs as; unchanged files are
    left alone. The volume holding it is mounted only into that container."""
    try:
        with open(path, encoding='utf-8') as file:
            if file.read().strip() == key:
                return
    except FileNotFoundError:
        pass
    temporary = f"{path}.tmp"
    with open(temporary, 'w', encoding='utf-8') as file:
        file.write(key + "\n")
    os.chmod(temporary, 0o644)
    os.replace(temporary, path)


def parse_targets(arguments):
    """{role: path} from ROLE=PATH arguments."""
    targets = {}
    for argument in arguments:
        role, separator, path = argument.partition('=')
        if not separator or role not in KEY_DEFINITIONS or not path:
            raise SearchConfigError(f"expected ROLE=PATH with ROLE one of {', '.join(KEY_DEFINITIONS)}, "
                                    f"not {argument!r}")
        targets[role] = path
    return targets


def main(arguments, environ):
    targets = parse_targets(arguments)
    url = read_settings(environ)['url']
    master_key = (environ.get('MEILI_MASTER_KEY') or '').strip()
    if url is None or not master_key:
        raise SearchConfigError("set MEILISEARCH_URL and MEILI_MASTER_KEY")
    client = MeiliClient(url, master_key, timeout=WRITER_TIMEOUT)
    for role in targets or KEY_DEFINITIONS:
        key = client.ensure_key(role)
        if targets:
            write_key(targets[role], key)
            print(f"The {role} key is in {targets[role]}.")
        else:
            print(f"{ROLE_KEYS[role]}={key}")


if __name__ == '__main__':
    try:
        main(sys.argv[1:], os.environ)
    except (SearchConfigError, SearchUnavailable) as error:
        sys.exit(f"search-keys: {error}")
