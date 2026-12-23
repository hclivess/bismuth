"""scripts/migrate_config.py --check must write nothing: it used to rename the source to <src>.migrated in
place (and back), silently overwriting an operator's existing config.txt.migrated backup."""
import importlib.util
import os

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def _tool():
    spec = importlib.util.spec_from_file_location("migrate_config", os.path.join(ROOT, "scripts", "migrate_config.py"))
    mc = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mc)
    return mc


def test_check_keeps_existing_migrated_backup(tmp_path, monkeypatch, capsys):
    monkeypatch.chdir(tmp_path)
    (tmp_path / "config.txt").write_text("port=5658\n")
    (tmp_path / "config.txt.migrated").write_text("OLD BACKUP\n")
    assert _tool().main(["--check"]) == 0
    assert "OK (--check)" in capsys.readouterr().out
    assert (tmp_path / "config.txt.migrated").read_text() == "OLD BACKUP\n"
    assert (tmp_path / "config.txt").read_text() == "port=5658\n"
    assert sorted(os.listdir(tmp_path)) == ["config.txt", "config.txt.migrated"]
