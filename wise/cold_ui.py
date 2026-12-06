from dataclasses import replace
from datetime import datetime
from pathlib import Path
from threading import Event
import time
from uuid import uuid4
import os
import sqlite3

from PySide6.QtCore import Qt, QTimer
from PySide6.QtWidgets import (QAbstractItemView, QComboBox, QDialog, QDialogButtonBox, QFileDialog, QHBoxLayout, QLabel,
    QListWidget, QMessageBox, QPlainTextEdit, QPushButton, QSpinBox, QVBoxLayout, QWidget)

from .cold import ALGORITHMS, WindowsWof, apply, plan, recovery_preview, restore_capacity
from .widgets import human_size
from .cold_auto import qualify_auto
from .cold_policy import Policies, register_policy
from .cold_windows import configure_task

class ColdPanel(QWidget):
    def __init__(self, run_job, journal_dir, parent=None, *, api_factory=WindowsWof, enabled=None):
        super().__init__(parent)
        self.run_job, self.journal_dir, self.api_factory = run_job, journal_dir, api_factory
        self.preview = None
        self.restore_count = 0
        self.restore_rows = ()
        self.last_directory = None
        self.auto_supported=False
        self.token = None
        self.policies = Policies(Path(journal_dir).parent)
        self.schedule = configure_task
        self.auto_timer = QTimer(self)
        self.auto_timer.setInterval(5000)
        self.auto_timer.timeout.connect(self.refresh_auto_status)
        self.auto_timer.start()
        self.auto_text = QLabel()
        self.auto_text.setTextFormat(Qt.TextFormat.PlainText)
        self.auto_text.setWordWrap(True)
        self.auto_enable = QPushButton("为当前目录开启后台压缩…")
        self.auto_manage = QPushButton("管理后台压缩…")
        self.auto_days = QSpinBox()
        self.auto_days.setAccessibleName("闲置天数")
        self.auto_days.setRange(1, 365)
        self.auto_days.setValue(30)
        self.auto_days.setSuffix(" 天")
        self.auto_enable.clicked.connect(self.enable_auto)
        self.auto_manage.clicked.connect(self.manage_auto)
        self.available = os.name=="nt" if enabled is None else enabled
        self.note = QLabel()
        self.note.setTextFormat(Qt.TextFormat.PlainText)
        self.note.setText("手动选择本地或外接 NTFS 盘上的便携软件目录。外接盘永远由你确认要不要压；智能模式自动选文件和算法。")
        self.note.setWordWrap(True)
        self.choose = QPushButton("选择便携软件目录并预览…")
        self.choose.clicked.connect(self.pick)
        self.choose_recovery = QPushButton("只查看还原记录…")
        self.choose_recovery.clicked.connect(self.pick_recovery)
        self.check_again = QPushButton("重新检查上次目录的还原记录")
        self.check_again.clicked.connect(lambda: self.inspect_recovery(self.last_directory))
        self.algorithm = QComboBox()
        self.algorithm.setAccessibleName("选择压缩算法")
        self.algorithm.addItem("智能（自动选择）","AUTO")
        for choice in ALGORITHMS:
            self.algorithm.addItem(choice,choice)
        self.compress=QPushButton("确认并压缩…")
        self.restore=QPushButton("恢复未压缩…")
        self.restore_selected = QPushButton("先还原选中项…")
        self.restore_selected.clicked.connect(self.choose_restore_items)
        self.next_batch = QPushButton("预览下一批")
        self.next_batch.clicked.connect(lambda: self.inspect(self.last_directory))
        self.stop=QPushButton("停止（当前文件处理完后）")
        self.compress.clicked.connect(lambda: self.execute(True))
        self.restore.clicked.connect(lambda: self.execute(False))
        self.stop.clicked.connect(self.cancel)
        self.result=QPlainTextEdit()
        self.result.setReadOnly(True)
        self.result.setAccessibleName("压缩预览和回退状态")
        self.result.setPlainText("不会对已安装软件自动运行。" if self.available else "仅 Windows NTFS 支持实际压缩和还原。")
        buttons=QHBoxLayout()
        for widget in (self.choose,self.algorithm,self.compress,self.restore,self.stop): buttons.addWidget(widget)
        layout=QVBoxLayout(self)
        layout.addWidget(self.note)
        layout.addLayout(buttons)
        recovery_line=QHBoxLayout()
        recovery_line.addWidget(self.choose_recovery)
        recovery_line.addWidget(self.check_again)
        recovery_line.addWidget(self.restore_selected)
        recovery_line.addWidget(self.next_batch)
        recovery_line.addStretch()
        layout.addLayout(recovery_line)
        layout.addWidget(self.result,1)
        auto_line=QHBoxLayout()
        for widget in (QLabel("闲置"), self.auto_days, self.auto_enable, self.auto_manage):
            auto_line.addWidget(widget)
        layout.addLayout(auto_line)
        layout.addWidget(self.auto_text)
        self.controls()

    def controls(self):
        free=self.available and self.token is None
        self.choose.setEnabled(free)
        self.choose_recovery.setEnabled(free)
        self.check_again.setEnabled(bool(free and self.last_directory))
        self.algorithm.setEnabled(free)
        self.compress.setEnabled(bool(free and self.preview and self.preview.entries))
        self.restore.setEnabled(bool(free and self.preview and self.restore_count))
        self.restore_selected.setEnabled(bool(free and self.preview and self.restore_rows))
        self.next_batch.setEnabled(bool(free and self.last_directory))
        self.stop.setEnabled(self.token is not None and not self.token.is_set())
        self.auto_days.setEnabled(free)
        self.auto_manage.setEnabled(self.available)
        self.refresh_auto_status()

    @staticmethod
    def policy_text(policy):
        def date(stamp):
            return datetime.fromtimestamp(stamp).strftime("%Y-%m-%d %H:%M")

        lines = [("已暂停" if not policy.enabled else policy.status),
                 f"闲置期限 {policy.days} 天"]
        if policy.enabled and policy.checked is not None and time.time() - policy.checked > 180:
            lines.append("后台近期未检查，恢复后会先核对日志")
        if policy.last_use is not None:
            lines.append("最近使用 " + date(policy.last_use))
        if policy.deadline is not None:
            lines.append("最早 " + date(policy.deadline))
        result = policy.result
        if result:
            saved = result["saved"]
            impact = ("已核实占用净减少 " + human_size(saved) if saved > 0 else
                      "已核实占用净增加 " + human_size(-saved) if saved < 0 else
                      "本批净占用未知" if result.get("allocation_unknown") else "已核实占用净变化 0 B")
            lines.append(f"{date(result['time'])}，状态改变 {result['changed']} 项，跳过 {result['skipped']} 项，{impact}")
            if result.get("pending"):
                lines.append(f"还有 {result['pending']} 项待处理")
            if result["message"]:
                lines.append(result["message"])
            if result["reasons"]:
                lines.append("跳过原因 " + "、".join(f"{reason} {n} 项" for reason, n in result["reasons"]))
        return "\n".join(lines)

    def refresh_auto_status(self):
        try:
            policy = self.policies.get(self.preview.root) if self.preview else None
        except (OSError, ValueError, sqlite3.Error) as error:
            self.auto_enable.setEnabled(False)
            self.auto_text.setText(str(error))
            return
        self.auto_enable.setEnabled(bool(self.available and not self.token and
                                         self.auto_supported and self.preview and not policy))
        if policy:
            self.auto_text.setText(self.policy_text(policy) + "\n可用「只查看还原记录」手动还原。")
        elif not self.token:
            self.auto_text.setText("后台压缩默认关闭。为便携软件目录单独启用后，关闭窗口也会继续观察。")

    def cancel(self):
        if self.token: self.token.set()
        self.controls()

    def pick(self):
        where=QFileDialog.getExistingDirectory(self,"选择便携软件目录（可在外接硬盘上）")
        if where: self.inspect(Path(where))

    def pick_recovery(self):
        where=QFileDialog.getExistingDirectory(self,"选择原先压缩过的便携软件目录",
                                                str(self.last_directory or ""))
        if where:
            self.inspect_recovery(Path(where))

    def inspect_recovery(self,root):
        if root is None or not self.available or self.token:
            return
        self.last_directory = root
        self.preview=None; self.restore_count=0; self.auto_supported=False
        token=self.token=Event()
        self.controls()
        self.result.setPlainText("正在只读检查还原记录，不扫描其他文件…")
        def show(value):
            p, records, capacity = value
            self.restore_rows = records
            self.preview,self.restore_count,self.token=p,len(records),None
            lines=[str(p.root), f"{len(records):,} 项还原记录。检查未读取文件内容，也没有更改文件。"]
            if records:
                lines.append(self.capacity_text(capacity))
            if not records:
                lines.append("没有同一磁盘、同一目录的恢复记录。请核对原硬盘和原目录。")
            lines.extend(f"{rel} · {reason}" for rel,reason in records[:240])
            if len(records)>240:
                lines.append("仅展示前 240 项；手动确认还原时仍会核对全部记录。")
            self.result.setPlainText("\n".join(lines))
            self.controls()
        def work(_):
            api = self.api_factory()
            p, rows = recovery_preview(root, api, self.journal_dir, cancel=token)
            return p, rows, restore_capacity(p, api, self.journal_dir, cancel=token)
        self.run_job("只读检查还原记录",work,token=token,success=show,failure=self.error,quiet=True)

    def error(self,message):
        self.token=None
        self.preview=None
        self.restore_count=0
        self.restore_rows=()
        self.result.setPlainText(str(message))
        self.controls()

    def inspect(self,root):
        if not self.available or self.token: return
        self.last_directory = root
        self.preview=None; self.restore_count=0
        self.token=Event(); self.controls()
        self.result.setPlainText("正在扫描和校验…")
        token=self.token
        def work(_):
            api=self.api_factory()
            p=plan(root,api,cancel=token)
            try: supported=bool(api.auto_safe(p.root))
            except (OSError,AttributeError): supported=False
            recovery, rows = recovery_preview(root, api, self.journal_dir, cancel=token)
            p = replace(p, recovery_token=recovery.recovery_token)
            return p, rows, supported, restore_capacity(p, api, self.journal_dir, cancel=token)
        self.run_job("便携软件透明压缩预览",work,token=token,success=self.show_preview,failure=self.error,quiet=True)

    def show_preview(self,value):
        self.preview, self.restore_rows, self.auto_supported, capacity = value
        self.restore_count, self.token = len(self.restore_rows), None
        p=self.preview
        lines=[str(p.root), f"候选 {len(p.entries)} 个（每批最多 240），跳过 {p.skipped} 个程序资源。",
               f"当前占用读数：{human_size(sum(e.bytes_before for e in p.entries))}（不是预计能省的空间）。",
               f"本工具的恢复记录：{self.restore_count} 项。"]
        resources = len(p.entries) + p.skipped
        if resources:
            lines.append(f"已扫描资源中的候选占比 {len(p.entries) / resources:.0%}。")
        if p.skip_reasons:
            lines.append("跳过原因 · " + " · ".join(f"{reason} {count} 项" for reason, count in p.skip_reasons))
        if self.restore_count:
            lines.append(self.capacity_text(capacity))
        lines.extend(f"{e.relative} · 智能方案 {e.hint}" for e in p.entries)
        self.result.setPlainText("\n".join(lines))
        self.controls()

    @staticmethod
    def capacity_text(report):
        return (f"可还原 {report.candidates} 项 · 卷可用 {human_size(report.free)}"
                f" · 预计净增长 {human_size(report.growth)}"
                f" · 单项临时预留 {human_size(report.scratch)}"
                f" · 建议可用 {human_size(report.required)}")

    def choose_restore_items(self):
        if not self.preview or not self.restore_rows or self.token:
            return
        dialog = QDialog(self)
        dialog.setWindowTitle("选择要先还原的文件")
        items = QListWidget(dialog)
        items.setSelectionMode(QAbstractItemView.SelectionMode.ExtendedSelection)
        for path, reason in self.restore_rows:
            items.addItem(f"{path} · {reason}")
            items.item(items.count() - 1).setData(Qt.ItemDataRole.UserRole, path)
        buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Ok | QDialogButtonBox.StandardButton.Cancel)
        buttons.accepted.connect(dialog.accept)
        buttons.rejected.connect(dialog.reject)
        layout = QVBoxLayout(dialog)
        layout.addWidget(items)
        layout.addWidget(buttons)
        dialog.resize(540, 360)
        if dialog.exec() != QDialog.DialogCode.Accepted:
            return
        chosen = tuple(item.data(Qt.ItemDataRole.UserRole) for item in items.selectedItems())
        if chosen:
            self.execute(False, selection=chosen)

    def execute(self, compress, *, selection=None):
        if self.token or self.preview is None:
            return
        p = self.preview
        algorithm = self.algorithm.currentData() if compress else None
        if compress and not p.entries or not compress and not self.restore_count:
            return
        title = "压缩便携软件文件" if compress else "恢复未压缩"
        if compress:
            self.confirm_operation(p, title, algorithm, None, None)
            return

        token = self.token = Event()
        self.controls()

        def previewed(capacity):
            self.token = None
            self.controls()
            if not token.is_set():
                self.confirm_operation(p, title, None, selection, capacity)

        self.run_job("预检还原空间", lambda _: restore_capacity(
            p, self.api_factory(), self.journal_dir, selection=selection, cancel=token),
            token=token, success=previewed, failure=self.error, quiet=True)

    def confirm_operation(self, p, title, algorithm, selection, capacity):
        message = str(p.root) + "\n\n"
        if algorithm:
            message += f"改动预览中的 {len(p.entries)} 个文件的 NTFS 压缩状态。"
        else:
            count = len(selection) if selection is not None else self.restore_count
            message += f"仅尝试还原 {count} 项记录。\n{self.capacity_text(capacity)}"
            if capacity.free < capacity.required:
                self.result.appendPlainText(message + "\n空间不足。可以选择较少项目先还原。")
                return
        message += "\n请先退出该软件，保持磁盘连接，并暂停软件更新。"
        buttons = QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No
        if QMessageBox.question(self, title, message, buttons, QMessageBox.StandardButton.No) != QMessageBox.StandardButton.Yes:
            return
        token = self.token = Event()
        self.controls()
        self.result.setPlainText("处理中。取消后会保留已完成项，并在下一项前停止。")
        self.run_job(title, lambda _: apply(p, self.api_factory(), self.journal_dir, algorithm=algorithm,
                                            cancel=token, selection=selection),
                     operation=True, token=token, success=self.operation_done, failure=self.error, quiet=True)

    def operation_done(self,result):
        n,skip,delta,why=result
        self.token=None;self.preview=None;self.restore_count=0;self.restore_rows=();self.controls()
        impact=f"净减少 {human_size(delta)}" if delta>0 else f"净增加 {human_size(-delta)}" if delta<0 else "净变化 0 B"
        self.result.setPlainText(f"确认压缩状态改变 {n} 项，状态未改变或保留 {skip} 项。已核实占用{impact}。"
            +(f"\n{why}" if why else "")+"\n可重新检查还原记录或预览下一批。")

    def enable_auto(self):
        if self.token or not self.auto_supported or not self.preview:
            return
        preview = self.preview
        days = self.auto_days.value()
        if QMessageBox.question(
            self, "启用关闭窗口后的自动压缩",
            f"{preview.root}\n\n"
            f"本目录及子目录内目前和以后符合规则的程序文件都在授权范围内。"
            f"连续闲置 {days} 天、接电且空闲后，Windows 才按批透明压缩。"
            "原快捷方式与 EXE 可照常使用。\n\n"
            "启用前会新建并清理隔离样本，验证本盘的压缩及还原。"
            "后台需能读取 Windows 安全日志中的进程创建和退出事件。"
            "可在「管理后台压缩」中暂停或移除，可用「只查看还原记录」手动还原。",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No,
        ) != QMessageBox.StandardButton.Yes:
            return
        token = self.token = Event()
        self.auto_text.setText("正在验证此卷的透明压缩及还原…")
        self.controls()

        def register(_):
            api = self.api_factory()
            policy = register_policy(preview, api, days)
            if qualify_auto(preview, api, token) and not token.is_set():
                self.policies.change(policy, schedule=self.schedule)

        def finished(_):
            self.token = None
            self.controls()

        def failed(error):
            finished(None)
            self.auto_text.setText(f"未启用后台压缩。{error}")

        self.run_job("登记后台压缩目录", register, operation=True, token=token,
                     success=finished, failure=failed, quiet=True)

    def manage_auto(self):
        dialog = QDialog(self)
        dialog.setWindowTitle("管理后台压缩")
        directories = QComboBox(dialog)
        directories.setAccessibleName("已登记的目录")
        details = QPlainTextEdit(dialog)
        details.setReadOnly(True)
        details.setAccessibleName("后台压缩状态")
        toggle = QPushButton(dialog)
        remove = QPushButton("移除策略", dialog)
        refresh = QPushButton("刷新", dialog)

        def display():
            policy = directories.currentData()
            toggle.setEnabled(policy is not None)
            remove.setEnabled(policy is not None)
            toggle.setText("暂停策略" if policy and policy.enabled else "恢复观察")
            details.setPlainText(self.policy_text(policy) if policy else "暂无已登记的目录。")

        def reload():
            selected = directories.currentText() or str(self.last_directory or "")
            directories.blockSignals(True)
            directories.clear()
            try:
                for policy in self.policies.all():
                    directories.addItem(policy.root, policy)
            except (OSError, ValueError, sqlite3.Error) as error:
                toggle.setEnabled(False)
                remove.setEnabled(False)
                details.setPlainText(str(error))
                return
            finally:
                index = directories.findText(selected)
                if index >= 0:
                    directories.setCurrentIndex(index)
                directories.blockSignals(False)
            display()

        def edit(delete):
            policy = directories.currentData()
            if policy is None:
                return
            if delete and QMessageBox.question(
                dialog, "移除后台压缩策略", "移除该目录的策略？现有文件及还原记录仍可使用。",
                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
                QMessageBox.StandardButton.No,
            ) != QMessageBox.StandardButton.Yes:
                return
            replacement = None
            if not delete:
                replacement = replace(policy, enabled=not policy.enabled, revision=uuid4().hex,
                                      registered=time.time() if not policy.enabled else policy.registered)
                replacement.reset("等待重新观察" if replacement.enabled else "已暂停")
            try:
                self.policies.change(replacement, root=policy.root, expected=policy.revision,
                                     schedule=self.schedule)
                reload()
                self.refresh_auto_status()
            except Exception as error:
                QMessageBox.warning(dialog, "后台策略未更改", str(error))

        directories.currentIndexChanged.connect(display)
        toggle.clicked.connect(lambda: edit(False))
        remove.clicked.connect(lambda: edit(True))
        refresh.clicked.connect(reload)
        buttons = QHBoxLayout()
        for button in (toggle, remove, refresh):
            buttons.addWidget(button)
        layout = QVBoxLayout(dialog)
        layout.addWidget(directories)
        layout.addLayout(buttons)
        layout.addWidget(details)
        layout.addWidget(QLabel("需要还原时，在软件压缩页选择「只查看还原记录」。"))
        reload()
        dialog.resize(640, 320)
        dialog.exec()
