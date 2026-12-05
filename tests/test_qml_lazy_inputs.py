"""Qt text inputs keep their paste state in sync with the system clipboard and
read foreign text without a size or time limit. The plugin therefore uses no
Qt text input at all: components/PlainField.qml draws its own text and pastes
through one bounded wl-paste. The panel content, the settings view, the entry
editor and the picker lists are additionally created only while shown. These
checks pin that structure."""

import re
import unittest
from pathlib import Path

UI = Path(__file__).resolve().parents[1] / "src" / "ui"
FIELD = re.compile(r"(?<![A-Za-z])(Ui\.)?(TextField|TextInput|TextEdit|TextArea|SpinBox|NumberField)\s*\{|QQC\.\w*(TextField|SpinBox)")


def src(rel):
    return (UI / rel).read_text()


class LazyInputs(unittest.TestCase):
    def test_no_qt_text_input_anywhere(self):
        found = []
        for qml in sorted(UI.parent.rglob("*.qml")):
            if FIELD.search(qml.read_text()):
                found.append(str(qml.relative_to(UI.parent)))
        self.assertEqual(found, [], "use components/PlainField.qml, never a Qt text input")

    def test_no_editable_combo_or_input_hint_properties(self):
        for qml in UI.parent.rglob("*.qml"):
            text = qml.read_text()
            self.assertNotRegex(text, r"editable:\s*true", str(qml))
            self.assertNotRegex(text, r"\bTextInput\.", str(qml))

    def test_paste_is_bounded(self):
        field = src("components/PlainField.qml")
        self.assertIn("timeout -k 1 2 wl-paste", field)
        self.assertIn("head -c", field)
        self.assertNotRegex(field, r"Clipboard|clipboard\.")

    def test_panel_has_no_field_of_its_own(self):
        self.assertIsNone(FIELD.search(src("Panel.qml")))

    def test_panel_content_exists_only_while_the_popup_is_visible(self):
        panel = src("Panel.qml")
        m = re.search(r"Loader\s*\{\s*id: contentLoader\b(.*?)sourceComponent", panel, re.S)
        self.assertIsNotNone(m, "panel content must be behind contentLoader")
        self.assertRegex(m.group(1), r"active:\s*panel\.visible")
        # the whole layout lives inside that loader, after its sourceComponent
        self.assertGreater(panel.index("id: layout"), panel.index("id: contentLoader"))

    def test_settings_and_editor_are_created_on_demand(self):
        panel = src("Panel.qml")
        self.assertRegex(panel, r"id: settingsLoader[\s\S]*?active:\s*root\.showSettings[\s\S]*?sourceComponent:\s*SettingsView")
        self.assertRegex(panel, r"id: editorLoader[\s\S]*?active:\s*false[\s\S]*?sourceComponent:\s*EntryEditor")
        # never declared directly (that would create their fields up front)
        self.assertIsNone(re.search(r"^\s*(SettingsView|EntryEditor)\s*\{", panel, re.M))

    def test_picker_list_is_created_only_while_showing(self):
        picker = src("components/PickerPopup.qml")
        self.assertRegex(picker, r"contentItem:\s*Loader\s*\{[\s\S]*?active:\s*root\.visible")
        head = picker.split("contentItem:")[0]
        self.assertIsNone(FIELD.search(head))


class BoundedShellReads(unittest.TestCase):
    """Everything the shell process reads from outside is capped and time-limited."""

    def test_file_views_only_watch(self):
        for qml in UI.parent.rglob("*.qml"):
            text = qml.read_text()
            for m in re.finditer(r"FileView\s*\{(.*?)\n\s*\}", text, re.S):
                self.assertRegex(m.group(1), r"preload:\s*false", f"{qml}: FileView must not read")
                self.assertNotRegex(m.group(1), r"(?<!root\.)reload\(\)|text\(\)|data\(\)", str(qml))
        self.assertNotRegex((UI.parent / "Service.qml").read_text(), r"\bFileView\s*\{")

    def test_cache_reads_are_capped_and_timed(self):
        bounded = src("BoundedFile.qml")
        self.assertIn('"timeout", "-k", "1", "5", "head", "-c"', bounded)
        self.assertRegex(bounded, r"bytes <= root\.maxBytes")

    def test_backend_output_is_capped(self):
        backend = src("Backend.qml")
        # both streams pass through head -c before the shell buffers them
        self.assertIn("2>&1 1>&3 3>&- | head -c ' + (root.maxErr + 1)", backend)
        self.assertIn("3>&1 | head -c ' + (root.maxOut + 1)", backend)
        self.assertRegex(backend, r"var oversized = ")
        self.assertRegex(backend, r"raw = oversized \? \"\"")

    def test_backend_kills_worker_process_group_and_handles_start_failure(self):
        backend = src("Backend.qml")
        self.assertIn('"timeout", "-k", "5"', backend)
        self.assertIn("collector.startFailed = true", backend)
        self.assertIn("onRunningChanged:", backend)

    def test_service_binds_writes_to_originating_account(self):
        service = (UI.parent / "Service.qml").read_text()
        self.assertIn("if (!root.signedIn || root.accountId === null)", service)
        self.assertIn('list.splice(1, 0, "--account", String(root.accountId))', service)
        self.assertIn('function toggle(): string { return root.toggle() ? "ok" : "error" }', service)

    def test_field_logic_avoids_unsupported_regex(self):
        # Qt's V4 engine lacks Unicode property escapes; Deno would hide that.
        logic = src("FieldLogic.js")
        self.assertNotIn("\\p{", logic)
        self.assertNotRegex(logic, r"/[a-z]*u[a-z]*\.test|/u\b")

    def test_only_known_processes_read_output(self):
        readers = sorted(str(q.relative_to(UI.parent)) for q in UI.parent.rglob("*.qml")
                         if "StdioCollector" in q.read_text())
        self.assertEqual(readers, ["ui/Backend.qml", "ui/BoundedFile.qml", "ui/components/PlainField.qml"])


class WlCopyWrites(unittest.TestCase):
    def test_copied_text_never_goes_on_a_command_line(self):
        """wl-copy outlives the copy to serve the selection, so text passed as an
        argument would sit in /proc/<pid>/cmdline for other local accounts."""
        offenders = [str(q.relative_to(UI.parent)) for q in UI.parent.rglob("*.qml")
                     if "wl-copy" in q.read_text() and q.name != "WlCopy.qml"]
        self.assertEqual(offenders, [], "copy through components/WlCopy.qml (stdin)")
        helper = src("components/WlCopy.qml")
        self.assertRegex(helper, r"write\(root\._text\)")
        self.assertIn("stdinEnabled = false", helper)
        self.assertIn("head -c", helper)


class ArgvStaysPrivate(unittest.TestCase):
    def test_cli_arguments_go_on_stdin(self):
        """Descriptions and tag names reach the CLI on stdin, not as arguments
        that any local account could read from /proc/<pid>/cmdline."""
        backend = src("Backend.qml")
        self.assertIn('python3 "$0" --argv-stdin', backend)
        self.assertNotIn('"$@"', backend)
        self.assertNotRegex(backend, r"root\.cliPath\]\.concat")
        self.assertIn("JSON.stringify(current.args)", backend)
        self.assertIn("stdinEnabled = false", backend)


def calls(text, name):
    """Argument text of every ``name(...)`` call (balanced parentheses)."""
    out, i = [], 0
    while (i := text.find(name + "(", i)) != -1:
        depth, j = 0, i + len(name)
        while j < len(text):
            depth += {"(": 1, ")": -1}.get(text[j], 0)
            if depth == 0:
                break
            j += 1
        out.append(text[i + len(name) + 1:j])
        i = j
    return out


PRIVATE = re.compile(r"description|projectName|clientName|tag|token|details|text\b")


class ProcessArgumentsStayPublic(unittest.TestCase):
    """Anything on a command line is readable by every local account through
    /proc/<pid>/cmdline, so no process gets entry text or secrets as arguments."""

    def test_spawned_commands_carry_no_private_text(self):
        for qml in UI.parent.rglob("*.qml"):
            text = qml.read_text()
            for name in ("execArgv", "execDetached"):
                for args in calls(text, name):
                    self.assertNotRegex(args, PRIVATE, f"{qml.name}: {name}({args})")

    def test_notifications_carry_no_entry_text(self):
        # notify() runs omarchy-notification-send, i.e. busctl with the text as arguments
        service = (UI.parent / "Service.qml").read_text()
        bar = (UI.parent / "BarWidget.qml").read_text()
        for qml, text in (("Service.qml", service), ("BarWidget.qml", bar)):
            for args in calls(text, "notify"):
                if args.startswith("glyph"):
                    continue                    # the definition
                self.assertNotRegex(args, PRIVATE, f"{qml}: notify({args})")
        totals = bar[bar.index("function showTotals"):]
        totals = totals[:totals.index("\n  }\n")]
        code = "\n".join(line.split("//")[0] for line in totals.splitlines())
        self.assertNotRegex(code, PRIVATE)


if __name__ == "__main__":
    unittest.main()
