"""Headless GUI regression tests backed by real temporary files."""
import os
import tempfile
import time
import unittest
from pathlib import Path

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
try:
    from PySide6.QtCore import QItemSelectionModel, QMimeData, QPointF, Qt, QUrl
    from PySide6.QtGui import QDropEvent
    from PySide6.QtTest import QTest
    from PySide6.QtWidgets import QApplication
    from wise.browser import BrowserPane
except ModuleNotFoundError as error:
    if error.name == "PySide6":
        raise unittest.SkipTest("PySide6 is not installed") from error
    raise


class BrowserTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory(prefix="立体 文件 ")
        self.addCleanup(self.temporary.cleanup)
        self.folder = Path(self.temporary.name)
        self.child = self.folder / "子文件夹"
        self.child.mkdir()
        self.document = self.folder / "样本 #1.txt"
        self.document.write_text("测试", encoding="utf-8")
        (self.folder / "b.bin").write_bytes(b"x")
        self.browser = BrowserPane(self.folder)
        self.browser.resize(700, 450)
        self.browser.show()
        self.addCleanup(self._close_browser)
        self.wait_for_rows(3)

    def _close_browser(self):
        self.browser.close()
        self.browser.deleteLater()
        QTest.qWait(20)

    def wait_for_rows(self, count):
        tab = self.browser.current_tab()
        deadline = time.monotonic() + 5
        while tab.proxy.rowCount(tab.tree.rootIndex()) != count and time.monotonic() < deadline:
            QTest.qWait(25)
        self.assertEqual(tab.proxy.rowCount(tab.tree.rootIndex()), count)

    def test_independent_history_and_refresh(self):
        b = self.browser
        self.assertTrue(b.navigate(self.child))
        b.go_back()
        self.assertEqual(b.location(), self.folder)
        b.new_tab(self.child)
        self.assertEqual(b.location(), self.child)
        b.go_back()
        self.assertEqual(b.location(), self.child)
        b.close_tab()
        b.go_forward()
        self.assertEqual(b.location(), self.child)
        b.go_up()
        self.assertEqual(b.location(), self.folder)
        self.assertFalse(b.navigate(self.folder / "不存在"))
        self.assertEqual(b.location(), self.folder)
        (self.folder / "new.txt").touch()
        b.refresh()
        self.wait_for_rows(4)
        self.assertTrue(b._model.isReadOnly())

    def test_history_skips_missing_folder_in_both_directions(self):
        b = self.browser
        finish = self.folder / "终点"
        finish.mkdir()
        self.assertTrue(b.navigate(self.child))
        self.assertTrue(b.navigate(finish))
        self.child.rmdir()
        b.refresh()  # Force the real Qt model to see the deleted directory.
        b.go_back()
        self.assertEqual(b.location(), self.folder)
        self.assertEqual(b.current_tab().address.text(), str(self.folder))
        self.assertTrue(b.current_tab().note.isHidden())
        b.go_forward()
        self.assertEqual(b.location(), finish)
        self.assertFalse(b.current_tab().forward_button.isEnabled())

    def test_history_all_unavailable_keeps_current_folder_and_future_retry(self):
        b = self.browser
        finish = self.folder / "终点"
        finish.mkdir()
        b.new_tab(self.child)
        self.assertTrue(b.navigate(finish))
        self.child.rmdir()
        b.refresh()
        b.go_back()
        self.assertEqual(b.location(), finish)
        self.assertEqual(b.current_tab().address.text(), str(finish))
        self.assertIn("无法打开", b.current_tab().note.text())
        self.child.mkdir()
        b.refresh()
        b.go_back()
        self.assertEqual(b.location(), self.child)

    def test_filter_selection_clipboard_request_and_grid_activation(self):
        b = self.browser
        tab = b.current_tab()
        tab.pattern.setText("*.txt")
        self.wait_for_rows(1)
        idx = tab.proxy.index(0, 0, tab.tree.rootIndex())
        flags = QItemSelectionModel.SelectionFlag
        tab.selection.setCurrentIndex(idx, flags.Select | flags.Rows)
        self.assertEqual(b.selected(), [self.document])
        actions = []
        opened = []
        b.actionRequested.connect(actions.append)
        b.activatedFile.connect(opened.append)
        QTest.keyClick(tab.tree, Qt.Key.Key_C, Qt.KeyboardModifier.ControlModifier)
        self.assertEqual(actions, ["copy"])
        tab.mode.click()
        self.assertEqual(b.selected(), [self.document])
        QTest.keyClick(tab.grid, Qt.Key.Key_Return)
        self.assertEqual(opened, [str(self.document)])
        tab.kind.setCurrentIndex(1)
        self.wait_for_rows(0)
        tab.pattern.clear()
        self.wait_for_rows(1)

    def test_drop_requests_copy_does_not_modify_disk(self):
        tab = self.browser.current_tab()
        requests = []
        self.browser.dropped.connect(lambda paths, dest: requests.append((paths, dest)))
        mime = QMimeData()
        mime.setUrls([QUrl.fromLocalFile(str(self.document))])
        evt = QDropEvent(QPointF(0, 400), Qt.DropAction.CopyAction, mime, Qt.MouseButton.LeftButton,
                         Qt.KeyboardModifier.NoModifier)
        tab.tree.dropEvent(evt)
        self.assertTrue(evt.isAccepted())
        self.assertEqual(requests, [([self.document], str(self.folder))])
        self.assertTrue(self.document.is_file())
        self.assertEqual(len(list(self.folder.iterdir())), 3)


if __name__ == "__main__":
    unittest.main()
