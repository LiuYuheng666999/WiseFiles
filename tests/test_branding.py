"""Rename the product without moving index, preferences or model files."""
from PySide6.QtWidgets import QApplication
from wise import DISPLAY_NAME, __version__
from wise.app import Window, main
from wise.state import State, data_directory


def test_new_window_title_and_old_data_path(monkeypatch, tmp_path):
    monkeypatch.delenv("WISEFILES_HOME", raising=False)
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path))
    legacy_path = tmp_path / "WiseFiles"
    old = State(legacy_path)
    old.settings["photo_root"] = str(tmp_path / "old photos")
    old.save()
    assert data_directory() == legacy_path
    app = QApplication.instance() or QApplication([])
    window = Window(data_directory())
    try:
        assert DISPLAY_NAME == "文件快速检索工具"
        assert window.windowTitle() == f"{DISPLAY_NAME} {__version__}"
        assert window.state.settings["photo_root"] == str(tmp_path / "old photos")
    finally:
        window.close()
        app.processEvents()


def test_help_displays_new_name(capsys):
    import pytest
    with pytest.raises(SystemExit) as result:
        main(["--help"])
    assert result.value.code == 0
    assert "文件快速检索工具" in capsys.readouterr().out
