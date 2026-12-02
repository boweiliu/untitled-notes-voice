"""Files attached to a note: the limits, how a file is named, and the text that tells the chat where they are.

A file dropped on a draft is kept in this app's own data folder until a chat on the destination machine has
stored it and served the same bytes back (``attach_remote.py``). Only then is the local copy deleted.
"""
import os
import re
from pathlib import PurePosixPath

from werkzeug.utils import secure_filename

MAX_FILE_BYTES = 25 * 1024 * 1024
MAX_DRAFT_BYTES = 100 * 1024 * 1024
MAX_DRAFT_FILES = 20
# The page shows the name as the writer knows it, so only what cannot be shown at all is taken out.
CONTROL_CHARACTERS = re.compile(r"[\x00-\x1f\x7f]")
IMAGE_EXTENSION = re.compile(r"\.(png|jpe?g|gif|webp|avif|bmp|svg|ico)$", re.IGNORECASE)


def display_name(raw: str) -> str:
    """The file's name as shown: its last path segment, without control characters, at most 200 characters."""
    name = CONTROL_CHARACTERS.sub("", PurePosixPath(raw.replace("\\", "/")).name).strip()
    stem, extension = os.path.splitext(name)
    if len(name) > 200:
        name = stem[: 200 - len(extension)] + extension
    return name or "file"


def delivery_filename(name: str) -> str:
    """The name the chat service stores the file under: letters, digits, dot, dash and underscore only.

    The chat service strips anything else, and a name made only of other characters (a Japanese screenshot
    title, say) would lose its extension with it, so a file keeps its extension here.
    """
    stem, extension = os.path.splitext(display_name(name))
    safe_stem = secure_filename(stem) or "attachment"
    safe_extension = secure_filename(extension.lstrip("."))
    return f"{safe_stem}.{safe_extension}" if safe_extension else safe_stem


def attachment_markdown(path: str) -> str:
    """One attachment as the chat app's composer writes it: an inline image, or a link that opens the file."""
    return f"![{path}]({path})" if IMAGE_EXTENSION.search(path) else f"[{path}]({path})"


def message_with_attachments(text: str, paths: list[str]) -> str:
    """The note followed by the chat app's "See attachment here:" block, so the chat shows the files
    like any it uploaded itself and the agent finds them at the paths named (``attachments.ts`` in the chat app)."""
    if not paths:
        return text
    prefix = "See attachment here: " if len(paths) == 1 else "See attachments here: "
    block = prefix + "\n".join(attachment_markdown(path) for path in paths)
    text = text.rstrip()
    return f"{text}\n\n{block}" if text else block
