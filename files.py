"""
Attachment storage, shared by the browser upload route and the agent API.

Kept separate from app.py so api.py can use it without importing the Flask app
back into itself.
"""

import os
import uuid

from werkzeug.utils import secure_filename

MAX_UPLOAD_BYTES = 16 * 1024 * 1024  # 16 MB

UPLOAD_FOLDER = os.environ.get(
    "MINISLACK_UPLOADS",
    os.path.join(os.path.dirname(os.path.abspath(__file__)), "uploads"),
)


def ensure_folder():
    os.makedirs(UPLOAD_FOLDER, exist_ok=True)


def save_upload(file_storage):
    """Store an uploaded file and return its attachment metadata.

    secure_filename() returns "" for names it cannot salvage (".." or a purely
    non-ASCII name like "文档.pdf"), which would otherwise produce a blank
    display name and a file called "<uuid>_".
    """
    ensure_folder()
    original_name = secure_filename(file_storage.filename) or "file"
    # Keep the original name readable but disambiguate storage with a uuid.
    stored_name = f"{uuid.uuid4().hex}_{original_name}"
    path = os.path.join(UPLOAD_FOLDER, stored_name)
    file_storage.save(path)

    return {
        "filename": stored_name,
        "original_name": original_name,
        "url": f"/uploads/{stored_name}",
        "size": os.path.getsize(path),
    }
