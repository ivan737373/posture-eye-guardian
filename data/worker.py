
import os
import sys
import queue
import threading
import time

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _ROOT not in sys.path:
    sys.path.insert(0, _ROOT)

from data import database

try:
    import cv2
except ImportError:
    cv2 = None

try:
    from vision import PostureDetector, VisionConfig
except Exception as _exc:
    PostureDetector = None
    VisionConfig = None
    print(f"[worker] 未能导入 vision 包：{_exc}")

# 监测频率、异常判定和提醒参数

CAMERA_INDEX = 0  # 默认摄像头编号
FPS_LIMIT = 10  # 每秒最多处理的画面数
QUEUE_MAX = 2  # 画面队列的容量
READ_FAIL_LIMIT = 3  # 连续读帧失败几次才算断流

HOLD_SEC = 5.0  # 累计不良多少秒触发报警
DECAY_RATE = 0.6  # 明确判为正常时的扣分速度
UNKNOWN_GIVEUP = 3.0  # 超过这么多秒判断不了，才开始扣分
ALERT_COOLDOWN_SEC = 60.0  # 同一问题再次提醒的间隔
MAX_FRAME_GAP_SEC = 1.0  # 单帧间隔超过这个值，不把时间计入


DEBUG = False  # 是否输出调试统计

# 各类异常对应的提示文字
ALERT_TEXT = {
    database.KIND_SHOULDER: "肩膀歪了，请坐正",
    database.KIND_HEAD: "头偏了，请回正",
    database.KIND_HUNCHBACK: "疑似驼背，请挺直腰背",
    database.KIND_TOO_CLOSE: "离屏幕太近，请后退",
}

# 检测字段与数据库事件类型的对应关系
FLAG_MAP = (
    ("shoulder_abnormal", database.KIND_SHOULDER),
    ("head_abnormal", database.KIND_HEAD),
    ("hunchback_abnormal", database.KIND_HUNCHBACK),
    ("too_close", database.KIND_TOO_CLOSE),
)


def _build_config():
    # 从偏好设置生成检测配置
    s = database.get_settings()

    def f(key, default):
        # 将设置转成浮点数，转换失败时使用默认值
        try:
            return float(s.get(key, default))
        except (TypeError, ValueError):
            return float(default)

    return VisionConfig(
        shoulder_threshold_deg=f("shoulder_threshold_deg", 4.0),
        head_threshold_ratio=f("head_threshold_ratio", 0.15),
        hunchback_threshold_ratio=f("hunchback_threshold_ratio", 0.40),
        min_distance_cm=f("distance_threshold_cm", 50),
        landmark_confidence=f("landmark_confidence", 0.6),
    )


class MonitorWorker(threading.Thread):
    def __init__(self, frame_queue, camera_index=CAMERA_INDEX):
        # 初始化监测线程、消息队列和计时状态
        super().__init__(daemon=True, name="MonitorWorker")
        self.q = frame_queue  # 画面帧
        self.alerts = queue.Queue()  # 报警，不丢弃
        self.camera_index = camera_index

        # 界面发来的操作命令队列
        self._cmds = queue.Queue()
        self._stop_evt = threading.Event()

        # 当前摄像头连接
        self._cap = None
        # 姿势检测器
        self._detector = None
        self._session_id = None

        # 本轮连续工作的秒数
        self._work_seconds = 0.0
        # 上次计时的时间戳
        self._last_tick = None
        self._last_db_save = 0.0
        # 是否正在休息
        self._break_required = False
        self._read_fail = 0
        self._stalled_reported = False
        self._load_timing_settings()

        # 每个类别一份积分状态
        self._st = {kind: {"score": 0.0, "last": None, "last_true": None,
                           "alerted": False, "alerted_at": 0.0,
                           "event_id": None, "episode_start": None}
                    for _, kind in FLAG_MAP}

        # 调试统计
        self._cnt = {kind: {"T": 0, "F": 0, "N": 0} for _, kind in FLAG_MAP}
        self._dbg_frames = 0
        self._dbg_t0 = time.time()


    @property
    def work_seconds(self):
        # 返回已连续工作的整数秒数
        return int(self._work_seconds)

    def start_posture_calibration(self):
        # 排队开始坐姿校准
        self._cmds.put("posture")

    def start_distance_calibration(self, known_cm=60.0):
        # 排队按已知距离校准
        self._cmds.put(("distance", known_cm))

    def start_combined_calibration(self):
        # 排队同时校准坐姿和距离
        self._cmds.put("combined_calibration")

    def reset_calibration(self):
        # 排队清除校准基准
        self._cmds.put("reset")

    def reload_settings(self):
        # 排队重新读取检测和计时设置
        self._cmds.put("reload_settings")

    def _load_timing_settings(self):
        # 读取提醒间隔和连续工作上限
        settings = database.get_settings()
        try:
            self._cooldown = float(settings.get("alert_cooldown_sec", ALERT_COOLDOWN_SEC))
        except (TypeError, ValueError):
            self._cooldown = ALERT_COOLDOWN_SEC
        default_minutes = database.DEFAULT_SETTINGS["work_duration_min"]
        try:
            minutes = int(settings.get("work_duration_min", default_minutes))
        except (TypeError, ValueError):
            minutes = int(default_minutes)
        self._work_limit_seconds = max(1, min(480, minutes)) * 60

    def resume_after_break(self):
        # 结束休息并重新开始计时
        self._work_seconds = 0.0
        self._last_tick = time.time()
        self._break_required = False

    def stop(self):
        # 通知监测线程停止
        self._stop_evt.set()

    def stop_and_wait(self, timeout=5.0):
        # 请求停止并等待线程退出
        self.stop()
        if self.is_alive():
            self.join(timeout)


    def run(self):
        # 捕获画面并执行检测、计时和提醒
        self._session_id = database.start_session()
        self._last_tick = time.time()

        try:
            self._open_camera()
            if self._stop_evt.is_set():
                self._cleanup()
                return
            self._open_detector()
        except Exception as exc:
            self.alerts.put({"type": "fatal", "message": str(exc)})
            print("[worker] 初始化失败:", exc)
            self._cleanup()
            return

        interval = 1.0 / max(1, FPS_LIMIT)
        try:
            while not self._stop_evt.is_set():
                t0 = time.time()
                self._drain_commands()

                ok, frame = self._cap.read() if self._cap is not None else (False, None)

                if not ok or frame is None:
                    self._read_fail += 1
                    if self._read_fail >= READ_FAIL_LIMIT:
                        if not self._stalled_reported:
                            self.alerts.put({"type": "stalled"})
                            self._stalled_reported = True
                        self._end_all("read_fail")
                    self._stop_evt.wait(0.1)
                    continue

                self._read_fail = 0
                if self._stalled_reported:
                    print("[worker] 画面已恢复")
                    self._stalled_reported = False

                now = time.time()
                try:
                    result = self._detector.detect(frame)
                except Exception as exc:
                    print("[worker] 检测异常:", exc)
                    self._publish(frame, None, now)
                    self._stop_evt.wait(0.2)
                    continue

                self._update_work_time(now)
                self._judge(result, now)
                self._publish(frame, result, now)
                if DEBUG:
                    self._debug(result, now)

                cost = time.time() - t0
                if cost < interval:
                    self._stop_evt.wait(interval - cost)
        finally:
            self._cleanup()


    def _open_camera(self):
        # 打开摄像头并确认能读取有效画面
        if cv2 is None:
            raise RuntimeError("未安装 opencv-contrib-python")
        for backend in (cv2.CAP_DSHOW, cv2.CAP_MSMF):
            cap = cv2.VideoCapture(self.camera_index, backend)
            try:
                if not cap.isOpened():
                    continue
                cap.set(cv2.CAP_PROP_FRAME_WIDTH, 640)
                cap.set(cv2.CAP_PROP_FRAME_HEIGHT, 480)
                for _ in range(5):
                    if self._stop_evt.is_set():
                        return
                    ok, frame = cap.read()
                    if ok and frame is not None and frame.size and frame.any():
                        # 当前摄像头连接
                        self._cap = cap
                        print(f"[worker] 摄像头已打开 ({cap.getBackendName()})")
                        return
                    self._stop_evt.wait(0.1)
            finally:
                if self._cap is not cap:
                    cap.release()
        raise RuntimeError(f"摄像头 {self.camera_index} 无法提供画面，请检查权限、隐私遮挡或程序占用")

    def _open_detector(self):
        # 创建姿势检测器
        if PostureDetector is None:
            raise RuntimeError("vision 包未导入，请把 vision/ 和 models/ 放到项目根目录")
        # 姿势检测器
        self._detector = PostureDetector(config=_build_config())
        print("[worker] 检测器已就绪")


    def _drain_commands(self):
        # 执行界面发来的待处理命令
        while True:
            try:
                cmd = self._cmds.get_nowait()
            except queue.Empty:
                return
            try:
                if cmd == "combined_calibration":
                    self._end_all("recalibrate")
                    self._detector.start_posture_calibration()
                    self._detector.start_distance_calibration()
                    print("[worker] 开始坐姿和距离校准")
                elif cmd == "posture":
                    self._end_all("recalibrate")
                    self._detector.start_posture_calibration()
                    print("[worker] 开始坐姿校准")
                elif isinstance(cmd, tuple) and cmd[0] == "distance":
                    self._end_all("recalibrate")
                    self._detector.start_distance_calibration(cmd[1])
                    print(f"[worker] 开始距离校准，参考 {cmd[1]} cm")
                elif cmd == "reset":
                    self._end_all("reset")
                    self._detector.reset_calibration()
                    print("[worker] 已重置校准")
                elif cmd == "reload_settings":
                    cfg = _build_config()
                    self._detector.update_settings(
                        shoulder_threshold_deg=cfg.shoulder_threshold_deg,
                        head_threshold_ratio=cfg.head_threshold_ratio,
                        hunchback_threshold_ratio=cfg.hunchback_threshold_ratio,
                        min_distance_cm=cfg.min_distance_cm,
                        landmark_confidence=cfg.landmark_confidence,
                    )
                    self._load_timing_settings()
                    print(f"[worker] 设置已重载，冷却 {self._cooldown:.0f}s")
            except Exception as exc:
                print("[worker] 命令失败:", exc)


    def _update_work_time(self, now):
        # 累计有效工作时间，到点时请求休息
        if self._break_required:
            self._last_tick = now
            return

        delta = 0.0 if self._last_tick is None else now - self._last_tick
        self._last_tick = now
        if delta > MAX_FRAME_GAP_SEC:  # 卡顿，这段不计入
            delta = 0.0
        self._work_seconds += max(delta, 0.0)

        if now - self._last_db_save >= 60:
            database.update_work_seconds(self._session_id, int(self._work_seconds))
            self._last_db_save = now

        if self._work_seconds >= self._work_limit_seconds:
            self._break_required = True
            self._work_seconds = 0.0
            database.log_event(database.KIND_SITTING_LONG,
                               self._work_limit_seconds, self._session_id)
            self.alerts.put({"type": "break_required"})


    def _judge(self, result, now):
        # 根据异常持续时间决定是否记录和提醒
        alert_kinds = set()
        for field, kind in FLAG_MAP:
            flag = result.get(field)
            st = self._st[kind]

            dt = 0.0 if st["last"] is None else now - st["last"]
            st["last"] = now
            if dt < 0 or dt > MAX_FRAME_GAP_SEC:
                dt = 0.0

            if DEBUG:
                self._cnt[kind]["T" if flag is True else
                                ("F" if flag is False else "N")] += 1

            if flag is True:
                st["score"] += dt
                st["last_true"] = now
            elif flag is False:
                st["score"] = max(0.0, st["score"] - dt * DECAY_RATE)
            else:
                # 短暂无法判断时保留积分，超过等待时间后扣减
                if st["last_true"] and now - st["last_true"] > UNKNOWN_GIVEUP:
                    st["score"] = max(0.0, st["score"] - dt * DECAY_RATE)

            if st["score"] >= HOLD_SEC and not st["alerted"]:
                st["alerted"] = True
                st["alerted_at"] = now
                st["episode_start"] = now - st["score"]
                st["event_id"] = database.log_event(
                    kind, int(st["score"]), self._session_id,
                    detail=f"hold={HOLD_SEC:.0f}s")
                alert_kinds.add(kind)
                print(f"[judge] {kind} 触发报警 score={st['score']:.1f}")


            elif (st["alerted"]
                  and now - st["alerted_at"] >= self._cooldown
                  and st["score"] >= HOLD_SEC):
                st["alerted_at"] = now
                alert_kinds.add(kind)
            if st["score"] <= 0.0 and st["alerted"]:
                dur = int(now - st["episode_start"]) if st["episode_start"] else 0
                if st["event_id"] is not None and dur > 0:
                    database.update_event_duration(st["event_id"], dur)
                print(f"[judge] {kind} 结束，时长 {dur}s")
                st["alerted"] = False
                st["alerted_at"] = 0.0
                st["event_id"] = None
                st["episode_start"] = None

        if alert_kinds:
            issues = {
                field: ALERT_TEXT[kind]
                for field, kind in FLAG_MAP
                if kind in alert_kinds or result.get(field) is True
            }
            self.alerts.put({"type": "alert", "issues": issues})

    def _end_all(self, reason):
        # 结束所有正在记录的异常
        now = time.time()
        for kind, st in self._st.items():
            if st["alerted"] and st["episode_start"]:
                dur = int(now - st["episode_start"])
                if st["event_id"] is not None and dur > 0:
                    database.update_event_duration(st["event_id"], dur)
            st["score"] = 0.0
            st["last"] = None
            st["last_true"] = None
            st["alerted"] = False
            st["alerted_at"] = 0.0
            st["event_id"] = None
            st["episode_start"] = None
        print(f"[worker] 所有计时已清零（{reason}）")


    def _debug(self, result, now):
        # 定期输出检测统计
        self._dbg_frames += 1
        if self._dbg_frames < 30:
            return
        self._dbg_frames = 0
        h = self._cnt[database.KIND_HEAD]
        print(f"[dbg] fps≈{30 / max(now - self._dbg_t0, 1e-6):.1f}  "
              f"头 score={self._st[database.KIND_HEAD]['score']:.1f}  "
              f"T/F/N={h['T']}/{h['F']}/{h['N']}  "
              f"可判定={result.get('posture_evaluable')}")
        self._cnt = {kind: {"T": 0, "F": 0, "N": 0} for _, kind in FLAG_MAP}
        self._dbg_t0 = now


    def _publish(self, frame, result, now):
        # 发送画面和检测结果，队列满时替换旧画面
        try:
            self.q.put_nowait({"type": "frame", "frame": frame,
                               "result": result, "ts": now})
            return
        except queue.Full:
            pass
        try:
            self.q.get_nowait()
        except queue.Empty:
            pass
        try:
            self.q.put_nowait({"type": "frame", "frame": frame,
                               "result": result, "ts": now})
        except queue.Full:
            pass


    def _cleanup(self):
        # 保存工作时段并释放检测器和摄像头
        self._end_all("shutdown")
        try:
            if self._session_id is not None:
                database.update_work_seconds(self._session_id, int(self._work_seconds))
                database.end_session(self._session_id)
        except Exception as exc:
            print("[worker] 收尾写库失败:", exc)

        try:
            if self._detector is not None:
                self._detector.close()
        except Exception as exc:
            print("[worker] 关闭检测器失败:", exc)

        try:
            if self._cap is not None:
                self._cap.release()
        except Exception:
            pass

        print("[worker] 已退出")


def start_monitor(camera_index=CAMERA_INDEX):
    # 创建监测线程并返回线程和画面队列
    database.init_db()
    q = queue.Queue(maxsize=QUEUE_MAX)
    w = MonitorWorker(q, camera_index=camera_index)
    w.start()
    return w, q
