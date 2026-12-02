"""主窗口：串口/波特率/目标地址选择，采集状态与日志展示。"""

from __future__ import annotations

import json
from datetime import datetime
from pathlib import Path
from urllib.parse import urlsplit

import serial.tools.list_ports
from PySide6.QtCore import QObject, Qt, QTimer, Signal
from PySide6.QtGui import QFont
from PySide6.QtWidgets import (
    QComboBox,
    QFileDialog,
    QFormLayout,
    QGridLayout,
    QGroupBox,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QLineEdit,
    QMainWindow,
    QMessageBox,
    QPlainTextEdit,
    QPushButton,
    QTableWidget,
    QTableWidgetItem,
    QTabWidget,
    QVBoxLayout,
    QWidget,
)

from app import config, protocol
from app.buffer import TagBuffer
from app.reader import Reader
from app.uploader import Uploader

BAUD_RATES = [9600, 19200, 28800, 38400, 57600, 115200, 230400, 460800, 921600]
DEFAULT_BAUD = 115200
MAX_TAG_ROWS = 50
MAX_LOG_LINES = 2000
STATS_INTERVAL_MS = 500
BATCH_RETRY_INTERVAL = 0.5


class Bridge(QObject):
    tag = Signal(str, object)
    tid = Signal(str, str)
    version = Signal(str)
    handshake_failed = Signal(str)
    runtime_error = Signal(str)
    log = Signal(str)
    write_state = Signal(bool)
    write_result = Signal(object)


class MainWindow(QMainWindow):
    def __init__(self) -> None:
        super().__init__()
        self.setWindowTitle(f"RFID EPC 采集上传工具 {config.APP_VERSION}")
        self.resize(940, 780)

        self._config = config.load_config()
        self._buffer: TagBuffer | None = None
        self._reader: Reader | None = None
        self._uploader: Uploader | None = None
        self._stopping = False
        self._running = False
        self._write_busy = False
        self._batch_records: list[bytes] = []
        self._batch_path = ""
        self._batch_queue: list[tuple[str, bytes, int]] = []
        self._batch_total = 0
        self._batch_results: list[dict] = []
        self._batch_active = False
        self._batch_current: tuple[str, bytes, int] | None = None
        self._batch_skipped_records = 0
        self._batch_untouched_cards = 0
        self._batch_cancel_requested = False
        self._batch_attempts: dict[int, int] = {}
        self._tag_window_count_value = -1
        self._batch_count_value = -1

        self._bridge = Bridge(self)
        self._bridge.tag.connect(self._on_tag)
        self._bridge.tid.connect(self._on_tid)
        self._bridge.version.connect(self._on_version)
        self._bridge.handshake_failed.connect(self._on_handshake_failed)
        self._bridge.runtime_error.connect(self._on_runtime_error)
        self._bridge.log.connect(self._show_worker_log)
        self._bridge.write_state.connect(self._on_write_state)
        self._bridge.write_result.connect(self._on_write_result)

        self._build_ui()
        self._refresh_ports()
        self._apply_config()

        self._stats_timer = QTimer(self)
        self._stats_timer.setInterval(STATS_INTERVAL_MS)
        self._stats_timer.timeout.connect(self._refresh_stats)
        self._stats_timer.start()

    def _build_ui(self) -> None:
        self.tabs = QTabWidget()
        self.tabs.addTab(self._build_collect_page(), "采集")
        self.tabs.addTab(self._build_write_page(), "写入")
        self.setCentralWidget(self.tabs)

    def _build_collect_page(self) -> QWidget:
        root = QWidget()
        layout = QVBoxLayout(root)

        settings = QGroupBox("连接设置")
        form = QFormLayout(settings)

        self.port_combo = QComboBox()
        self.refresh_btn = QPushButton("刷新")
        self.refresh_btn.clicked.connect(self._on_refresh_ports)
        port_row = QWidget()
        port_layout = QHBoxLayout(port_row)
        port_layout.setContentsMargins(0, 0, 0, 0)
        port_layout.addWidget(self.port_combo, 1)
        port_layout.addWidget(self.refresh_btn)
        form.addRow("串口设备", port_row)

        self.baud_combo = QComboBox()
        for baud in BAUD_RATES:
            self.baud_combo.addItem(str(baud), baud)
        form.addRow("波特率", self.baud_combo)

        self.url_edit = QLineEdit()
        self.url_edit.setPlaceholderText("http://127.0.0.1:8000/api/epc")
        form.addRow("HTTP 目标地址", self.url_edit)

        self.device_edit = QLineEdit()
        self.device_edit.setPlaceholderText("RFID-PLATE-001")
        form.addRow("设备 ID", self.device_edit)
        layout.addWidget(settings)

        buttons = QHBoxLayout()
        self.start_btn = QPushButton("开始采集")
        self.start_btn.clicked.connect(self._on_start)
        self.stop_btn = QPushButton("停止")
        self.stop_btn.setEnabled(False)
        self.stop_btn.clicked.connect(self._on_stop)
        buttons.addWidget(self.start_btn)
        buttons.addWidget(self.stop_btn)
        buttons.addStretch(1)
        layout.addLayout(buttons)

        status = QGroupBox("运行状态")
        grid = QGridLayout(status)
        grid.addWidget(QLabel("状态："), 0, 0)
        self.state_value = QLabel("空闲")
        self.state_value.setMinimumWidth(80)
        grid.addWidget(self.state_value, 0, 1)
        grid.addWidget(QLabel("硬件版本："), 0, 2)
        self.version_value = QLabel("—")
        grid.addWidget(self.version_value, 0, 3)

        stats = [
            ("轮询次数", "poll_value"),
            ("空盘次数", "empty_value"),
            ("读到标签", "tag_value"),
            ("上传成功", "success_value"),
            ("上传失败", "failure_value"),
            ("缓冲条数", "buffer_value"),
        ]
        for index, (text, attr) in enumerate(stats):
            row = 1 + index // 3
            column = (index % 3) * 2
            grid.addWidget(QLabel(f"{text}："), row, column)
            value = QLabel("0")
            setattr(self, attr, value)
            grid.addWidget(value, row, column + 1)
        grid.setColumnStretch(5, 1)
        layout.addWidget(status)

        tags = QGroupBox("最近标签")
        tags_layout = QVBoxLayout(tags)
        self.tag_table = QTableWidget(0, 4)
        self.tag_table.setHorizontalHeaderLabels(["EPC", "TID", "RSSI", "时间"])
        self.tag_table.setEditTriggers(QTableWidget.EditTrigger.NoEditTriggers)
        self.tag_table.setSelectionBehavior(QTableWidget.SelectionBehavior.SelectRows)
        self.tag_table.verticalHeader().setVisible(False)
        header = self.tag_table.horizontalHeader()
        header.setSectionResizeMode(0, QHeaderView.ResizeMode.Stretch)
        header.setSectionResizeMode(1, QHeaderView.ResizeMode.ResizeToContents)
        header.setSectionResizeMode(2, QHeaderView.ResizeMode.ResizeToContents)
        header.setSectionResizeMode(3, QHeaderView.ResizeMode.ResizeToContents)
        self.tag_table.setMaximumHeight(190)
        tags_layout.addWidget(self.tag_table)
        layout.addWidget(tags)

        log_group = QGroupBox("日志")
        log_layout = QVBoxLayout(log_group)
        self.log_view = QPlainTextEdit()
        self.log_view.setReadOnly(True)
        self.log_view.setMaximumBlockCount(MAX_LOG_LINES)
        self.log_view.setFont(QFont("Consolas", 9))
        log_layout.addWidget(self.log_view)
        layout.addWidget(log_group, 1)

        return root

    def _build_write_page(self) -> QWidget:
        root = QWidget()
        layout = QVBoxLayout(root)

        tip = QLabel(
            "需先在“采集”页开始采集。识别到的标签在独立窗口显示；"
            "选中标签后输入新的 EPC（连续 HEX），写入标签 EPC 区。"
        )
        tip.setWordWrap(True)
        layout.addWidget(tip)

        self._create_tag_window()
        tag_row = QHBoxLayout()
        self.tag_window_btn = QPushButton("打开识别到的标签窗口")
        self.tag_window_btn.clicked.connect(self._show_tag_window)
        tag_row.addWidget(self.tag_window_btn)
        self.tag_window_hint = QLabel(
            "窗口内显示 EPC / TID / RSSI / 最后识别，选中一行后在主窗口写入。"
        )
        self.tag_window_hint.setWordWrap(True)
        tag_row.addWidget(self.tag_window_hint, 1)
        layout.addLayout(tag_row)

        self.write_selection_label = QLabel("未选择标签")
        self.write_selection_label.setWordWrap(True)
        layout.addWidget(self.write_selection_label)

        form = QFormLayout()
        self.write_epc_edit = QLineEdit()
        self.write_epc_edit.setPlaceholderText("E2003412AABBCCDD")
        self.write_epc_edit.textChanged.connect(self._update_write_button)
        form.addRow("新 EPC", self.write_epc_edit)
        layout.addLayout(form)

        hints = QLabel(
            "写入标签 EPC 区（MemBank=0x01，从 word1 写入 PC + 新 EPC），标签 EPC 会被替换。\n"
            "输入连续十六进制，不要空格，例如 E2003412AABBCCDD；长度 4~60 个字符（2~30 字节）且为偶数。\n"
            "PC 按新 EPC 长度自动计算，CRC 由标签自动更新。\n"
            "EPC 区容量不足或长度超过标签支持范围返回 0xB3，已锁定返回 0xB4。\n"
            "Access Password 固定 00000000（不发送 Access 指令）。"
        )
        hints.setWordWrap(True)
        layout.addWidget(hints)

        self.write_hint = QLabel("请先选择要写入的标签")
        self.write_hint.setWordWrap(True)
        layout.addWidget(self.write_hint)

        self.write_btn = QPushButton("写入")
        self.write_btn.setEnabled(False)
        self.write_btn.clicked.connect(self._on_write)
        layout.addWidget(self.write_btn)

        result_group = QGroupBox("写入结果")
        result_layout = QVBoxLayout(result_group)
        self.write_result = QPlainTextEdit()
        self.write_result.setReadOnly(True)
        self.write_result.setMaximumHeight(120)
        result_layout.addWidget(self.write_result)
        layout.addWidget(result_group)

        batch_group = QGroupBox("批量写入")
        batch_layout = QVBoxLayout(batch_group)
        self.batch_count_label = QLabel("当前识别到 0 张卡")
        batch_layout.addWidget(self.batch_count_label)
        batch_hint = QLabel("写入失败会自动重试，直到成功或点击“停止批量写入”。")
        batch_hint.setWordWrap(True)
        batch_layout.addWidget(batch_hint)

        batch_file_row = QHBoxLayout()
        self.batch_import_btn = QPushButton("导入 JSON…")
        self.batch_import_btn.clicked.connect(self._on_batch_import)
        batch_file_row.addWidget(self.batch_import_btn)
        self.batch_file_label = QLabel("未导入 JSON")
        self.batch_file_label.setWordWrap(True)
        batch_file_row.addWidget(self.batch_file_label, 1)
        batch_layout.addLayout(batch_file_row)

        self.batch_start_btn = QPushButton("开始批量写入")
        self.batch_start_btn.setEnabled(False)
        self.batch_start_btn.clicked.connect(self._on_batch_write)
        batch_layout.addWidget(self.batch_start_btn)

        self.batch_progress = QLabel("")
        self.batch_progress.setWordWrap(True)
        batch_layout.addWidget(self.batch_progress)

        self.batch_report = QPlainTextEdit()
        self.batch_report.setReadOnly(True)
        self.batch_report.setMaximumHeight(140)
        batch_layout.addWidget(self.batch_report)
        layout.addWidget(batch_group)

        self._update_write_button()
        self._update_batch_controls()
        return root

    def _create_tag_window(self) -> None:
        self._tag_window = QWidget(self, Qt.Window)
        self._tag_window.setWindowTitle("识别到的标签（唯一）")
        self._tag_window.resize(900, 520)
        tag_layout = QVBoxLayout(self._tag_window)

        hint = QLabel("采集过程中识别到的唯一标签；选中一行后回到主窗口点击“写入”。")
        hint.setWordWrap(True)
        tag_layout.addWidget(hint)

        self.unique_table = QTableWidget(0, 4)
        self.unique_table.setHorizontalHeaderLabels(["EPC", "TID", "RSSI", "最后识别"])
        self.unique_table.setEditTriggers(QTableWidget.EditTrigger.NoEditTriggers)
        self.unique_table.setSelectionBehavior(QTableWidget.SelectionBehavior.SelectRows)
        self.unique_table.setSelectionMode(QTableWidget.SelectionMode.SingleSelection)
        self.unique_table.verticalHeader().setVisible(False)
        header = self.unique_table.horizontalHeader()
        header.setSectionResizeMode(0, QHeaderView.ResizeMode.Stretch)
        header.setSectionResizeMode(1, QHeaderView.ResizeMode.ResizeToContents)
        header.setSectionResizeMode(2, QHeaderView.ResizeMode.ResizeToContents)
        header.setSectionResizeMode(3, QHeaderView.ResizeMode.ResizeToContents)
        self.unique_table.itemSelectionChanged.connect(self._update_write_button)
        tag_layout.addWidget(self.unique_table, 1)

        self.tag_window_count = QLabel("共 0 张")
        tag_layout.addWidget(self.tag_window_count)
        self._tag_window.hide()

    def _show_tag_window(self) -> None:
        self._tag_window.show()
        self._tag_window.raise_()
        self._tag_window.activateWindow()

    def _apply_config(self) -> None:
        url = self._config.get("url", "")
        if url:
            self.url_edit.setText(url)
        self.device_edit.setText(self._config.get("device_id", ""))
        index = self.baud_combo.findData(self._config.get("baud", DEFAULT_BAUD))
        self.baud_combo.setCurrentIndex(index if index >= 0 else self.baud_combo.findData(DEFAULT_BAUD))

    def _refresh_ports(self, preferred: str | None = None) -> None:
        if preferred is None:
            preferred = self.port_combo.currentData() or self._config.get("port", "")
        self.port_combo.clear()
        ports = sorted(serial.tools.list_ports.comports(), key=lambda item: item.device)
        for info in ports:
            label = info.device
            if info.description and info.description != "n/a":
                label = f"{info.device} - {info.description}"
            self.port_combo.addItem(label, info.device)
        if not ports:
            self.port_combo.addItem("未找到串口", None)
            return
        index = self.port_combo.findData(preferred)
        if index >= 0:
            self.port_combo.setCurrentIndex(index)

    def _on_refresh_ports(self) -> None:
        self._refresh_ports()
        self._append_log("已刷新串口列表")

    def _on_start(self) -> None:
        if self._reader is not None:
            return
        port = self.port_combo.currentData()
        if not port:
            QMessageBox.warning(self, "未选择串口", "没有可用串口，请连接设备后点击“刷新”。")
            return
        url = self.url_edit.text().strip()
        error = self._validate_url(url)
        if error:
            QMessageBox.warning(self, "地址无效", error)
            self.url_edit.setFocus()
            return
        baud = self.baud_combo.currentData()
        if baud is None:
            QMessageBox.warning(self, "未选择波特率", "请选择波特率。")
            return

        self._config.update(
            {"port": port, "baud": baud, "url": url, "device_id": self.device_edit.text().strip()}
        )
        config.save_config(self._config)

        self._buffer = TagBuffer()
        self._reader = Reader(
            port,
            baud,
            self._buffer,
            on_tag=self._bridge.tag.emit,
            on_tid=self._bridge.tid.emit,
            on_version=self._bridge.version.emit,
            on_handshake_failed=self._bridge.handshake_failed.emit,
            on_runtime_error=self._bridge.runtime_error.emit,
            on_log=self._bridge.log.emit,
            on_write_state=self._bridge.write_state.emit,
            on_write_result=self._bridge.write_result.emit,
        )
        self.tag_table.setRowCount(0)
        self.unique_table.setRowCount(0)
        self.write_result.clear()
        self._batch_active = False
        self._batch_current = None
        self._batch_queue = []
        self._batch_records = []
        self._batch_path = ""
        self._batch_results = []
        self._batch_skipped_records = 0
        self._batch_untouched_cards = 0
        self._batch_cancel_requested = False
        self._batch_attempts = {}
        self._write_busy = False
        self.batch_file_label.setText("未导入 JSON")
        self.batch_progress.setText("")
        self.batch_report.clear()
        self._update_batch_controls()
        self._set_running(True)
        self.state_value.setText("读取硬件版本…")
        self._append_log(f"打开串口 {port} @ {baud}，读取硬件版本…")
        self._reader.start()

    def _on_stop(self) -> None:
        self._stop()

    def _stop(self) -> None:
        if self._stopping:
            return
        self._stopping = True
        if self._batch_active:
            self._batch_cancel_requested = True
            self.batch_progress.setText("正在停止批量写入…")
        reader, uploader, buffer = self._reader, self._uploader, self._buffer
        self._reader = self._uploader = self._buffer = None
        if reader is not None:
            reader.stop()
            reader.join(timeout=3)
        if buffer is not None:
            buffer.stop()
        if uploader is not None:
            uploader.stop()
            uploader.join(timeout=8)
            if uploader.is_alive():
                self._append_log("上传线程未在 8 秒内退出，程序退出时将被终止")
        if self._batch_active:
            self._finish_batch(cancelled=True)
        self._set_running(False)
        self.state_value.setText("空闲")
        self._append_log("采集已停止")
        self._stopping = False

    def _set_running(self, running: bool) -> None:
        self._running = running
        for widget in (
            self.port_combo,
            self.refresh_btn,
            self.baud_combo,
            self.url_edit,
            self.device_edit,
        ):
            widget.setEnabled(not running)
        self.start_btn.setEnabled(not running)
        self.stop_btn.setEnabled(running)
        self.unique_table.setEnabled(running)
        self.write_epc_edit.setEnabled(running)
        if not running:
            self._write_busy = False
        self._update_write_button()
        self._update_batch_controls()

    def _on_version(self, version: str) -> None:
        self.version_value.setText(version or "—")
        self.state_value.setText("采集中")
        self._append_log(f"硬件版本：{version}")
        self._update_batch_controls()
        if self._uploader is not None or self._buffer is None:
            return
        self._uploader = Uploader(
            self._buffer,
            self.url_edit.text().strip(),
            device_id=self.device_edit.text().strip(),
            on_log=self._bridge.log.emit,
        )
        self._uploader.start()

    def _on_tag(self, epc: str, rssi: object) -> None:
        tid = self._reader.get_tid(epc) if self._reader is not None else ""
        self.tag_table.insertRow(0)
        self.tag_table.setItem(0, 0, QTableWidgetItem(epc))
        self.tag_table.setItem(0, 1, QTableWidgetItem(tid or "—"))
        rssi_text = f"{rssi} dBm" if rssi is not None else "—"
        self.tag_table.setItem(0, 2, QTableWidgetItem(rssi_text))
        stamp = datetime.now().strftime("%H:%M:%S.%f")[:-3]
        self.tag_table.setItem(0, 3, QTableWidgetItem(stamp))
        while self.tag_table.rowCount() > MAX_TAG_ROWS:
            self.tag_table.removeRow(self.tag_table.rowCount() - 1)
        self._record_unique_tag(epc, tid, rssi_text, stamp)

    def _on_tid(self, epc: str, tid: str) -> None:
        text = tid or "—"
        for row in range(self.tag_table.rowCount()):
            item = self.tag_table.item(row, 0)
            if item is not None and item.text() == epc:
                self.tag_table.item(row, 1).setText(text)
        for row in range(self.unique_table.rowCount()):
            item = self.unique_table.item(row, 0)
            if item is not None and item.text() == epc:
                self.unique_table.item(row, 1).setText(text)
                return

    def _record_unique_tag(self, epc: str, tid: str, rssi_text: str, stamp: str) -> None:
        for row in range(self.unique_table.rowCount()):
            if self.unique_table.item(row, 0).text() == epc:
                self.unique_table.item(row, 1).setText(tid or "—")
                self.unique_table.item(row, 2).setText(rssi_text)
                self.unique_table.item(row, 3).setText(stamp)
                if self._is_selected_row(row):
                    self._update_write_button()
                self._update_batch_controls()
                return
        row = self.unique_table.rowCount()
        self.unique_table.insertRow(row)
        self.unique_table.setItem(row, 0, QTableWidgetItem(epc))
        self.unique_table.setItem(row, 1, QTableWidgetItem(tid or "—"))
        self.unique_table.setItem(row, 2, QTableWidgetItem(rssi_text))
        self.unique_table.setItem(row, 3, QTableWidgetItem(stamp))
        self._update_batch_controls()

    def _is_selected_row(self, row: int) -> bool:
        return any(index.row() == row for index in self.unique_table.selectedIndexes())

    def _selected_epc(self) -> str | None:
        rows = self.unique_table.selectionModel().selectedRows()
        if not rows:
            return None
        item = self.unique_table.item(rows[0].row(), 0)
        return item.text() if item else None

    def _update_write_button(self) -> None:
        epc = self._selected_epc()
        if epc is None:
            self.write_selection_label.setText("未选择标签")
            self.write_hint.setText("请先在上表选择要写入的标签")
            ok = False
        else:
            self.write_selection_label.setText(f"当前选择：{epc}")
            try:
                data = protocol.prepare_epc_write(self.write_epc_edit.text())
            except ValueError as exc:
                self.write_hint.setText(str(exc))
                ok = False
            else:
                self.write_hint.setText(
                    f"输入合法：{len(data)} 字节（{len(data) * 2} 个连续 HEX 字符），"
                    f"写入后 EPC 将变为 {data.hex().upper()}"
                )
                ok = True
        self.write_btn.setEnabled(
            ok and self._running and not self._write_busy and not self._batch_active
        )

    def _on_write_state(self, running: bool) -> None:
        self._write_busy = running
        busy = running or self._batch_active
        self.unique_table.setEnabled(self._running and not busy)
        self.write_epc_edit.setEnabled(self._running and not busy)
        self._update_write_button()
        self._update_batch_controls()

    def _on_write(self) -> None:
        epc = self._selected_epc()
        if epc is None or self._reader is None or self._write_busy or self._batch_active:
            return
        try:
            data = protocol.prepare_epc_write(self.write_epc_edit.text())
        except ValueError as exc:
            self.write_result.setPlainText(f"输入无效：{exc}")
            return
        self._reader.set_write_mode(True)
        if self._reader is None or not self._reader.submit_epc_write(epc, data):
            if self._reader is not None:
                self._reader.set_write_mode(False)
            self.write_result.setPlainText("写入任务未提交：当前已有写入任务或采集未就绪")
            return
        self._write_busy = True
        self.write_result.setPlainText(f"已提交：{epc} → {data.hex().upper()}，等待结果…")
        self._update_write_button()
        self._append_log(f"提交写入 EPC：{epc} → {data.hex().upper()}")

    def _replace_epc_row(self, old_epc: str, new_epc: str) -> None:
        for row in range(self.unique_table.rowCount()):
            item = self.unique_table.item(row, 0)
            if item is not None and item.text() == old_epc:
                item.setText(new_epc)
                if self._is_selected_row(row):
                    self.write_selection_label.setText(f"当前选择：{new_epc}")
                return

    def _on_write_result(self, result: dict) -> None:
        if self._batch_active:
            self._handle_batch_result(result)
            return
        if self._reader is not None:
            self._reader.set_write_mode(False)
        self._write_busy = False
        lines = [
            f"结果：{'成功' if result['ok'] else '失败'}",
            f"说明：{result['message']}",
            f"原 EPC：{result['epc']}",
            f"新 EPC：{result['new_epc']}",
        ]
        if result["read_epc"]:
            lines.append(f"回读 EPC：{result['read_epc']}")
        if result["readbacks"]:
            lines.append("回读数据：" + " / ".join(result["readbacks"]))
        self.write_result.setPlainText("\n".join(lines))
        if result["ok"]:
            self._replace_epc_row(result["epc"], result["new_epc"])
        self._append_log(f"写入{'成功' if result['ok'] else '失败'}：{result['message']}")
        self._update_write_button()
        self._update_batch_controls()

    @staticmethod
    def _load_batch_records(path: str) -> list[bytes]:
        try:
            data = json.loads(Path(path).read_text(encoding="utf-8-sig"))
        except Exception as exc:
            raise ValueError(f"JSON 读取失败：{exc}") from exc
        if not isinstance(data, list) or not data:
            raise ValueError("JSON 必须是字符串数组，且不能为空")
        records: list[bytes] = []
        for index, item in enumerate(data, 1):
            if not isinstance(item, str):
                raise ValueError(f"第 {index} 条不是字符串")
            compact = "".join(item.split())
            if not compact:
                raise ValueError(f"第 {index} 条为空")
            spaced = " ".join(compact[i : i + 2] for i in range(0, len(compact), 2))
            try:
                records.append(protocol.prepare_epc_write(spaced))
            except ValueError as exc:
                raise ValueError(f"第 {index} 条无效：{exc}") from exc
        return records

    def _on_batch_import(self) -> None:
        if self._batch_active or self._write_busy:
            return
        path, _ = QFileDialog.getOpenFileName(
            self, "导入写入数据", "", "JSON 文件 (*.json);;所有文件 (*)"
        )
        if not path:
            return
        try:
            records = self._load_batch_records(path)
        except ValueError as exc:
            self._batch_records = []
            self._batch_path = ""
            self.batch_file_label.setText("未导入 JSON")
            self.batch_progress.setText("")
            self.batch_report.setPlainText(f"导入失败：{exc}")
            self._update_batch_controls()
            return
        self._batch_records = records
        self._batch_path = path
        self.batch_file_label.setText(f"{Path(path).name}（{len(records)} 条）")
        self.batch_progress.setText(f"已导入 {len(records)} 条数据，等待开始")
        self.batch_report.clear()
        self._update_batch_controls()
        self._append_log(f"批量写入：已导入 {Path(path).name}，{len(records)} 条")

    def _update_batch_controls(self) -> None:
        if not hasattr(self, "batch_start_btn"):
            return
        count = self.unique_table.rowCount()
        ready = self._reader is not None and bool(self._reader.version)
        if count != self._batch_count_value:
            self._batch_count_value = count
            self.batch_count_label.setText(
                f"当前识别到 {count} 张卡（按表格顺序对应数据）"
            )
            if hasattr(self, "tag_window_count"):
                self.tag_window_count.setText(f"共 {count} 张")
                self._tag_window.setWindowTitle(f"识别到的标签（唯一） - {count} 张")
        if self._batch_active:
            self.batch_import_btn.setEnabled(False)
            self.batch_start_btn.setEnabled(not self._batch_cancel_requested)
            self.batch_start_btn.setText(
                "停止中…" if self._batch_cancel_requested else "停止批量写入"
            )
            return
        busy = self._write_busy
        self.batch_import_btn.setEnabled(self._running and not busy)
        self.batch_start_btn.setEnabled(
            self._running
            and ready
            and not busy
            and count > 0
            and bool(self._batch_records)
        )
        self.batch_start_btn.setText("开始批量写入")

    def _on_batch_write(self) -> None:
        if self._batch_active:
            self._cancel_batch()
            return
        if self._write_busy or self._reader is None:
            return
        if not self._reader.version:
            self.batch_progress.setText("采集未就绪，请等待硬件版本读取成功")
            return
        if not self._batch_records:
            self.batch_progress.setText("请先导入 JSON 数据")
            return
        cards = []
        for row in range(self.unique_table.rowCount()):
            item = self.unique_table.item(row, 0)
            if item is not None and item.text():
                cards.append(item.text())
        if not cards:
            self.batch_progress.setText("当前没有识别到标签")
            return
        total = min(len(cards), len(self._batch_records))
        self._batch_total = total
        self._batch_results = []
        self._batch_queue = [
            (cards[index], self._batch_records[index], index + 1)
            for index in range(total)
        ]
        self._batch_skipped_records = max(0, len(self._batch_records) - total)
        self._batch_untouched_cards = max(0, len(cards) - total)
        self._batch_active = True
        self._batch_current = None
        self._batch_cancel_requested = False
        self._batch_attempts = {}
        self.batch_report.clear()
        self.batch_progress.setText(f"准备写入 {total} 张卡…")
        self._append_log(f"开始批量写入：{total} 张卡")
        self._update_batch_controls()
        self._update_write_button()
        if self._reader is not None:
            self._reader.set_write_mode(True)
        self._submit_next_batch()

    def _submit_next_batch(self) -> None:
        if not self._batch_active:
            return
        if not self._batch_queue:
            self._finish_batch()
            return
        old_epc, new_epc, seq = self._batch_queue.pop(0)
        self._batch_current = (old_epc, new_epc, seq)
        self._submit_batch_item(old_epc, new_epc, seq)

    def _submit_batch_item(self, old_epc: str, new_epc: bytes, seq: int) -> None:
        if not self._batch_active:
            return
        attempts = self._batch_attempts.get(seq, 0) + 1
        self._batch_attempts[seq] = attempts
        new_hex = new_epc.hex().upper()
        self.batch_progress.setText(
            f"正在写入 {seq}/{self._batch_total}（第 {attempts} 次）："
            f"{old_epc} → {new_hex}"
        )
        self._write_busy = True
        if self._reader is None or not self._reader.submit_epc_write(old_epc, new_epc):
            self._write_busy = False
            self._retry_batch_after_delay(seq, "任务未提交：采集未就绪或已有写入任务")

    def _retry_batch_after_delay(self, seq: int, message: str) -> None:
        if not self._batch_active:
            return
        if self._batch_cancel_requested:
            self._finish_batch(cancelled=True)
            return
        self.batch_progress.setText(
            f"{seq}/{self._batch_total} 第 {self._batch_attempts.get(seq, 1)} 次失败，"
            f"{BATCH_RETRY_INTERVAL:.1f} 秒后重试：{message}"
        )
        self._update_batch_controls()
        QTimer.singleShot(
            int(BATCH_RETRY_INTERVAL * 1000), self._retry_current_batch
        )

    def _retry_current_batch(self) -> None:
        if not self._batch_active:
            return
        if self._batch_cancel_requested:
            self._finish_batch(cancelled=True)
            return
        current = self._batch_current
        if current is None:
            self._submit_next_batch()
            return
        self._submit_batch_item(*current)

    def _cancel_batch(self) -> None:
        if not self._batch_active or self._batch_cancel_requested:
            return
        self._batch_cancel_requested = True
        self.batch_progress.setText("正在停止批量写入…")
        self._update_batch_controls()
        if not self._write_busy:
            self._finish_batch(cancelled=True)

    def _handle_batch_result(self, result: dict) -> None:
        current = self._batch_current
        if current is None:
            return
        old_epc, new_epc, seq = current
        new_hex = new_epc.hex().upper()
        attempts = self._batch_attempts.get(seq, 0)
        self._write_busy = False
        if result["ok"]:
            self._batch_results.append(
                {
                    "seq": seq,
                    "old": old_epc,
                    "new": new_hex,
                    "ok": True,
                    "cancelled": False,
                    "attempts": attempts,
                    "message": result["message"],
                    "read_epc": result.get("read_epc"),
                    "readbacks": list(result.get("readbacks") or []),
                }
            )
            self._replace_epc_row(old_epc, new_hex)
            self.batch_report.appendPlainText(
                f"{seq}. {old_epc} → {new_hex}：成功（尝试 {attempts} 次）"
            )
            self._batch_current = None
            if self._batch_cancel_requested:
                self._finish_batch(cancelled=True)
                return
            self._update_batch_controls()
            QTimer.singleShot(0, self._submit_next_batch)
            return

        if self._batch_cancel_requested:
            self._batch_results.append(
                {
                    "seq": seq,
                    "old": old_epc,
                    "new": new_hex,
                    "ok": False,
                    "cancelled": True,
                    "attempts": attempts,
                    "message": result["message"],
                    "read_epc": result.get("read_epc"),
                    "readbacks": list(result.get("readbacks") or []),
                }
            )
            self.batch_report.appendPlainText(
                f"{seq}. {old_epc} → {new_hex}：已取消"
                f"（尝试 {attempts} 次，最后一次：{result['message']}）"
            )
            self._batch_current = None
            self._finish_batch(cancelled=True)
            return

        if attempts <= 1:
            self.batch_report.appendPlainText(
                f"{seq}. {old_epc} → {new_hex}：首次失败，自动重试"
                f"（{result['message']}）"
            )
        self._retry_batch_after_delay(seq, result["message"])

    def _finish_batch(self, cancelled: bool = False) -> None:
        if cancelled and self._batch_current is not None:
            old_epc, new_epc, seq = self._batch_current
            attempts = self._batch_attempts.get(seq, 0)
            self._batch_results.append(
                {
                    "seq": seq,
                    "old": old_epc,
                    "new": new_epc.hex().upper(),
                    "ok": False,
                    "cancelled": True,
                    "attempts": attempts,
                    "message": "用户终止",
                    "read_epc": None,
                    "readbacks": [],
                }
            )
            self.batch_report.appendPlainText(
                f"{seq}. {old_epc} → {new_epc.hex().upper()}：已取消"
                f"（尝试 {attempts} 次）"
            )
            self._batch_current = None

        success = sum(1 for item in self._batch_results if item["ok"])
        cancelled_count = sum(
            1 for item in self._batch_results if item.get("cancelled")
        )
        unprocessed = len(self._batch_queue)
        lines = [
            f"批量写入完成：成功 {success}，取消 {cancelled_count}，未写入 {unprocessed}"
        ]
        if self._batch_skipped_records:
            lines.append(f"数据条数多于卡数，忽略后 {self._batch_skipped_records} 条数据")
        if self._batch_untouched_cards:
            lines.append(f"卡数多于数据条数，后 {self._batch_untouched_cards} 张卡未写入")
        if self._batch_path:
            lines.append(f"数据文件：{Path(self._batch_path).name}")
        self.batch_report.appendPlainText("")
        self.batch_report.appendPlainText("\n".join(lines))
        self.batch_progress.setText(
            f"批量写入完成：成功 {success}，取消 {cancelled_count}，未写入 {unprocessed}"
        )
        self._append_log(
            f"批量写入完成：成功 {success}，取消 {cancelled_count}，未写入 {unprocessed}"
        )
        self._batch_active = False
        self._batch_current = None
        self._batch_queue = []
        self._batch_records = []
        self._batch_path = ""
        self._batch_skipped_records = 0
        self._batch_untouched_cards = 0
        self._batch_cancel_requested = False
        self._batch_attempts = {}
        self._write_busy = False
        if self._reader is not None:
            self._reader.set_write_mode(False)
        self.batch_file_label.setText("未导入 JSON")
        self.unique_table.setEnabled(self._running)
        self.write_epc_edit.setEnabled(self._running)
        self._update_batch_controls()
        self._update_write_button()

    def _on_handshake_failed(self, message: str) -> None:
        self._show_worker_log(f"错误：{message}")
        QMessageBox.critical(
            self,
            "读取硬件版本失败",
            f"{message}\n\n请检查串口、波特率与接线后重新选择。",
        )
        self._stop()
        self._refresh_ports()
        self.port_combo.setFocus()

    def _on_runtime_error(self, message: str) -> None:
        self._show_worker_log(f"错误：{message}")
        QMessageBox.critical(self, "采集已停止", message)
        self._stop()
        self._refresh_ports()

    def _refresh_stats(self) -> None:
        reader = self._reader
        uploader = self._uploader
        buffer = self._buffer
        self.poll_value.setText(str(reader.polls) if reader else "0")
        self.empty_value.setText(str(reader.empty_polls) if reader else "0")
        self.tag_value.setText(str(reader.tags) if reader else "0")
        self.success_value.setText(str(uploader.success_batches) if uploader else "0")
        self.failure_value.setText(str(uploader.failed_batches) if uploader else "0")
        self.buffer_value.setText(str(buffer.size()) if buffer else "0")

    def _validate_url(self, url: str) -> str:
        if not url:
            return "请填写 HTTP 目标地址。"
        parts = urlsplit(url)
        if parts.scheme not in ("http", "https"):
            return "地址必须以 http:// 或 https:// 开头。"
        if not parts.netloc:
            return "地址缺少主机名。"
        return ""

    def _show_worker_log(self, message: str) -> None:
        stamp = datetime.now().strftime("%H:%M:%S")
        self.log_view.appendPlainText(f"[{stamp}] {message}")

    def _append_log(self, message: str) -> None:
        config.logger.info(message)
        self._show_worker_log(message)

    def closeEvent(self, event) -> None:  # noqa: N802 (Qt 命名)
        self._stop()
        if getattr(self, "_tag_window", None) is not None:
            self._tag_window.close()
        self._config.update(
            {
                "port": self.port_combo.currentData() or "",
                "baud": self.baud_combo.currentData() or DEFAULT_BAUD,
                "url": self.url_edit.text().strip(),
                "device_id": self.device_edit.text().strip(),
            }
        )
        config.save_config(self._config)
        event.accept()
