"""One-file backup of everything kept in the config folder (v1.7.6, v1.7.13).

profiles.json, appwatch.json, settings.json, persistence.json, macros.json,
snaptap.json, integrations.json and Studio's own studio/settings.json (its app
links and default profiles) are gathered into a single JSON file that can be
kept aside or moved to another PC.  Importing one writes them back; what was
there before is first kept as ``backup-before-import.json`` in the same folder,
so a wrong import can be undone.
"""
from __future__ import annotations

import json
import os
import tempfile
from datetime import datetime, timezone
from typing import Optional

from ._version import __version__
from .core.persistence import default_config_dir

BACKUP_FORMAT = 'openrazer-win-backup'
BACKUP_FORMAT_VERSION = 1
SAFETY_FILE = 'backup-before-import.json'

#: Every file in the config folder that is worth backing up.  Entries with a
#: slash are subfolders of it (studio/settings.json: Studio's app links,
#: default profiles and window settings, v1.7.13).
MANAGED_FILES = (
    'profiles.json',
    'appwatch.json',
    'settings.json',
    'persistence.json',
    'macros.json',
    'snaptap.json',
    'integrations.json',
    'studio/settings.json',
)


class BackupError(ValueError):
    """The file is not a backup this app can read."""


def _write_json_atomic(path: str, payload) -> None:
    directory = os.path.dirname(os.path.abspath(path))
    os.makedirs(directory, exist_ok=True)
    handle = tempfile.NamedTemporaryFile('w', encoding='utf-8', dir=directory,
                                         delete=False, prefix='backup-', suffix='.tmp')
    try:
        with handle:
            json.dump(payload, handle, indent=1, sort_keys=True, ensure_ascii=False)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(handle.name, path)
    except OSError:
        try:
            os.unlink(handle.name)
        except OSError:
            pass
        raise


def export_backup(path: str, config_dir: Optional[str] = None) -> dict:
    """Gather the config files into ``path``; returns what was written."""
    config_dir = config_dir or default_config_dir()
    files = {}
    for name in MANAGED_FILES:
        full = os.path.join(config_dir, name)
        if not os.path.isfile(full):
            continue
        try:
            with open(full, encoding='utf-8') as handle:
                files[name] = json.load(handle)
        except (OSError, ValueError) as error:
            raise BackupError('could not read {0}: {1}'.format(full, error)) from error
    payload = {
        'format': BACKUP_FORMAT,
        'format_version': BACKUP_FORMAT_VERSION,
        'app': 'openrazer-win',
        'app_version': __version__,
        'exported_at': datetime.now(timezone.utc).isoformat(timespec='seconds'),
        'files': files,
    }
    _write_json_atomic(path, payload)
    return {'path': path, 'files': sorted(files)}


def read_backup(path: str) -> dict:
    """Parse and validate a backup file; raises :class:`BackupError` if not one."""
    try:
        with open(path, encoding='utf-8') as handle:
            payload = json.load(handle)
    except (OSError, ValueError) as error:
        raise BackupError('could not read {0}: {1}'.format(path, error)) from error
    if not isinstance(payload, dict) or payload.get('format') != BACKUP_FORMAT:
        raise BackupError('{0} is not an openrazer-win backup'.format(path))
    version = payload.get('format_version')
    if not isinstance(version, int) or version > BACKUP_FORMAT_VERSION:
        raise BackupError('backup format version {0!r} is not supported'.format(version))
    files = payload.get('files')
    if not isinstance(files, dict) or not files:
        raise BackupError('backup has no files')
    for name, content in files.items():
        if name not in MANAGED_FILES:
            raise BackupError('unknown file {0!r} in the backup'.format(name))
        if not isinstance(content, (dict, list)):
            raise BackupError('file {0!r} in the backup is not an object'.format(name))
    return payload


def import_backup(path: str, config_dir: Optional[str] = None) -> dict:
    """Write a backup's files back into the config folder.

    Whatever is there now is first exported to ``backup-before-import.json``
    in the same folder, so a wrong import can be undone.
    """
    config_dir = config_dir or default_config_dir()
    payload = read_backup(path)
    files = payload['files']
    if any(os.path.isfile(os.path.join(config_dir, name)) for name in files):
        export_backup(os.path.join(config_dir, SAFETY_FILE), config_dir)
    written = []
    for name in MANAGED_FILES:
        if name not in files:
            continue
        _write_json_atomic(os.path.join(config_dir, name), files[name])
        written.append(name)
    return {'path': path, 'files': written}
