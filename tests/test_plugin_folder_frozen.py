"""
Node-free tests for PluginManager.resolve_plugin_folder: a frozen (PyInstaller) build finds the plugins it
bundled (sys._MEIPASS/plugins) when there is no ./plugins where the node runs, and a real ./plugins folder
still wins. Without the fallback the release binary starts with no tokens_aliases plugin.
"""
import os
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from plugins import PluginManager

resolve = PluginManager.resolve_plugin_folder


def _plugin(base, name="tokens_aliases"):
    d = base / "plugins" / name
    d.mkdir(parents=True)
    (d / "__init__.py").write_text("")
    return base / "plugins"


def test_not_frozen_keeps_the_given_folder(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    monkeypatch.delattr(sys, "_MEIPASS", raising=False)
    assert resolve("./plugins") == "./plugins"


def test_frozen_without_local_folder_uses_the_bundle(tmp_path, monkeypatch):
    bundle = tmp_path / "bundle"
    _plugin(bundle)
    run = tmp_path / "run"
    run.mkdir()
    monkeypatch.chdir(run)
    monkeypatch.setattr(sys, "_MEIPASS", str(bundle), raising=False)
    folder = resolve("./plugins")
    assert os.path.samefile(folder, bundle / "plugins")
    assert "tokens_aliases" in os.listdir(folder)


def test_frozen_local_folder_takes_precedence(tmp_path, monkeypatch):
    bundle = tmp_path / "bundle"
    _plugin(bundle)
    run = tmp_path / "run"
    _plugin(run, "local_plugin")
    monkeypatch.chdir(run)
    monkeypatch.setattr(sys, "_MEIPASS", str(bundle), raising=False)
    assert resolve("./plugins") == "./plugins"


def test_frozen_absolute_folder_is_left_alone(tmp_path, monkeypatch):
    bundle = tmp_path / "bundle"
    _plugin(bundle)
    monkeypatch.setattr(sys, "_MEIPASS", str(bundle), raising=False)
    missing = str(tmp_path / "nowhere")
    assert resolve(missing) == missing


def test_frozen_bundle_without_plugins_keeps_the_given_folder(tmp_path, monkeypatch):
    bundle = tmp_path / "bundle"
    bundle.mkdir()
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(sys, "_MEIPASS", str(bundle), raising=False)
    assert resolve("./plugins") == "./plugins"
