from pathlib import Path

ROOT = Path('/srv/files')


def read_upload(name):
    path = (ROOT / name).resolve()
    if not path.is_relative_to(ROOT):
        raise ValueError('outside the upload directory')
    return path.read_text()
