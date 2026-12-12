/* extension.js — Trimum GNOME Shell extension (G2 第一片, GNOME 46 ESM).
 *
 * 能力面（只读）：
 *   - 可配置快捷键（GSettings io.github.guzhujushi.Trimum 键 "toggle-trimum"，
 *     默认 <Super><Alt>space，见 gschema）：触发时按 desktop id
 *     io.github.guzhujushi.Trimum.desktop 找到控制中心应用并启动；
 *     走 Shell 键位注册（Main.wm.addKeybinding），不走 Portal 全局快捷键
 *     （gnome-integration-plan-v0.1.md §3.1 / §10 决策 6）。
 *   - 面板状态指示器（PanelMenu.Button 子类，菜单随按钮自带）+ Quick Settings
 *     条目（实时摘要）；菜单只有三项：状态行（Bridge 连接 / Core 连接 /
 *     运行数 / 待审批数 / degraded 标记）、
 *     「打开控制中心」「刷新状态」。
 *
 * 安全边界（gnome-integration-plan-v0.1.md §4.5 设计规则 1/5、§10 决策 8；
 * desktop-bridge.md §7）：
 *   - 只调 Bridge 的只读 GetStatus，全异步（无同步 D-Bus 调用，
 *     Shell 主线程永不阻塞）；
 *   - Shell 内绝不调审批 / 提交 / 取消类 D-Bus 方法——审批与提交只在
 *     GTK 控制中心（G2 第二片）；
 *   - 敏感字段（command / cwd / prompt / env / token / secret）一律不进
 *     UI；错误原文一律不上屏（fail-safe，错误拒绝、不泄露）。
 *
 * Shell 46 / GJS 1.80 API 基线（2026-12-12 验收 FAIL 后补）：
 * - 无 resource:///org/gnome/shell/ui/indicator 模块，菜单也不走独立管理器对象；
 *     面板指示器 = PanelMenu.Button 子类 + Main.panel.addToStatusArea；
 *   - Quick Settings 走 QuickSettings.SystemIndicator + QuickToggle +
 *     addExternalIndicator（无三参条目构造器）；
 *   - GJS 1.80 只有 snake_case：Gio.DBusProxy.new_for_bus（八参，含
 *     interface_info 位）/ new_for_bus_finish / call_finish；
 *   - g-signal:: handler 签名四参 (proxy, senderName, signalName, parameters)；
 *   - GLib.idle_add 两参 (PRIORITY_DEFAULT, callback)。
 */

import GObject from 'gi://GObject';
import { Extension } from 'resource:///org/gnome/shell/extensions/extension.js';
import * as Main from 'resource:///org/gnome/shell/ui/main.js';
import * as PanelMenu from 'resource:///org/gnome/shell/ui/panelMenu.js';
import * as PopupMenu from 'resource:///org/gnome/shell/ui/popupMenu.js';
import * as QuickSettings from 'resource:///org/gnome/shell/ui/quickSettings.js';
import St from 'gi://St';
import Gio from 'gi://Gio';
import GLib from 'gi://GLib';
import Meta from 'gi://Meta';
import Shell from 'gi://Shell';

const DEFAULT_SHORTCUT = '<Super><Alt>space';
const KEYBINDING_NAME = 'toggle-trimum';

const BUS_NAME = 'io.github.guzhujushi.Trimum';
const OBJECT_PATH = '/io/github/guzhujushi/Trimum';
const INTERFACE = 'io.github.guzhujushi.Trimum.Bridge1';
const DESKTOP_ID = 'io.github.guzhujushi.Trimum.desktop';

const STATUS_OFFLINE = '未连接';
const LABEL_ON = '●';
const LABEL_OFF = '○';

/* ------------------------------------------------------------------ *
 * 面板状态指示器（PanelMenu.Button 子类；Shell 46 无独立指示器类）。
 * 菜单随按钮自带（this.menu），随指示器一起销毁；信号连接一律走
 * 扩展注入的 wire 回调（扩展的 _connectSignal 追踪），保证 disable()
 * 对称清理。
 * ------------------------------------------------------------------ */
const TrimumIndicator = GObject.registerClass(
class TrimumIndicator extends PanelMenu.Button {
    _init(wire, openControlCenter, refreshStatus) {
        super._init(0.0, 'Trimum');
        // 状态点：_updateUi 只改这个 label 的文本。
        this._statusLabel = new St.Label({ text: LABEL_OFF });
        this.add_child(this._statusLabel);

        // 菜单只有三项：状态行 / 分隔线 / 打开控制中心 / 刷新状态。
        this._statusMenuItem = new PopupMenu.PopupMenuItem(STATUS_OFFLINE);
        this.menu.addMenuItem(this._statusMenuItem);
        this.menu.addMenuItem(new PopupMenu.PopupSeparatorMenuItem());

        const openItem = new PopupMenu.PopupMenuItem('打开控制中心');
        this.menu.addMenuItem(openItem);
        const refreshItem = new PopupMenu.PopupMenuItem('刷新状态');
        this.menu.addMenuItem(refreshItem);

        wire(openItem, 'activate', () => {
            this.menu.close();
            openControlCenter();
        });
        wire(refreshItem, 'activate', () => {
            this.menu.close();
            refreshStatus();
        });
        wire(this.menu, 'open-state-changed', (menu, open) => {
            if (open)
                refreshStatus();
        });
    }

    setOnline(online) {
        this._statusLabel.set_text(online ? LABEL_ON : LABEL_OFF);
    }
});

/* ------------------------------------------------------------------ *
 * Quick Settings 条目（SystemIndicator + QuickToggle）。
 * QuickToggle：toggleMode 关（纯按钮，无开关语义）；状态摘要写自带
 * subtitle 属性（不自加 label 到内部 _box）；clicked → 打开控制中心
 * （二选一取此，扩展绝不做审批 / 提交 / 取消）。
 * ------------------------------------------------------------------ */
const TrimumQuickToggle = GObject.registerClass(
class TrimumQuickToggle extends QuickSettings.QuickToggle {
    _init(wire, openControlCenter) {
        super._init({
            title: 'Trimum',
            iconName: 'utilities-system-monitor-symbolic',
            toggleMode: false,
        });
        // 点击动作：打开控制中心（单一选择，不做其他动作）。
        wire(this, 'clicked', () => {
            openControlCenter();
        });
    }
});

const TrimumQuickSettingsIndicator = GObject.registerClass(
class TrimumQuickSettingsIndicator extends QuickSettings.SystemIndicator {
    _init(wire, openControlCenter) {
        super._init();
        this._indicator = this._addIndicator();
        this._indicator.iconName = 'utilities-system-monitor-symbolic';
        this._toggle = new TrimumQuickToggle(wire, openControlCenter);
        this.quickSettingsItems.push(this._toggle);
    }

    destroy() {
        this.quickSettingsItems.forEach((item) => item.destroy());
        super.destroy();
    }
});

export default class TrimumExtension extends Extension {
    enable() {
        this._settings = this.getSettings();
        this._status = null;
        this._bridgeOnline = false;
        this._appMissing = false;
        this._proxy = null;
        this._proxyPending = false;
        this._signalIds = [];
        this._keybinding = null;
        this._indicator = null;
        this._qsIndicator = null;

        this._registerKeybinding();
        this._constructIndicator();
        this._constructQuickSettings();
        this._ensureProxy(() => {});
        this._updateUi();
    }

    disable() {
        this._unregisterKeybinding();
        this._disconnectSignals();
        this._closeMenu();

        // 面板指示器与其菜单一并销毁（菜单随 PanelMenu.Button 自带）。
        if (this._indicator !== null) {
            this._indicator.destroy();
            this._indicator = null;
        }
        // Quick Settings 条目连同其 toggle 子项一并销毁。
        if (this._qsIndicator !== null) {
            this._qsIndicator.destroy();
            this._qsIndicator = null;
        }
        this._proxy = null;
        this._proxyPending = false;
        this._settings = null;
        this._status = null;
        this._bridgeOnline = false;
        this._appMissing = false;
    }

    /* ------------------------------------------------------------------ *
     * 快捷键（Shell 键位注册，disable 对称注销）
     * ------------------------------------------------------------------ */

    _registerKeybinding() {
        this._keybinding = Main.wm.addKeybinding(
            KEYBINDING_NAME, this._settings,
            Meta.KeyBindingFlags.NONE, Shell.ActionMode.NORMAL,
            () => this._onToggleShortcut());
    }

    _unregisterKeybinding() {
        if (this._keybinding !== null) {
            Main.wm.removeKeybinding(KEYBINDING_NAME);
            this._keybinding = null;
        }
    }

    _onToggleShortcut() {
        // 决策 8：快捷键 → 面板 ≤ 300ms；本地应用注册表扫描推迟到 idle，
        // 不占用快捷键回调的关键路径。GLib.idle_add 必须两参。
        GLib.idle_add(GLib.PRIORITY_DEFAULT, () => {
            if (this._settings === null)
                return GLib.SOURCE_REMOVE;
            this._openControlCenter();
            return GLib.SOURCE_REMOVE;
        });
    }

    /* ------------------------------------------------------------------ *
     * 打开控制中心（只读启动，绝不向 Shell 抛错 / 阻塞）
     * ------------------------------------------------------------------ */

    _openControlCenter() {
        let app = null;
        try {
            for (const candidate of Gio.AppInfo.get_all()) {
                if (candidate.get_id() === DESKTOP_ID) {
                    app = candidate;
                    break;
                }
            }
        } catch (e) {
            app = null;
        }
        if (app === null) {
            // 找不到应用只在菜单状态行提示，不抛错、不阻塞。
            this._appMissing = true;
            this._updateUi();
            return;
        }
        this._appMissing = false;
        try {
            app.launch(null, null);
        } catch (e) {
            this._appMissing = true;
        }
        this._updateUi();
    }

    /* ------------------------------------------------------------------ *
     * UI 构造
     * ------------------------------------------------------------------ */

    _constructIndicator() {
        this._indicator = new TrimumIndicator(
            (obj, signal, handler) => this._connectSignal(obj, signal, handler),
            () => this._openControlCenter(),
            () => this._refreshStatus());
        Main.panel.addToStatusArea('trimum', this._indicator);
    }

    _closeMenu() {
        this._indicator?.menu.close();
    }

    _constructQuickSettings() {
        this._qsIndicator = new TrimumQuickSettingsIndicator(
            (obj, signal, handler) => this._connectSignal(obj, signal, handler),
            () => this._openControlCenter());
        Main.panel.statusArea.quickSettings.addExternalIndicator(this._qsIndicator);
    }

    /* ------------------------------------------------------------------ *
     * Bridge 状态（只读 GetStatus，全异步；信号驱动计数更新）
     * ------------------------------------------------------------------ */

    _ensureProxy(callback) {
        if (this._proxy !== null) {
            callback(this._proxy);
            return;
        }
        if (this._proxyPending) {
            callback(null);
            return;
        }
        this._proxyPending = true;
        // GJS 1.80 只有 snake_case：new_for_bus 八参（第 3 位 interface_info
        // 传 null 自动解析）。同步抛错一律降级为「未连接」，绝不让
        // enable() 中止（判据⑤ Bridge 不可达降级）。
        try {
            Gio.DBusProxy.new_for_bus(Gio.BusType.SESSION,
                Gio.DBusProxyFlags.NONE, null,
                BUS_NAME, OBJECT_PATH, INTERFACE, null,
                (source, result) => {
                    this._proxyPending = false;
                    if (this._settings === null) {
                        callback(null);
                        return;
                    }
                    try {
                        this._proxy = Gio.DBusProxy.new_for_bus_finish(result);
                    } catch (e) {
                        this._proxy = null;
                    }
                    if (this._proxy === null) {
                        // 名字未持有 / 创建失败：降级为未连接；错误原文
                        // 故意不上屏（fail-safe）。
                        this._bridgeOnline = false;
                        this._status = null;
                        this._updateUi();
                    } else {
                        this._connectProxySignals();
                    }
                    callback(this._proxy);
                });
        } catch (e) {
            this._proxyPending = false;
            this._bridgeOnline = false;
            this._status = null;
            this._updateUi();
            callback(null);
        }
    }

    _connectProxySignals() {
        // g-signal:: handler 四参：(proxy, senderName, signalName, parameters)；
        // parameters 才是参数 GLib.Variant。
        this._connectSignal(this._proxy, 'g-signal::StatusChanged',
            (proxy, senderName, signalName, parameters) => {
                if (this._settings === null)
                    return;
                const [statusJson] = parameters.deep_unpack();
                this._applyStatus(statusJson);
            });
        this._connectSignal(this._proxy, 'g-signal::ApprovalPending',
            (proxy, senderName, signalName, parameters) => {
                if (this._settings === null)
                    return;
                // 有待审批事件即证明 Bridge 在线；权威计数以只读
                // GetStatus 为准。Shell 自身不审批任何东西。
                this._bridgeOnline = true;
                this._updateUi();
                this._refreshStatus();
            });
    }

    _refreshStatus() {
        this._ensureProxy((proxy) => {
            if (this._settings === null)
                return;
            if (proxy === null) {
                this._bridgeOnline = false;
                this._status = null;
                this._updateUi();
                return;
            }
            proxy.call('GetStatus', new GLib.Variant('()', []),
                Gio.DBusCallFlags.NONE, -1, null,
                (p, result) => {
                    if (this._settings === null)
                        return;
                    try {
                        const [statusJson] = p.call_finish(result).deep();
                        this._applyStatus(statusJson);
                    } catch (e) {
                        // 名字未持有 / 调用失败：显示未连接。错误原文
                        // 故意不上屏（fail-safe）。
                        this._bridgeOnline = false;
                        this._status = null;
                        this._updateUi();
                    }
                });
        });
    }

    _applyStatus(statusJson) {
        let status = null;
        try {
            const parsed = JSON.parse(statusJson);
            if (parsed !== null && typeof parsed === 'object' && !Array.isArray(parsed))
                status = parsed;
        } catch (e) {
            status = null;
        }
        this._status = status;
        this._bridgeOnline = true;
        this._updateUi();
    }

    /* ------------------------------------------------------------------ *
     * UI 刷新（只展示状态行所需字段，敏感字段一律不渲染）
     * ------------------------------------------------------------------ */

    _updateUi() {
        if (this._indicator !== null) {
            this._indicator.setOnline(this._bridgeOnline);
            this._indicator._statusMenuItem.label.text = this._detailText();
        }
        if (this._qsIndicator !== null) {
            this._qsIndicator._toggle.subtitle = this._summaryText();
            // QS 图标常显（二选一取此）：离线状态靠副标题「未连接」
            // 表达，不靠隐藏条目。
            this._qsIndicator._indicator.visible = true;
        }
    }

    _summaryText() {
        if (!this._bridgeOnline)
            return STATUS_OFFLINE;
        const status = this._status;
        if (status === null)
            return '已连接';
        let text = '运行 ' + String(status.running_count ?? 0) +
            ' · 待审批 ' + String(status.pending_approvals ?? 0);
        if (status.degraded === true)
            text += ' · 降级';
        return text;
    }

    _detailText() {
        if (!this._bridgeOnline)
            return 'Bridge ' + STATUS_OFFLINE;
        let text;
        const status = this._status;
        if (status === null) {
            text = 'Bridge 已连接';
        } else {
            const core = status.core_connected === true ? '已连接' : '未连接';
            text = 'Bridge 已连接 · Core ' + core +
                ' · 运行 ' + String(status.running_count ?? 0) +
                ' · 待审批 ' + String(status.pending_approvals ?? 0);
            if (status.degraded === true)
                text += ' · 降级';
        }
        if (this._appMissing)
            text += ' · 未找到控制中心应用';
        return text;
    }

    /* ------------------------------------------------------------------ *
     * 信号连接追踪（disable() 对称清理，enable/disable 可重复无泄漏）
     * ------------------------------------------------------------------ */

    _connectSignal(obj, signal, handler) {
        const id = obj.connect(signal, handler);
        this._signalIds.push([obj, id]);
        return id;
    }

    _disconnectSignals() {
        for (const [obj, id] of this._signalIds) {
            try {
                obj.disconnect(id);
            } catch (e) {
                // 对象已销毁，无可清理。
            }
        }
        this._signalIds = [];
    }
}
