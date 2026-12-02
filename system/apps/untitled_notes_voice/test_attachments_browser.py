"""Files dropped, pasted or picked onto a note, in a real browser over disposable data; nothing is sent anywhere."""
import threading

import pytest
from playwright.sync_api import expect, sync_playwright
from werkzeug.serving import make_server

from prompt_notes import runner

DROP_FILES = """(files) => {
  const transfer = new DataTransfer();
  for (const [name, text] of files) transfer.items.add(new File([text], name, { type: 'text/plain' }));
  return transfer;
}"""
PASTE_PICTURE = """() => {
  const transfer = new DataTransfer();
  transfer.items.add(new File(['not really a picture'], 'pasted.png', { type: 'image/png' }));
  const event = new ClipboardEvent('paste', { clipboardData: transfer, bubbles: true, cancelable: true });
  document.querySelector('#draft-text').dispatchEvent(event);
  return event.defaultPrevented;
}"""


def drop(page, target: str, files: list[tuple[str, str]]) -> None:
    transfer = page.evaluate_handle(DROP_FILES, files)
    for kind in ("dragenter", "dragover", "drop"):
        page.dispatch_event(target, kind, {"dataTransfer": transfer})


@pytest.fixture
def notes(tmp_path, monkeypatch):
    monkeypatch.setattr(runner, "DATA_DIR", tmp_path)
    # A send would reach the real chat service of this machine; these tests only look at the page.
    monkeypatch.setattr(runner, "deliver_action", lambda action_id: None)
    server = make_server("127.0.0.1", 0, runner.app, threaded=True)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(executable_path="/opt/fortress/tilion-fortress/tilion", args=["--no-sandbox"])
        page = browser.new_page(viewport={"width": 1100, "height": 800})
        page.on("pageerror", lambda error: pytest.fail(f"page error: {error}"))
        page.route("**/api/chat-models/*", lambda route: route.abort())
        page.route("**/api/machines", lambda route: route.abort())
        base = f"http://127.0.0.1:{server.server_port}"
        page.goto(base + "/")
        page.wait_for_function("document.querySelector('#draft-text') !== null")
        yield page, base, tmp_path
        browser.close()
    server.shutdown()


@pytest.mark.browser
def test_a_dropped_file_shows_as_a_chip_is_kept_with_the_draft_and_survives_leaving_the_note(notes) -> None:
    page, base, data = notes
    drop(page, "#draft-text", [("meeting notes.txt", "agenda: one two three")])
    chip = page.locator(".attachment.stored")
    expect(chip).to_have_count(1)
    expect(chip).to_contain_text("meeting notes.txt")
    expect(chip).to_contain_text("21 B")
    [draft] = page.request.get(base + "/api/drafts").json()["drafts"]
    [kept] = draft["attachments"]
    assert kept["name"] == "meeting notes.txt" and kept["size"] == 21
    assert chip.locator("a").get_attribute("href") == f"/api/attachments/{kept['id']}"
    assert page.request.get(base + f"/api/attachments/{kept['id']}").text() == "agenda: one two three"
    assert (data / "attachments" / kept["id"] / "meeting_notes.txt").read_text() == "agenda: one two three"

    # A note with only a file on it is not blank: leaving it does not throw it away.
    page.get_by_role("button", name="New draft", exact=True).click()
    expect(page.locator(".attachment")).to_have_count(0)
    page.locator("#drafts-button").click()
    expect(page.locator(".draft-row").filter(has_text="1 file")).to_have_count(1)
    assert len(page.request.get(base + "/api/drafts").json()["drafts"]) == 1
    page.locator(".draft-row").filter(has_text="1 file").click()
    expect(page.locator(".attachment.stored")).to_contain_text("meeting notes.txt")

    # After a reload the page lists the same file.
    page.reload()
    expect(page.locator(".attachment.stored")).to_contain_text("meeting notes.txt")


@pytest.mark.browser
def test_files_can_be_picked_or_pasted_and_removed(notes) -> None:
    page, base, data = notes
    page.get_by_label("Draft text", exact=True).fill("with files")
    page.locator("#attach-input").set_input_files([
        {"name": "a.txt", "mimeType": "text/plain", "buffer": b"aaa"},
        {"name": "b.txt", "mimeType": "text/plain", "buffer": b"bbbb"},
    ])
    expect(page.locator(".attachment.stored")).to_have_count(2)
    assert page.evaluate(PASTE_PICTURE) is True
    expect(page.locator(".attachment.stored")).to_have_count(3)
    [draft] = page.request.get(base + "/api/drafts").json()["drafts"]
    assert [item["name"] for item in draft["attachments"]] == ["a.txt", "b.txt", "pasted.png"]
    assert draft["body"] == "with files"

    page.get_by_role("button", name="Remove b.txt", exact=True).click()
    expect(page.locator(".attachment.stored")).to_have_count(2)
    [draft] = page.request.get(base + "/api/drafts").json()["drafts"]
    assert [item["name"] for item in draft["attachments"]] == ["a.txt", "pasted.png"]
    assert sorted(path.name for folder in (data / "attachments").iterdir() for path in folder.iterdir()) == ["a.txt", "pasted.png"]

    # Pasting only text is left to the note.
    page.get_by_label("Draft text", exact=True).focus()
    assert page.evaluate("""() => {
      const transfer = new DataTransfer(); transfer.setData('text/plain', 'just words');
      const event = new ClipboardEvent('paste', { clipboardData: transfer, bubbles: true, cancelable: true });
      document.querySelector('#draft-text').dispatchEvent(event); return event.defaultPrevented; }""") is False


@pytest.mark.browser
def test_a_file_over_the_limit_is_refused_with_the_reason_and_the_message_can_be_dismissed(notes) -> None:
    page, base, _ = notes
    # Built inside the page, so the test itself never moves 26 MB through the browser driver.
    page.evaluate("""() => {
      const input = document.querySelector('#attach-input');
      const transfer = new DataTransfer();
      transfer.items.add(new File([new ArrayBuffer(26 * 1024 * 1024)], 'huge.bin', { type: 'application/octet-stream' }));
      input.files = transfer.files;
      input.dispatchEvent(new Event('change', { bubbles: true }));
    }""")
    failed = page.locator(".attachment.failed")
    expect(failed).to_contain_text("huge.bin")
    expect(failed).to_contain_text("25 MB")
    page.get_by_role("button", name="Dismiss huge.bin", exact=True).click()
    expect(page.locator(".attachment")).to_have_count(0)


@pytest.mark.browser
def test_files_are_ignored_where_they_cannot_be_attached_and_the_page_stays_put(notes) -> None:
    page, base, _ = notes
    page.locator("#drafts-button").click()
    drop(page, "#draft-list", [("stray.txt", "x")])
    assert page.url == base + "/"
    assert page.request.get(base + "/api/drafts").json()["drafts"] == []
    expect(page.locator(".attachment")).to_have_count(0)


@pytest.mark.browser
def test_a_sent_note_shows_its_files_read_only_until_they_are_confirmed(notes) -> None:
    page, base, _ = notes
    page.get_by_label("Draft text", exact=True).fill("Please read")
    drop(page, "#draft-text", [("brief.txt", "the brief")])
    expect(page.locator(".attachment.stored")).to_have_count(1)
    [draft] = page.request.get(base + "/api/drafts").json()["drafts"]
    sent = page.request.post(base + "/api/fire", data={
        "draft_id": draft["id"], "destination": {"mode": "follow-up", "chat_id": "chat-1", "machine": "test"}})
    assert sent.status == 202 and [item["name"] for item in sent.json()["attachments"]] == ["brief.txt"]
    runner.set_action(sent.json()["id"], "attention", error="Chat refused the message")
    page.reload()
    page.locator("#fired-button").click()
    page.locator(".fired-row").first.click()
    chip = page.locator(".attachment.stored")
    expect(chip).to_contain_text("brief.txt")
    expect(chip.locator("button")).to_have_count(0)
    expect(page.locator("#fired-info")).to_contain_text("kept here until the chat confirms it")
    assert page.request.get(base + f"/api/attachments/{draft['attachments'][0]['id']}").text() == "the brief"
