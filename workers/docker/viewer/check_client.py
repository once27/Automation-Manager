"""check_viewer.py's operator: noVNC's own page in a headless browser.

Runs in the worker image, on the viewer's network. It takes one command a line on
stdin, as JSON, and answers each with a line. The password arrives only that way.
"""

import json
import sys
from typing import Any

from playwright.sync_api import Page, sync_playwright

_CONNECTED = "document.documentElement.classList.contains('noVNC_connected')"
# The password prompt, or noVNC's error where the server closed before asking.
_ANSWERED = """() => {
  const prompt = document.getElementById('noVNC_password_input');
  const status = document.getElementById('noVNC_status').classList;
  return (prompt && prompt.checkVisibility({visibilityProperty: true}))
    || status.contains('noVNC_status_error');
}"""
_COUNT = """color => {
  const canvas = document.querySelector('#noVNC_container canvas');
  if (!canvas || !canvas.width) return 0;
  const data = canvas.getContext('2d')
    .getImageData(0, 0, canvas.width, canvas.height).data;
  const [r, g, b] = [0, 2, 4].map(i => parseInt(color.slice(i, i + 2), 16));
  let count = 0;
  for (let i = 0; i < data.length; i += 4)
    if (Math.abs(data[i] - r) < 8 && Math.abs(data[i + 1] - g) < 8
        && Math.abs(data[i + 2] - b) < 8) count++;
  return count;
}"""


def state(page: Page) -> dict[str, Any]:
    return {"connected": page.evaluate(_CONNECTED), "title": page.title()}


def connect(page: Page, url: str, password: "str | None") -> dict[str, Any]:
    page.goto("about:blank")
    page.goto(url)
    page.wait_for_function(_ANSWERED, timeout=20000)
    if not page.is_visible("#noVNC_password_input"):
        return state(page) | {"asked": False}
    if password is not None:
        page.fill("#noVNC_password_input", password)
        page.click("#noVNC_credentials_button")
    for _ in range(30):
        if page.evaluate(_CONNECTED):
            break
        page.wait_for_timeout(100)
    return state(page) | {"asked": True}


def send_input(page: Page) -> None:
    """Everything an operator could send: pointer, keys and a clipboard."""
    box = page.locator("#noVNC_container canvas").bounding_box()
    assert box is not None
    x, y = box["x"] + box["width"] / 2, box["y"] + box["height"] / 2
    for step in range(5):
        page.mouse.move(x + step * 10, y + step * 10)
        page.wait_for_timeout(50)
    page.mouse.click(x, y)
    page.keyboard.type("typed")
    page.evaluate(
        "() => { const box = document.getElementById('noVNC_clipboard_text');"
        " box.value = 'from-the-operator';"
        " box.dispatchEvent(new Event('change')); }"
    )


def main() -> None:
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch()
        page = browser.new_page(viewport={"width": 1280, "height": 800})
        for line in sys.stdin:
            command = json.loads(line)
            answer: dict[str, Any] = {}
            try:
                match command["do"]:
                    case "connect":
                        answer = connect(page, command["url"], command["password"])
                    case "state":
                        answer = state(page)
                    case "count":
                        answer = {"count": page.evaluate(_COUNT, command["color"])}
                    case "input":
                        send_input(page)
                    case _:
                        raise ValueError(command["do"])
            except Exception as error:  # noqa: BLE001
                answer = {"error": str(error)}
            page.wait_for_timeout(50)
            print(json.dumps(answer), flush=True)
        browser.close()


if __name__ == "__main__":
    main()
