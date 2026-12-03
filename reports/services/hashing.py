"""SHA-256 of an uploaded file (streamed, without loading it into memory)."""
import hashlib


def sha256_of_upload(upload) -> str:
    digest = hashlib.sha256()
    for chunk in upload.chunks():
        digest.update(chunk)
    upload.seek(0)
    return digest.hexdigest()
