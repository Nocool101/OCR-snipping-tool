from functools import partial
import time

from PySide6.QtCore import Qt, QThread, QTimer, Signal
from PySide6.QtGui import QGuiApplication, QTextCursor
from PySide6.QtWidgets import (
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QPlainTextEdit,
    QPushButton,
    QSplitter,
    QTextBrowser,
    QVBoxLayout,
    QWidget,
)

from .controller import ACTION_ORDER, Action, AppController
from .qt_support import describe, keep_alive, set_point_size
from .settings import DEFAULT_FONT_SIZE


class _StreamWorker(QThread):
    chunk = Signal(str)
    failed = Signal(str)
    completed = Signal()

    def __init__(self, start):
        super().__init__()
        self._start = start

    def run(self) -> None:
        try:
            for piece in self._start():
                self.chunk.emit(piece)
        except BaseException as exc:
            self.failed.emit(describe(exc))
        else:
            self.completed.emit()


class ResultWindow(QWidget):
    """**结果窗口**：上半区是识别出的**文本**，下半区是**动作**的答案。"""

    closed = Signal(object)

    def __init__(self, controller: AppController, font_size: int = DEFAULT_FONT_SIZE):
        super().__init__()
        self._controller = controller
        self._worker: _StreamWorker | None = None
        self._filling_text = False
        self._answer_markdown = ""
        self._activity = ""

        self.setWindowTitle("识别结果")
        self.resize(640, 520)
        self.setAttribute(Qt.WidgetAttribute.WA_DeleteOnClose)

        self._editor = QPlainTextEdit()
        self._editor.setPlaceholderText("识别出的文字会出现在这里")
        self._editor.setReadOnly(True)
        self._editor.textChanged.connect(self._on_edited)

        self._answer = QTextBrowser()
        self._answer.setPlaceholderText("翻译、总结、表格转换、自定义提问的答案会出现在这里")
        self._answer.setOpenExternalLinks(True)

        splitter = QSplitter(Qt.Orientation.Vertical)
        splitter.addWidget(self._editor)
        splitter.addWidget(self._answer)

        self._status = QLabel("")
        self._copy = QPushButton("复制")
        self._copy.clicked.connect(self._copy_to_clipboard)
        self._retry = QPushButton("重试")
        self._retry.setEnabled(False)
        self._retry.setVisible(False)
        self._retry.clicked.connect(self.retry)
        self._last_attempt = None

        # 识别要等模型先思考再吐字，耗时可能好几秒。把已用时长显示出来，
        # 用户能看出程序还在干活，而不是以为卡死了。
        self._started_at = 0.0
        self._elapsed = QTimer(self)
        self._elapsed.setInterval(100)
        self._elapsed.timeout.connect(self._show_elapsed)

        self._question = QLineEdit()
        self._question.setPlaceholderText("在这里输入你的问题，回车发送")
        self._question.returnPressed.connect(self._run_ask)

        self._action_buttons: list[QPushButton] = []
        actions = QHBoxLayout()
        actions.addWidget(self._copy)
        actions.addWidget(self._retry)
        for action in ACTION_ORDER:
            button = QPushButton(action.value)
            button.clicked.connect(partial(self._run_action, action))
            self._action_buttons.append(button)
            actions.addWidget(button)
        actions.addStretch(1)

        layout = QVBoxLayout(self)
        layout.addWidget(splitter, stretch=1)
        layout.addWidget(self._status)
        layout.addLayout(actions)
        layout.addWidget(self._question)

        self.set_font_size(font_size)

    def set_font_size(self, size: int) -> None:
        """调整**文本**与答案的字号；设置里改大小时，已开着的窗口也实时跟着变。"""
        for widget in (self._editor, self._answer):
            set_point_size(widget, size)

    def start_recognition(self, image: bytes) -> None:
        if self.is_busy():
            return
        self._last_attempt = lambda: self.start_recognition(image)
        self._filling_text = True
        self._editor.clear()
        self._answer.clear()
        self._answer_markdown = ""
        self._editor.setReadOnly(True)
        self._activity = "识别"
        self._begin()
        self._start_worker(
            lambda: self._controller.recognize(image),
            self._append_text,
            self._finish_recognition,
        )

    def show_text(self, text: str) -> None:
        """直接显示一条已有的**文本**（例如来自历史记录），不做识别。"""
        self._editor.setReadOnly(False)
        self._editor.setPlainText(text)
        self._answer.clear()
        self._answer_markdown = ""
        self._last_attempt = None
        self._retry.setVisible(False)
        self._retry.setEnabled(False)
        self._controller.set_text(text)
        self._status.setText("来自历史记录")

    def retry(self) -> None:
        """重跑上一次失败的操作（同一张截图，或同一段文本与问题）。"""
        if self.is_busy() or self._last_attempt is None:
            return
        self._last_attempt()

    def _run_action(self, action: Action) -> None:
        if self.is_busy():
            return
        text = self._processable_text()
        if text is None:
            return
        self._run(action, lambda: self._controller.perform(action, text))

    def _run_ask(self) -> None:
        if self.is_busy():
            return
        question = self._question.text().strip()
        if not question:
            self._status.setText("请先输入要问的问题")
            return
        text = self._processable_text()
        if text is None:
            return
        self._run(
            Action.ASK,
            lambda: self._controller.perform(Action.ASK, text, question),
        )

    def _processable_text(self) -> str | None:
        text = self._editor.toPlainText()
        if not text.strip():
            self._status.setText("还没有可处理的文字")
            return None
        return text

    def _run(self, action: Action, start_stream) -> None:
        self._last_attempt = lambda: self._run(action, start_stream)
        self._answer.clear()
        self._answer_markdown = ""
        self._activity = action.value
        self._begin()
        self._start_worker(start_stream, self._append_answer, self._finish_action)

    def is_busy(self) -> bool:
        return self._worker is not None and self._worker.isRunning()

    def _start_worker(self, start, on_chunk, on_completed) -> None:
        worker = _StreamWorker(start)
        keep_alive(worker)
        worker.chunk.connect(on_chunk)
        worker.failed.connect(self._fail)
        worker.completed.connect(on_completed)
        self._worker = worker
        worker.start()

    def _begin(self) -> None:
        self._started_at = time.perf_counter()
        self._status.setText(f"{self._activity}中…")
        self._retry.setVisible(False)
        self._retry.setEnabled(False)
        self._set_busy(True)
        self._elapsed.start()

    def _show_elapsed(self) -> None:
        """把已用时长显示在状态栏上——等待过程本身是可见的。"""
        if self._started_at <= 0:
            return
        seconds = time.perf_counter() - self._started_at
        self._status.setText(f"{self._activity}中… {seconds:.1f}s")

    def _end(self) -> None:
        self._elapsed.stop()
        self._status.setText(f"{self._activity}完成")
        self._set_busy(False)

    def _set_busy(self, busy: bool) -> None:
        for button in self._action_buttons:
            button.setEnabled(not busy)
        self._copy.setEnabled(not busy)
        self._question.setEnabled(not busy)

    @staticmethod
    def _append_plain(widget, piece: str) -> None:
        cursor = widget.textCursor()
        cursor.movePosition(QTextCursor.MoveOperation.End)
        cursor.insertText(piece)
        widget.setTextCursor(cursor)
        scrollbar = widget.verticalScrollBar()
        scrollbar.setValue(scrollbar.maximum())

    def _append_text(self, piece: str) -> None:
        self._append_plain(self._editor, piece)

    def _append_answer(self, piece: str) -> None:
        self._answer_markdown += piece
        self._append_plain(self._answer, piece)

    def _finish_recognition(self) -> None:
        self._filling_text = False
        self._editor.setReadOnly(False)
        self._end()
        self._controller.set_text(self._editor.toPlainText())

    def _finish_action(self) -> None:
        self._answer.setMarkdown(self._answer_markdown)
        self._end()

    def _fail(self, message: str) -> None:
        self._elapsed.stop()
        if self._filling_text:
            self._filling_text = False
            self._editor.setReadOnly(False)
            self._controller.set_text(self._editor.toPlainText())
        self._set_busy(False)
        self._status.setText(f"{self._activity}失败：{message}")
        self._retry.setVisible(True)
        self._retry.setEnabled(True)

    def _on_edited(self) -> None:
        if self._filling_text:
            return
        self._controller.set_text(self._editor.toPlainText())

    def _copy_to_clipboard(self) -> None:
        QGuiApplication.clipboard().setText(self._editor.toPlainText())
        self._status.setText("已复制到剪贴板")

    def closeEvent(self, event) -> None:
        self.closed.emit(self)
        super().closeEvent(event)
