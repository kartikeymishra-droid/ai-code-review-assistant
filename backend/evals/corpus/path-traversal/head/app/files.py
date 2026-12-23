import os

ROOT = '/srv/files'


def read_upload(name):
    with open(os.path.join(ROOT, name)) as f:
        return f.read()
