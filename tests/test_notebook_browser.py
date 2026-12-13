from __future__ import annotations

import base64
import json
import os
import re
import socket
import sys
import threading
import time
from collections.abc import Iterator
from contextlib import closing
from pathlib import Path
from typing import Any

import pytest
import uvicorn

playwright = pytest.importorskip("playwright.sync_api")

from kedi_notebook.host_environment import PreparedHostEnvironment  # noqa: E402
from kedi_notebook.secrets import NotebookSecretStore  # noqa: E402
from kedi_notebook.server import create_app  # noqa: E402

STATIC = Path(__file__).resolve().parents[1] / "src" / "kedi_notebook" / "static"
_MONACO = re.search(
    r"https://cdn\.jsdelivr\.net/npm/monaco-editor@[^/]+/min/",
    (STATIC / "notebook" / "index.html").read_text(encoding="utf-8"),
)
assert _MONACO is not None
MONACO_CDN = _MONACO.group(0)


@pytest.fixture(autouse=True)
def _local_monaco(monkeypatch: pytest.MonkeyPatch) -> None:
    """Serve the pinned Monaco from KEDI_NOTEBOOK_MONACO_DIR when it is set.

    The page loads Monaco from jsDelivr. Where that CDN cannot be reached (offline, a proxy
    that intercepts TLS), point KEDI_NOTEBOOK_MONACO_DIR at the same version's npm package
    (``npm pack monaco-editor@<version>``, unpacked) and the browser tests run on it.
    """

    directory = os.environ.get("KEDI_NOTEBOOK_MONACO_DIR")
    if not directory:
        return
    root = (Path(directory) / "min").resolve()
    new_page = playwright.Browser.new_page

    def serve(route: Any) -> None:
        relative = route.request.url[len(MONACO_CDN) :].split("?")[0]
        path = (root / relative).resolve()
        if path.is_relative_to(root) and path.is_file():
            route.fulfill(path=path, headers={"Access-Control-Allow-Origin": "*"})
        else:
            route.abort()

    def routed(self: Any, *args: Any, **kwargs: Any) -> Any:
        page = new_page(self, *args, **kwargs)
        page.route(f"{MONACO_CDN}**", serve)
        return page

    monkeypatch.setattr(playwright.Browser, "new_page", routed)


class _PassthroughHostEnvironment:
    def prepare(
        self,
        *,
        executable: str,
        version: str,
        cwd: Path,
    ) -> PreparedHostEnvironment:
        del version, cwd
        python = Path(executable)
        return PreparedHostEnvironment(executable, str(python.parent.parent))


@pytest.fixture
def notebook_url(tmp_path: Path) -> Iterator[str]:
    app = create_app(
        cwd=tmp_path,
        explicit_pythons=[sys.executable],
        host_environment=_PassthroughHostEnvironment(),
        secret_store=NotebookSecretStore(tmp_path / "secrets.json"),
    )
    config = uvicorn.Config(app, log_level="error")
    server = uvicorn.Server(config)
    with closing(socket.socket()) as listener:
        listener.bind(("127.0.0.1", 0))
        listener.listen()
        port = listener.getsockname()[1]
        thread = threading.Thread(target=server.run, kwargs={"sockets": [listener]})
        thread.start()
        try:
            deadline = time.monotonic() + 5
            while not server.started and thread.is_alive() and time.monotonic() < deadline:
                time.sleep(0.01)
            assert server.started
            yield f"http://127.0.0.1:{port}/notebook/"
        finally:
            server.should_exit = True
            thread.join(timeout=5)


def test_notebook_completion_preserves_marker_and_newline(notebook_url: str) -> None:
    chrome = Path("/Applications/Google Chrome.app/Contents/MacOS/Google Chrome")
    executable = os.environ.get("KEDI_NOTEBOOK_BROWSER")
    if executable is None and chrome.is_file():
        executable = str(chrome)
    with playwright.sync_playwright() as engine:
        browser = engine.chromium.launch(
            headless=True,
            **({"executable_path": executable} if executable else {}),
        )
        try:
            page = browser.new_page()
            page.goto(notebook_url, wait_until="networkidle", timeout=120_000)
            page.wait_for_function("() => !!globalThis.monaco?.editor?.getEditors().length")
            page.evaluate("""() => {
                const editor = monaco.editor.getEditors()[0];
                editor.setValue('  > model');
                editor.setPosition({lineNumber: 1, column: 10});
                editor.focus();
                editor.trigger('test', 'editor.action.triggerSuggest', {});
            }""")
            suggestions = page.locator(".suggest-widget.visible")
            playwright.expect(suggestions).to_be_visible()
            playwright.expect(suggestions).to_contain_text("model")
            page.keyboard.press("Enter")
            page.wait_for_function(
                "() => monaco.editor.getEditors()[0].getValue() === '  > model: '"
            )
            for prefix in ("> model:", "`", "```"):
                page.evaluate("""() => {
                    const editor = monaco.editor.getEditors()[0];
                    editor.setValue('');
                    editor.focus();
                }""")
                page.keyboard.type(prefix, delay=40)
                page.wait_for_timeout(600)
                playwright.expect(suggestions).not_to_be_visible()
                page.keyboard.press("Enter")
                assert page.evaluate("monaco.editor.getEditors()[0].getValue()") == prefix + "\n"
        finally:
            browser.close()


def test_notebook_cell_lifecycle_streaming_and_interrupt(notebook_url: str) -> None:
    chrome = Path("/Applications/Google Chrome.app/Contents/MacOS/Google Chrome")
    executable = os.environ.get("KEDI_NOTEBOOK_BROWSER")
    if executable is None and chrome.is_file():
        executable = str(chrome)

    with playwright.sync_playwright() as engine:
        browser = engine.chromium.launch(
            headless=True,
            **({"executable_path": executable} if executable else {}),
        )
        page = browser.new_page(viewport={"width": 1440, "height": 1000})
        errors: list[str] = []
        page_errors: list[str] = []
        page.on(
            "console",
            lambda message: errors.append(message.text) if message.type == "error" else None,
        )
        page.on("pageerror", lambda error: page_errors.append(str(error)))
        page.goto(notebook_url, wait_until="networkidle", timeout=120_000)

        playwright.expect(page.locator("#manage-secrets")).to_have_text("Secret Manager")
        page.locator("#manage-secrets").click()
        playwright.expect(page.locator("#secret-dialog")).to_be_visible()
        page.locator("#secret-name").fill("KEDI_TEST_VALUE")
        page.locator("#secret-value").fill("browser-secret-value")
        page.locator("#save-secret").click()
        playwright.expect(page.locator("#secret-list")).to_contain_text("KEDI_TEST_VALUE")
        assert page.locator("#secret-value").input_value() == ""
        assert "browser-secret-value" not in page.locator("body").inner_text()
        page.locator("#close-secrets").click()

        host = page.locator('#runtime-select option[data-mode="host"]').first
        page.select_option("#runtime-select", host.get_attribute("value"))
        playwright.expect(page.locator("#manage-packages")).to_be_visible()
        page.locator("#manage-packages").click()
        playwright.expect(page.locator("#package-dialog")).to_be_visible(timeout=30_000)
        playwright.expect(page.locator("#package-list")).to_contain_text("kedi", timeout=30_000)
        assert "Kedi Notebook environment" not in page.locator("#package-environment").inner_text()
        page.locator("#close-packages").click()
        first = page.locator(".cell").first
        assert first.locator(".cell-index").inner_text() == "[1]"

        page.locator("#add-cell").click()
        dependent = page.locator(".cell").nth(1)
        page.evaluate(
            "source => globalThis.monaco.editor.getModels().at(-1).setValue(source)",
            "> show: `len(values)`",
        )
        dependent.locator('button[aria-label="Run cell"]').click()
        playwright.expect(dependent.locator(".error-content")).to_be_visible(timeout=30_000)
        assert (
            page.evaluate(
                """() => {
              const model = globalThis.monaco.editor.getModels().find(
                (candidate) => candidate.getValue() === "> show: `len(values)`",
              );
              return globalThis.monaco.editor.getModelMarkers({
                owner: "kedi-runtime",
                resource: model.uri,
              }).length;
            }"""
            )
            == 1
        )

        first.locator('button[aria-label="Run cell"]').click()
        playwright.expect(first.locator(".output-content")).to_have_text("38", timeout=30_000)
        dependent.locator('button[aria-label="Run cell"]').click()
        playwright.expect(dependent.locator(".output-content")).to_have_text("3", timeout=30_000)
        assert (
            page.evaluate(
                """() => {
              const model = globalThis.monaco.editor.getModels().find(
                (candidate) => candidate.getValue() === "> show: `len(values)`",
              );
              return globalThis.monaco.editor.getModelMarkers({
                owner: "kedi-runtime",
                resource: model.uri,
              }).length;
            }"""
            )
            == 0
        )
        page.once("dialog", lambda dialog: dialog.accept())
        dependent.locator('button[aria-label="Delete cell"]').click()
        playwright.expect(page.locator(".cell")).to_have_count(1)

        assert first.locator(".editor-host").is_visible()

        page.locator("#save-notebook").click()
        playwright.expect(page.locator("#save-dialog")).to_be_visible()
        with page.expect_download() as progress_download:
            page.locator("#save-progress").click()
        progress_path = Path(progress_download.value.path())
        progress_document = json.loads(progress_path.read_text(encoding="utf-8"))
        assert progress_document["version"] == 2
        assert progress_document["saveMode"] == "progress"
        assert progress_document["cells"][0]["progress"]["result"] is None
        assert progress_document["cells"][0]["progress"]["stdout"] == "38\n"
        session_document = json.loads(
            base64.b64decode(progress_document["sessionSnapshot"], validate=True)
        )
        assert session_document["format"] == "kedi.interactive-session"
        assert "browser-secret-value" not in progress_path.read_text(encoding="utf-8")

        page.locator("#save-notebook").click()
        with page.expect_download() as notebook_download:
            page.locator("#save-just-notebook").click()
        notebook_document = json.loads(
            Path(notebook_download.value.path()).read_text(encoding="utf-8")
        )
        assert notebook_document["saveMode"] == "notebook"
        assert "sessionSnapshot" not in notebook_document
        assert "progress" not in notebook_document["cells"][0]

        page.locator("#notebook-file").set_input_files(str(progress_path))
        playwright.expect(page.locator("#save-state")).to_have_text("Opened")
        playwright.expect(page.locator(".cell").first.locator(".output-content")).to_have_text(
            "38",
            timeout=30_000,
        )
        page.evaluate(
            'globalThis.monaco.editor.getModels().at(-1).setValue("> show: `sum(values)`")'
        )
        assert (
            page.evaluate("globalThis.monaco.editor.getModels().at(-1).getValue()")
            == "> show: `sum(values)`"
        )
        restored_run = first.locator('button[aria-label="Run cell"]')
        playwright.expect(restored_run).to_be_enabled()
        restored_run.click()
        playwright.expect(first.locator(".output-content")).to_have_text("10", timeout=30_000)
        page.evaluate(
            "source => globalThis.monaco.editor.getModels().at(-1).setValue(source)",
            "[values: list[int]] = `[2, 3, 5]`\n> show: `sum(value * value for value in values)`",
        )

        first.locator('button[aria-label="Run cell"]').click()
        playwright.expect(first.locator(".output-content")).to_have_text("38", timeout=30_000)
        assert first.locator(".cell-index").inner_text() == "[1]"
        assert page.locator(".cell").count() == 1

        page.select_option("#cell-kind", "terminal")
        page.locator("#add-cell").click()
        terminal = page.locator(".cell.active")
        terminal_id = terminal.get_attribute("data-cell-id")
        terminal = page.locator(f'[data-cell-id="{terminal_id}"]')
        assert first.locator(".editor-host").is_visible()
        assert terminal.locator(".cell-kind-select").input_value() == "terminal"
        terminal.locator(".cell-kind-select").select_option("markdown")
        playwright.expect(terminal.locator(".markdown-editor")).to_be_visible()
        terminal.locator(".cell-kind-select").select_option("terminal")
        page.evaluate('globalThis.monaco.editor.getModels().at(-1).setValue("> show: `41`")')
        first.locator('button[aria-label="Run cell"]').click()
        playwright.expect(first.locator(".output-content")).to_have_text("41", timeout=30_000)
        terminal.locator("textarea").fill("!python -u -c \"print('stream-ok')\"")
        terminal.locator('button[aria-label="Run command"]').click()
        playwright.expect(terminal.locator(".output-content")).to_contain_text(
            "stream-ok",
            timeout=30_000,
        )
        assert terminal.locator("textarea").is_visible()

        terminal.locator('button[aria-label="Move cell up"]').click()
        assert page.locator(".cell").first.locator(".cell-kind-select").input_value() == "terminal"
        page.once("dialog", lambda dialog: dialog.accept())
        page.locator(".cell").first.locator('button[aria-label="Delete cell"]').click()
        playwright.expect(page.locator(".cell")).to_have_count(1)

        first = page.locator(".cell").first
        first.locator('button[aria-label="Hide cell"]').click()
        playwright.expect(first.locator(".cell-hidden-label")).to_have_text("Hidden")
        playwright.expect(first.locator(".editor-host")).to_have_count(0)
        first.locator('button[aria-label="Show cell"]').click()
        playwright.expect(first.locator(".editor-host")).to_be_visible()

        page.evaluate(
            "globalThis.monaco.editor.getModels().at(-1).setValue("
            '"> show: `(__import__(\\"time\\").sleep(30), 1)[1]`"'
            ")"
        )
        first = page.locator(".cell").first
        first.locator('button[aria-label="Run cell"]').click()
        playwright.expect(page.locator("#interrupt-session")).to_be_visible(timeout=10_000)
        playwright.expect(first.locator(".cell-run-button.running")).to_have_attribute(
            "aria-label",
            "Running cell",
        )
        page.locator("#interrupt-session").click()
        playwright.expect(first.locator(".error-content")).to_contain_text(
            "interrupted",
            timeout=10_000,
        )
        playwright.expect(first.locator(".cell-run-button")).to_have_attribute(
            "aria-label",
            "Run cell",
        )

        page.evaluate('globalThis.monaco.editor.getModels().at(-1).setValue("> show: `7`")')
        first.locator('button[aria-label="Run cell"]').click()
        playwright.expect(first.locator(".output-content")).to_have_text("7", timeout=30_000)
        assert not page_errors
        assert not [
            error
            for error in errors
            if "Content Security Policy" in error or "Model is disposed" in error
        ]
        browser.close()


def test_cell_output_appears_while_the_cell_runs(notebook_url: str, tmp_path: Path) -> None:
    chrome = Path("/Applications/Google Chrome.app/Contents/MacOS/Google Chrome")
    executable = os.environ.get("KEDI_NOTEBOOK_BROWSER")
    if executable is None and chrome.is_file():
        executable = str(chrome)
    # The cell waits for the test, which goes on only once the first line is visible:
    # output that arrived with the result would time the cell out instead.
    source = (
        "> show: first\n"
        "```\n"
        "import pathlib, time\n"
        "for _ in range(600):\n"
        "    if pathlib.Path('go').exists():\n"
        "        break\n"
        "    time.sleep(0.05)\n"
        "else:\n"
        "    raise TimeoutError('the first line was not shown while the cell ran')\n"
        "```\n"
        "> show: second"
    )

    with playwright.sync_playwright() as engine:
        browser = engine.chromium.launch(
            headless=True,
            **({"executable_path": executable} if executable else {}),
        )
        try:
            page = browser.new_page()
            page.goto(notebook_url, wait_until="networkidle", timeout=120_000)
            host = page.locator('#runtime-select option[data-mode="host"]').first
            page.select_option("#runtime-select", host.get_attribute("value"))
            page.locator("#add-cell").click()
            cell = page.locator(".cell").nth(1)
            page.evaluate(
                "source => globalThis.monaco.editor.getModels().at(-1).setValue(source)",
                source,
            )
            cell.locator('button[aria-label="Run cell"]').click()
            playwright.expect(cell.locator(".output-content")).to_have_text("first", timeout=30_000)
            playwright.expect(cell).to_have_class(re.compile(r"\brunning\b"))
            (tmp_path / "go").touch()
            playwright.expect(cell.locator(".output-content")).to_have_text(
                "first\nsecond", timeout=30_000
            )
            playwright.expect(cell).to_have_class(re.compile(r"\bsuccess\b"))
        finally:
            browser.close()


def test_browser_runtime_uses_vendored_pyodide(notebook_url: str) -> None:
    chrome = Path("/Applications/Google Chrome.app/Contents/MacOS/Google Chrome")
    executable = os.environ.get("KEDI_NOTEBOOK_BROWSER")
    if executable is None and chrome.is_file():
        executable = str(chrome)

    with playwright.sync_playwright() as engine:
        browser = engine.chromium.launch(
            headless=True,
            **({"executable_path": executable} if executable else {}),
        )
        page = browser.new_page(viewport={"width": 1200, "height": 800})
        external_pyodide_requests: list[str] = []
        page.on(
            "request",
            lambda request: (
                external_pyodide_requests.append(request.url)
                if "cdn.jsdelivr.net/pyodide" in request.url
                else None
            ),
        )
        page.goto(notebook_url, wait_until="networkidle", timeout=120_000)
        cell = page.locator(".cell").first
        run_button = cell.locator('button[aria-label="Run cell"]')
        run_button.click()
        playwright.expect(cell.locator(".output-content")).to_have_text("38", timeout=60_000)

        page.evaluate(
            "source => globalThis.monaco.editor.getModels().at(-1).setValue(source)",
            "```\nnumbers = [2, 3]\n```",
        )
        run_button.click()
        playwright.expect(run_button).to_be_enabled(timeout=60_000)
        page.evaluate(
            "source => globalThis.monaco.editor.getModels().at(-1).setValue(source)",
            "```\nnumbers.append(5)\n```\n> show: `sum(numbers)`",
        )
        run_button.click()
        playwright.expect(cell.locator(".output-content")).to_have_text("10", timeout=60_000)

        page.evaluate(
            "source => globalThis.monaco.editor.getModels().at(-1).setValue(source)",
            "```\ndefer_tools = False\n```\n"
            "> capability: evidence:\n"
            "  > defer: `defer_tools`\n"
            "  > instructions: Cite the supplied evidence.\n"
            "> use: evidence\n> show: Capability ready.\n",
        )
        run_button.click()
        playwright.expect(cell.locator(".output-content")).to_have_text(
            "Capability ready.", timeout=60_000
        )
        page.evaluate(
            "source => globalThis.monaco.editor.getModels().at(-1).setValue(source)",
            "> instructions: New cell guidance.\n> use: evidence\n> show: Capability reused.\n",
        )
        run_button.click()
        playwright.expect(cell.locator(".output-content")).to_have_text(
            "Capability reused.", timeout=60_000
        )

        page.evaluate(
            "source => globalThis.monaco.editor.getModels().at(-1).setValue(source)",
            (
                "> import: filesystem\n"
                '> show: <write_text_file(`"note.txt"`, `"browser value"`)>\n'
                '> show: <read_text_file(`"note.txt"`)>'
            ),
        )
        run_button.click()
        playwright.expect(cell.locator(".output-content").last).to_contain_text(
            "browser value", timeout=60_000
        )

        page.route(
            "**/api/notebook/sessions/*/bridge/response",
            lambda route: route.abort(),
            times=1,
        )
        page.evaluate(
            "source => globalThis.monaco.editor.getModels().at(-1).setValue(source)",
            "> show: `7`",
        )
        run_button.click()
        playwright.expect(cell.locator(".error-content")).to_be_visible(timeout=15_000)
        playwright.expect(run_button).to_be_enabled(timeout=15_000)
        run_button.click()
        playwright.expect(cell.locator(".output-content")).to_have_text("7", timeout=60_000)

        assert external_pyodide_requests == []
        browser.close()


def test_browser_python_calls_kedi_procedures(notebook_url: str) -> None:
    chrome = Path("/Applications/Google Chrome.app/Contents/MacOS/Google Chrome")
    executable = os.environ.get("KEDI_NOTEBOOK_BROWSER")
    if executable is None and chrome.is_file():
        executable = str(chrome)

    with playwright.sync_playwright() as engine:
        browser = engine.chromium.launch(
            headless=True,
            **({"executable_path": executable} if executable else {}),
        )
        page = browser.new_page(viewport={"width": 1200, "height": 800})
        page.goto(notebook_url, wait_until="networkidle", timeout=120_000)
        cell = page.locator(".cell").first
        run_button = cell.locator('button[aria-label="Run cell"]')
        output = cell.locator(".output-content").last

        def run(source: str) -> None:
            page.evaluate(
                "source => globalThis.monaco.editor.getModels().at(-1).setValue(source)",
                source,
            )
            run_button.click()

        run("[base: int] = `40`\n@add_two() -> int:\n  = `base + 2`\n\n> show: `add_two()`")
        playwright.expect(output).to_have_text("42", timeout=60_000)
        run(
            "[count: int] = `0`\n@bump() -> int:\n  [count] := `count + 1`\n  = `count`\n\n"
            "> show: `[bump() + bump(), count]`"
        )
        playwright.expect(output).to_have_text("[3, 0]", timeout=60_000)
        run("> show: `count`")
        playwright.expect(output).to_have_text("2", timeout=60_000)
        run(
            "@loud() -> int:\n  `print('inside')`\n  = `1`\n\n"
            "```\nlocal = 5\nprint('before')\nloud()\nprint('after', local, base)\n```"
        )
        playwright.expect(output).to_have_text("before\ninside\nafter 5 40", timeout=60_000)
        run("@boom() -> int:\n  = `1 // 0`\n\n> show: `boom()`")
        playwright.expect(cell.locator(".error-content")).to_contain_text(
            "ZeroDivisionError:", timeout=60_000
        )
        run("> show: `add_two()`")
        playwright.expect(output).to_have_text("42", timeout=60_000)
        browser.close()


def test_adding_cells_during_execution_keeps_running_cell_and_editor(notebook_url: str) -> None:
    chrome = Path("/Applications/Google Chrome.app/Contents/MacOS/Google Chrome")
    executable = os.environ.get("KEDI_NOTEBOOK_BROWSER")
    if executable is None and chrome.is_file():
        executable = str(chrome)

    with playwright.sync_playwright() as engine:
        browser = engine.chromium.launch(
            headless=True,
            **({"executable_path": executable} if executable else {}),
        )
        page = browser.new_page(viewport={"width": 1200, "height": 800})
        page.goto(notebook_url, wait_until="networkidle", timeout=120_000)
        host = page.locator('#runtime-select option[data-mode="host"]').first
        page.select_option("#runtime-select", host.get_attribute("value"))
        first = page.locator(".cell").first
        page.wait_for_function(
            "() => !!globalThis.monaco?.editor?.getModels().length",
            timeout=60_000,
        )
        page.evaluate(
            "source => globalThis.monaco.editor.getModels().at(-1).setValue(source)",
            "> show: `(__import__('time').sleep(2), 42)[1]`",
        )
        model_uri = page.evaluate("globalThis.monaco.editor.getModels().at(-1).uri.toString()")
        first.locator('button[aria-label="Run cell"]').click()
        playwright.expect(first.locator(".cell-run-button.running")).to_be_visible()

        first_id = first.get_attribute("data-cell-id")
        page.locator("#new-notebook").click()
        playwright.expect(page.locator("#toast")).to_contain_text("Wait for the active operation")
        assert first.get_attribute("data-cell-id") == first_id

        page.locator("#add-cell").click()
        page.locator("#add-cell").click()
        playwright.expect(page.locator(".cell")).to_have_count(3)
        assert page.evaluate(
            "uri => globalThis.monaco.editor.getModels()"
            ".some(model => model.uri.toString() === uri)",
            model_uri,
        )
        assert first.locator(".cell-index").inner_text() == "[1]"
        assert page.locator(".cell").last.locator(".cell-index").inner_text() == "[3]"
        page.evaluate(
            "source => globalThis.monaco.editor.getModels().at(-1).setValue(source)",
            "> show: `99`",
        )
        playwright.expect(first.locator(".output-content")).to_have_text("42", timeout=30_000)
        playwright.expect(first.locator('button[aria-label="Run cell"]')).to_be_enabled()
        last = page.locator(".cell").last
        playwright.expect(last.locator(".editor-host")).to_be_visible()
        last.locator('button[aria-label="Run cell"]').click()
        playwright.expect(last.locator(".output-content")).to_have_text("99", timeout=30_000)
        page.route(
            "**/api/notebook/sessions/*/cells/execute",
            lambda route: route.abort(),
            times=1,
        )
        page.evaluate(
            "source => globalThis.monaco.editor.getModels().at(-1).setValue(source)",
            "> show: `11`",
        )
        last.locator('button[aria-label="Run cell"]').click()
        playwright.expect(last.locator(".error-content")).to_be_visible(timeout=15_000)
        playwright.expect(last.locator('button[aria-label="Run cell"]')).to_be_enabled()
        last.locator('button[aria-label="Run cell"]').click()
        playwright.expect(last.locator(".output-content")).to_have_text("11", timeout=30_000)
        assert page.locator(".cell.active").count() == 1
        browser.close()


def test_media_values_preview_and_cross_the_host_bridge(notebook_url: str, tmp_path: Path) -> None:
    chrome = Path("/Applications/Google Chrome.app/Contents/MacOS/Google Chrome")
    executable = os.environ.get("KEDI_NOTEBOOK_BROWSER")
    if executable is None and chrome.is_file():
        executable = str(chrome)
    png = (
        "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAIAAACQd1PeAAAADElEQVR4nGP4z8AAAAMBAQDJ/"
        "pLvAAAAAElFTkSuQmCC"
    )
    wav = base64.b64encode(
        b"RIFF$\x00\x00\x00WAVEfmt \x10\x00\x00\x00\x01\x00\x01\x00@\x1f\x00\x00\x80>\x00\x00"
        b"\x02\x00\x10\x00data\x00\x00\x00\x00"
    ).decode()

    with playwright.sync_playwright() as engine:
        browser = engine.chromium.launch(
            headless=True,
            **({"executable_path": executable} if executable else {}),
        )
        page = browser.new_page(viewport={"width": 1200, "height": 800})
        page_errors: list[str] = []
        page.on("pageerror", lambda error: page_errors.append(str(error)))
        page.goto(notebook_url, wait_until="networkidle", timeout=120_000)
        host = page.locator('#runtime-select option[data-mode="host"]').first
        page.select_option("#runtime-select", host.get_attribute("value"))
        cell = page.locator(".cell").first
        run_button = cell.locator('button[aria-label="Run cell"]')
        image = cell.locator("figure.media-result img")

        def run(source: str) -> None:
            page.evaluate(
                "source => globalThis.monaco.editor.getModels().at(-1).setValue(source)",
                source,
            )
            run_button.click()

        # A media value made in the worker Python reaches Kedi and shows as a preview;
        # printed text stays in the output above it.
        run(
            "> import: media\n"
            f'[photo: Image] = `image("data:image/png;base64,{png}")`\n'
            "> show: before\n"
            "> show: `photo`\n"
            "> show: `1 + 1`"
        )
        playwright.expect(image).to_be_visible(timeout=60_000)
        assert image.get_attribute("src") == f"data:image/png;base64,{png}"
        playwright.expect(cell.locator("figure.media-result figcaption")).to_contain_text(
            "<image data · image/png"
        )
        playwright.expect(cell.locator("[data-live-output]")).to_have_text("before\n2\n")

        # A later run sends the stored value back to the worker: save() runs there.
        run(
            "> import: media\n"
            "[path] = <save(`photo`, out/cat.png)>\n"
            "> show: <path>\n"
            "> show: `photo`"
        )
        playwright.expect(cell.locator("[data-live-output]")).to_contain_text("out/cat.png")
        playwright.expect(image).to_be_visible(timeout=60_000)
        assert (tmp_path / "out" / "cat.png").read_bytes() == base64.b64decode(png)

        run(
            "> import: media\n"
            f'[clip: Audio] = `audio("data:audio/wav;base64,{wav}")`\n'
            "> show: `clip`"
        )
        audio = cell.locator("figure.media-result audio")
        playwright.expect(audio).to_be_attached(timeout=60_000)
        assert audio.get_attribute("src") == f"data:audio/wav;base64,{wav}"
        assert page_errors == []
        browser.close()


def test_browser_python_function_is_a_tool(notebook_url: str) -> None:
    # The cell from kedi-lang/kedi#362, in the default browser runtime.
    chrome = Path("/Applications/Google Chrome.app/Contents/MacOS/Google Chrome")
    executable = os.environ.get("KEDI_NOTEBOOK_BROWSER")
    if executable is None and chrome.is_file():
        executable = str(chrome)

    with playwright.sync_playwright() as engine:
        browser = engine.chromium.launch(
            headless=True,
            **({"executable_path": executable} if executable else {}),
        )
        page = browser.new_page(viewport={"width": 1200, "height": 800})
        page.goto(notebook_url, wait_until="networkidle", timeout=120_000)
        cell = page.locator(".cell").first
        run_button = cell.locator('button[aria-label="Run cell"]')
        output = cell.locator(".output-content").last

        def run(source: str) -> None:
            page.evaluate(
                "source => globalThis.monaco.editor.getModels().at(-1).setValue(source)",
                source,
            )
            run_button.click()

        agent = (
            "> agent: pydantic\n> model: test\n> approval: allow\n"
            "> artifacts:\n    enabled: false\n"
        )
        run(
            "```\ncalls = []\n\ndef greet(name):\n    calls.append(name)\n"
            "    print(f'Hello {name}')\n```\n\n"
            + agent
            + "\n> capability: advisor:\n  > use: `greet`\n\n> use: advisor\n\n"
            ">> Use advisor to greet Alice\n"
        )
        playwright.expect(output).to_have_text("Hello a", timeout=60_000)
        run("> show: `calls`")
        playwright.expect(output).to_have_text("['a']", timeout=60_000)
        browser.close()


def test_the_plain_editor_runs_cells_when_monaco_cannot_load(notebook_url: str) -> None:
    """Without the Monaco CDN the notebook falls back to a plain editor that still runs cells."""

    chrome = Path("/Applications/Google Chrome.app/Contents/MacOS/Google Chrome")
    executable = os.environ.get("KEDI_NOTEBOOK_BROWSER")
    if executable is None and chrome.is_file():
        executable = str(chrome)
    with playwright.sync_playwright() as engine:
        browser = engine.chromium.launch(
            headless=True,
            **({"executable_path": executable} if executable else {}),
        )
        try:
            page = browser.new_page()
            page.unroute(f"{MONACO_CDN}**")  # drop a local Monaco: this test has none
            page.route(f"{MONACO_CDN}**", lambda route: route.abort())
            page.goto(notebook_url, wait_until="networkidle", timeout=120_000)
            assert page.evaluate("() => globalThis.monaco === undefined")
            host = page.locator('#runtime-select option[data-mode="host"]').first
            page.select_option("#runtime-select", host.get_attribute("value"))
            page.locator("#add-cell").click()
            cell = page.locator(".cell").nth(1)
            editor = cell.locator("textarea.kedi-fallback-editor")
            editor.fill("> show: `40 + 1`")
            cell.locator('button[aria-label="Run cell"]').click()
            playwright.expect(cell.locator(".output-content")).to_have_text("41", timeout=30_000)
            playwright.expect(cell).to_have_class(re.compile(r"\bsuccess\b"))
        finally:
            browser.close()
