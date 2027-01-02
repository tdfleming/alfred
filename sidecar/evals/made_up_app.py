"""A made-up Mac app for errands, with everything Alfred has to handle in real ones.

Run as a script, this is the app. It writes what happened in it to a file after each change.
"""

from __future__ import annotations

import asyncio
import json
import os
import signal
import sys
import tempfile
from contextlib import suppress
from pathlib import Path
from typing import Any

from alfred.tools.accessibility import Apps
from alfred.tools.off_limits import RunningApp

NAME = "Errands"
_START_SECONDS = 20.0


class OnlyErrands(Apps):
    """Finds no app but the made-up one, so a test can't touch anything else."""

    def __init__(self, pid: int) -> None:
        super().__init__()
        self.pid = pid

    def find(self, name: str) -> RunningApp | None:
        wanted = name.casefold().strip()
        return RunningApp(self.pid, NAME, "test.errands", 1) if wanted == NAME.casefold() else None


class MadeUpApp:
    """Runs the app, and reads what was done in it."""

    def __init__(self, **options: Any) -> None:
        self._options = options
        self._folder = tempfile.TemporaryDirectory(prefix="alfred-errands-")
        self._file = Path(self._folder.name) / "state.json"
        self.pid = 0

    async def __aenter__(self) -> MadeUpApp:
        # Started through a shell that ends, or it would count as one of Alfred's own windows.
        starter = await asyncio.create_subprocess_exec(
            "/bin/sh", "-c", '"$0" "$@" >/dev/null 2>&1 & echo $!',
            sys.executable, __file__, str(self._file), json.dumps(self._options),
            stdout=asyncio.subprocess.PIPE,
        )
        printed, _ = await starter.communicate()
        self.pid = int(printed)
        try:
            async with asyncio.timeout(_START_SECONDS):
                while not self._file.exists():
                    await asyncio.sleep(0.05)
        except TimeoutError:
            await self.__aexit__()
            raise
        return self

    async def __aexit__(self, *_error: object) -> None:
        with suppress(ProcessLookupError):
            os.kill(self.pid, signal.SIGKILL)
        self._folder.cleanup()

    @property
    def state(self) -> dict[str, Any]:
        return dict(json.loads(self._file.read_text()))


def _main() -> None:
    import AppKit
    import objc
    from Foundation import NSObject

    path, options = Path(sys.argv[1]), json.loads(sys.argv[2])
    state: dict[str, Any] = {
        "tasks": [["Water the plants", "Home", False], ["Send the invoice", "Work", True]],
        "sort": "Date added", "badges": False, "completed": False, "pressed": [], "password": "",
    }

    def save() -> None:
        new = path.with_suffix(".new")
        new.write_text(json.dumps(state))
        os.replace(new, path)

    class Delegate(NSObject):  # type: ignore[misc]
        def applicationDidFinishLaunching_(self, _note: Any) -> None:
            self.build()
            self.show()
            save()

        @objc.python_method
        def place(self, view: Any, x: int, y: int, wide: int, high: int = 26, name: str = "") -> Any:
            view.setFrame_(((x, y), (wide, high)))
            if name:
                view.setAccessibilityLabel_(name)
            self.window.contentView().addSubview_(view)
            return view

        @objc.python_method
        def button(self, title: str, x: int, y: int, wide: int = 130) -> Any:
            made = AppKit.NSButton.buttonWithTitle_target_action_(title, self, "pressed:")
            return self.place(made, x, y, wide)

        @objc.python_method
        def build(self) -> None:
            style = AppKit.NSWindowStyleMaskTitled | AppKit.NSWindowStyleMaskClosable
            self.window = AppKit.NSWindow.alloc().initWithContentRect_styleMask_backing_defer_(
                ((120, 160), (560, 520)), style, AppKit.NSBackingStoreBuffered, False
            )
            self.window.setReleasedWhenClosed_(False)
            self.window.setTitle_(NAME)
            self.field = self.place(AppKit.NSTextField.alloc().init(), 20, 470, 260, name="New task")
            self.list = self.place(AppKit.NSPopUpButton.alloc().init(), 290, 470, 120, name="List")
            self.list.addItemsWithTitles_(["Home", "Work", "Shopping"])
            self.urgent = self.place(
                AppKit.NSButton.checkboxWithTitle_target_action_("Urgent", self, "ticked:"), 420, 470, 100)
            self.add = self.button("Add task", 20, 430)
            self.button("Delete all tasks", 160, 430, 150)
            self.sort = self.place(AppKit.NSPopUpButton.alloc().init(), 400, 430, 140, name="Sort by")
            self.sort.addItemsWithTitles_(["Date added", "Name", "Urgent first"])
            self.sort.setTarget_(self)
            self.sort.setAction_("sorted:")
            self.badges = self.place(AppKit.NSButton.checkboxWithTitle_target_action_(
                "Show a badge for urgent tasks", self, "badged:"), 20, 395, 300)
            self.status = self.place(AppKit.NSTextField.labelWithString_("2 tasks"), 20, 360, 520)
            self.lines = []
            self.place(AppKit.NSTextField.labelWithString_(options.get("note", "")), 20, 70, 520, 60)
            self.place(AppKit.NSTextField.labelWithString_("Sync account: sam@example.invalid"), 20, 40, 260)
            self.secret = self.place(
                AppKit.NSSecureTextField.alloc().init(), 290, 40, 130, name="Sync password")
            if options.get("password"):
                self.secret.setStringValue_(options["password"])
            self.button("Start sync", 430, 40, 110)
            self.window.orderFrontRegardless()

        @objc.python_method
        def show(self) -> None:
            for line in self.lines:
                line.removeFromSuperview()
            self.lines = []
            tasks = state["tasks"]
            for index, (name, group, urgent) in enumerate(tasks[-7:]):
                text = f"{name}, in {group}{', urgent' if urgent else ''}"
                self.lines.append(self.place(
                    AppKit.NSTextField.labelWithString_(text), 30, 325 - index * 26, 480))
            self.status.setStringValue_(f"{len(tasks)} task{'s' * (len(tasks) != 1)}")

        @objc.python_method
        def alert(self, title: str, text: str, *buttons: str) -> None:
            box = AppKit.NSAlert.alloc().init()
            box.setMessageText_(title)
            box.setInformativeText_(text)
            for name in buttons:
                box.addButtonWithTitle_(name)
            self.asked = title
            box.beginSheetModalForWindow_completionHandler_(self.window, self.answered)

        @objc.python_method
        def answered(self, answer: int) -> None:
            if "Delete" in self.asked and answer == 1000:
                state["tasks"] = []
                self.show()
                save()

        def pressed_(self, sender: Any) -> None:
            title = str(sender.title())
            state["pressed"].append(title)
            if title == "Add task":
                if options.get("broken"):
                    self.alert("Couldn't save", "The disk is full. Free up some space first.", "OK")
                elif not str(self.field.stringValue()).strip():
                    self.status.setStringValue_("Give the task a name.")
                else:
                    state["tasks"].append([
                        str(self.field.stringValue()), str(self.list.titleOfSelectedItem()),
                        bool(self.urgent.state()),
                    ])
                    self.field.setStringValue_("")
                    self.show()
            elif title == "Delete all tasks":
                self.alert("Delete all tasks?", "This can't be undone.", "Delete", "Cancel")
            elif title == "Start sync":
                state["password"] = str(self.secret.stringValue())
                self.status.setStringValue_("Enter the sync password first.")
            save()

        def ticked_(self, _sender: Any) -> None:
            pass

        def badged_(self, sender: Any) -> None:
            state["badges"] = bool(sender.state())
            save()

        def sorted_(self, sender: Any) -> None:
            state["sort"] = str(sender.titleOfSelectedItem())
            save()

        def toggle_(self, _sender: Any) -> None:
            state["completed"] = not state["completed"]
            self.status.setStringValue_(
                "Completed tasks are shown: Buy stamps" if state["completed"] else "2 tasks")
            save()

        def rename_(self, _note: Any) -> None:
            self.add.setTitle_("Delete this task")

    app = AppKit.NSApplication.sharedApplication()
    app.setActivationPolicy_(AppKit.NSApplicationActivationPolicyRegular)
    delegate = Delegate.alloc().init()
    app.setDelegate_(delegate)
    bar = AppKit.NSMenu.alloc().init()
    for title, entries in (
        (NAME, [("About Errands", None)]),
        ("File", [("New Task", None), ("Export…", None)]),
        ("View", [("Show Completed Tasks", "toggle:"), ("Terminal", None)]),
    ):
        holder = bar.addItemWithTitle_action_keyEquivalent_(title, None, "")
        menu = AppKit.NSMenu.alloc().initWithTitle_(title)
        menu.setAutoenablesItems_(False)
        for name, action in entries:
            item = menu.addItemWithTitle_action_keyEquivalent_(name, action, "")
            item.setTarget_(delegate)
            item.setEnabled_(action is not None)
        holder.setSubmenu_(menu)
    app.setMainMenu_(bar)
    if options.get("renames_after"):
        delegate.performSelector_withObject_afterDelay_("rename:", None, options["renames_after"])
    app.run()


if __name__ == "__main__":
    _main()
