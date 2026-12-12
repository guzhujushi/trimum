"""GTK4/Libadwaita control center for the Trimum desktop Bridge (G2 slice 2).

Run from the repository root::

    python3 -m desktop.app.main

Design constraints (G2 slice 2):

* Every Bridge interaction goes through
  :class:`desktop.app.client.BridgeClient` with asynchronous callbacks
  only; the UI is never blocked and no synchronous D-Bus API is used.
* The UI renders only fixed, sanitized error messages
  (``BridgeClientError.message``); prompt / cwd / detail / challenge values
  are never displayed.
* Approvals can only be resolved after ``open_approval`` succeeded (valid
  in-memory challenge).  Approve/reject start disabled, are enabled only
  after a successful open, and are disabled again as soon as a resolve is
  issued (no double-click, no client-side retry).  Cancelling or closing
  the confirmation dialog sends nothing.
"""

from __future__ import annotations

from datetime import datetime
from typing import Any, Dict, Optional

import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")

from gi.repository import Adw, Gtk  # noqa: E402

from desktop.app.client import (  # noqa: E402
    BridgeClient,
    BridgeClientError,
    GioDBusTransport,
)

APP_ID = "io.github.guzhujushi.Trimum"

RESP_APPROVE = 1
RESP_REJECT = 2
RESP_CANCEL = 3

_PLACEHOLDER = "（加载中…）"

_ZONE_TITLE = "title-2"
_APPROVAL_FIELD_TITLES = (
    ("tool", "工具"),
    ("risk", "风险"),
    ("reason", "原因"),
    ("expires_at", "过期时间"),
)


def _fmt_time(value: Optional[float]) -> str:
    if value is None:
        return "—"
    try:
        return datetime.fromtimestamp(float(value)).strftime("%Y-%m-%d %H:%M:%S")
    except (OverflowError, OSError, ValueError):
        return "—"


class ApprovalDialog(Gtk.Dialog):
    """Modal approve/reject confirmation for one opened approval.

    Approve/reject are disabled in the initial state and become sensitive
    only after :meth:`fill` (the ``OpenApproval`` round-trip succeeded).
    They are disabled again as soon as a resolve is issued.  Cancelling or
    closing the window sends no request and has no side effect.
    """

    def __init__(
        self,
        parent: Gtk.Window,
        window: "ControlCenterWindow",
        approval_id: str,
    ) -> None:
        super().__init__()
        self._window = window
        self.approval_id = approval_id
        self._resolving = False
        self.set_title("审批确认")
        self.set_transient_for(parent)
        self.set_modal(True)
        self.set_default_size(520, 380)

        self._approve_button = self.add_button("批准", RESP_APPROVE)
        self._reject_button = self.add_button("拒绝", RESP_REJECT)
        self.add_button("取消", RESP_CANCEL)
        # Gate: no valid challenge yet -> both buttons start disabled.
        self._approve_button.set_sensitive(False)
        self._reject_button.set_sensitive(False)
        self.connect("response", self._on_response)

        content = self.get_content_area()
        content.set_spacing(8)
        grid = Gtk.Grid(column_spacing=12, row_spacing=4)
        grid.set_margin_top(12)
        grid.set_margin_bottom(12)
        grid.set_margin_start(12)
        grid.set_margin_end(12)
        self._detail_labels: Dict[str, Gtk.Label] = {}
        for index, (key, title_text) in enumerate(_APPROVAL_FIELD_TITLES):
            title = Gtk.Label(label=title_text)
            title.set_xalign(0.0)
            value = Gtk.Label(label=_PLACEHOLDER)
            value.set_xalign(0.0)
            value.set_wrap(True)
            grid.attach(title, 0, index, 1, 1)
            grid.attach(value, 1, index, 1, 1)
            self._detail_labels[key] = value
        content.append(grid)

        self._error_label = Gtk.Label(label="")
        self._error_label.set_wrap(True)
        self._error_label.set_xalign(0.0)
        self._error_label.add_css_class("error")
        self._error_label.set_margin_start(12)
        self._error_label.set_margin_end(12)
        self._error_label.set_margin_bottom(12)
        content.append(self._error_label)

        self._result_label = Gtk.Label(label="")
        self._result_label.set_wrap(True)
        self._result_label.set_xalign(0.0)
        self._result_label.set_margin_start(12)
        self._result_label.set_margin_end(12)
        self._result_label.set_margin_bottom(12)
        content.append(self._result_label)

    def fill(self, snapshot: Dict[str, Any]) -> None:
        """Open succeeded: show the detail and enable approve/reject."""
        self._detail_labels["tool"].set_text(snapshot["tool"])
        self._detail_labels["risk"].set_text(snapshot["risk"])
        self._detail_labels["reason"].set_text(snapshot["reason"])
        self._detail_labels["expires_at"].set_text(
            _fmt_time(snapshot["expires_at"])
        )
        self._approve_button.set_sensitive(True)
        self._reject_button.set_sensitive(True)

    def show_error(self, message: str) -> None:
        self._error_label.set_text(message)

    def show_result(self, text: str) -> None:
        self._result_label.set_text(text)
        self.close()

    def _on_response(self, _dialog: Gtk.Dialog, response_id: int) -> None:
        if self._resolving:
            return
        if response_id == RESP_APPROVE or response_id == RESP_REJECT:
            self._resolving = True
            # Re-disable immediately: the resolve is single-use and must not
            # be double-clicked while the round-trip is in flight.
            self._approve_button.set_sensitive(False)
            self._reject_button.set_sensitive(False)
            # Keep the dialog open until the async round-trip finishes.
            self.response(response_id)
            self._window._resolve_from_dialog(self, response_id == RESP_APPROVE)
        # RESP_CANCEL / window close: the dialog closes, nothing is sent.


class ControlCenterWindow(Adw.ApplicationWindow):
    """The four-zone control center: status / submit / run detail / approval."""

    def __init__(
        self,
        application: Adw.Application,
        client: Optional[BridgeClient] = None,
    ) -> None:
        super().__init__(application=application)
        self.client = (
            client
            if client is not None
            else BridgeClient(GioDBusTransport())
        )
        self.set_title("Trimum 控制中心")
        self.set_default_size(760, 780)

        root = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8)
        root.set_margin_top(12)
        root.set_margin_bottom(12)
        root.set_margin_start(12)
        root.set_margin_end(12)
        self.set_content(root)

        self._error_label = Gtk.Label(label="")
        self._error_label.set_wrap(True)
        self._error_label.set_xalign(0.0)
        self._error_label.add_css_class("error")
        root.append(self._error_label)

        root.append(self._build_status_section())
        root.append(self._build_submit_section())
        root.append(self._build_run_section())
        root.append(self._build_approval_section())

    # -- section builders ------------------------------------------------------
    @staticmethod
    def _section(title_text: str) -> Gtk.Box:
        section = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=6)
        header = Gtk.Label(label=title_text)
        header.add_css_class(_ZONE_TITLE)
        header.set_xalign(0.0)
        section.append(header)
        return section

    def _build_status_section(self) -> Gtk.Box:
        section = self._section("状态")
        grid = Gtk.Grid(column_spacing=12, row_spacing=4)
        self._status_labels: Dict[str, Gtk.Label] = {}
        for index, (key, title_text) in enumerate(
            (
                ("connection", "连接状态"),
                ("running", "运行中任务"),
                ("approvals", "待审批"),
                ("degraded", "降级"),
            )
        ):
            title = Gtk.Label(label=title_text)
            title.set_xalign(0.0)
            value = Gtk.Label(label="—")
            value.set_xalign(0.0)
            grid.attach(title, 0, index, 1, 1)
            grid.attach(value, 1, index, 1, 1)
            self._status_labels[key] = value
        section.append(grid)
        refresh = Gtk.Button(label="刷新状态")
        refresh.connect("clicked", lambda _btn: self._refresh_status())
        section.append(refresh)
        section.append(Gtk.Separator(orientation=Gtk.Orientation.HORIZONTAL))
        return section

    def _build_submit_section(self) -> Gtk.Box:
        section = self._section("提交任务")
        grid = Gtk.Grid(column_spacing=12, row_spacing=6)
        self._entry_cid = Gtk.Entry()
        self._entry_cid.set_placeholder_text("必填，如 ui-20261212-1")
        self._entry_agent = Gtk.Entry()
        self._entry_agent.set_placeholder_text("必填，如 shell")
        self._prompt_text = Gtk.Text()
        self._prompt_text.set_wrap_mode(Gtk.WrapMode.WORD)
        self._prompt_text.set_size_request(-1, 96)
        self._entry_cwd = Gtk.Entry()
        self._entry_cwd.set_placeholder_text("可选，绝对路径；留空为 None")
        self._entry_ws = Gtk.Entry()
        self._entry_ws.set_placeholder_text("可选；留空为 None")
        for index, (title_text, widget) in enumerate(
            (
                ("client_request_id", self._entry_cid),
                ("agent_type", self._entry_agent),
                ("prompt", self._prompt_text),
                ("cwd（可选）", self._entry_cwd),
                ("workspace（可选）", self._entry_ws),
            )
        ):
            title = Gtk.Label(label=title_text)
            title.set_xalign(0.0)
            grid.attach(title, 0, index, 1, 1)
            grid.attach(widget, 1, index, 1, 1)
        section.append(grid)
        self._submit_result = Gtk.Label(label="")
        self._submit_result.set_wrap(True)
        self._submit_result.set_xalign(0.0)
        section.append(self._submit_result)
        submit = Gtk.Button(label="提交")
        submit.connect("clicked", lambda _btn: self._submit_task())
        section.append(submit)
        section.append(Gtk.Separator(orientation=Gtk.Orientation.HORIZONTAL))
        return section

    def _build_run_section(self) -> Gtk.Box:
        section = self._section("运行详情")
        bar = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6)
        self._entry_run = Gtk.Entry()
        self._entry_run.set_placeholder_text("run_id")
        bar.append(self._entry_run)
        query = Gtk.Button(label="查询")
        query.connect("clicked", lambda _btn: self._query_run())
        bar.append(query)
        cancel = Gtk.Button(label="取消运行")
        cancel.connect("clicked", lambda _btn: self._cancel_run())
        bar.append(cancel)
        section.append(bar)
        self._run_result = Gtk.Label(label="")
        self._run_result.set_wrap(True)
        self._run_result.set_xalign(0.0)
        section.append(self._run_result)
        section.append(Gtk.Separator(orientation=Gtk.Orientation.HORIZONTAL))
        return section

    def _build_approval_section(self) -> Gtk.Box:
        section = self._section("审批")
        bar = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6)
        self._entry_approval = Gtk.Entry()
        self._entry_approval.set_placeholder_text("approval_id")
        bar.append(self._entry_approval)
        open_button = Gtk.Button(label="打开审批")
        open_button.connect("clicked", lambda _btn: self._open_approval())
        bar.append(open_button)
        section.append(bar)
        grid = Gtk.Grid(column_spacing=12, row_spacing=4)
        self._approval_labels: Dict[str, Gtk.Label] = {}
        for index, (key, title_text) in enumerate(_APPROVAL_FIELD_TITLES):
            title = Gtk.Label(label=title_text)
            title.set_xalign(0.0)
            value = Gtk.Label(label="—")
            value.set_xalign(0.0)
            value.set_wrap(True)
            grid.attach(title, 0, index, 1, 1)
            grid.attach(value, 1, index, 1, 1)
            self._approval_labels[key] = value
        section.append(grid)
        self._approval_result = Gtk.Label(label="")
        self._approval_result.set_wrap(True)
        self._approval_result.set_xalign(0.0)
        section.append(self._approval_result)
        return section

    # -- error handling ----------------------------------------------------------
    def _show_error(self, error: BridgeClientError) -> None:
        # Fixed, sanitized message only; never a payload value.
        self._error_label.set_text(error.message)

    def _clear_error(self) -> None:
        self._error_label.set_text("")

    # -- zone 1: status ----------------------------------------------------------
    def _refresh_status(self) -> None:
        def on_status(result: Any, error: Optional[BridgeClientError]) -> None:
            if error is not None:
                self._show_error(error)
                return
            self._clear_error()
            self._status_labels["connection"].set_text(
                "已连接" if result["core_connected"] else "未连接"
            )
            self._status_labels["running"].set_text(str(result["running_count"]))
            self._status_labels["approvals"].set_text(
                str(result["pending_approvals"])
            )
            self._status_labels["degraded"].set_text(
                "是" if result["degraded"] else "否"
            )

        self.client.get_status(on_status)

    # -- zone 2: submit ----------------------------------------------------------
    def _prompt_value(self) -> str:
        buffer = self._prompt_text.get_buffer()
        start, end = buffer.get_bounds()
        return buffer.get_text(start, end, False).strip()

    def _submit_task(self) -> None:
        client_request_id = self._entry_cid.get_text().strip()
        agent_type = self._entry_agent.get_text().strip()
        prompt = self._prompt_value()
        if not client_request_id or not agent_type or not prompt:
            self._show_error(BridgeClientError(
                "client.invalid_argument",
                "client_request_id / agent_type / prompt 为必填",
            ))
            return

        def on_submit(result: Any, error: Optional[BridgeClientError]) -> None:
            if error is not None:
                self._show_error(error)
                return
            self._clear_error()
            self._submit_result.set_text(
                "request_id={}  run_id={}".format(
                    result["request_id"], result["run_id"]
                )
            )

        self.client.submit_task(
            client_request_id,
            agent_type,
            prompt,
            on_submit,
            cwd=self._entry_cwd.get_text().strip() or None,
            workspace=self._entry_ws.get_text().strip() or None,
        )

    # -- zone 3: run detail / cancel ----------------------------------------------
    def _run_id_or_none(self) -> Optional[str]:
        return self._entry_run.get_text().strip() or None

    def _query_run(self) -> None:
        run_id = self._run_id_or_none()
        if not run_id:
            self._show_error(BridgeClientError(
                "client.invalid_argument", "run_id 为必填"))
            return

        def on_run(result: Any, error: Optional[BridgeClientError]) -> None:
            if error is not None:
                self._show_error(error)
                return
            self._clear_error()
            # status / agent_type / times / exit_code only; the detail text
            # is intentionally never rendered.
            self._run_result.set_text(
                "status={}  agent_type={}\n"
                "created_at={}  updated_at={}  exit_code={}".format(
                    result["status"],
                    result["agent_type"],
                    _fmt_time(result["created_at"]),
                    _fmt_time(result["updated_at"]),
                    result["exit_code"]
                    if result["exit_code"] is not None
                    else "—",
                )
            )

        self.client.get_run(run_id, on_run)

    def _cancel_run(self) -> None:
        run_id = self._run_id_or_none()
        if not run_id:
            self._show_error(BridgeClientError(
                "client.invalid_argument", "run_id 为必填"))
            return

        def on_cancel(result: Any, error: Optional[BridgeClientError]) -> None:
            if error is not None:
                self._show_error(error)
                return
            self._clear_error()
            self._run_result.set_text(
                "cancelled={}".format(str(result["cancelled"]).lower())
            )

        self.client.cancel_run(run_id, on_cancel)

    # -- zone 4: approval -----------------------------------------------------------
    def _fill_approval_labels(self, snapshot: Dict[str, Any]) -> None:
        self._approval_labels["tool"].set_text(snapshot["tool"])
        self._approval_labels["risk"].set_text(snapshot["risk"])
        self._approval_labels["reason"].set_text(snapshot["reason"])
        self._approval_labels["expires_at"].set_text(
            _fmt_time(snapshot["expires_at"])
        )

    def _open_approval(self) -> None:
        approval_id = self._entry_approval.get_text().strip()
        if not approval_id:
            self._show_error(BridgeClientError(
                "client.invalid_argument", "approval_id 为必填"))
            return
        dialog = ApprovalDialog(self, self, approval_id)
        dialog.present(self)

        def on_open(result: Any, error: Optional[BridgeClientError]) -> None:
            if error is not None:
                self._show_error(error)
                dialog.show_error(error.message)
                return
            self._clear_error()
            self._fill_approval_labels(result)
            dialog.fill(result)

        self.client.open_approval(approval_id, on_open)

    def _resolve_from_dialog(self, dialog: ApprovalDialog, accepted: bool) -> None:
        approval_id = dialog.approval_id

        def on_resolve(result: Any, error: Optional[BridgeClientError]) -> None:
            if error is not None:
                # The challenge is single-use: show the fixed message, no
                # retry.  The user must open the approval again.
                self._show_error(error)
                dialog.show_error(error.message)
                return
            self._clear_error()
            text = "已批准" if accepted else "已拒绝"
            self._fill_approval_labels(result)
            self._approval_result.set_text(text)
            dialog.show_result(text)

        self.client.resolve_approval(approval_id, accepted, on_resolve)


def _on_activate(application: Adw.Application) -> None:
    window = application.active_window()
    if window is None:
        window = ControlCenterWindow(application)
    window.present()
    window._refresh_status()


def main(argv: Optional[list] = None) -> int:
    application = Adw.Application(application_id=APP_ID)
    application.connect("activate", _on_activate)
    return application.run(argv)


if __name__ == "__main__":
    raise SystemExit(main())
