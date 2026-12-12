"""G2 shell slice 1: GNOME Shell extension static contract tests.

Pure stdlib + pytest: no ``gi`` / GNOME Shell import (so the suite-wide
``skipped`` count is untouched) and no real D-Bus bus. The real
enable/disable on a GNOME 46 session is a manual check
(docs/architecture/desktop-bridge.md §12).
"""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import xml.etree.ElementTree as ET
from pathlib import Path

import pytest

_ROOT = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..")
if _ROOT not in sys.path:
    sys.path.insert(0, _ROOT)

SHELL_DIR = Path(_ROOT) / "desktop" / "gnome-shell"
DATA_DIR = Path(_ROOT) / "desktop" / "data"
EXTENSION_JS = SHELL_DIR / "extension.js"
METADATA_JSON = SHELL_DIR / "metadata.json"
PREFS_JS = SHELL_DIR / "prefs.js"
# gschema 源码在 desktop/data/（安装时复制到扩展目录 schemas/ 并编译）。
GSHEMA_XML = DATA_DIR / "io.github.guzhujushi.Trimum.gschema.xml"

UUID = "trimum@guzhujushi.github.io"
SCHEMA_ID = "io.github.guzhujushi.Trimum"
TOGGLE_KEY = "toggle-trimum"
DEFAULT_SHORTCUT = "<Super><Alt>space"
KEYBINDING_NAME = "toggle-trimum"
DESKTOP_ID = "io.github.guzhujushi.Trimum.desktop"

FORBIDDEN_METHODS = ("ResolveApproval", "SubmitTask", "CancelRun")
SYNC_DBUS_TOKENS = (
    "call_sync",
    "newForBusSync",
    "new_for_bus_sync",
    "get_cached_object",
    "lookup_proxy_sync",
    "callSync",
)
# Shell 46 / GJS 1.80 不存在的 API（2026-12-12 验收 FAIL 后补的禁用清单）：
# extension.js 与 prefs.js 都不得出现这些字符串（含注释）。
# 第三轮补：错误的导入形式与已废弃常量同样禁用。
REMOVED_SHELL_TOKENS = (
    "newForBus",
    "newForBusFinish",
    "callFinish",
    "toggleOpen",
    "StatusIndicator",
    "PanelMenuManager",
    "statusArea_battery",
    "indicator.js",
    "populateAdwPreferencesWindow",
    "Adw.ButtonContent",
    "addSeparatorMenuItem",
    "QuickSettingsItem",
    "import Extension from",
    "ui/st.js",
    "import * as St",
    "import * as Gio",
    "import * as GLib",
    "import * as Adw",
    "import * as Gtk",
    "GLib.Source.REMOVE",
)


def _read(path: Path) -> str:
    return path.read_text(encoding="utf-8")


def test_files_exist():
    for path in (EXTENSION_JS, METADATA_JSON, PREFS_JS, GSHEMA_XML):
        assert path.is_file(), f"missing {path}"
    # 无残留：扩展目录内不再带自己的 schemas/ 副本。
    assert not (SHELL_DIR / "schemas").exists()


def test_metadata_fields():
    metadata = json.loads(_read(METADATA_JSON))
    assert metadata["uuid"] == UUID
    assert metadata["name"] == "Trimum"
    assert metadata["shell-version"] == ["46"]
    assert metadata["settings-schema"] == SCHEMA_ID


def test_key_names_consistent_across_files():
    """gschema / metadata / prefs / extension 键名一致（工单⑥）。"""
    root = ET.parse(GSHEMA_XML).getroot()
    assert [s.get("id") for s in root.iter("schema")] == [SCHEMA_ID]
    assert [k.get("name") for k in root.iter("key")] == [TOGGLE_KEY]

    metadata = json.loads(_read(METADATA_JSON))
    assert metadata["settings-schema"] == SCHEMA_ID

    for path in (EXTENSION_JS, PREFS_JS):
        src = _read(path)
        assert f"'{SCHEMA_ID}'" in src, f"{path.name} 缺 schema id 字面量"
        assert f"'{TOGGLE_KEY}'" in src, f"{path.name} 缺 toggle-trimum 键名"


def _add_keybinding_arg_count(src: str) -> int:
    """统计唯一一次 Main.wm.addKeybinding(...) 调用的实参个数。"""
    marker = "Main.wm.addKeybinding("
    start = src.index(marker) + len(marker)
    depth = 1
    pos = start
    while pos < len(src) and depth:
        if src[pos] == "(":
            depth += 1
        elif src[pos] == ")":
            depth -= 1
        pos += 1
    body = src[start : pos - 1]
    top_level_commas = 0
    paren_depth = 0
    in_string = None
    i = 0
    while i < len(body):
        ch = body[i]
        if in_string is not None:
            if ch == "\\":
                i += 1
            elif ch == in_string:
                in_string = None
        elif ch in "'\"`":
            in_string = ch
        elif ch in "([{":
            paren_depth += 1
        elif ch in ")]}":
            paren_depth -= 1
        elif ch == "," and paren_depth == 0:
            top_level_commas += 1
        i += 1
    return top_level_commas + 1


def test_keybinding_symmetry():
    src = _read(EXTENSION_JS)
    assert src.count("Main.wm.addKeybinding(") == 1
    assert src.count("Main.wm.removeKeybinding(") == 1
    assert f"'{KEYBINDING_NAME}'" in src
    assert "Shell.ActionMode.NORMAL" in src
    # 走 Shell 键位注册，不走 GlobalShortcuts Portal（§3.1）。
    assert "GlobalShortcuts" not in src
    # 五参签名：键名 / settings / Meta flags / Shell 模式 / handler，
    # Meta 与 Shell 必须显式 import。
    assert _add_keybinding_arg_count(src) == 5
    assert "Meta.KeyBindingFlags.NONE" in src
    assert "import Meta from 'gi://Meta'" in src
    assert "import Shell from 'gi://Shell'" in src
    # 不再误传键名参数：SHORTCUT_KEY 常量已删除。
    assert "SHORTCUT_KEY" not in src
    # settings 走扩展自带 schema：this.getSettings()，不 new Gio.Settings。
    assert "this.getSettings()" in src
    assert "new Gio.Settings" not in src
    assert "get_string" not in src
    # 快捷键回调经两参 GLib.idle_add 进主循环（GJS 1.80 无单参形式）。
    assert "GLib.idle_add(GLib.PRIORITY_DEFAULT" in src


def test_signal_connect_disconnect_symmetry():
    src = _read(EXTENSION_JS)
    # 所有连接都走带追踪的 helper（全文件仅一处 .connect）；
    # 指示器 / Quick Settings 类经扩展注入的 wire 回调连接
    # （wire 即 _connectSignal 的薄封装，两处构造器各注入一次）。
    assert src.count(".connect(") == 1
    assert src.count("this._connectSignal(obj, signal, handler)") == 2
    # 连接点共 6 处：面板菜单 3（打开控制中心 / 刷新状态 /
    # open-state-changed）+ Quick Settings toggle 1 + D-Bus 信号 2。
    assert src.count("wire(openItem, 'activate'") == 1
    assert src.count("wire(refreshItem, 'activate'") == 1
    assert src.count("wire(this.menu, 'open-state-changed'") == 1
    assert src.count("wire(this, 'clicked'") == 1
    assert src.count("this._connectSignal(this._proxy,") == 2
    # 对称清理：一处 .disconnect + 清空追踪列表，且 disable 调用它。
    assert src.count(".disconnect(") == 1
    assert "this._signalIds = []" in src
    assert "this._disconnectSignals()" in src


def test_no_synchronous_dbus_calls():
    src = _read(EXTENSION_JS)
    for token in SYNC_DBUS_TOKENS:
        assert token not in src, f"禁止同步 D-Bus 调用: {token}"
    # GJS 1.80 只有 snake_case：new_for_bus 八参（含 interface_info 位）
    # / new_for_bus_finish / call_finish。
    assert "Gio.DBusProxy.new_for_bus(" in src
    assert "new_for_bus_finish" in src
    assert "call_finish" in src
    assert "newForBus" not in src
    assert "newForBusFinish" not in src
    assert "callFinish" not in src
    assert "'GetStatus'" in src


def test_no_removed_shell_46_symbols():
    """Shell 46 / GJS 1.80 不存在的 API 一律不出现（2026-12-12 验收 FAIL 后补）。"""
    for path in (EXTENSION_JS, PREFS_JS):
        src = _read(path)
        for token in REMOVED_SHELL_TOKENS:
            assert token not in src, f"{path.name} 残留已废弃 API: {token}"
    # 替代 API 必须实际使用（不能只删不补）。
    ext = _read(EXTENSION_JS)
    assert "import GObject from 'gi://GObject'" in ext
    assert "GObject.registerClass" in ext
    # 第三轮：gi:// 库一律默认导入；extension.js 模块是命名导入
    #（Shell 46 该模块 export class Extension，默认导入报 ambiguous
    # indirect export: default）；St 是 GI 库，不在 resource:// 里。
    assert (
        "import { Extension } from 'resource:///org/gnome/shell/extensions/extension.js'"
        in ext
    )
    for token in (
        "import St from 'gi://St'",
        "import Gio from 'gi://Gio'",
        "import GLib from 'gi://GLib'",
        "GLib.SOURCE_REMOVE",
    ):
        assert token in ext, f"extension.js 缺导入/常量: {token}"
    prefs = _read(PREFS_JS)
    for token in (
        "import Adw from 'gi://Adw'",
        "import Gtk from 'gi://Gtk'",
    ):
        assert token in prefs, f"prefs.js 缺导入: {token}"
    assert "fillPreferencesWindow" in prefs
    assert "new Gtk.Button(" in prefs


def test_no_privileged_bridge_methods():
    """Shell 内禁止审批 / 提交 / 取消类方法（工单④）。"""
    src = _read(EXTENSION_JS)
    for name in FORBIDDEN_METHODS:
        assert name not in src, f"禁止在 Shell 侧引用 {name}"
    assert "OpenApproval" not in src
    assert "InvokeDesktopAction" not in src


def test_default_shortcut_matches_schema():
    schema = None
    root = ET.parse(GSHEMA_XML).getroot()
    for node in root.iter("schema"):
        if node.get("id") == SCHEMA_ID:
            schema = node
    assert schema is not None
    key = None
    for node in schema.iter("key"):
            if node.get("name") == TOGGLE_KEY:
                key = node
    assert key is not None
    assert key.get("type") == "as"
    default = key.find("default").text.strip()
    # GVariant 字符串数组字面量：['<Super><Alt>space']。
    assert default.startswith("[") and default.endswith("]")
    elements = re.findall(r"'([^']*)'", default)
    assert elements == [DEFAULT_SHORTCUT]
    assert key.find("summary") is not None
    assert key.find("description") is not None
    # extension / prefs 里的默认值常量与 schema 一致。
    for path in (EXTENSION_JS, PREFS_JS):
        assert f"'{DEFAULT_SHORTCUT}'" in _read(path)


def test_disable_cleanup_complete():
    src = _read(EXTENSION_JS)
    assert "this._unregisterKeybinding()" in src
    assert "this._disconnectSignals()" in src
    assert "this._indicator.destroy()" in src
    assert "this._qsIndicator.destroy()" in src
    for token in (
        "this._keybinding = null",
        "this._indicator = null",
        "this._qsIndicator = null",
        "this._proxy = null",
        "this._settings = null",
        "this._status = null",
    ):
        assert token in src, f"disable 清理缺: {token}"
    # 面板菜单随 PanelMenu.Button 指示器一并销毁，不再有独立菜单管理；
    # 关菜单走指示器自带菜单的可选链。
    assert "_menuManager" not in src
    assert "_qsItem" not in src
    assert "this._indicator?.menu.close()" in src


def test_quick_settings_menu_surface():
    src = _read(EXTENSION_JS)
    # Shell 46 真实 API：面板指示器 = PanelMenu.Button 子类；
    # Quick Settings = SystemIndicator + QuickToggle + addExternalIndicator。
    assert "extends PanelMenu.Button" in src
    assert "extends QuickSettings.SystemIndicator" in src
    assert "extends QuickSettings.QuickToggle" in src
    assert "addExternalIndicator" in src
    assert "Main.panel.addToStatusArea('trimum'" in src
    # 菜单随按钮自带（this.menu），分隔线类名是 PopupSeparatorMenuItem
    #（Shell 46 popupMenu.js 只导出该符号，无 Menu 前缀写法）。
    assert "PopupMenu.PopupSeparatorMenuItem()" in src
    assert "PopupMenuSeparatorMenuItem" not in src
    # 菜单只有：状态行 / 打开控制中心 / 刷新状态。
    assert "打开控制中心" in src
    assert "刷新状态" in src
    assert "open-state-changed" in src
    # 信号驱动计数更新；Bridge 不可达显示「未连接」。
    assert "g-signal::StatusChanged" in src
    assert "g-signal::ApprovalPending" in src
    assert "未连接" in src
    # g-signal handler 四参签名：(proxy, senderName, signalName, parameters)。
    assert "(proxy, senderName, signalName, parameters)" in src
    # 状态字段口径与冻结契约一致。
    for field in ("core_connected", "running_count", "pending_approvals", "degraded"):
        assert field in src


def test_control_center_opened_by_desktop_id():
    src = _read(EXTENSION_JS)
    assert f"'{DESKTOP_ID}'" in src
    assert "Gio.AppInfo" in src
    assert "get_id()" in src


def test_prefs_page_contract():
    src = _read(PREFS_JS)
    assert "ExtensionPreferences" in src
    # Shell 46 ExtensionPreferences 只调 fillPreferencesWindow。
    assert "fillPreferencesWindow" in src
    assert "Adw.PreferencesPage" in src
    assert f"'{SCHEMA_ID}'" in src
    assert f"'{DEFAULT_SHORTCUT}'" in src
    assert "settings.reset(" in src
    assert f"'{TOGGLE_KEY}'" in src
    # settings 走扩展自带 schema；type as 按字符串数组读，
    # 旧的 get_string 字符串读法不再出现。
    assert "this.getSettings()" in src
    assert "new Gio.Settings" not in src
    assert "get_strv" in src
    assert "get_string" not in src
    # 「恢复默认」按钮是真正的 Gtk.Button（带 clicked 信号）。
    assert "new Gtk.Button(" in src
    assert "resetButton.connect('clicked'" in src
    # 不引入新依赖：只用 Shell 46 运行时自带模块。
    for bad in ("require(", "npm:"):
        assert bad not in src


def test_gschema_compiles_strict():
    compiler = shutil.which("glib-compile-schemas")
    if compiler is None:
        pytest.skip("glib-compile-schemas not available")
    with tempfile.TemporaryDirectory() as tmp:
        schema_dir = Path(tmp) / "schemas"
        schema_dir.mkdir()
        shutil.copy(GSHEMA_XML, schema_dir / GSHEMA_XML.name)
        proc = subprocess.run(
            [compiler, "--strict", "--dry-run", str(schema_dir)],
            capture_output=True,
            text=True,
        )
    assert proc.returncode == 0, proc.stdout + proc.stderr
