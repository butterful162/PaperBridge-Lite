"""File helpers for the project-only installer."""
import hashlib
import shutil

def digest(path):
    with path.open("rb") as stream:
        return hashlib.file_digest(stream,"sha256").hexdigest()

def copy(path,target):
    if not path.is_file() or path.is_symlink() or path.resolve()!=path:
        raise ValueError(path)
    target.parent.mkdir(parents=True,exist_ok=True)
    if not target.exists() or digest(path)!=digest(target):
        shutil.copyfile(path,target)
