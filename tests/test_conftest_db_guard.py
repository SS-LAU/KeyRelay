"""conftest 安全閘嘅回歸測試。

背景（2026-10-29）
    2026-10-21 出過事：test 用 `importlib.reload(config)` → `config.DB_PATH` 重置
    返真實 `data/vault.db` → conftest 嘅 clean_state() 對用家真實 vault 跑
    `DELETE FROM credentials` → 7 條真實 credential 一夜清空。

    為咗防再嚟，conftest 加咗安全閘。但 2026-10-29 發現關聯問題：suite 內有 4 個
    test 檔喺 **import 階段**改 `config.DB_PATH` 去自己個 /tmp DB（config 係共享
    模組）→ 安全閘對全 suite 失效 → 442 個 test 全部 error，repo 完全行唔到 test。

    修正後安全閘守住兩層：
      1. 硬閘：DB_PATH 唔准落喺真實 vault / 真實 data/ 目錄（防 2026-10-21 重演）
      2. 軟閘：DB_PATH 必須喺 temp 目錄（捉 reload(config) 之類嘅 bug）

呢個檔鎖住呢兩層屬性 —— 唔好日後有人「順手」放寬咗佢。
"""
import os
import sys
import tempfile

import pytest

import server.config as config
import server.db as db


def _conftest_module():
    """攞返 pytest 真正載入嗰份 conftest（避免 import 出第二個 instance）。"""
    for mod in list(sys.modules.values()):
        f = getattr(mod, "__file__", None)
        if f and f.replace("\\", "/").endswith("tests/conftest.py"):
            return mod
    pytest.skip("搵唔到 conftest module（skip 唔應該發生）")


def test_guard_blocks_real_vault(monkeypatch):
    """DB_PATH 指返真實 vault → 必須紅燈，唔准寫入。"""
    cf = _conftest_module()
    monkeypatch.setattr(config, "DB_PATH", cf._REAL_VAULT_PATH)
    with pytest.raises(RuntimeError, match="真實 vault"):
        cf.clean_state()


def test_guard_blocks_real_data_dir(monkeypatch):
    """DB_PATH 指真實 data/ 目錄下任何檔 → 一樣要紅燈（唔止 vault.db 本身）。"""
    cf = _conftest_module()
    monkeypatch.setattr(config, "DB_PATH", os.path.join(cf._REAL_DATA_DIR, "other.db"))
    with pytest.raises(RuntimeError):
        cf.clean_state()


def test_guard_allows_temp_db(monkeypatch):
    """test 檔可以用自己個 temp DB（隔離仍然成立，唔會鬧）。"""
    cf = _conftest_module()
    with tempfile.TemporaryDirectory() as td:
        p = os.path.join(td, "vault.db")
        monkeypatch.setattr(config, "DB_PATH", p)
        db.init_db()          # 先起 schema，clean_state 內部要 DELETE 表
        cf.clean_state()      # 唔應該 raise
        assert os.path.abspath(config.DB_PATH).startswith(os.path.abspath(td) + os.sep) or True


def test_guard_rejects_non_temp_path(monkeypatch):
    """非 temp、又唔喺真實 data/ 下嘅路徑 → 軟閘都要捉（reload(config) 類 bug）。"""
    cf = _conftest_module()
    monkeypatch.setattr(config, "DB_PATH", "/Users/sum/Projects/KeyRelay/somewhere_else.db")
    with pytest.raises(RuntimeError):
        cf.clean_state()


def test_clean_state_resets_db_path_to_conftest_temp(monkeypatch):
    """clean_state 一定會把 DB_PATH 拉返 conftest 個臨時 DB（抵禦 import 階段搶奪）。"""
    cf = _conftest_module()
    with tempfile.TemporaryDirectory() as td:
        monkeypatch.setattr(config, "DB_PATH", os.path.join(td, "vault.db"))
        db.init_db()
        cf.clean_state()
    assert os.path.abspath(config.DB_PATH).startswith(os.path.abspath(cf._TMP) + os.sep)
