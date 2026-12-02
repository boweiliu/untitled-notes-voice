"""Files dropped on a note: kept with the draft, delivered with the send, deleted only once a chat has them."""
import hashlib
import io
import json
import sqlite3
import subprocess
import threading
import uuid
from pathlib import Path
from types import SimpleNamespace

import pytest
from flask import Flask, request
from werkzeug.serving import make_server
from werkzeug.utils import secure_filename

from prompt_notes import attachments, runner

PNG = b"\x89PNG\r\n\x1a\n" + bytes(range(256)) * 8
NEW_CHAT = {"mode": "new", "machine": "local-machine", "machine_name": "This machine", "provider": "claude",
            "model": "sonnet", "effort": "high", "chat_name": "Files"}


@pytest.fixture
def chat(tmp_path: Path, monkeypatch):
    """A real chat service stand-in on a local port: stores uploads, serves them back, records chats and messages."""
    store = tmp_path / "chat-data" / "uploads"
    seen = SimpleNamespace(creates=[], messages=[], upload_status=201, corrupt_readback=False, store=store)
    stub = Flask("chat-stub")

    @stub.post("/api/uploads")
    def upload():
        if seen.upload_status != 201:
            return {"detail": "disk full"}, seen.upload_status
        sent = request.files["file"]
        target = store / uuid.uuid4().hex / secure_filename(sent.filename)
        target.parent.mkdir(parents=True)
        sent.save(target)
        return {"path": str(target), "size": target.stat().st_size}, 201

    @stub.get("/api/uploads/<path:relative>")
    def serve(relative):
        data = (store / relative).read_bytes()
        return data[::-1] if seen.corrupt_readback else data

    @stub.get("/api/accounts")
    def accounts():
        return {"accounts": [{"id": "account-1", "harness": "claude"}]}

    @stub.post("/api/chats/create")
    def create():
        seen.creates.append(request.get_json())
        return {"chat_id": "chat-1"}, 201

    @stub.post("/api/chats/<chat_id>/message")
    def message(chat_id):
        seen.messages.append((chat_id, request.get_json()))
        return {"ok": True}, 200

    server = make_server("127.0.0.1", 0, stub, threaded=False)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    monkeypatch.setattr(runner, "CHAT_BASE_URL", f"http://127.0.0.1:{server.server_port}")
    monkeypatch.setenv("MNGR_AGENT_ID", "local-machine")
    yield seen
    server.shutdown()


@pytest.fixture
def launched(monkeypatch) -> list:
    """Sends are delivered by a thread; hold it so the test decides when delivery runs."""
    held = []

    class WaitingThread:
        def __init__(self, target, args, daemon):
            self.target, self.args = target, args

        def start(self):
            held.append(self)

    monkeypatch.setattr(runner.threading, "Thread", WaitingThread)
    return held


def attach(client, draft_id: str, name: str, data: bytes, status: int = 201) -> dict:
    response = client.post(
        f"/api/drafts/{draft_id}/attachments", data={"file": (io.BytesIO(data), name)}, content_type="multipart/form-data"
    )
    assert response.status_code == status, response.json
    return response.json


def fire(client, draft_id: str, destination: dict) -> dict:
    response = client.post("/api/fire", json={"draft_id": draft_id, "destination": destination})
    assert response.status_code == 202, response.json
    return response.json


def run_delivery(launched: list) -> None:
    launched[-1].target(*launched[-1].args)


def stored_folders(tmp_path: Path) -> list[Path]:
    root = tmp_path / "attachments"
    return sorted(root.iterdir()) if root.exists() else []


def database_rows(tmp_path: Path, sql: str) -> list[tuple]:
    with sqlite3.connect(tmp_path / "drafts.sqlite3") as connection:
        return connection.execute(sql).fetchall()


# ---- keeping files with a draft ---------------------------------------------------------------------------

def test_a_dropped_file_is_kept_with_its_draft_and_listed(tmp_path: Path) -> None:
    client = runner.app.test_client()
    draft = client.post("/api/drafts", json={"title": "With a file", "body": "See the picture"}).json
    saved = attach(client, draft["id"], "shot.png", PNG)
    assert (saved["name"], saved["size"], saved["confirmed"]) == ("shot.png", len(PNG), False)
    [folder] = stored_folders(tmp_path)
    assert (folder / "shot.png").read_bytes() == PNG
    [listed] = client.get("/api/drafts").json["drafts"]
    assert [(item["id"], item["name"]) for item in listed["attachments"]] == [(saved["id"], "shot.png")]
    # A save of the text does not lose the files, and the answer still lists them.
    patched = client.patch(f"/api/drafts/{draft['id']}", json={"title": "With a file", "body": "More"}).json
    assert [item["id"] for item in patched["attachments"]] == [saved["id"]]
    assert client.get(f"/api/attachments/{saved['id']}").data == PNG


def test_adding_a_file_moves_its_draft_to_the_top(tmp_path: Path) -> None:
    client = runner.app.test_client()
    first = client.post("/api/drafts", json={"title": "First", "body": "a"}).json
    client.post("/api/drafts", json={"title": "Second", "body": "b"})
    attach(client, first["id"], "a.txt", b"hello")
    assert [item["title"] for item in client.get("/api/drafts").json["drafts"]] == ["First", "Second"]


def test_a_file_name_cannot_leave_the_attachments_folder_and_keeps_its_extension(tmp_path: Path) -> None:
    client = runner.app.test_client()
    draft = client.post("/api/drafts", json={"body": "names"}).json
    names = {}
    for raw in ("../../outside.sh", "スクリーンショット.png", "a\x00b.txt", "C:\\Users\\me\\report final.pdf"):
        saved = attach(client, draft["id"], raw, b"x")
        names[raw] = saved["name"]
    assert names == {
        "../../outside.sh": "outside.sh", "スクリーンショット.png": "スクリーンショット.png",
        "a\x00b.txt": "ab.txt", "C:\\Users\\me\\report final.pdf": "report final.pdf",
    }
    kept = sorted(path.name for folder in stored_folders(tmp_path) for path in folder.iterdir())
    assert kept == ["ab.txt", "attachment.png", "outside.sh", "report_final.pdf"]
    assert not (tmp_path.parent / "outside.sh").exists()
    assert attachments.delivery_filename("スクリーンショット.png") == "attachment.png"
    assert attachments.delivery_filename("noextension") == "noextension"


def test_limits_on_one_file_the_count_and_the_total_refuse_with_a_reason(tmp_path: Path, monkeypatch) -> None:
    client = runner.app.test_client()
    draft = client.post("/api/drafts", json={"body": "limits"}).json
    monkeypatch.setattr(attachments, "MAX_FILE_BYTES", 2 * 1024 * 1024)
    too_big = attach(client, draft["id"], "big.bin", b"x" * (2 * 1024 * 1024 + 1), 413)
    assert "2 MB" in too_big["description"] and "big.bin" in too_big["description"]
    assert stored_folders(tmp_path) == []

    monkeypatch.setattr(attachments, "MAX_FILE_BYTES", 100)
    monkeypatch.setattr(attachments, "MAX_DRAFT_BYTES", 150)
    attach(client, draft["id"], "one.bin", b"x" * 100)
    over_total = attach(client, draft["id"], "two.bin", b"x" * 100, 409)
    assert "at most" in over_total["description"]
    monkeypatch.setattr(attachments, "MAX_DRAFT_BYTES", 10_000)
    monkeypatch.setattr(attachments, "MAX_DRAFT_FILES", 1)
    assert "1 files" in attach(client, draft["id"], "three.bin", b"x", 409)["description"]
    assert len(stored_folders(tmp_path)) == 1 and len(database_rows(tmp_path, "SELECT id FROM attachments")) == 1


def test_a_request_far_over_the_limit_is_refused_before_it_is_stored(tmp_path: Path) -> None:
    client = runner.app.test_client()
    draft = client.post("/api/drafts", json={"body": "huge"}).json
    refused = attach(client, draft["id"], "huge.bin", b"x" * (27 * 1024 * 1024), 413)
    assert "25 MB" in refused["description"]
    assert stored_folders(tmp_path) == []


def test_a_file_for_a_draft_that_is_gone_is_refused_and_leaves_nothing(tmp_path: Path) -> None:
    client = runner.app.test_client()
    assert "gone" in attach(client, "no-such-draft", "a.txt", b"x", 404)["description"]
    assert stored_folders(tmp_path) == []
    response = client.post("/api/drafts/no-such-draft/attachments", data={}, content_type="multipart/form-data")
    assert response.status_code == 400


def test_removing_a_file_and_deleting_the_draft_delete_the_copies(tmp_path: Path) -> None:
    client = runner.app.test_client()
    draft = client.post("/api/drafts", json={"body": "to delete"}).json
    gone = attach(client, draft["id"], "gone.txt", b"1")
    attach(client, draft["id"], "stays.txt", b"2")
    assert client.delete(f"/api/attachments/{gone['id']}").status_code == 200
    assert client.delete(f"/api/attachments/{gone['id']}").status_code == 404
    assert [path.name for folder in stored_folders(tmp_path) for path in folder.iterdir()] == ["stays.txt"]
    assert client.delete(f"/api/drafts/{draft['id']}").status_code == 200
    assert stored_folders(tmp_path) == []
    assert database_rows(tmp_path, "SELECT id FROM attachments") == []


def test_a_file_is_served_to_view_and_cannot_run_as_part_of_the_page(tmp_path: Path) -> None:
    client = runner.app.test_client()
    draft = client.post("/api/drafts", json={"body": "serving"}).json
    picture = attach(client, draft["id"], "shot.png", PNG)
    page = attach(client, draft["id"], "page.html", b"<script>alert(1)</script>")
    shown = client.get(f"/api/attachments/{picture['id']}")
    assert shown.mimetype == "image/png" and shown.headers["Content-Disposition"].startswith("inline")
    downloaded = client.get(f"/api/attachments/{page['id']}")
    assert downloaded.mimetype == "application/octet-stream"
    assert downloaded.headers["Content-Disposition"].startswith("attachment")
    assert "sandbox" in downloaded.headers["Content-Security-Policy"]
    assert downloaded.headers["X-Content-Type-Options"] == "nosniff"
    assert client.get("/api/attachments/not-a-file").status_code == 404


def test_a_view_only_copy_refuses_attaching_and_removing(tmp_path: Path) -> None:
    (tmp_path / "mirror.json").write_text(json.dumps({"source": "talker"}))
    client = runner.app.test_client()
    refused = client.post("/api/drafts/any/attachments", data={"file": (io.BytesIO(b"x"), "a.txt")}, content_type="multipart/form-data")
    assert refused.status_code == 409 and "view-only" in refused.json["description"]
    assert client.delete("/api/attachments/any").status_code == 409


# ---- sending ----------------------------------------------------------------------------------------------

def test_a_note_can_be_only_files_but_not_nothing(tmp_path: Path, launched: list) -> None:
    client = runner.app.test_client()
    empty = client.post("/api/drafts", json={"body": "  "}).json
    assert client.post("/api/fire", json={"draft_id": empty["id"], "destination": NEW_CHAT}).status_code == 400
    attach(client, empty["id"], "only.txt", b"just a file")
    action = fire(client, empty["id"], NEW_CHAT)
    assert [item["name"] for item in action["attachments"]] == ["only.txt"]
    assert client.get("/api/drafts").json["drafts"] == []
    # The file stays where it was dropped, now owned by the send, and is listed with it in Fired.
    assert database_rows(tmp_path, "SELECT draft_id, action_id FROM attachments") == [("", action["id"])]
    [listed] = client.get("/api/fired").json["actions"]
    assert [item["name"] for item in listed["attachments"]] == ["only.txt"]
    assert len(stored_folders(tmp_path)) == 1


def test_files_are_stored_by_the_chat_and_read_back_before_the_note_is_sent_then_deleted(tmp_path: Path, chat, launched: list) -> None:
    client = runner.app.test_client()
    draft = client.post("/api/drafts", json={"title": "Files", "body": "Look at these"}).json
    attach(client, draft["id"], "shot.png", PNG)
    attach(client, draft["id"], "log.txt", b"line one\nline two\n")
    action = fire(client, draft["id"], NEW_CHAT)
    assert len(stored_folders(tmp_path)) == 2
    run_delivery(launched)

    [created] = chat.creates
    stored = sorted(chat.store.glob("*/*"), key=lambda path: path.name)
    assert [path.name for path in stored] == ["log.txt", "shot.png"]
    assert stored[1].read_bytes() == PNG
    # One message, with the note first and then the chat app's own attachment block naming the stored paths.
    log_path, shot_path = str(stored[0]), str(stored[1])
    assert created["message"] == f"Look at these\n\nSee attachments here: ![{shot_path}]({shot_path})\n[{log_path}]({log_path})"
    # Delivered, so the local copies are gone and the send has left the list.
    assert stored_folders(tmp_path) == []
    assert database_rows(tmp_path, "SELECT id FROM attachments") == []
    assert client.get("/api/fired").json["actions"] == []
    assert action["state"] == "sending"


def test_files_travel_with_a_follow_up_too(tmp_path: Path, chat, launched: list) -> None:
    client = runner.app.test_client()
    draft = client.post("/api/drafts", json={"title": "", "body": ""}).json
    attach(client, draft["id"], "notes.md", b"# notes")
    fire(client, draft["id"], {"mode": "follow-up", "chat_id": "chat-9", "machine": "local-machine"})
    run_delivery(launched)
    [(chat_id, payload)] = chat.messages
    [stored] = chat.store.glob("*/*")
    assert chat_id == "chat-9" and payload["message"] == f"See attachment here: [{stored}]({stored})"
    assert stored_folders(tmp_path) == []


def test_a_failed_upload_sends_nothing_keeps_the_files_and_a_resend_delivers_them(tmp_path: Path, chat, launched: list) -> None:
    client = runner.app.test_client()
    draft = client.post("/api/drafts", json={"title": "Files", "body": "Please read"}).json
    attach(client, draft["id"], "report.pdf", b"%PDF-1.4 fake")
    action = fire(client, draft["id"], NEW_CHAT)
    chat.upload_status = 500
    run_delivery(launched)

    [stuck] = client.get("/api/fired").json["actions"]
    assert stuck["state"] == "attention"
    assert "report.pdf" in stuck["error"] and "500" in stuck["error"]
    assert chat.creates == [] and chat.messages == []
    assert len(stored_folders(tmp_path)) == 1 and [item["name"] for item in stuck["attachments"]] == ["report.pdf"]

    chat.upload_status = 201
    retry = client.post(f"/api/fired/{action['id']}/resend").json
    assert [item["name"] for item in retry["attachments"]] == ["report.pdf"]
    run_delivery(launched)
    [created] = chat.creates
    assert "See attachment here:" in created["message"] and created["message"].startswith("Please read\n\n")
    assert stored_folders(tmp_path) == [] and client.get("/api/fired").json["actions"] == []


def test_a_file_that_does_not_read_back_identically_is_not_confirmed(tmp_path: Path, chat, launched: list) -> None:
    client = runner.app.test_client()
    draft = client.post("/api/drafts", json={"body": "Check the bytes"}).json
    attach(client, draft["id"], "data.bin", bytes(range(200)))
    fire(client, draft["id"], NEW_CHAT)
    chat.corrupt_readback = True
    run_delivery(launched)
    [stuck] = client.get("/api/fired").json["actions"]
    assert stuck["state"] == "attention" and "does not match" in stuck["error"]
    assert chat.creates == []
    assert len(stored_folders(tmp_path)) == 1
    assert database_rows(tmp_path, "SELECT confirmed_at FROM attachments") == [(None,)]


def test_a_file_changed_on_disk_after_it_was_attached_is_not_sent(tmp_path: Path, chat, launched: list) -> None:
    client = runner.app.test_client()
    draft = client.post("/api/drafts", json={"body": "Changed"}).json
    attach(client, draft["id"], "a.txt", b"original")
    fire(client, draft["id"], NEW_CHAT)
    (stored_folders(tmp_path)[0] / "a.txt").write_bytes(b"tampered!")
    run_delivery(launched)
    [stuck] = client.get("/api/fired").json["actions"]
    assert stuck["state"] == "attention" and "changed on disk" in stuck["error"]
    assert chat.creates == [] and chat.store.exists() is False


def test_a_file_gone_from_disk_is_reported_rather_than_sent_without_it(tmp_path: Path, chat, launched: list) -> None:
    client = runner.app.test_client()
    draft = client.post("/api/drafts", json={"body": "Missing"}).json
    attach(client, draft["id"], "a.txt", b"original")
    fire(client, draft["id"], NEW_CHAT)
    (stored_folders(tmp_path)[0] / "a.txt").unlink()
    run_delivery(launched)
    [stuck] = client.get("/api/fired").json["actions"]
    assert stuck["state"] == "attention" and "no longer stored here" in stuck["error"]
    assert chat.creates == []


def test_landing_keeps_a_file_the_destination_never_confirmed(tmp_path: Path, launched: list) -> None:
    client = runner.app.test_client()
    draft = client.post("/api/drafts", json={"body": "Mixed"}).json
    attach(client, draft["id"], "delivered.txt", b"1")
    attach(client, draft["id"], "unconfirmed.txt", b"2")
    action = fire(client, draft["id"], NEW_CHAT)
    with sqlite3.connect(tmp_path / "drafts.sqlite3") as connection:
        connection.execute("UPDATE attachments SET confirmed_at = 1 WHERE name = 'delivered.txt'")
    runner.set_action(action["id"], "landed", chat_id="chat-1")
    assert [path.name for folder in stored_folders(tmp_path) for path in folder.iterdir()] == ["unconfirmed.txt"]
    assert database_rows(tmp_path, "SELECT name FROM attachments") == [("unconfirmed.txt",)]


def test_a_dismissed_send_keeps_its_files(tmp_path: Path, launched: list) -> None:
    client = runner.app.test_client()
    draft = client.post("/api/drafts", json={"body": "Dismissed"}).json
    attach(client, draft["id"], "a.txt", b"1")
    action = fire(client, draft["id"], NEW_CHAT)
    runner.set_action(action["id"], "attention", error="Chat refused")
    assert client.delete(f"/api/fired/{action['id']}").status_code == 200
    assert len(stored_folders(tmp_path)) == 1


def test_a_remote_machine_gets_the_header_line_then_the_file_bytes_and_the_note_names_the_path_it_reports(
    tmp_path: Path, launched: list, monkeypatch
) -> None:
    monkeypatch.setenv("MNGR_AGENT_ID", "worker")
    client = runner.app.test_client()
    draft = client.post("/api/drafts", json={"title": "Remote", "body": "Over there"}).json
    attach(client, draft["id"], "スクリーン.png", PNG)
    fire(client, draft["id"], {**NEW_CHAT, "machine": "talker"})
    ran, sent = [], []

    def helper(machine, script, stdin, timeout):
        ran.append((machine, script is runner.ATTACH_REMOTE_SOURCE, timeout))
        header, _, body = stdin.partition(b"\n")
        ran.append((json.loads(header), body == PNG))
        answer = {"ok": True, "path": "/home/user/workspace/data/uploads/abc123/attachment.png", "size": len(PNG)}
        return subprocess.CompletedProcess([], 0, json.dumps(answer) + "\n", "")

    def chat_request(machine, method, path, payload=None, timeout=45):
        sent.append((machine, path, payload))
        if path == "/api/accounts":
            return 200, {"accounts": [{"id": "account-1", "harness": "claude"}]}
        return 201, {"chat_id": "chat-1"}

    monkeypatch.setattr(runner, "run_machine_python", helper)
    monkeypatch.setattr(runner, "chat_request", chat_request)
    run_delivery(launched)
    assert ran[0] == ("talker", True, 120 + len(PNG) // (256 * 1024))
    assert ran[1] == ({"name": "attachment.png", "size": len(PNG), "sha256": hashlib.sha256(PNG).hexdigest(),
                       "chat_url": "http://127.0.0.1:8010"}, True)
    [create] = [payload for _, path, payload in sent if path == "/api/chats/create"]
    path = "/home/user/workspace/data/uploads/abc123/attachment.png"
    assert create["message"] == f"Over there\n\nSee attachment here: ![{path}]({path})"
    assert stored_folders(tmp_path) == []


def test_a_machine_that_does_not_answer_leaves_the_send_in_attention_with_its_files(tmp_path: Path, launched: list, monkeypatch) -> None:
    monkeypatch.setenv("MNGR_AGENT_ID", "worker")
    client = runner.app.test_client()
    draft = client.post("/api/drafts", json={"body": "Offline"}).json
    attach(client, draft["id"], "a.txt", b"1")
    fire(client, draft["id"], {**NEW_CHAT, "machine": "talker"})

    def unreachable(*args, **kwargs):
        raise OSError("Selected machine did not respond")

    monkeypatch.setattr(runner, "run_machine_python", unreachable)
    run_delivery(launched)
    [stuck] = client.get("/api/fired").json["actions"]
    assert stuck["state"] == "attention" and "a.txt" in stuck["error"] and "did not respond" in stuck["error"]
    assert len(stored_folders(tmp_path)) == 1


def test_the_helper_that_runs_on_the_machine_refuses_damaged_input() -> None:
    def run(stdin: bytes) -> dict:
        done = subprocess.run(["python3", "-c", runner.ATTACH_REMOTE_SOURCE], input=stdin, capture_output=True, timeout=30)
        return json.loads(done.stdout.decode().strip().splitlines()[-1])

    good = json.dumps({"name": "a.txt", "size": 3, "sha256": "0" * 64, "chat_url": "http://127.0.0.1:9"}).encode()
    assert "damaged" in run(good + b"\nabc")["detail"]
    assert "damaged" in run(good + b"\nab")["detail"]
    assert "details did not arrive" in run(b"not json\n")["detail"]
