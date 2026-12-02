"""Run on the machine that hosts the chat: put one file into that chat service's uploads and read it back.

The notes app sends this source to the machine with ``python3 -c`` (the same way as ``pi_remote.py``),
so it uses only the standard library. Standard input is one JSON line, then exactly ``size`` bytes
of the file::

    {"name": "report.pdf", "size": 1234, "sha256": "<hex>", "chat_url": "http://127.0.0.1:8010"}

``name`` is already safe for the chat service's file store. The last line printed is one JSON object:
``{"ok": true, "path": "<absolute path on this machine>", "size": 1234}`` once the chat service has stored
the file and served the same bytes back, else ``{"ok": false, "detail": "<why>"}``. Nothing is
reported as stored unless the bytes read back match the checksum the notes app computed.
"""
import hashlib
import json
import sys
import urllib.error
import urllib.parse
import urllib.request
import uuid


def reply(answer: dict) -> None:
    print(json.dumps(answer))
    sys.exit(0)


def chat_answer(request: urllib.request.Request, timeout: int) -> tuple[int, bytes]:
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            return response.status, response.read()
    except urllib.error.HTTPError as error:
        return error.code, error.read()


def main() -> None:
    try:
        header = json.loads(sys.stdin.buffer.readline())
        size = int(header["size"])
        name = str(header["name"])
        checksum = str(header["sha256"])
        chat_url = str(header.get("chat_url") or "http://127.0.0.1:8010").rstrip("/")
    except (ValueError, KeyError, TypeError):
        reply({"ok": False, "detail": "the file's details did not arrive"})
    data = sys.stdin.buffer.read(size)
    if len(data) != size or hashlib.sha256(data).hexdigest() != checksum:
        reply({"ok": False, "detail": "the file was damaged on its way to the machine"})
    boundary = uuid.uuid4().hex
    body = (
        f'--{boundary}\r\nContent-Disposition: form-data; name="file"; filename="{name}"\r\n'
        "Content-Type: application/octet-stream\r\n\r\n"
    ).encode() + data + f"\r\n--{boundary}--\r\n".encode()
    upload = urllib.request.Request(
        f"{chat_url}/api/uploads", data=body, method="POST",
        headers={"Content-Type": f"multipart/form-data; boundary={boundary}"},
    )
    try:
        status, answer = chat_answer(upload, 300)
    except (OSError, ValueError) as error:
        reply({"ok": False, "detail": f"the chat service could not be reached ({error})"})
    try:
        stored = json.loads(answer)
        path = str(stored["path"])
    except (ValueError, KeyError, TypeError):
        reply({"ok": False, "detail": f"the chat service did not take the file (it answered {status})"})
    if status != 201 or "/uploads/" not in path:
        reply({"ok": False, "detail": f"the chat service did not take the file (it answered {status})"})
    relative = path.split("/uploads/", 1)[1]
    served = f"{chat_url}/api/uploads/{urllib.parse.quote(relative)}"
    try:
        status, echoed = chat_answer(urllib.request.Request(served), 300)
    except (OSError, ValueError) as error:
        reply({"ok": False, "detail": f"the stored file could not be read back ({error})"})
    if status != 200 or hashlib.sha256(echoed).hexdigest() != checksum:
        reply({"ok": False, "detail": "the stored file does not match what was sent"})
    reply({"ok": True, "path": path, "size": size})


if __name__ == "__main__":
    main()
