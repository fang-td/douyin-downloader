import os
import sys
import tempfile
from pathlib import Path
from typing import Optional

from douyin_core import (
    DEFAULT_FFMPEG_EXE,
    DESKTOP_UA,
    DouyinMediaInfo,
    DouyinWebParser,
    VideoQualityOption,
    convert_to_audio_file,
    download_stream_with_fallback,
    extract_urls_from_text,
    get_app_base_dir,
    mux_video_and_audio,
    resolve_aweme_id,
    unique_output_path,
)

import requests
from PySide6.QtCore import Qt, QThread, QUrl, Signal
from PySide6.QtGui import QDesktopServices, QFont, QIcon, QKeyEvent, QPixmap
from PySide6.QtWidgets import (
    QAbstractItemView,
    QApplication,
    QButtonGroup,
    QCheckBox,
    QComboBox,
    QFileDialog,
    QFrame,
    QGroupBox,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QLineEdit,
    QMainWindow,
    QMessageBox,
    QPlainTextEdit,
    QProgressBar,
    QPushButton,
    QRadioButton,
    QSplitter,
    QTableWidget,
    QTableWidgetItem,
    QTextEdit,
    QVBoxLayout,
    QWidget,
)


class SpaceCheckTableWidget(QTableWidget):
    """支持选中多行后按空格键批量勾选/取消勾选"""

    def keyPressEvent(self, event: QKeyEvent):
        if event.key() == Qt.Key_Space:
            selected_rows = sorted({idx.row() for idx in self.selectedIndexes()})
            if selected_rows:
                all_checked = all(
                    self.item(r, 0) and self.item(r, 0).checkState() == Qt.Checked
                    for r in selected_rows
                )
                target_state = Qt.Unchecked if all_checked else Qt.Checked
                self.blockSignals(True)
                for r in selected_rows:
                    item = self.item(r, 0)
                    if item:
                        item.setCheckState(target_state)
                self.blockSignals(False)
                return
        super().keyPressEvent(event)


class UrlResolveWorker(QThread):
    """后台将短链/分享口令重定向解析为 aweme_id，避免阻塞 UI"""

    resolved_one = Signal(str, str, str)  # (orig_url, aweme_id, desktop_url)
    resolve_err = Signal(str, str)        # (orig_url, err_msg)
    all_done = Signal()

    def __init__(self, urls: list[str], parent=None):
        super().__init__(parent)
        self.urls = urls

    def run(self):
        for u in self.urls:
            try:
                aweme_id, desktop_url = resolve_aweme_id(u)
                self.resolved_one.emit(u, aweme_id, desktop_url)
            except Exception as exc:
                self.resolve_err.emit(u, str(exc))
        self.all_done.emit()


class CoverFetchWorker(QThread):
    """后台异步加载视频封面缩略图"""

    cover_ready = Signal(str, bytes)  # (aweme_id, image_bytes)

    def __init__(self, aweme_id: str, cover_url: str, parent=None):
        super().__init__(parent)
        self.aweme_id = aweme_id
        self.cover_url = cover_url

    def run(self):
        if not self.cover_url:
            return
        try:
            resp = requests.get(
                self.cover_url,
                headers={"User-Agent": DESKTOP_UA, "Referer": "https://www.douyin.com/"},
                timeout=10,
            )
            if resp.status_code == 200 and resp.content:
                self.cover_ready.emit(self.aweme_id, resp.content)
        except Exception:
            pass


class MediaDownloadWorker(QThread):
    """后台执行视频下载、只出音频或音视频同时导出的工作线程"""

    task_status = Signal(int, str)          # (row_idx, status_text)
    task_progress = Signal(int, int, int)   # (row_idx, cur_bytes, total_bytes)
    overall_progress = Signal(int, int)     # (done_count, total_count)
    log_signal = Signal(str)
    finished_all = Signal(int, int)         # (ok_count, fail_count)

    def __init__(
        self,
        tasks: list[dict],
        output_dir: Path,
        ffmpeg_exe: Path,
        mode: str,             # "video" | "audio" | "both"
        audio_format: str,     # "mp3" | "m4a" | "wav" | "flac"
        overwrite: bool,
        user_agent: str = DESKTOP_UA,
        parent=None,
    ):
        super().__init__(parent)
        self.tasks = tasks
        self.output_dir = output_dir
        self.ffmpeg_exe = ffmpeg_exe
        self.mode = mode
        self.audio_format = audio_format.lower()
        self.overwrite = overwrite
        self.user_agent = user_agent
        self._cancelled = False

    def cancel(self):
        self._cancelled = True

    def _is_cancelled(self) -> bool:
        return self._cancelled

    def run(self):
        ok_count = 0
        fail_count = 0
        total_tasks = len(self.tasks)
        self.output_dir.mkdir(parents=True, exist_ok=True)

        for idx, task in enumerate(self.tasks, start=1):
            if self._cancelled:
                self.log_signal.emit("[已停止] 用户取消了后续任务。")
                break

            row = task["row"]
            info: DouyinMediaInfo = task["info"]
            quality: Optional[VideoQualityOption] = task.get("quality")
            custom_stem = (task.get("custom_stem") or "").strip()
            stem = custom_stem or info.safe_stem

            self.log_signal.emit(f"\n[{idx}/{total_tasks}] 开始处理：{stem} (ID: {info.aweme_id})")
            try:
                saved_files = self._process_single_task(row, info, quality, stem)
                ok_count += 1
                names = " , ".join(p.name for p in saved_files)
                self.task_status.emit(row, f"✅ 完成 ({names})")
                for p in saved_files:
                    self.log_signal.emit(f"   -> 已保存：{p}")
            except InterruptedError:
                self.task_status.emit(row, "⏹ 已取消")
                self.log_signal.emit(f"   -> 任务已取消：{stem}")
                break
            except Exception as exc:
                fail_count += 1
                self.task_status.emit(row, f"❌ 失败: {exc}")
                self.log_signal.emit(f"   -> [失败] {exc}")

            self.overall_progress.emit(idx, total_tasks)

        self.finished_all.emit(ok_count, fail_count)

    def _process_single_task(
        self,
        row: int,
        info: DouyinMediaInfo,
        quality: Optional[VideoQualityOption],
        stem: str,
    ) -> list[Path]:
        saved: list[Path] = []

        def _prog(cur: int, total: int):
            self.task_progress.emit(row, cur, total)

        need_video = self.mode in ("video", "both")
        need_audio = self.mode in ("audio", "both")

        # 情况 A：仅导出音频（无须下载上百 MB 的完整视频，速度提升数倍！）
        if need_audio and not need_video:
            out_audio = unique_output_path(
                self.output_dir, stem, self.audio_format, overwrite=self.overwrite
            )
            with tempfile.TemporaryDirectory(prefix="dy_audio_") as tmp_dir_str:
                tmp_dir = Path(tmp_dir_str)

                # 优先策略 1：如果目标格式就是 mp3 且官方 music_urls 是完整原声 MP3，或优先使用 192kbps 独立音轨
                if info.dash_audio_urls:
                    self.task_status.emit(row, "⬇ 下载高清原声音轨...")
                    raw_audio = tmp_dir / "dash_audio.m4a"
                    download_stream_with_fallback(
                        info.dash_audio_urls,
                        raw_audio,
                        user_agent=self.user_agent,
                        progress_cb=_prog,
                        is_cancelled=self._is_cancelled,
                    )
                    self.task_status.emit(row, f"🎵 转换 {self.audio_format.upper()}...")
                    convert_to_audio_file(self.ffmpeg_exe, raw_audio, out_audio, self.audio_format)
                    saved.append(out_audio)
                    return saved

                if info.music_urls:
                    self.task_status.emit(row, "⬇ 下载原声 MP3...")
                    if self.audio_format == "mp3":
                        download_stream_with_fallback(
                            info.music_urls,
                            out_audio,
                            user_agent=self.user_agent,
                            progress_cb=_prog,
                            is_cancelled=self._is_cancelled,
                        )
                        saved.append(out_audio)
                        return saved
                    else:
                        raw_mp3 = tmp_dir / "music.mp3"
                        download_stream_with_fallback(
                            info.music_urls,
                            raw_mp3,
                            user_agent=self.user_agent,
                            progress_cb=_prog,
                            is_cancelled=self._is_cancelled,
                        )
                        self.task_status.emit(row, f"🎵 转换 {self.audio_format.upper()}...")
                        convert_to_audio_file(self.ffmpeg_exe, raw_mp3, out_audio, self.audio_format)
                        saved.append(out_audio)
                        return saved

                # 兜底策略：从视频流下载后用 FFmpeg 剥离音频
                if not quality and info.qualities:
                    quality = info.qualities[-1]  # 仅提音频时选体积较小的完整流即可
                if not quality:
                    raise RuntimeError("该作品未找到任何可用的音频或视频流")

                muxed_candidates = [q for q in info.qualities if not q.is_dash_video_only]
                chosen_q = muxed_candidates[-1] if muxed_candidates else quality

                self.task_status.emit(row, "⬇ 下载媒体流用于提取音频...")
                raw_vid = tmp_dir / "source_video.mp4"
                download_stream_with_fallback(
                    [chosen_q.url, *chosen_q.backup_urls],
                    raw_vid,
                    user_agent=self.user_agent,
                    progress_cb=_prog,
                    is_cancelled=self._is_cancelled,
                )
                self.task_status.emit(row, f"🎵 提取 {self.audio_format.upper()} 音频...")
                convert_to_audio_file(self.ffmpeg_exe, raw_vid, out_audio, self.audio_format)
                saved.append(out_audio)
                return saved

        # 情况 B：需要下载视频（仅视频 或 视频+音频同时导出）
        if not quality:
            if info.qualities:
                quality = info.qualities[0]
            else:
                raise RuntimeError("该作品没有可下载的视频流（可能是纯图文作品）")

        out_video = unique_output_path(self.output_dir, stem, "mp4", overwrite=self.overwrite)

        if quality.is_dash_video_only:
            # 音画分离流：分别下载纯视频与独立音轨后用 FFmpeg 无损混流
            with tempfile.TemporaryDirectory(prefix="dy_mux_") as tmp_dir_str:
                tmp_dir = Path(tmp_dir_str)
                raw_v = tmp_dir / "video_only.mp4"
                raw_a = tmp_dir / "audio_only.m4a"

                self.task_status.emit(row, "⬇ 下载无水印视频轨...")
                download_stream_with_fallback(
                    [quality.url, *quality.backup_urls],
                    raw_v,
                    user_agent=self.user_agent,
                    progress_cb=_prog,
                    is_cancelled=self._is_cancelled,
                )

                audio_sources = info.dash_audio_urls or info.music_urls
                if audio_sources:
                    self.task_status.emit(row, "⬇ 下载高清音轨...")
                    download_stream_with_fallback(
                        audio_sources,
                        raw_a,
                        user_agent=self.user_agent,
                        progress_cb=_prog,
                        is_cancelled=self._is_cancelled,
                    )
                    self.task_status.emit(row, "🎬 FFmpeg 音画无损合并中...")
                    mux_video_and_audio(self.ffmpeg_exe, raw_v, raw_a, out_video)
                else:
                    raw_v.replace(out_video)
        else:
            # 完整音画合一无水印直链
            self.task_status.emit(row, "⬇ 下载无水印视频中...")
            download_stream_with_fallback(
                [quality.url, *quality.backup_urls],
                out_video,
                user_agent=self.user_agent,
                progress_cb=_prog,
                is_cancelled=self._is_cancelled,
            )

        saved.append(out_video)

        # 如果选择了“视频 + 音频同时导出”，直接从已下载好的本地视频秒提音频
        if need_audio:
            out_audio = unique_output_path(
                self.output_dir, stem, self.audio_format, overwrite=self.overwrite
            )
            self.task_status.emit(row, f"🎵 正在分离 {self.audio_format.upper()} 音频...")
            convert_to_audio_file(self.ffmpeg_exe, out_video, out_audio, self.audio_format)
            saved.append(out_audio)

        return saved


class DouyinDownloaderGUI(QMainWindow):
    def __init__(self):
        super().__init__()
        self.setWindowTitle("抖音无水印视频解析 & 音频提取工具 — By Kimy方 (wfy.wang)")
        self.resize(1180, 780)

        self.default_out_dir = get_app_base_dir() / "downloads"
        self.default_out_dir.mkdir(parents=True, exist_ok=True)

        self.parser = DouyinWebParser(self)
        self.parser.parsed_ok.connect(self._on_parsed_ok)
        self.parser.parsed_err.connect(self._on_parsed_err)
        self.parser.log_msg.connect(self._append_log)

        self._url_to_row: dict[str, int] = {}
        self._row_media: dict[int, DouyinMediaInfo] = {}
        self._cover_workers: list[CoverFetchWorker] = []
        self._resolve_worker: Optional[UrlResolveWorker] = None
        self._download_worker: Optional[MediaDownloadWorker] = None
        self._auto_download_after_parse = False
        self._pending_parse_count = 0

        self._apply_stylesheet()
        self._init_ui()

    def _apply_stylesheet(self):
        self.setStyleSheet(
            """
            QMainWindow {
                background-color: #161823;
                color: #E8E8EC;
            }
            QWidget {
                font-family: "Microsoft YaHei UI", "Segoe UI", sans-serif;
                font-size: 13px;
                color: #E8E8EC;
            }
            QGroupBox {
                background-color: #1E2130;
                border: 1px solid #2E3348;
                border-radius: 8px;
                margin-top: 10px;
                padding: 12px 10px 10px 10px;
                font-weight: bold;
                color: #FFFFFF;
            }
            QGroupBox::title {
                subcontrol-origin: margin;
                left: 12px;
                padding: 0 6px;
                color: #FE2C55;
            }
            QPlainTextEdit, QTextEdit, QLineEdit, QComboBox {
                background-color: #12141D;
                border: 1px solid #323850;
                border-radius: 6px;
                padding: 6px 8px;
                color: #F0F2F5;
                selection-background-color: #FE2C55;
            }
            QPlainTextEdit:focus, QLineEdit:focus, QComboBox:focus {
                border: 1px solid #25F4EE;
            }
            QComboBox::drop-down {
                border: none;
                width: 24px;
            }
            QComboBox QAbstractItemView {
                background-color: #1E2130;
                color: #F0F2F5;
                selection-background-color: #FE2C55;
                border: 1px solid #323850;
            }
            QPushButton {
                background-color: #2A2F45;
                border: 1px solid #3B425E;
                border-radius: 6px;
                padding: 7px 14px;
                color: #FFFFFF;
                font-weight: 600;
            }
            QPushButton:hover {
                background-color: #363D59;
                border-color: #25F4EE;
            }
            QPushButton:disabled {
                background-color: #1D202D;
                color: #656B85;
                border-color: #282C3E;
            }
            QPushButton#PrimaryBtn {
                background-color: #FE2C55;
                border: 1px solid #FE2C55;
                color: #FFFFFF;
                font-size: 14px;
                padding: 8px 18px;
            }
            QPushButton#PrimaryBtn:hover {
                background-color: #FF476B;
            }
            QPushButton#PrimaryBtn:disabled {
                background-color: #6B2334;
                border-color: #6B2334;
                color: #A88A92;
            }
            QPushButton#CyanBtn {
                background-color: #00B8B2;
                border: 1px solid #25F4EE;
                color: #FFFFFF;
                font-size: 14px;
                padding: 8px 18px;
            }
            QPushButton#CyanBtn:hover {
                background-color: #00CFC8;
            }
            QTableWidget {
                background-color: #12141D;
                alternate-background-color: #181B28;
                gridline-color: #262B3D;
                border: 1px solid #2E3348;
                border-radius: 6px;
                selection-background-color: #2D3654;
                selection-color: #FFFFFF;
            }
            QHeaderView::section {
                background-color: #222638;
                color: #B8C0D8;
                font-weight: bold;
                padding: 6px;
                border: none;
                border-right: 1px solid #2E3348;
                border-bottom: 1px solid #2E3348;
            }
            QProgressBar {
                background-color: #12141D;
                border: 1px solid #2E3348;
                border-radius: 6px;
                text-align: center;
                color: #FFFFFF;
                font-weight: bold;
                height: 20px;
            }
            QProgressBar::chunk {
                background-color: qlineargradient(
                    x1:0, y1:0, x2:1, y2:0,
                    stop:0 #25F4EE, stop:1 #FE2C55
                );
                border-radius: 5px;
            }
            QRadioButton, QCheckBox {
                spacing: 6px;
                color: #E8E8EC;
            }
            QRadioButton::indicator, QCheckBox::indicator {
                width: 16px;
                height: 16px;
            }
            """
        )

    def _init_ui(self):
        central = QWidget()
        self.setCentralWidget(central)
        root_layout = QVBoxLayout(central)
        root_layout.setContentsMargins(14, 12, 14, 12)
        root_layout.setSpacing(10)

        # 顶部标题栏
        header_row = QHBoxLayout()
        title_lbl = QLabel("🎵 抖音无水印视频解析 & 纯音频提取器")
        title_font = QFont("Microsoft YaHei UI", 15, QFont.Bold)
        title_lbl.setFont(title_font)
        title_lbl.setStyleSheet("color: #FFFFFF;")
        header_row.addWidget(title_lbl)
        header_row.addStretch()

        sub_lbl = QLabel("支持分享口令 / 短链 / 网页直链 / 批量多条解析 | 免 Cookie 无水印直下")
        sub_lbl.setStyleSheet("color: #9AA3BC; font-size: 12px;")
        header_row.addWidget(sub_lbl)
        header_row.addSpacing(10)

        feedback_btn = QPushButton("💬 反馈 / 留言")
        feedback_btn.setCursor(Qt.PointingHandCursor)
        feedback_btn.setToolTip("遇到问题、提新功能建议或给作者留言支持")
        feedback_btn.setStyleSheet(
            "QPushButton { background-color: #261E2C; border: 1px solid #FE2C55; border-radius: 14px; "
            "padding: 4px 12px; color: #FF7590; font-size: 12px; font-weight: bold; } "
            "QPushButton:hover { background-color: #FE2C55; border-color: #FE2C55; color: #FFFFFF; }"
        )
        feedback_btn.clicked.connect(
            lambda: QDesktopServices.openUrl(QUrl("https://github.com/fang-td/douyin-downloader/issues"))
        )
        header_row.addWidget(feedback_btn)

        author_btn = QPushButton("🌐 Kimy方 · wfy.wang")
        author_btn.setCursor(Qt.PointingHandCursor)
        author_btn.setToolTip("访问作者个人主页：https://wfy.wang")
        author_btn.setStyleSheet(
            "QPushButton { background-color: #202538; border: 1px solid #394264; border-radius: 14px; "
            "padding: 4px 12px; color: #25F4EE; font-size: 12px; font-weight: bold; } "
            "QPushButton:hover { background-color: #2A314A; border-color: #FE2C55; color: #FFFFFF; }"
        )
        author_btn.clicked.connect(lambda: QDesktopServices.openUrl(QUrl("https://wfy.wang")))
        header_row.addWidget(author_btn)
        root_layout.addLayout(header_row)

        # 1. 链接输入区
        input_group = QGroupBox("1. 粘贴抖音分享口令或链接（支持一次粘贴多行批量解析）")
        input_layout = QHBoxLayout(input_group)
        input_layout.setSpacing(10)

        self.url_input = QPlainTextEdit()
        self.url_input.setPlaceholderText(
            "在此粘贴抖音分享文本或链接（支持多条换行），例如：\n"
            "1.02 复制打开抖音，看看【雾岛听风的作品】抚花抱剑君此去... https://v.douyin.com/KM_43IK4q80/\n"
            "或直接粘贴 https://www.douyin.com/video/7714072208414846035"
        )
        self.url_input.setFixedHeight(84)
        input_layout.addWidget(self.url_input, stretch=1)

        btn_col = QVBoxLayout()
        btn_col.setSpacing(6)

        top_small_btns = QHBoxLayout()
        btn_paste = QPushButton("📋 粘贴剪贴板")
        btn_paste.clicked.connect(self._paste_from_clipboard)
        btn_clear_in = QPushButton("清空输入")
        btn_clear_in.clicked.connect(self.url_input.clear)
        top_small_btns.addWidget(btn_paste)
        top_small_btns.addWidget(btn_clear_in)
        btn_col.addLayout(top_small_btns)

        action_btns = QHBoxLayout()
        self.btn_parse = QPushButton("🔍 仅解析链接")
        self.btn_parse.setObjectName("CyanBtn")
        self.btn_parse.clicked.connect(lambda: self._start_parse(auto_download=False))

        self.btn_parse_and_dl = QPushButton("⚡ 一键解析并下载")
        self.btn_parse_and_dl.setObjectName("PrimaryBtn")
        self.btn_parse_and_dl.clicked.connect(lambda: self._start_parse(auto_download=True))

        action_btns.addWidget(self.btn_parse)
        action_btns.addWidget(self.btn_parse_and_dl)
        btn_col.addLayout(action_btns)

        input_layout.addLayout(btn_col)
        root_layout.addWidget(input_group)

        # 2. 输出模式与环境设置区
        cfg_group = QGroupBox("2. 下载模式与输出配置")
        cfg_layout = QVBoxLayout(cfg_group)
        cfg_layout.setSpacing(8)

        mode_row = QHBoxLayout()
        mode_row.addWidget(QLabel("导出模式："))

        self.mode_btn_group = QButtonGroup(self)
        self.rb_video = QRadioButton("🎬 下载无水印视频 (MP4)")
        self.rb_audio = QRadioButton("🎵 只出纯音频 (极速提取)")
        self.rb_both = QRadioButton("📦 视频 + 音频同时导出")
        self.rb_video.setChecked(True)

        for idx, rb in enumerate((self.rb_video, self.rb_audio, self.rb_both)):
            self.mode_btn_group.addButton(rb, idx)
            mode_row.addWidget(rb)
            rb.toggled.connect(self._update_mode_ui_state)

        mode_row.addSpacing(20)
        mode_row.addWidget(QLabel("音频格式："))
        self.audio_fmt_combo = QComboBox()
        self.audio_fmt_combo.addItems(["mp3 (320kbps 通用)", "m4a (AAC 原生高音质)", "wav (无损波形)", "flac (无损压缩)"])
        self.audio_fmt_combo.setFixedWidth(185)
        mode_row.addWidget(self.audio_fmt_combo)

        mode_row.addSpacing(16)
        self.chk_overwrite = QCheckBox("同名文件直接覆盖")
        mode_row.addWidget(self.chk_overwrite)
        mode_row.addStretch()
        cfg_layout.addLayout(mode_row)

        path_row = QHBoxLayout()
        path_row.addWidget(QLabel("保存目录："))
        self.out_dir_edit = QLineEdit(str(self.default_out_dir))
        path_row.addWidget(self.out_dir_edit, stretch=2)

        btn_browse_out = QPushButton("浏览...")
        btn_browse_out.clicked.connect(self._browse_output_dir)
        path_row.addWidget(btn_browse_out)

        btn_open_out = QPushButton("📂 打开输出目录")
        btn_open_out.clicked.connect(self._open_output_dir)
        path_row.addWidget(btn_open_out)

        path_row.addSpacing(14)
        path_row.addWidget(QLabel("FFmpeg："))
        self.ffmpeg_edit = QLineEdit(str(DEFAULT_FFMPEG_EXE))
        path_row.addWidget(self.ffmpeg_edit, stretch=1)
        btn_browse_ff = QPushButton("选择")
        btn_browse_ff.clicked.connect(self._browse_ffmpeg)
        path_row.addWidget(btn_browse_ff)

        cfg_layout.addLayout(path_row)
        root_layout.addWidget(cfg_group)

        # 3. 中部任务表格 + 右侧作品预览卡片
        mid_splitter = QSplitter(Qt.Horizontal)

        table_container = QGroupBox("3. 解析结果列表（可双击修改“输出文件名”，支持切换画质，空格键批量勾选）")
        table_layout = QVBoxLayout(table_container)
        table_layout.setSpacing(8)

        self.table = SpaceCheckTableWidget(0, 7)
        self.table.setAlternatingRowColors(True)
        self.table.setSelectionBehavior(QAbstractItemView.SelectRows)
        self.table.setHorizontalHeaderLabels(
            ["勾选", "作品 ID", "作者", "时长", "输出文件名 (可双击改名)", "视频清晰度", "状态 / 进度"]
        )
        hdr = self.table.horizontalHeader()
        hdr.setSectionResizeMode(0, QHeaderView.ResizeToContents)
        hdr.setSectionResizeMode(1, QHeaderView.ResizeToContents)
        hdr.setSectionResizeMode(2, QHeaderView.Interactive)
        hdr.setSectionResizeMode(3, QHeaderView.ResizeToContents)
        hdr.setSectionResizeMode(4, QHeaderView.Stretch)
        hdr.setSectionResizeMode(5, QHeaderView.Interactive)
        hdr.setSectionResizeMode(6, QHeaderView.Interactive)
        self.table.setColumnWidth(2, 115)
        self.table.setColumnWidth(5, 250)
        self.table.setColumnWidth(6, 210)
        self.table.itemSelectionChanged.connect(self._on_table_selection_changed)
        table_layout.addWidget(self.table)

        # 表格下方操作按钮行
        tbl_btn_row = QHBoxLayout()
        btn_sel_all = QPushButton("全选")
        btn_sel_all.clicked.connect(lambda: self._set_all_checked(True))
        btn_sel_none = QPushButton("全不选")
        btn_sel_none.clicked.connect(lambda: self._set_all_checked(False))
        btn_clear_tbl = QPushButton("清空列表")
        btn_clear_tbl.clicked.connect(self._clear_table)

        tbl_btn_row.addWidget(btn_sel_all)
        tbl_btn_row.addWidget(btn_sel_none)
        tbl_btn_row.addWidget(btn_clear_tbl)
        tbl_btn_row.addStretch()

        self.btn_stop = QPushButton("⏹ 停止任务")
        self.btn_stop.setEnabled(False)
        self.btn_stop.clicked.connect(self._stop_tasks)
        tbl_btn_row.addWidget(self.btn_stop)

        self.btn_download_checked = QPushButton("⬇ 开始下载勾选项")
        self.btn_download_checked.setObjectName("PrimaryBtn")
        self.btn_download_checked.clicked.connect(self._start_download_checked)
        tbl_btn_row.addWidget(self.btn_download_checked)

        table_layout.addLayout(tbl_btn_row)
        mid_splitter.addWidget(table_container)

        # 右侧预览面板
        preview_group = QGroupBox("作品详情预览")
        preview_group.setMinimumWidth(260)
        preview_group.setMaximumWidth(320)
        prev_layout = QVBoxLayout(preview_group)
        prev_layout.setSpacing(8)

        self.cover_lbl = QLabel("选中列表项查看封面")
        self.cover_lbl.setAlignment(Qt.AlignCenter)
        self.cover_lbl.setFixedHeight(220)
        self.cover_lbl.setStyleSheet(
            "background-color: #12141D; border: 1px dashed #363D59; border-radius: 6px; color: #6F7894;"
        )
        prev_layout.addWidget(self.cover_lbl)

        self.detail_info_lbl = QLabel("作者：-\n时长：-\n原声：-")
        self.detail_info_lbl.setWordWrap(True)
        self.detail_info_lbl.setStyleSheet("color: #CFD5E6; line-height: 1.4;")
        prev_layout.addWidget(self.detail_info_lbl)

        self.detail_desc_box = QTextEdit()
        self.detail_desc_box.setReadOnly(True)
        self.detail_desc_box.setPlaceholderText("作品文案与直链信息...")
        prev_layout.addWidget(self.detail_desc_box, stretch=1)

        btn_copy_direct = QPushButton("🔗 复制当前无水印视频直链")
        btn_copy_direct.clicked.connect(self._copy_current_direct_url)
        prev_layout.addWidget(btn_copy_direct)

        mid_splitter.addWidget(preview_group)
        mid_splitter.setStretchFactor(0, 4)
        mid_splitter.setStretchFactor(1, 1)
        root_layout.addWidget(mid_splitter, stretch=1)

        # 4. 底部总进度与日志区
        bottom_group = QGroupBox("4. 执行进度与运行日志")
        bottom_layout = QVBoxLayout(bottom_group)
        bottom_layout.setSpacing(6)

        self.progress_bar = QProgressBar()
        self.progress_bar.setValue(0)
        self.progress_bar.setFormat("就绪")
        bottom_layout.addWidget(self.progress_bar)

        self.log_box = QTextEdit()
        self.log_box.setReadOnly(True)
        self.log_box.setFixedHeight(115)
        bottom_layout.addWidget(self.log_box)
        root_layout.addWidget(bottom_group)

        self._update_mode_ui_state()
        self._append_log(
            f"[系统就绪] Python: {sys.version.split()[0]} | FFmpeg: {self.ffmpeg_edit.text()} | 默认输出: {self.default_out_dir}"
        )

    def _selected_audio_ext(self) -> str:
        txt = self.audio_fmt_combo.currentText().strip()
        return txt.split()[0].lower()

    def _selected_mode(self) -> str:
        if self.rb_audio.isChecked():
            return "audio"
        if self.rb_both.isChecked():
            return "both"
        return "video"

    def _update_mode_ui_state(self):
        need_audio = self.rb_audio.isChecked() or self.rb_both.isChecked()
        self.audio_fmt_combo.setEnabled(need_audio)

    def _append_log(self, msg: str):
        self.log_box.append(msg)
        sb = self.log_box.verticalScrollBar()
        sb.setValue(sb.maximum())

    def _paste_from_clipboard(self):
        clip = QApplication.clipboard().text().strip()
        if not clip:
            QMessageBox.information(self, "提示", "剪贴板为空！")
            return
        cur = self.url_input.toPlainText().strip()
        self.url_input.setPlainText(f"{cur}\n{clip}" if cur else clip)

    def _browse_output_dir(self):
        d = QFileDialog.getExistingDirectory(self, "选择保存目录", self.out_dir_edit.text().strip())
        if d:
            self.out_dir_edit.setText(os.path.normpath(d))

    def _open_output_dir(self):
        p = Path(self.out_dir_edit.text().strip() or str(self.default_out_dir))
        p.mkdir(parents=True, exist_ok=True)
        QDesktopServices.openUrl(QUrl.fromLocalFile(str(p)))

    def _browse_ffmpeg(self):
        f, _ = QFileDialog.getOpenFileName(
            self, "选择 ffmpeg.exe", self.ffmpeg_edit.text().strip(), "FFmpeg (ffmpeg.exe);;所有文件 (*.*)"
        )
        if f:
            self.ffmpeg_edit.setText(os.path.normpath(f))

    def _set_all_checked(self, checked: bool):
        state = Qt.Checked if checked else Qt.Unchecked
        for r in range(self.table.rowCount()):
            it = self.table.item(r, 0)
            if it:
                it.setCheckState(state)

    def _clear_table(self):
        self.table.setRowCount(0)
        self._url_to_row.clear()
        self._row_media.clear()
        self.cover_lbl.setPixmap(QPixmap())
        self.cover_lbl.setText("选中列表项查看封面")
        self.detail_info_lbl.setText("作者：-\n时长：-\n原声：-")
        self.detail_desc_box.clear()

    # -------------------- 解析流程 --------------------

    def _start_parse(self, auto_download: bool = False):
        raw_text = self.url_input.toPlainText().strip()
        if not raw_text:
            # 若输入框为空，自动尝试读取剪贴板里的抖音链接
            clip = QApplication.clipboard().text().strip()
            if clip and extract_urls_from_text(clip):
                self.url_input.setPlainText(clip)
                raw_text = clip
            else:
                QMessageBox.warning(self, "提示", "请先粘贴抖音分享链接或口令文本！")
                return

        urls = extract_urls_from_text(raw_text)
        if not urls:
            QMessageBox.warning(
                self,
                "未识别到抖音链接",
                "未能从输入文本中识别出有效的抖音链接（v.douyin.com / douyin.com）或 19 位作品 ID。",
            )
            return

        self._auto_download_after_parse = auto_download
        self._pending_parse_count = len(urls)
        self.btn_parse.setEnabled(False)
        self.btn_parse_and_dl.setEnabled(False)
        self.btn_stop.setEnabled(True)
        self.progress_bar.setRange(0, 0)
        self.progress_bar.setFormat(f"正在解析 {len(urls)} 条抖音链接...")

        for u in urls:
            if u not in self._url_to_row:
                row = self._insert_placeholder_row(u)
                self._url_to_row[u] = row
            else:
                row = self._url_to_row[u]
                self._set_row_status(row, "🔄 重新解析中...")

        self._append_log(f"[开始解析] 共提取到 {len(urls)} 条抖音链接...")
        self._resolve_worker = UrlResolveWorker(urls, self)
        self._resolve_worker.resolved_one.connect(self._on_url_resolved)
        self._resolve_worker.resolve_err.connect(self._on_url_resolve_err)
        self._resolve_worker.start()

    def _insert_placeholder_row(self, orig_url: str) -> int:
        r = self.table.rowCount()
        self.table.insertRow(r)

        chk = QTableWidgetItem()
        chk.setFlags(Qt.ItemIsUserCheckable | Qt.ItemIsEnabled | Qt.ItemIsSelectable)
        chk.setCheckState(Qt.Checked)
        self.table.setItem(r, 0, chk)

        for col, text in enumerate(["解析中...", "-", "-", orig_url, "-", "⏳ 等待解析..."], start=1):
            item = QTableWidgetItem(text)
            if col != 4:
                item.setFlags(Qt.ItemIsEnabled | Qt.ItemIsSelectable)
            self.table.setItem(r, col, item)

        return r

    def _set_row_status(self, row: int, text: str):
        if 0 <= row < self.table.rowCount():
            it = self.table.item(row, 6)
            if it:
                it.setText(text)

    def _on_url_resolved(self, orig_url: str, aweme_id: str, desktop_url: str):
        row = self._url_to_row.get(orig_url)
        if row is not None and row < self.table.rowCount():
            self.table.item(row, 1).setText(aweme_id)
            self._set_row_status(row, "🌐 获取无水印流...")
        self.parser.enqueue(orig_url, aweme_id, desktop_url)

    def _on_url_resolve_err(self, orig_url: str, err_msg: str):
        row = self._url_to_row.get(orig_url)
        if row is not None:
            self._set_row_status(row, f"❌ 短链解析失败")
        self._append_log(f"[解析失败] {orig_url} -> {err_msg}")
        self._decrement_pending_parse()

    def _on_parsed_ok(self, orig_url: str, info_obj: object):
        info: DouyinMediaInfo = info_obj  # type: ignore[assignment]
        row = self._url_to_row.get(orig_url)
        if row is not None and row < self.table.rowCount():
            self._row_media[row] = info
            self.table.item(row, 1).setText(info.aweme_id)
            self.table.item(row, 2).setText(info.author)
            self.table.item(row, 3).setText(info.duration_str)
            self.table.item(row, 4).setText(info.safe_stem)

            q_combo = QComboBox()
            if info.qualities:
                for q in info.qualities:
                    q_combo.addItem(q.label, q)
            elif info.is_image_post:
                q_combo.addItem("图文作品 (仅支持提取配乐)", None)
            else:
                q_combo.addItem("无可用视频流", None)
            self.table.setCellWidget(row, 5, q_combo)

            self._set_row_status(row, "✅ 解析成功，待下载")
            self.table.selectRow(row)

            # 异步拉取封面
            if info.cover_url:
                cw = CoverFetchWorker(info.aweme_id, info.cover_url, self)
                cw.cover_ready.connect(self._on_cover_ready)
                cw.finished.connect(lambda w=cw: self._cover_workers.remove(w) if w in self._cover_workers else None)
                self._cover_workers.append(cw)
                cw.start()

        self._append_log(
            f"[解析成功] 【{info.author}】{info.safe_stem} | 时长 {info.duration_str} | 可选画质 {len(info.qualities)} 档"
        )
        self._decrement_pending_parse()

    def _on_parsed_err(self, orig_url: str, err_msg: str):
        row = self._url_to_row.get(orig_url)
        if row is not None:
            self._set_row_status(row, "❌ 解析超时/失败")
        self._append_log(f"[解析失败] {orig_url} -> {err_msg}")
        self._decrement_pending_parse()

    def _decrement_pending_parse(self):
        self._pending_parse_count = max(0, self._pending_parse_count - 1)
        if self._pending_parse_count == 0:
            self.btn_parse.setEnabled(True)
            self.btn_parse_and_dl.setEnabled(True)
            self.btn_stop.setEnabled(False)
            self.progress_bar.setRange(0, 100)
            self.progress_bar.setValue(100)
            self.progress_bar.setFormat("解析全部完成")

            if self._auto_download_after_parse:
                self._auto_download_after_parse = False
                self._start_download_checked()

    # -------------------- 预览面板 --------------------

    def _on_table_selection_changed(self):
        rows = sorted({idx.row() for idx in self.table.selectedIndexes()})
        if not rows:
            return
        row = rows[0]
        info = self._row_media.get(row)
        if not info:
            return

        self.detail_info_lbl.setText(
            f"作者：{info.author}\n时长：{info.duration_str}\n原声：{info.music_title or '默认原声'}"
        )
        q_url = info.qualities[0].url if info.qualities else (info.music_urls[0] if info.music_urls else "")
        self.detail_desc_box.setPlainText(
            f"【作品 ID】{info.aweme_id}\n"
            f"【文案标题】\n{info.title or '(无文案)'}\n\n"
            f"【首选无水印流直链】\n{q_url}"
        )
        pix = getattr(info, "_cached_pixmap", None)
        if isinstance(pix, QPixmap) and not pix.isNull():
            self.cover_lbl.setPixmap(
                pix.scaled(self.cover_lbl.size(), Qt.KeepAspectRatio, Qt.SmoothTransformation)
            )
        else:
            self.cover_lbl.setPixmap(QPixmap())
            self.cover_lbl.setText("封面加载中...")

    def _on_cover_ready(self, aweme_id: str, img_bytes: bytes):
        pix = QPixmap()
        if not pix.loadFromData(img_bytes):
            return
        for r, info in self._row_media.items():
            if info.aweme_id == aweme_id:
                setattr(info, "_cached_pixmap", pix)
                sel_rows = {idx.row() for idx in self.table.selectedIndexes()}
                if r in sel_rows:
                    self.cover_lbl.setPixmap(
                        pix.scaled(self.cover_lbl.size(), Qt.KeepAspectRatio, Qt.SmoothTransformation)
                    )

    def _copy_current_direct_url(self):
        rows = sorted({idx.row() for idx in self.table.selectedIndexes()})
        if not rows:
            QMessageBox.information(self, "提示", "请先在列表中选中一条已解析的作品！")
            return
        row = rows[0]
        info = self._row_media.get(row)
        if not info:
            QMessageBox.warning(self, "提示", "该行尚未解析成功！")
            return
        combo = self.table.cellWidget(row, 5)
        url = ""
        if isinstance(combo, QComboBox) and combo.currentData():
            q: VideoQualityOption = combo.currentData()
            url = q.url
        elif info.qualities:
            url = info.qualities[0].url
        elif info.music_urls:
            url = info.music_urls[0]

        if url:
            QApplication.clipboard().setText(url)
            self._append_log(f"[已复制直链] 作品 {info.aweme_id} 的无水印直链已复制到剪贴板。")
        else:
            QMessageBox.warning(self, "提示", "未找到可复制的直链。")

    # -------------------- 下载与提取流程 --------------------

    def _start_download_checked(self):
        if self._download_worker and self._download_worker.isRunning():
            QMessageBox.information(self, "提示", "当前已有下载任务正在运行中！")
            return

        mode = self._selected_mode()
        audio_ext = self._selected_audio_ext()
        out_dir = Path(self.out_dir_edit.text().strip() or str(self.default_out_dir))
        ffmpeg_exe = Path(self.ffmpeg_edit.text().strip())

        if mode in ("audio", "both") and not ffmpeg_exe.is_file():
            QMessageBox.critical(
                self,
                "未找到 FFmpeg",
                f"音频提取与转换需要 FFmpeg，请检查路径是否正确：\n{ffmpeg_exe}",
            )
            return

        tasks: list[dict] = []
        for r in range(self.table.rowCount()):
            chk = self.table.item(r, 0)
            if not chk or chk.checkState() != Qt.Checked:
                continue
            info = self._row_media.get(r)
            if not info:
                continue

            combo = self.table.cellWidget(r, 5)
            chosen_q: Optional[VideoQualityOption] = None
            if isinstance(combo, QComboBox):
                chosen_q = combo.currentData()

            if chosen_q and chosen_q.is_dash_video_only and not ffmpeg_exe.is_file():
                QMessageBox.critical(
                    self,
                    "未找到 FFmpeg",
                    f"所选画质为音画分离流，需要 FFmpeg 合并音视频：\n{ffmpeg_exe}",
                )
                return

            custom_stem = self.table.item(r, 4).text().strip() if self.table.item(r, 4) else info.safe_stem
            tasks.append(
                {
                    "row": r,
                    "info": info,
                    "quality": chosen_q,
                    "custom_stem": custom_stem,
                }
            )

        if not tasks:
            QMessageBox.warning(self, "没有可下载项", "请先解析链接并勾选至少一条已解析成功的作品！")
            return

        self.btn_download_checked.setEnabled(False)
        self.btn_parse.setEnabled(False)
        self.btn_parse_and_dl.setEnabled(False)
        self.btn_stop.setEnabled(True)

        self.progress_bar.setRange(0, len(tasks))
        self.progress_bar.setValue(0)
        self.progress_bar.setFormat(f"准备下载 0 / {len(tasks)} ...")

        self._download_worker = MediaDownloadWorker(
            tasks=tasks,
            output_dir=out_dir,
            ffmpeg_exe=ffmpeg_exe,
            mode=mode,
            audio_format=audio_ext,
            overwrite=self.chk_overwrite.isChecked(),
            user_agent=self.parser.user_agent,
            parent=self,
        )
        self._download_worker.task_status.connect(self._set_row_status)
        self._download_worker.task_progress.connect(self._on_task_byte_progress)
        self._download_worker.overall_progress.connect(self._on_overall_progress)
        self._download_worker.log_signal.connect(self._append_log)
        self._download_worker.finished_all.connect(self._on_download_finished_all)
        self._download_worker.start()

    def _on_task_byte_progress(self, row: int, cur_bytes: int, total_bytes: int):
        if total_bytes > 0:
            pct = min(100, int(cur_bytes * 100 / total_bytes))
            mb_cur = cur_bytes / 1048576
            mb_tot = total_bytes / 1048576
            self._set_row_status(row, f"⬇ {pct}% ({mb_cur:.1f}/{mb_tot:.1f} MB)")
        else:
            mb_cur = cur_bytes / 1048576
            self._set_row_status(row, f"⬇ 已下载 {mb_cur:.1f} MB")

    def _on_overall_progress(self, done_cnt: int, total_cnt: int):
        self.progress_bar.setRange(0, total_cnt)
        self.progress_bar.setValue(done_cnt)
        self.progress_bar.setFormat(f"已完成 {done_cnt} / {total_cnt}")

    def _on_download_finished_all(self, ok_cnt: int, fail_cnt: int):
        self.btn_download_checked.setEnabled(True)
        self.btn_parse.setEnabled(True)
        self.btn_parse_and_dl.setEnabled(True)
        self.btn_stop.setEnabled(False)
        self.progress_bar.setFormat(f"任务结束：成功 {ok_cnt} 个，失败 {fail_cnt} 个")
        self._append_log(f"\n[全部完成] 成功导出 {ok_cnt} 个任务，失败 {fail_cnt} 个。")

    def _stop_tasks(self):
        self._auto_download_after_parse = False
        self.parser.clear_queue()
        self._pending_parse_count = 0
        if self._download_worker and self._download_worker.isRunning():
            self._download_worker.cancel()
            self._append_log("[正在停止] 已发送取消指令，等待当前分片结束...")
        else:
            self.btn_parse.setEnabled(True)
            self.btn_parse_and_dl.setEnabled(True)
            self.btn_download_checked.setEnabled(True)
            self.btn_stop.setEnabled(False)
            self.progress_bar.setRange(0, 100)
            self.progress_bar.setFormat("已停止")


def _resolve_app_icon() -> Optional[Path]:
    candidates = [
        get_app_base_dir() / "assets" / "app_icon.ico",
        Path(getattr(sys, "_MEIPASS", get_app_base_dir())) / "assets" / "app_icon.ico",
        Path(__file__).resolve().parent / "assets" / "app_icon.ico",
    ]
    for p in candidates:
        if p.is_file():
            return p
    return None


def main():
    # 让 Windows 任务栏显示专属 KF 图标而不是默认 Python 图标
    if os.name == "nt":
        try:
            import ctypes
            ctypes.windll.shell32.SetCurrentProcessExplicitAppUserModelID("wfy.kimy.douyin.downloader")
        except Exception:
            pass

    # 高分屏自适应缩放
    QApplication.setHighDpiScaleFactorRoundingPolicy(
        Qt.HighDpiScaleFactorRoundingPolicy.PassThrough
    )
    app = QApplication(sys.argv)
    icon_file = _resolve_app_icon()
    if icon_file:
        app.setWindowIcon(QIcon(str(icon_file)))

    win = DouyinDownloaderGUI()
    if icon_file:
        win.setWindowIcon(QIcon(str(icon_file)))
    win.show()
    sys.exit(app.exec())


if __name__ == "__main__":
    main()
