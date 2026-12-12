/* prefs.js — Trimum GNOME Shell 46 ESM 偏好页（G2 第一片）。
 *
 * 只用 Shell 46 运行时自带依赖（Adw / Gtk / ExtensionPreferences），
 * 不引入新包。页面展示当前快捷键（扩展自带 schema
 * 'io.github.guzhujushi.Trimum' 键 "toggle-trimum"，type as，默认
 * ['<Super><Alt>space']，见 gschema），并提供「恢复默认」按钮；
 * 快捷键的实际绑定在 extension.js 的 Main.wm.addKeybinding 上生效。
 */

import { ExtensionPreferences } from 'resource:///org/gnome/shell/extensions/prefs.js';
import Adw from 'gi://Adw';
import Gtk from 'gi://Gtk';

const TOGGLE_KEY = 'toggle-trimum';
const DEFAULT_SHORTCUT = '<Super><Alt>space';

export default class TrimumPreferences extends ExtensionPreferences {
    // Shell 46 的 ExtensionPreferences 只调 fillPreferencesWindow。
    fillPreferencesWindow(window) {
        const settings = this.getSettings();

        const page = new Adw.PreferencesPage({ title: 'Trimum' });
        const group = new Adw.PreferencesGroup({
            title: '快捷键',
            description: '按下后打开 Trimum 控制中心（快捷键在 GNOME 设置 → 键盘 → 自定义快捷键中修改）。',
        });

        const row = new Adw.ActionRow({
            title: '打开 Trimum 控制中心',
        });
        const valueLabel = new Gtk.Label({
            label: DEFAULT_SHORTCUT,
            halign: Gtk.Align.END,
            valign: Gtk.Align.CENTER,
            xalign: 1.0,
        });
        // 恢复默认按钮用真正的 Gtk.Button（带 clicked 信号）。
        const resetButton = new Gtk.Button({
            label: '恢复默认',
            valign: Gtk.Align.CENTER,
        });
        row.add_suffix(valueLabel);
        row.add_suffix(resetButton);

        const update = () => {
            const value = settings.get_strv(TOGGLE_KEY);
            valueLabel.set_text(value.length > 0 ? value[0] : '未绑定');
        };
        settings.connect('changed::' + TOGGLE_KEY, update);
        update();

        resetButton.connect('clicked', () => {
            settings.reset(TOGGLE_KEY);
        });

        group.add(row);
        page.add(group);
        window.add(page);
    }
}
