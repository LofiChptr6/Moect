"""Stable library identifiers shared by desktop and archive readers."""
import hashlib
import os


def export_selection_key(library):
    """Scope the saved selection to a stable account or local archive."""
    if not library:
        return None
    if library.get('demo'):
        return 'demo'
    account = library.get('account_dir')
    path = account or library.get('root')
    if not isinstance(path, str) or not path:
        return None
    scope = 'account' if account else 'archive'
    normalized = os.path.normcase(os.path.abspath(path))
    return hashlib.sha256(f'{scope}\0{normalized}'.encode('utf-8')).hexdigest()
