# 主窗口、休息提醒和设置界面

import math
import time
import queue
import cv2
import threading
import win32com.client  # Windows 原生语音

from PySide6.QtCore import Qt, QTimer, QEvent
from PySide6.QtGui import QImage, QPixmap
from PySide6.QtWidgets import (
    QApplication, QHBoxLayout, QLabel, QMainWindow, QPushButton,
    QVBoxLayout, QWidget, QSystemTrayIcon, QMenu, QDialog,
    QFormLayout, QSpinBox, QCheckBox, QSizePolicy
)

from data import database
from data.worker import ALERT_TEXT, FLAG_MAP
from ui.charts import ChartDialog

# 界面读取后台消息的间隔，单位毫秒
POLL_MS = 50

# 后台语音播报
class VoiceEngine:
    def __init__(self):
        # 创建语音队列并启动播报线程
        self.speech_queue = queue.Queue()
        self._stopped = False
        self._thread = threading.Thread(target=self._speech_worker, daemon=True, name="VoiceWorker")
        self._thread.start()

    def _speech_worker(self):
        # 从队列取出文本并播报
        try:
            speaker = win32com.client.Dispatch("SAPI.SpVoice")
            # 尝试找中文语音
            for voice in speaker.GetVoices():
                if "Chinese" in voice.GetDescription() or "中文" in voice.GetDescription():
                    speaker.Voice = voice
                    break
            
            while True:
                text = self.speech_queue.get()
                try:
                    if text is None: break
                    speaker.Speak(text)
                except Exception as exc:
                    print("[语音播报异常]", exc)
                finally:
                    self.speech_queue.task_done()
        except Exception as exc:
            print("[语音引擎初始化失败]", exc)

    def speak(self, text):
        # 将提醒文本放入播报队列
        if text and not self._stopped:
            self.speech_queue.put(text)

    def stop(self):
        # 通知播报线程退出
        if not self._stopped:
            self._stopped = True
            self.speech_queue.put(None)


# 休息窗口
class BreakOverlay(QDialog):
    def __init__(self, parent, on_resume):
        # 创建屏幕中央的休息倒计时窗口
        super().__init__(parent)
        self.on_resume = on_resume
        self.setWindowTitle("休息时间")
        self.setWindowFlags(Qt.Dialog | Qt.FramelessWindowHint | Qt.WindowStaysOnTopHint)
        self.setWindowModality(Qt.ApplicationModal)
        self.setFixedSize(520, 300)
        self.setStyleSheet("QDialog { background-color: #f3f6fa; border: 1px solid #d7e0ec; }")
        
        layout = QVBoxLayout(self)
        layout.setContentsMargins(24, 16, 24, 28)
        exit_button = QPushButton("退出休息")
        exit_button.setCursor(Qt.PointingHandCursor)
        exit_button.setStyleSheet("""
            QPushButton { background: white; color: #344054; padding: 6px 12px;
                border: 1px solid #d7e0ec; border-radius: 6px; }
            QPushButton:hover { background: #eaf1ff; }
        """)
        exit_button.setAutoDefault(False)
        exit_button.clicked.connect(self._resume)
        layout.addWidget(exit_button, alignment=Qt.AlignRight)
        layout.addStretch()
        
        self.title = QLabel("该休息了！")
        self.title.setStyleSheet("color: #1d2939; font-size: 34px; font-weight: bold;")
        self.title.setAlignment(Qt.AlignCenter)
        
        self.subtitle = QLabel("站起来活动一下，倒计时结束后自动恢复监测。")
        self.subtitle.setStyleSheet("color: #475569; font-size: 16px;")
        self.subtitle.setAlignment(Qt.AlignCenter)
        
        layout.addWidget(self.title)
        layout.addWidget(self.subtitle)
        self.countdown = QLabel()
        self.countdown.setAlignment(Qt.AlignCenter)
        self.countdown.setStyleSheet("color: #2454c6; font-size: 28px;")
        layout.addWidget(self.countdown)
        layout.addStretch()

        self._timer = QTimer(self)
        self._timer.setInterval(200)
        self._timer.timeout.connect(self._update_countdown)

    def start_break(self, minutes):
        # 休息倒计时的结束时刻
        # 按指定分钟数启动休息倒计时
        self._deadline = time.monotonic() + minutes * 60
        self._update_countdown()
        screen_center = self.parentWidget().screen().availableGeometry().center()
        self.move(screen_center - self.rect().center())
        self.show()
        self.raise_()
        self.activateWindow()
        self._timer.start()

    def reject(self):
        # 休息计时期间拦截 Esc 关闭
        if not self._timer.isActive():
            super().reject()

    def closeEvent(self, event):
        # 休息计时期间拦截普通关闭请求
        if self._timer.isActive():
            event.ignore()
        else:
            super().closeEvent(event)

    def _update_countdown(self):
        # 刷新剩余时间，到点时恢复监测
        remaining = self._deadline - time.monotonic()
        if remaining <= 0:
            self._resume()
            return
        minutes, seconds = divmod(math.ceil(remaining), 60)
        self.countdown.setText(f"剩余 {minutes:02d}:{seconds:02d}")

    def _resume(self):
        # 结束休息并恢复监测
        self._timer.stop()
        self.hide()
        self.on_resume()


class PostureReminder(QDialog):
    def __init__(self, parent):
        # 创建右下角的姿势提醒窗口
        super().__init__(parent, Qt.Tool | Qt.WindowStaysOnTopHint)
        self.setWindowTitle("姿势提醒")
        self.setAttribute(Qt.WA_ShowWithoutActivating)
        self.setFixedWidth(320)
        self.setStyleSheet("""
            QDialog { background: #fff8f6; }
            QLabel { color: #832821; font-size: 15px; }
        """)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(18, 16, 18, 16)
        self.message = QLabel()
        self.message.setWordWrap(True)
        layout.addWidget(self.message)

    def show_issues(self, issues):
        # 显示异常项并将提醒放到屏幕右下角
        self.message.setText("\n".join(issues.values()))
        self.adjustSize()
        available = self.parentWidget().screen().availableGeometry()
        self.show()
        frame = self.frameGeometry()
        self.move(available.right() - frame.width() - 15,
                  available.bottom() - frame.height() - 15)


# 设置面板
class SettingsDialog(QDialog):
    def __init__(self, parent=None):
        # 创建偏好设置表单并填入当前值
        super().__init__(parent)
        self.setWindowTitle("偏好设置")
        self.setFixedWidth(320)
        self.setStyleSheet("""
            QDialog { background-color: #f8fafc; }
            QLabel, QCheckBox, QSpinBox, QPushButton { color: #1d2939; font-size: 14px; }
            QSpinBox { background-color: white; border: 1px solid #d7e0ec;
                border-radius: 6px; padding: 5px 8px; }
            QSpinBox:focus { border-color: #2454c6; }
        """)
        self.settings = database.get_settings()
        
        layout = QFormLayout(self)
        layout.setContentsMargins(20, 18, 20, 18)
        layout.setVerticalSpacing(12)
        
        self.spin_cooldown = QSpinBox()
        self.spin_cooldown.setRange(1, 300) 
        self.spin_cooldown.setValue(int(self.settings.get("alert_cooldown_sec", 60)))
        layout.addRow("提醒冷却时间 (秒):", self.spin_cooldown)
        
        self.spin_distance = QSpinBox()
        self.spin_distance.setRange(30, 100)
        self.spin_distance.setValue(int(self.settings.get("distance_threshold_cm", 50)))
        layout.addRow("距离过近阈值 (cm):", self.spin_distance)
        
        self.spin_work_duration = QSpinBox()
        self.spin_work_duration.setRange(1, 480)
        self.spin_work_duration.setValue(int(self.settings["work_duration_min"]))
        layout.addRow("连续工作时长 (分钟):", self.spin_work_duration)

        self.spin_break_duration = QSpinBox()
        self.spin_break_duration.setRange(1, 120)
        self.spin_break_duration.setValue(int(self.settings["break_duration_min"]))
        layout.addRow("休息时长 (分钟):", self.spin_break_duration)

        self.chk_voice = QCheckBox("开启语音播报")
        self.chk_voice.setChecked(self.settings.get("voice_enabled", "true") == "true")
        layout.addRow(self.chk_voice)
        
        btn_save = QPushButton("保存并应用")
        btn_save.setStyleSheet("background-color: #2454c6; color: white; padding: 8px; border-radius: 6px; font-weight: bold;")
        btn_save.clicked.connect(self.save_settings)
        layout.addRow(btn_save)

    def save_settings(self):
        # 保存表单中的偏好设置
        database.set_setting("work_duration_min", self.spin_work_duration.value())
        database.set_setting("break_duration_min", self.spin_break_duration.value())
        database.set_setting("alert_cooldown_sec", self.spin_cooldown.value())
        database.set_setting("distance_threshold_cm", self.spin_distance.value())
        database.set_setting("voice_enabled", "true" if self.chk_voice.isChecked() else "false")
        self.accept()


# 主窗口
class MainWindow(QMainWindow):
    def _open_report(self):
        # 打开健康报告窗口
        dlg = ChartDialog(self)
        dlg.exec()
    def __init__(self, worker, result_q):
        # 初始化主窗口、托盘和消息轮询
        super().__init__()
        self._worker = worker
        # 后台发送画面的队列
        self._result_q = result_q
        self._breaking = False
        # 最近一帧的有效检测结果
        self._latest_result = {}
        # 本轮提醒尚未消除的异常
        self._reminder_issues = {}
        # 本轮提醒是否被手动关闭
        self._reminder_dismissed = False
        self.voice = VoiceEngine()
        self._force_quit = False 
        self._last_voice_time = 0.0 
        
        self.setWindowTitle("健康坐姿助手")
        self.resize(1100, 700)
        self.setStyleSheet("""
            QWidget { color: #1d2939; font-family: "Microsoft YaHei UI"; }
            QWidget#workspace { background-color: #f3f6fa; }
            QWidget#videoCard, QWidget#controlCard {
                background-color: white; border: 1px solid #e2e8f0; border-radius: 18px;
            }
            QLabel[sectionTitle="true"] { font-size: 15px; font-weight: bold; }
        """)

        self._build_ui()
        self.reminder = PostureReminder(self)
        self.reminder.rejected.connect(self._dismiss_reminder)
        self._init_tray()

        self._timer = QTimer(self)
        self._timer.timeout.connect(self._poll)
        self._timer.start(POLL_MS)

    def _build_ui(self):
        # 布置视频区、检测状态和操作按钮
        central = QWidget(self)
        central.setObjectName("workspace")
        self.setCentralWidget(central)
        page_layout = QVBoxLayout(central)
        page_layout.setContentsMargins(28, 22, 28, 24)
        page_layout.setSpacing(18)
        heading = QLabel("健康坐姿助手")
        heading.setStyleSheet("font-size: 28px; font-weight: bold;")
        page_layout.addWidget(heading)
        main_layout = QHBoxLayout()
        main_layout.setSpacing(20)
        page_layout.addLayout(main_layout, 1)

        # 左侧视频
        left_widget = QWidget()
        left_widget.setObjectName("videoCard")
        left_layout = QVBoxLayout(left_widget)
        left_layout.setContentsMargins(16, 14, 16, 16)
        left_layout.setSpacing(12)
        video_title = QLabel("摄像头预览")
        video_title.setProperty("sectionTitle", True)
        left_layout.addWidget(video_title)
        
        self.lbl_video = QLabel("正在唤醒摄像头...")
        self.lbl_video.setAlignment(Qt.AlignCenter)
        self.lbl_video.setWordWrap(True)
        self.lbl_video.setMinimumSize(240, 180)
        self.lbl_video.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Ignored)
        self.lbl_video.setStyleSheet("background-color: #edf2f8; color: #475569; font-size: 15px; border-radius: 12px;")
        left_layout.addWidget(self.lbl_video, 1)
        main_layout.addWidget(left_widget, stretch=3)

        # 右侧面板
        right_widget = QWidget()
        right_widget.setObjectName("controlCard")
        right_widget.setFixedWidth(320)
        right_layout = QVBoxLayout(right_widget)
        right_layout.setSpacing(8)
        right_layout.setContentsMargins(16, 14, 16, 16)

        status_title = QLabel("坐姿监测")
        status_title.setProperty("sectionTitle", True)
        right_layout.addWidget(status_title)

        self.lbl_status = QLabel("正在初始化...")
        self.lbl_status.setAlignment(Qt.AlignCenter)
        self.lbl_status.setFixedHeight(80)
        self.lbl_status.setWordWrap(True)
        self.lbl_status.setStyleSheet("font-size: 32px; font-weight: bold; color: #875410; background-color: #f1f5f9; border-radius: 12px;")
        right_layout.addWidget(self.lbl_status)

        self.lbl_shoulder = self._create_chip("肩部: -")
        self.lbl_head = self._create_chip("头部: -")
        self.lbl_hunch = self._create_chip("驼背: -")
        self.lbl_close = self._create_chip("距离: -")
        for lbl in (self.lbl_shoulder, self.lbl_head, self.lbl_hunch, self.lbl_close):
            right_layout.addWidget(lbl)

        self.lbl_work = QLabel("已连续工作 00:00")
        self.lbl_work.setAlignment(Qt.AlignCenter)
        self.lbl_work.setStyleSheet("font-size: 14px; color: #475569; padding: 8px;")
        right_layout.addWidget(self.lbl_work)

        right_layout.addStretch()

        self.btn_calib_p = self._create_btn("矫正坐姿", primary=True)
        self.btn_settings = self._create_btn("偏好设置")
        self.btn_report = self._create_btn("健康报告", primary=True)
        self.btn_reset = self._create_btn("重新矫正")
        
        self.btn_calib_p.clicked.connect(self._start_calibration)
        self.btn_settings.clicked.connect(self._open_settings)
        self.btn_report.clicked.connect(self._open_report)
        self.btn_reset.clicked.connect(self._start_calibration)

        right_layout.addWidget(self.btn_calib_p)
        row = QHBoxLayout()
        row.setSpacing(8)
        row.addWidget(self.btn_settings)
        row.addWidget(self.btn_reset)
        right_layout.addLayout(row)
        right_layout.addWidget(self.btn_report)

        main_layout.addWidget(right_widget, stretch=1)
        self.overlay = BreakOverlay(self, self._on_resume)

    def _start_calibration(self):
        # 请求同时校准坐姿和距离
        if self._worker:
            self._worker.start_combined_calibration()

    def _create_chip(self, text):
        # 创建一项检测结果标签
        lbl = QLabel(text)
        lbl.setAlignment(Qt.AlignCenter)
        lbl.setFixedHeight(36)
        lbl.setStyleSheet("font-size: 14px; font-weight: bold; background-color: #f4f6f9; color: #475569; border-radius: 8px;")
        return lbl

    def _create_btn(self, text, primary=False):
        # 创建主按钮或普通按钮
        btn = QPushButton(text)
        btn.setFixedHeight(38)
        btn.setCursor(Qt.PointingHandCursor)
        btn.setFocusPolicy(Qt.TabFocus)
        background, ink, border, hover = (
            ("#2454c6", "white", "#2454c6", "#1c449f") if primary
            else ("white", "#344054", "#d7e0ec", "#eef4ff")
        )
        btn.setStyleSheet(f"""
            QPushButton {{ background-color: {background}; color: {ink}; border-radius: 8px;
                font-size: 14px; font-weight: bold; border: 1px solid {border}; }}
            QPushButton:hover, QPushButton:pressed {{ background-color: {hover}; }}
            QPushButton:focus {{ border: 2px solid #789cff; }}
        """)
        return btn

    def _init_tray(self):
        # 创建系统托盘图标及菜单
        self.tray = QSystemTrayIcon(self)
        icon = QApplication.style().standardIcon(QApplication.style().StandardPixmap.SP_ComputerIcon)
        self.tray.setIcon(icon)
        self.tray.setToolTip("健康坐姿助手")
        
        menu = QMenu()
        menu.setStyleSheet("QMenu { background-color: #f8fafc; color: #1d2939; } QMenu::item:selected { background-color: #eaf1ff; }")
        show_action = menu.addAction("显示主窗口")
        show_action.triggered.connect(self._show_main_window)
        quit_action = menu.addAction("退出程序")
        quit_action.triggered.connect(self._quit_app)
        self.tray.setContextMenu(menu)
        self.tray.show()

    def _show_main_window(self):
        # 显示主窗口或正在倒计时的休息窗口
        if self._breaking:
            self.overlay.raise_()
            self.overlay.activateWindow()
        else:
            self.showNormal()

    def _open_settings(self):
        # 打开偏好设置并在保存后通知监测线程
        dlg = SettingsDialog(self)
        if dlg.exec():
            if self._worker: self._worker.reload_settings()

    def _poll(self):
        # 读取后台消息并刷新画面、提醒和计时
        if self._result_q is None: return

        while True:
            try: msg = self._result_q.get_nowait()
            except queue.Empty: break
            t = msg.get("type")
            if t == "frame":
                self._show_frame(msg["frame"], msg["result"])
                if msg["result"] is not None:
                    self._latest_result = msg["result"]
                    self._update_reminder()
                    self._apply(msg["result"])

        if self._worker is not None:
            while True:
                try: msg = self._worker.alerts.get_nowait()
                except queue.Empty: break
                t = msg.get("type")
                if t == "alert" and not self._breaking:
                    self._reminder_issues.update(msg["issues"])
                    self._update_reminder()
                    if self._reminder_issues and not self._reminder_dismissed:
                        self.reminder.show_issues(self._reminder_issues)
                elif t == "break_required":
                    self._on_break()
                elif t == "fatal":
                    self.lbl_status.setText("启动失败")
                    self.lbl_video.setText(msg.get("message", ""))
                elif t == "stalled":
                    self.lbl_status.setText("摄像头画面中断，等待恢复")
                    self.lbl_status.setStyleSheet("font-size: 28px; color: #a72c28; background-color: #f1f5f9; border-radius: 12px;")

        if self._worker:
            s = getattr(self._worker, "work_seconds", 0)
            self.lbl_work.setText(f"已连续工作 {s // 60:02d}:{s % 60:02d}")

    def _dismiss_reminder(self):
        # 标记本轮提醒已手动关闭
        self._reminder_dismissed = True

    def _update_reminder(self):
        # 更新异常项并在恢复正常后关闭提醒
        if not self._reminder_issues:
            return
        result = self._latest_result
        previous = self._reminder_issues.copy()
        for field, kind in FLAG_MAP:
            if result.get(field) is True:
                self._reminder_issues[field] = ALERT_TEXT[kind]
        resolved = [field for field in self._reminder_issues if result.get(field) is False]
        for field in resolved:
            del self._reminder_issues[field]
        if not self._reminder_issues:
            self.reminder.hide()
            self._reminder_dismissed = False
        elif self.reminder.isVisible() and self._reminder_issues != previous:
            self.reminder.show_issues(self._reminder_issues)

    def chk_voice_enabled(self):
        # 读取语音播报开关
        return database.get_settings().get("voice_enabled", "true") == "true"

    def _show_frame(self, frame, result):
        # 在画面上绘制关键点并显示预览
        img_bgr = frame.copy()
        pts = ((result or {}).get("points") or {}).get("pose") or {}
        for i, p in pts.items():
            cv2.circle(img_bgr, (int(p[0]), int(p[1])), 4, (0, 255, 0), -1)
        face = ((result or {}).get("points") or {}).get("face") or {}
        for i, p in face.items():
            cv2.circle(img_bgr, (int(p[0]), int(p[1])), 2, (255, 100, 100), -1)

        rgb = cv2.cvtColor(img_bgr, cv2.COLOR_BGR2RGB)
        h, w, _ = rgb.shape
        img = QImage(rgb.data, w, h, 3 * w, QImage.Format_RGB888).copy()
        self.lbl_video.setPixmap(QPixmap.fromImage(img).scaled(self.lbl_video.size(), Qt.KeepAspectRatio, Qt.SmoothTransformation))

    def _apply(self, r: dict):
        # 根据检测结果更新坐姿状态、标签和语音提醒
        if self._breaking: return
        
        # 按间隔播报检测到的异常部位
        if r.get("overall_posture_abnormal") is True:
            now_time = time.time()
            if now_time - self._last_voice_time > 3.0:  # 每 3 秒强提醒一次
                self._last_voice_time = now_time
                if self.chk_voice_enabled():
                    issues = []
                    if r.get("shoulder_abnormal") is True: issues.append("肩膀歪了")
                    if r.get("head_abnormal") is True: issues.append("头偏了")
                    if r.get("hunchback_abnormal") is True: issues.append("驼背了")
                    if r.get("too_close") is True: issues.append("太近了")
                    
                    if issues:
                        text_to_speak = "，".join(issues) + "，请注意"
                        self.voice.speak(text_to_speak)
                    else:
                        self.voice.speak("请注意坐姿")

        # 坐姿校准状态和进度
        pc = r.get("posture_calibration") or {}
        state = pc.get("state")
        # 距离校准状态和进度
        dc = r.get("distance_calibration") or {}
        distance_state = dc.get("state")
        # 仍在采集样本的校准项
        collecting = [item for item in (pc, dc) if item.get("state") == "collecting"]

        if r.get("overall_posture_abnormal") is True:
            self.lbl_status.setText("⚠ 坐姿不标准")
            self.lbl_status.setStyleSheet("font-size: 32px; color: #a72c28; background-color: #fcebea; border-radius: 12px;")
        elif collecting:
            pct = int(min(item.get("progress", 0) for item in collecting) * 100)
            self.lbl_status.setText(f"矫正中 {pct}%\n距屏幕约 60 cm，坐正不动")
            self.lbl_status.setStyleSheet("font-size: 17px; padding: 8px 12px; color: #2454c6; background-color: #eaf1ff; border-radius: 12px;")
        elif "failed" in (state, distance_state):
            self.lbl_status.setText("校准失败，请重试")
            self.lbl_status.setStyleSheet("font-size: 28px; color: #a72c28; background-color: #fcebea; border-radius: 12px;")
        elif not r.get("pose_detected", False):
            self.lbl_status.setText("未检测到人")
            self.lbl_status.setStyleSheet("font-size: 28px; color: #475569; background-color: #f1f5f9; border-radius: 12px;")
        elif state == "ready":
            if r.get("overall_posture_abnormal") is False:
                self.lbl_status.setText("坐姿正常")
                self.lbl_status.setStyleSheet("font-size: 32px; color: #146749; background-color: #e6f5ee; border-radius: 12px;")
            else:
                self.lbl_status.setText("状态未知")
                self.lbl_status.setStyleSheet("font-size: 28px; color: #875410; background-color: #fff4dc; border-radius: 12px;")
        else:
            self.lbl_status.setText("尚未校准\n请先点击下方按钮")
            self.lbl_status.setStyleSheet("font-size: 24px; color: #875410; background-color: #f1f5f9; border-radius: 12px;")

        def update_chip(label, name, val):
            # 根据检测值显示正常、异常或未知
            if val is True:
                label.setText(f"{name}: 异常")
                label.setStyleSheet("font-size: 14px; font-weight: bold; background-color: #fcebea; color: #a72c28; border-radius: 8px;")
            elif val is False:
                label.setText(f"{name}: 正常")
                label.setStyleSheet("font-size: 14px; font-weight: bold; background-color: #e6f5ee; color: #146749; border-radius: 8px;")
            else:
                label.setText(f"{name}: -")
                label.setStyleSheet("font-size: 14px; font-weight: bold; background-color: #f4f6f9; color: #475569; border-radius: 8px;")

        update_chip(self.lbl_shoulder, "肩部", r.get("shoulder_abnormal"))
        update_chip(self.lbl_head, "头部", r.get("head_abnormal"))
        update_chip(self.lbl_hunch, "驼背", r.get("hunchback_abnormal"))
        
        dist = r.get("estimated_distance_cm")
        if isinstance(dist, (int, float)):
            is_close = r.get("too_close") is True
            update_chip(self.lbl_close, "距离", is_close)
            self.lbl_close.setText(f"距离: {dist:.0f} cm" + (" (过近)" if is_close else ""))
        else:
            update_chip(self.lbl_close, "距离", None)

    def _on_break(self):
        # 打开休息窗口并按设置播报提醒
        if self._breaking: return
        self._breaking = True
        self.overlay.start_break(int(database.get_settings()["break_duration_min"]))
        if self.chk_voice_enabled(): self.voice.speak("您已连续工作较长时间，请站起来休息一下。")

    def _on_resume(self):
        # 恢复监测并将工作计时归零
        if self._worker: self._worker.resume_after_break()
        self._breaking = False
        self.lbl_work.setText("已连续工作 00:00")
        self.lbl_status.setText("休息结束\n继续为您监测")
        self.lbl_status.setStyleSheet("font-size: 26px; color: #146749; background-color: #e6f5ee; border-radius: 12px;")

    def _quit_app(self):
        # 停止后台监测和播报后退出程序
        self._force_quit = True
        self._timer.stop()
        if self._worker: self._worker.stop_and_wait()
        self.voice.stop()
        QApplication.quit()

    def changeEvent(self, event):
        # 最小化时隐藏主窗口并保留托盘入口
        if event.type() == QEvent.Type.WindowStateChange:
            if self.isMinimized():
                event.ignore()
                self.hide()
                self.tray.showMessage("健康坐姿助手", "程序已最小化到托盘，正在后台为您监测。", QSystemTrayIcon.Information, 3000)
        super().changeEvent(event)

    def closeEvent(self, event):
        # 关闭窗口时停止后台任务
        if self._force_quit:
            event.accept()
            return
        self._timer.stop()
        if self._worker: self._worker.stop_and_wait()
        self.voice.stop()
        QApplication.quit()
