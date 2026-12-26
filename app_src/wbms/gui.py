"""WorkBuddy 分身同步管家 - dark themed tkinter GUI + system tray."""
from __future__ import annotations

import os
import queue
import subprocess
import sys
import threading
import time
import webbrowser
from typing import Optional

from . import APP_DISPLAY_NAME, __version__
from .auth_cfg import inspect_auth_status
from .cdp import reload_profile_window
from .daemon import SyncDaemon
from .db_util import snapshot_db, table_exists
from .health import audit_profile, repair_profile
from .launcher import CLONE_DEBUG_PORTS, close_profile, launch_with_sync, spawn_profile
from .model_map import load_model_catalog, resolve_model_for_target
from .paths import app_home_dir, resource_dir
from .profiles import (
    InstanceProfile,
    build_profiles,
    get_nickname,
    get_uid,
    load_user_config,
    save_user_config,
)
from .sync_engine import SyncEngine

# Palette
BG = "#0f1115"
PANEL = "#171a21"
CARD = "#1c2029"
CARD_HOVER = "#232836"
BORDER = "#2a3040"
TEXT = "#e8ebf2"
MUTED = "#8b93a7"
ACCENT = "#3b82f6"
ACCENT_HOVER = "#2563eb"
GREEN = "#22c55e"
AMBER = "#f59e0b"
RED = "#ef4444"
PURPLE = "#8b5cf6"
CYAN = "#06b6d4"

BRAND_COLOR = {"cn": "#3b82f6", "ai": "#8b5cf6"}


def _icon_path(name: str) -> str:
    return str(resource_dir() / f"{name}.ico")


def _png_path(name: str) -> str:
    return str(resource_dir() / f"{name}.png")


def _spawn_manager_gui() -> None:
    try:
        if getattr(sys, "frozen", False):
            cmd = [sys.executable]
        else:
            cmd = [sys.executable, os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "main.py")]
        subprocess.Popen(cmd, creationflags=0x00000008 | 0x00000200, close_fds=True)
    except Exception:
        pass


class App:
    def __init__(self):
        import tkinter as tk
        from tkinter import ttk

        self.tk = tk
        self.ttk = ttk
        self.root = tk.Tk()
        self.root.title(f"{APP_DISPLAY_NAME} v{__version__}")
        self.root.configure(bg=BG)
        self.root.geometry("1180x800")
        self.root.minsize(1020, 700)
        try:
            self.root.iconbitmap(_icon_path("manager"))
        except Exception:
            pass
        try:
            from PIL import Image, ImageTk

            self._icon_img = ImageTk.PhotoImage(Image.open(_png_path("manager")).resize((64, 64)))
            self.root.iconphoto(True, self._icon_img)
        except Exception:
            pass

        self.config = load_user_config()
        self.profiles = build_profiles()
        self.log_q: queue.Queue = queue.Queue()
        self.ui_q: queue.Queue = queue.Queue()
        self._busy_count = 0
        self.last_audit: dict = {}
        self.session_catalog: list[dict] = []
        self.tray_icon = None
        self._closing = False
        self._tray_tip_shown = False

        self.engine = SyncEngine(
            profiles=self.profiles,
            log_cb=lambda lv, msg: self.log_q.put((lv, msg)),
            config=self.config,
        )
        self.daemon = SyncDaemon(
            self.engine,
            self.config,
            on_log=lambda lv, msg: self.log_q.put((lv, msg)),
            on_status=lambda st: self.ui_q.put(("status", st)),
        )

        self._build_style()
        self._build_ui()
        self._start_tray()
        self.daemon.start()
        self.root.after(120, self._pump)
        self.root.after(400, self._initial_refresh)
        self.root.protocol("WM_DELETE_WINDOW", self._on_close)

    # ------------------------------------------------------------------ style
    def _build_style(self):
        st = self.ttk.Style(self.root)
        try:
            st.theme_use("clam")
        except Exception:
            pass
        st.configure(".", background=BG, foreground=TEXT, fieldbackground=PANEL, bordercolor=BORDER, darkcolor=PANEL, lightcolor=PANEL)
        st.configure("TNotebook", background=BG, borderwidth=0, tabmargins=(0, 6, 0, 0))
        st.configure(
            "TNotebook.Tab",
            background="#1b1f29",
            foreground=MUTED,
            padding=(16, 8),
            font=("Microsoft YaHei UI", 9),
            borderwidth=0,
        )
        st.map(
            "TNotebook.Tab",
            background=[("selected", CARD)],
            foreground=[("selected", TEXT)],
            expand=[("selected", (0, 0, 0, 0))],
        )
        st.configure(
            "Treeview",
            background=PANEL,
            fieldbackground=PANEL,
            foreground=TEXT,
            rowheight=28,
            font=("Microsoft YaHei UI", 9),
            borderwidth=0,
        )
        st.configure(
            "Treeview.Heading",
            background=CARD,
            foreground=MUTED,
            font=("Microsoft YaHei UI", 9, "bold"),
            borderwidth=0,
            relief="flat",
        )
        st.map("Treeview", background=[("selected", "#243a63")], foreground=[("selected", TEXT)])
        st.configure("Vertical.TScrollbar", background=CARD, troughcolor=BG, bordercolor=BG, arrowcolor=MUTED)

    # ------------------------------------------------------------------ helpers
    def _mk_btn(self, parent, text, command, kind="normal", small=False, width=None):
        tk = self.tk
        palette = {
            "primary": (ACCENT, "#ffffff", ACCENT_HOVER),
            "success": ("#166534", "#dcfce7", "#15803d"),
            "danger": ("#7f1d1d", "#fecaca", "#991b1b"),
            "normal": ("#232838", TEXT, "#2d3448"),
            "ghost": (CARD, MUTED, CARD_HOVER),
        }
        bg, fg, hover = palette.get(kind, palette["normal"])
        font = ("Microsoft YaHei UI", 8 if small else 9, "bold" if kind == "primary" else "normal")
        b = tk.Button(
            parent,
            text=text,
            command=command,
            bg=bg,
            fg=fg,
            activebackground=hover,
            activeforeground=fg,
            relief="flat",
            bd=0,
            highlightthickness=0,
            padx=10 if small else 14,
            pady=3 if small else 6,
            font=font,
            cursor="hand2",
        )
        if width:
            b.configure(width=width)
        b.bind("<Enter>", lambda e, b=b, h=hover: b.configure(bg=h))
        b.bind("<Leave>", lambda e, b=b, c=bg: b.configure(bg=c))
        return b

    def _run_bg(self, fn, busy_text: Optional[str] = None):
        """Run blocking task in background thread; disable nothing globally, just log."""
        if busy_text:
            self._log("INFO", busy_text)

        def wrapper():
            try:
                fn()
            except Exception as e:
                self.log_q.put(("ERROR", f"操作失败: {e}"))

        threading.Thread(target=wrapper, daemon=True).start()

    def _log(self, level: str, msg: str):
        self.log_q.put((level, msg))

    # ------------------------------------------------------------------ UI build
    def _build_ui(self):
        tk = self.tk
        ttk = self.ttk
        root = self.root

        # Header
        header = tk.Frame(root, bg=BG, height=74)
        header.pack(fill="x", padx=20, pady=(14, 6))
        header.pack_propagate(False)
        try:
            from PIL import Image, ImageTk

            self._logo_img = ImageTk.PhotoImage(Image.open(_png_path("manager")).resize((48, 48)))
            tk.Label(header, image=self._logo_img, bg=BG).pack(side="left", padx=(0, 12))
        except Exception:
            pass
        title_box = tk.Frame(header, bg=BG)
        title_box.pack(side="left", fill="y")
        tk.Label(title_box, text=APP_DISPLAY_NAME, bg=BG, fg=TEXT, font=("Microsoft YaHei UI", 17, "bold")).pack(anchor="w", pady=(4, 0))
        tk.Label(
            title_box,
            text="四端会话互通 · 登录态免重登保留 · 防损坏安全同步 · 跨账号无损接手续聊 · Skills 校验备份",
            bg=BG,
            fg=MUTED,
            font=("Microsoft YaHei UI", 9),
        ).pack(anchor="w")

        right = tk.Frame(header, bg=BG)
        right.pack(side="right", fill="y")
        self.pill_label = tk.Label(
            right,
            text="● 同步守护运行中",
            bg="#0f2a1b",
            fg="#4ade80",
            font=("Microsoft YaHei UI", 9, "bold"),
            padx=12,
            pady=5,
        )
        self.pill_label.pack(side="top", anchor="e", pady=(8, 8))
        btns = tk.Frame(right, bg=BG)
        btns.pack(side="top", anchor="e")
        self._mk_btn(btns, "立即全量同步", self.on_sync_now, "primary").pack(side="left", padx=(0, 8))
        self._mk_btn(btns, "刷新分身窗口", self.on_refresh_windows, "normal").pack(side="left", padx=(0, 8))
        self._mk_btn(btns, "打开备份目录", self.on_open_backups, "normal").pack(side="left")

        # Body container
        body = tk.Frame(root, bg=BG)
        body.pack(fill="both", expand=True, padx=20, pady=(4, 8))

        # Cards grid (2x2)
        cards_frame = tk.Frame(body, bg=BG)
        cards_frame.pack(fill="x", pady=(0, 10))
        cards_frame.grid_columnconfigure(0, weight=1, uniform="c")
        cards_frame.grid_columnconfigure(1, weight=1, uniform="c")
        self.cards = {}
        order = ["cn-main", "cn-clone", "ai-main", "ai-clone"]
        for idx, key in enumerate(order):
            card = self._build_card(cards_frame, self.profiles[key])
            card["frame"].grid(row=idx // 2, column=idx % 2, sticky="nsew", padx=(0 if idx % 2 == 0 else 8, 0), pady=(0, 8))
            self.cards[key] = card

        # Options bar
        opt = tk.Frame(body, bg=CARD, highlightbackground=BORDER, highlightthickness=1)
        opt.pack(fill="x", pady=(0, 10))
        inner = tk.Frame(opt, bg=CARD)
        inner.pack(fill="x", padx=12, pady=8)
        self.var_cross = tk.BooleanVar(value=bool(self.config.get("cross_brand", True)))
        self.var_skills = tk.BooleanVar(value=bool(self.config.get("sync_skills", True)))
        self.var_cfg = tk.BooleanVar(value=bool(self.config.get("sync_user_config", True)))
        self.var_daemon = tk.BooleanVar(value=bool(self.config.get("auto_daemon", True)))
        self.var_cwd = tk.BooleanVar(value=bool(self.config.get("repair_missing_cwd", True)))
        self.var_autostart = tk.BooleanVar(value=bool(self.config.get("auto_start_windows", False)))
        self.var_interval = tk.IntVar(value=int(self.config.get("sync_interval_sec", 20)))

        def mk_check(text, var, tip=""):
            cb = tk.Checkbutton(
                inner,
                text=text,
                variable=var,
                bg=CARD,
                fg=TEXT,
                activebackground=CARD,
                activeforeground=TEXT,
                selectcolor="#0f172a",
                font=("Microsoft YaHei UI", 9),
                bd=0,
                highlightthickness=0,
                cursor="hand2",
                command=self.on_options_changed,
            )
            if tip:
                cb.bind("<Enter>", lambda e: self.status_hint.configure(text=tip))
                cb.bind("<Leave>", lambda e: self.status_hint.configure(text=""))
            return cb

        mk_check("四端互通（国内 ↔ 国际共享会话）", self.var_cross, "开启后 4 个实例（国内原版/国内分身/国际原版/国际分身）共享全部会话，跨账号自动映射模型").pack(side="left", padx=(0, 12))
        mk_check("自动同步自定义 Skills", self.var_skills, "4 端 skills/ 目录按最新版本合并分发，SHA-256 校验，修改前自动备份").pack(side="left", padx=(0, 12))
        mk_check("同步同品牌用户配置/身份文件", self.var_cfg, "settings.json、mcp.json、SOUL.md/USER.md、全局记忆等同品牌同步").pack(side="left", padx=(0, 12))
        mk_check("后台自动同步守护", self.var_daemon, "检测到任意实例启动/退出自动同步，并按间隔定时增量同步").pack(side="left", padx=(0, 12))
        mk_check("自动修复缺失工作目录", self.var_cwd, "原工作目录被删除时（会导致 4011 静默打不开），自动映射到空间目录或恢复目录").pack(side="left", padx=(0, 12))

        tk.Label(inner, text="间隔", bg=CARD, fg=MUTED, font=("Microsoft YaHei UI", 9)).pack(side="left", padx=(6, 2))
        sp = tk.Spinbox(
            inner,
            from_=10,
            to=300,
            increment=5,
            width=4,
            textvariable=self.var_interval,
            bg=PANEL,
            fg=TEXT,
            buttonbackground=CARD,
            relief="flat",
            highlightthickness=1,
            highlightbackground=BORDER,
            font=("Microsoft YaHei UI", 9),
            command=self.on_options_changed,
        )
        sp.pack(side="left")
        sp.bind("<FocusOut>", lambda e: self.on_options_changed())
        tk.Label(inner, text="秒", bg=CARD, fg=MUTED, font=("Microsoft YaHei UI", 9)).pack(side="left", padx=(2, 8))

        # Notebook
        nb = ttk.Notebook(body)
        nb.pack(fill="both", expand=True)
        self.notebook = nb

        # Tab 1: log
        t1 = tk.Frame(nb, bg=PANEL)
        nb.add(t1, text="  实时同步日志  ")
        self.log_text = tk.Text(
            t1,
            bg="#0c0e13",
            fg=TEXT,
            insertbackground=TEXT,
            relief="flat",
            bd=0,
            font=("Consolas", 9),
            wrap="word",
            padx=12,
            pady=10,
            state="disabled",
        )
        self.log_text.pack(side="left", fill="both", expand=True)
        sb = ttk.Scrollbar(t1, orient="vertical", command=self.log_text.yview)
        sb.pack(side="right", fill="y")
        self.log_text.configure(yscrollcommand=sb.set)
        self.log_text.tag_configure("INFO", foreground="#93c5fd")
        self.log_text.tag_configure("OK", foreground="#4ade80")
        self.log_text.tag_configure("WARN", foreground="#fbbf24")
        self.log_text.tag_configure("ERROR", foreground="#f87171")
        self.log_text.tag_configure("TS", foreground="#64748b")

        # Tab 2: audit & repair
        t2 = tk.Frame(nb, bg=PANEL)
        nb.add(t2, text="  对话体检与修复  ")
        bar2 = tk.Frame(t2, bg=PANEL)
        bar2.pack(fill="x", padx=12, pady=10)
        self._mk_btn(bar2, "开始体检（4 端）", self.on_audit, "primary").pack(side="left", padx=(0, 8))
        self._mk_btn(bar2, "一键修复检测出的问题", self.on_repair, "success").pack(side="left", padx=(0, 8))
        self.audit_summary = tk.Label(
            bar2,
            text="点击「开始体检」检查 cwd 缺失(4011)、正文缺失/损坏、重复 id、工具调用不配对、parentId 断链、user_id 不匹配、多副本不一致",
            bg=PANEL,
            fg=MUTED,
            font=("Microsoft YaHei UI", 9),
        )
        self.audit_summary.pack(side="left", padx=10)
        cols = ("profile", "title", "codes", "detail")
        self.audit_tree = ttk.Treeview(t2, columns=cols, show="headings", height=10)
        for c, txt, w in (("profile", "实例", 100), ("title", "会话", 220), ("codes", "问题类型", 220), ("detail", "详情", 460)):
            self.audit_tree.heading(c, text=txt)
            self.audit_tree.column(c, width=w, anchor="w")
        self.audit_tree.pack(fill="both", expand=True, padx=12, pady=(0, 12))

        # Tab 3: cross-account continue
        t3 = tk.Frame(nb, bg=PANEL)
        nb.add(t3, text="  跨账号接手续聊  ")
        bar3 = tk.Frame(t3, bg=PANEL)
        bar3.pack(fill="x", padx=12, pady=(10, 4))
        tk.Label(bar3, text="选择要接手的会话 → 目标实例：", bg=PANEL, fg=TEXT, font=("Microsoft YaHei UI", 9)).pack(side="left")
        self.var_target = tk.StringVar(value="国际原版")
        tgt = ttk.Combobox(
            bar3,
            textvariable=self.var_target,
            values=["国内原版", "国内分身", "国际原版", "国际分身"],
            width=10,
            state="readonly",
            font=("Microsoft YaHei UI", 9),
        )
        tgt.pack(side="left", padx=(4, 10))
        self._mk_btn(bar3, "同步并切换到目标实例继续此任务", self.on_continue_task, "primary").pack(side="left", padx=(0, 8))
        self._mk_btn(bar3, "刷新会话列表", self.refresh_session_catalog, "normal").pack(side="left")
        tk.Label(
            t3,
            text="说明：同步完成后目标账号直接打开同一会话继续发送即可——历史消息、工具调用、计划/Todo 进度、工作目录产物全部保留；若目标账号无该模型 ID 会自动映射到同族可用模型。",
            bg=PANEL,
            fg=MUTED,
            font=("Microsoft YaHei UI", 8),
            anchor="w",
            justify="left",
            wraplength=1080,
        ).pack(fill="x", padx=12, pady=(0, 6))
        cols3 = ("title", "source", "model", "mapped", "updated")
        self.sess_tree = ttk.Treeview(t3, columns=cols3, show="headings", height=9)
        for c, txt, w in (("title", "会话标题", 360), ("source", "来源实例", 110), ("model", "原模型", 170), ("mapped", "目标可用模型", 200), ("updated", "最后活动", 150)):
            self.sess_tree.heading(c, text=txt)
            self.sess_tree.column(c, width=w, anchor="w")
        self.sess_tree.pack(fill="both", expand=True, padx=12, pady=(0, 10))
        self.sess_tree.bind("<<TreeviewSelect>>", self._on_session_select)
        self.sess_info = tk.Label(t3, text="", bg=PANEL, fg=AMBER, font=("Microsoft YaHei UI", 9), anchor="w", justify="left", wraplength=1080)
        self.sess_info.pack(fill="x", padx=12, pady=(0, 10))

        # Tab 4: explanation
        t4 = tk.Frame(nb, bg=PANEL)
        nb.add(t4, text="  原理与说明  ")
        explain = (
            "【为什么以前同步后对话会“损坏”？—— 从客户端源码与真实数据验证出的根因】\n\n"
            "1. 只同步 workbuddy.db 或漏掉 -wal：会话列表来自 sessions 表，但正文在 projects/<项目键>/<会话ID>.jsonl 及同名子目录。只搬 DB 行会导致点进去读不到正文/为空；整库覆盖运行中的 .db 还会破坏 SQLite WAL 触发客户端“数据库已自动修复，部分历史会话丢失”。\n"
            "2. user_id 不匹配：侧边栏只显示 user_id == 当前登录账号 的会话。国内 uid 与国际 uid 不同，不映射 user_id 的话跨账号同步后根本不可见；还需保持 transport=local、清空 project_id/buddy_snapshot_id/buddy_binding_json 与云端同步标记，避免被云端串号。\n"
            "3. 项目目录键不匹配：客户端按 compress(realpath(cwd)) 和原始 cwd 两个候选键找 <会话ID>.jsonl（只把 / \\ : 换成 -，盘符大小写与空格保留）。放错目录或 cwd 指向的文件夹已被删除（4011 SESSION_CWD_UNAVAILABLE 会被前端静默忽略，表现为点进去没反应），都会打不开。\n"
            "4. 按“整行文本”去重 + 全局按时间拼接：官方迁移/修复代码按行字符串去重，同一记录 id 的更新版本会被重复保留；两条分叉按时间交错拼接后 parentId 链断裂成兄弟分支，客户端 walkBranch 只走得通一条分支——另一半任务进度在模型上下文里直接丢失（失忆），还会触发 11149 工具记录重复 / 11148 工具调用对不上 / 10009 消息记录不合法。\n"
            "5. 在客户端运行/生成中覆盖 JSONL：客户端分页按字节偏移读取，覆盖或改写正在读取的文件会抛 corrupt JSONL / paged record is not an object，直接触发 HISTORY_LOAD_FAILED → 4010“会话记录损坏”；正在生成的会话被合并还会截断进行中的 function_call。\n"
            "6. 登录态失效：凭证加密存放在 %LOCALAPPDATA%\\CodeBuddyExtension\\Data\\Public\\auth\\<authId>.info，密钥由 <configDir>\\keyblob 包裹。新目录缺少原版 keyblob 时会自动生成新密钥，解不开原登录态 → 显示为新号；在分身里重新登录会用新密钥覆盖共享 .info，把原版也顶掉线。\n\n"
            "【本工具如何做到安全无损】\n"
            "• 分身：使用客户端原生多实例环境变量（WORKBUDDY_CONFIG_DIR / CODEBUDDY_CONFIG_DIR / WORKBUDDY_USER_DATA_DIR / WORKBUDDY_INSTANCE_NUMBER=2 / 独立深链 scheme），不修改任何原版文件、不复制庞大安装目录，与原版并行运行且不抢占 workbuddy:// 登录回调。\n"
            "• 登录保留：国内分身复制国内原版的 keyblob、device-id、login-device-nonce 与配置；国际分身复制国际原版的。共享同品牌 .info 凭证文件（客户端自带文件监视器会在 token 刷新时自动同步），账号、头像、历史归属、用户配置完全保留。注意：不要在任何一端点“退出登录”，否则会同时登出同品牌所有实例；如需重新登录，在原版登录即可。\n"
            "• 防损坏：JSONL 以 conversationRequestId 轮次为整体合并、按记录 id 去重择优、把全部分支重建成一条严格单链（tip 回溯 100% 可达）、重写 plans 路径、强制校验重复 id/工具调用配对/父链完整，校验不过绝不落盘；写入一律临时文件+原子替换；正在生成/刚写入的会话自动跳过延后；跨进程互斥锁防止并发同步；每次写库/覆盖 JSONL/改技能前自动备份（SQLite backup API 一致性快照）。\n"
            "• 四端互通 + 无损续聊：会话正文、子代理/工具结果目录、plans、tasks（Todo 进度）、artifact-index、changes-index/detail、blobs、file-history 一并同步；跨账号按目标模型目录自动映射模型并修正 context_window（同 ID 可用则原样保留，例如 hy4flash-free、kimi-k3.2-flash 两端通用）。所有实例共享同一台电脑的真实工作目录，任务产物原地保留。\n"
            "• 续聊小贴士：同一会话同一时间只在一个实例里“发消息”（同时查看没问题）；若在另一个实例续聊时遇到 4013“该会话正被其他 WorkBuddy 实例占用”，先关闭原实例中该会话页或退出原实例后再发送即可（客户端写锁机制，属正常保护）。\n\n"
            "【备份与恢复】\n"
            "备份目录：%LOCALAPPDATA%\\WorkBuddyMultiSync\\backups\\ （db/ 每次写库前的整库快照，jsonl/ 覆盖前的正文备份，skills/ 修改前的技能目录备份，repairs/ 修复前备份）。恢复时先关闭对应 WorkBuddy 实例，再把备份文件复制回对应目录即可。\n"
        )
        ex = tk.Text(t4, bg="#0c0e13", fg=TEXT, relief="flat", bd=0, font=("Microsoft YaHei UI", 9), wrap="word", padx=14, pady=12, spacing1=2, spacing3=2)
        ex.insert("1.0", explain)
        ex.configure(state="disabled")
        ex.pack(side="left", fill="both", expand=True)
        ex_sb = ttk.Scrollbar(t4, orient="vertical", command=ex.yview)
        ex_sb.pack(side="right", fill="y")
        ex.configure(yscrollcommand=ex_sb.set)

        # Status bar
        status = tk.Frame(root, bg="#0b0d11", height=30)
        status.pack(fill="x", side="bottom")
        status.pack_propagate(False)
        self.status_hint = tk.Label(status, text="就绪", bg="#0b0d11", fg=MUTED, font=("Microsoft YaHei UI", 8), anchor="w")
        self.status_hint.pack(side="left", padx=14)
        self.status_right = tk.Label(status, text="", bg="#0b0d11", fg=MUTED, font=("Microsoft YaHei UI", 8), anchor="e")
        self.status_right.pack(side="right", padx=14)

    def _build_card(self, parent, p: InstanceProfile) -> dict:
        tk = self.tk
        brand_color = BRAND_COLOR.get(p.brand, ACCENT)
        frame = tk.Frame(parent, bg=CARD, highlightbackground=BORDER, highlightthickness=1)
        # left accent bar
        bar = tk.Frame(frame, bg=brand_color, width=5)
        bar.pack(side="left", fill="y")
        inner = tk.Frame(frame, bg=CARD)
        inner.pack(side="left", fill="both", expand=True, padx=12, pady=10)
        top = tk.Frame(inner, bg=CARD)
        top.pack(fill="x")
        try:
            from PIL import Image, ImageTk

            ico_name = f"clone_{p.brand}" if p.is_clone else "manager"
            # use brand-colored icon for clone; original uses tiny colored dot instead of manager logo
        except Exception:
            pass
        tk.Label(top, text=f"● {p.label}", bg=CARD, fg=brand_color, font=("Microsoft YaHei UI", 12, "bold")).pack(side="left")
        status_lbl = tk.Label(top, text="未运行", bg="#262c3a", fg=MUTED, font=("Microsoft YaHei UI", 8, "bold"), padx=8, pady=2)
        status_lbl.pack(side="right")

        acct_lbl = tk.Label(inner, text="账号：读取中…", bg=CARD, fg=TEXT, font=("Microsoft YaHei UI", 9), anchor="w")
        acct_lbl.pack(fill="x", pady=(6, 1))
        auth_lbl = tk.Label(inner, text="登录态：检查中…", bg=CARD, fg=MUTED, font=("Microsoft YaHei UI", 8), anchor="w")
        auth_lbl.pack(fill="x")
        meta_lbl = tk.Label(inner, text="会话：-   自定义 Skills：-", bg=CARD, fg=MUTED, font=("Microsoft YaHei UI", 8), anchor="w")
        meta_lbl.pack(fill="x", pady=(1, 2))
        path_lbl = tk.Label(inner, text=f"数据目录：{p.config_dir}", bg=CARD, fg="#5f6880", font=("Microsoft YaHei UI", 8), anchor="w")
        path_lbl.pack(fill="x", pady=(0, 6))

        btn_row = tk.Frame(inner, bg=CARD)
        btn_row.pack(fill="x")
        btns = {}
        if p.is_clone:
            btns["prepare"] = self._mk_btn(btn_row, "初始化/修复环境", lambda k=p.key: self.on_prepare_clone(k), "normal", small=True)
            btns["prepare"].pack(side="left", padx=(0, 6))
            btns["launch"] = self._mk_btn(btn_row, "启动分身（先同步）", lambda k=p.key: self.on_launch_clone(k), "primary", small=True)
            btns["launch"].pack(side="left", padx=(0, 6))
            btns["close"] = self._mk_btn(btn_row, "关闭分身", lambda k=p.key: self.on_close_clone(k), "danger", small=True)
            btns["close"].pack(side="left")
        else:
            btns["launch"] = self._mk_btn(btn_row, "同步后打开原版", lambda k=p.key: self.on_launch_clone(k), "normal", small=True)
            btns["launch"].pack(side="left", padx=(0, 6))
            btns["close"] = self._mk_btn(btn_row, "关闭原版", lambda k=p.key: self.on_close_clone(k), "ghost", small=True)
            btns["close"].pack(side="left")
        return {
            "frame": frame,
            "status": status_lbl,
            "acct": acct_lbl,
            "auth": auth_lbl,
            "meta": meta_lbl,
            "path": path_lbl,
            "btns": btns,
            "profile": p,
        }

    # ------------------------------------------------------------------ tray
    def _start_tray(self):
        try:
            import pystray
            from PIL import Image
        except Exception:
            return
        try:
            image = Image.open(_png_path("manager"))
            menu = pystray.Menu(
                pystray.MenuItem("显示主界面", lambda icon, item: self.root.after(0, self._show_window), default=True),
                pystray.MenuItem("立即全量同步", lambda icon, item: self.root.after(0, self.on_sync_now)),
                pystray.MenuItem("启动国内分身", lambda icon, item: self.root.after(0, lambda: self.on_launch_clone("cn-clone"))),
                pystray.MenuItem("启动国际分身", lambda icon, item: self.root.after(0, lambda: self.on_launch_clone("ai-clone"))),
                pystray.Menu.SEPARATOR,
                pystray.MenuItem("退出管家", lambda icon, item: self.root.after(0, self._quit_app)),
            )
            self.tray_icon = pystray.Icon("wbms_manager", image, APP_DISPLAY_NAME, menu)
            threading.Thread(target=self.tray_icon.run, daemon=True).start()
        except Exception:
            self.tray_icon = None

    def _show_window(self):
        try:
            self.root.deiconify()
            self.root.lift()
            self.root.focus_force()
        except Exception:
            pass

    # ------------------------------------------------------------------ refresh
    def _initial_refresh(self):
        self.refresh_cards()
        self.refresh_session_catalog()
        self._log("INFO", f"{APP_DISPLAY_NAME} v{__version__} 已启动。数据目录：{app_home_dir()}")

    def refresh_cards(self, status: Optional[dict] = None):
        st = status or self.daemon.status
        rt = st.get("runtime") or {}
        # Fallback: use cached runtime or quick poll
        for key, card in self.cards.items():
            p: InstanceProfile = card["profile"]
            info = rt.get(key, {})
            running = bool(info.get("running"))
            # status pill
            if running:
                card["status"].configure(text=f"● 运行中 ({len(info.get('pids') or [])})", bg="#0f2a1b", fg="#4ade80")
            else:
                card["status"].configure(text="○ 未运行", bg="#262c3a", fg=MUTED)
            # account & auth
            uid = info.get("uid") or get_uid(p)
            nick = info.get("nickname") or get_nickname(p)
            orig = self.profiles.get(f"{p.brand}-main") if p.is_clone else None
            auth = inspect_auth_status(p, orig)
            if p.is_clone:
                kb_ok = auth.get("keyblob_matches_original")
                if kb_ok is True:
                    auth_txt, auth_color = "登录态：已与原版共享（keyblob 校验一致 ✓ 免重复登录）", "#4ade80"
                elif kb_ok is False:
                    auth_txt, auth_color = "登录态：keyblob 与原版不一致 ⚠ 请点「初始化/修复环境」", AMBER
                else:
                    auth_txt, auth_color = ("登录态：keyblob 已就绪" if auth["keyblob_exists"] else "登录态：尚未初始化（点「初始化/修复环境」）"), MUTED if not auth["keyblob_exists"] else "#93c5fd"
            else:
                auth_txt, auth_color = (
                    ("登录态：凭证文件就绪（与分身自动同步）" if auth["auth_info_exists"] else "登录态：未检测到凭证文件（请先登录一次原版）"),
                    "#93c5fd" if auth["auth_info_exists"] else AMBER,
                )
            if auth.get("logout_marker"):
                auth_txt = "⚠ 检测到登出标记 .logged-out（所有同品牌实例均已登出，请重新登录原版）"
                auth_color = AMBER
            if uid:
                card["acct"].configure(text=f"账号：{nick or '已登录'}   UID {uid[:8]}…" + ("（与原版同号）" if p.is_clone and uid else ""))
            else:
                card["acct"].configure(text="账号：未读取到（首次启动或未登录）")
            card["auth"].configure(text=auth_txt, fg=auth_color)
            # counts
            sess_cnt = "-"
            skill_cnt = "-"
            if os.path.isfile(p.db_path):
                try:
                    import sqlite3

                    con = sqlite3.connect(f"file:{p.db_path}?mode=ro", uri=True, timeout=2)
                    sess_cnt = str(con.execute("SELECT COUNT(*) FROM sessions WHERE deleted_at IS NULL").fetchone()[0])
                    con.close()
                except Exception:
                    pass
            if os.path.isdir(p.skills_dir):
                try:
                    skill_cnt = str(sum(1 for n in os.listdir(p.skills_dir) if not n.startswith(".") and os.path.isdir(os.path.join(p.skills_dir, n))))
                except Exception:
                    pass
            card["meta"].configure(text=f"会话：{sess_cnt}   自定义 Skills：{skill_cnt}")
            # close button state
            if "close" in card["btns"]:
                card["btns"]["close"].configure(state="normal" if running else "disabled")
        if st.get("last_sync_at"):
            rep = st.get("last_report") or {}
            s = rep.get("sessions") or {}
            sk = rep.get("skills") or {}
            self.status_right.configure(
                text=f"上次同步 {st['last_sync_at']}（{rep.get('reason','')}）｜会话写入 {s.get('sessions_written',0)} · 活跃延后 {s.get('deferred_active',0)} · Skills 更新 {sk.get('skills_updated',0)} · {rep.get('duration_ms',0)}ms"
            )

    def refresh_session_catalog(self):
        """Collect sessions across all 4 instances for the cross-account continue tab."""
        rows = []
        seen = {}
        for key, p in self.profiles.items():
            if not os.path.isfile(p.db_path):
                continue
            try:
                import sqlite3

                con = sqlite3.connect(f"file:{p.db_path}?mode=ro", uri=True, timeout=3)
                con.row_factory = sqlite3.Row
                for r in con.execute("SELECT id, title, custom_title, model, context_window, updated_at, cwd, status FROM sessions WHERE deleted_at IS NULL ORDER BY updated_at DESC LIMIT 100"):
                    d = dict(r)
                    d["profile"] = key
                    rows.append(d)
                con.close()
            except Exception:
                pass
        # group by session id, pick newest as representative, collect where present
        by_id = {}
        for r in rows:
            by_id.setdefault(r["id"], []).append(r)
        self.session_catalog = []
        for sid, lst in by_id.items():
            lst.sort(key=lambda x: int(x.get("updated_at") or 0), reverse=True)
            rep = dict(lst[0])
            rep["present_in"] = [self.profiles[x["profile"]].label for x in lst]
            self.session_catalog.append(rep)
        self.session_catalog.sort(key=lambda x: int(x.get("updated_at") or 0), reverse=True)
        tree = self.sess_tree
        tree.delete(*tree.get_children())
        for rep in self.session_catalog[:80]:
            title = (rep.get("custom_title") or rep.get("title") or "(未命名会话)")[:48]
            tstr = time.strftime("%m-%d %H:%M", time.localtime(int(rep.get("updated_at") or 0) / 1000)) if rep.get("updated_at") else "-"
            tree.insert("", "end", iid=rep["id"], values=(title, rep["present_in"][0] if rep.get("present_in") else "-", rep.get("model") or "-", "点选查看映射", tstr))
        self._log("INFO", f"会话列表已刷新：共 {len(self.session_catalog)} 个会话")

    def _on_session_select(self, _event=None):
        sel = self.sess_tree.selection()
        if not sel:
            return
        sid = sel[0]
        rep = next((x for x in self.session_catalog if x["id"] == sid), None)
        if not rep:
            return
        target_key = self._target_key_from_label(self.var_target.get())
        tp = self.profiles[target_key]
        cat = load_model_catalog(tp)
        mapped, cw, note = resolve_model_for_target(rep.get("model"), cat)
        self.sess_info.configure(text=f"→ 目标 {tp.label}：{note}（上下文窗口 {cw or '自动'}）｜当前存在于：{'、'.join(rep.get('present_in') or [])}")

    def _target_key_from_label(self, label: str) -> str:
        for k, p in self.profiles.items():
            if p.label == label:
                return k
        return "ai-main"

    # ------------------------------------------------------------------ options
    def on_options_changed(self):
        try:
            iv = int(self.var_interval.get())
        except Exception:
            iv = 20
        iv = max(10, min(300, iv))
        self.config.update(
            {
                "cross_brand": bool(self.var_cross.get()),
                "sync_skills": bool(self.var_skills.get()),
                "sync_user_config": bool(self.var_cfg.get()),
                "auto_daemon": bool(self.var_daemon.get()),
                "repair_missing_cwd": bool(self.var_cwd.get()),
                "auto_start_windows": bool(self.var_autostart.get()),
                "sync_interval_sec": iv,
            }
        )
        save_user_config(self.config)
        self.daemon.config = self.config
        self.engine.config = self.config
        self._apply_autostart()
        self._log("INFO", "同步选项已保存")

    def _apply_autostart(self):
        try:
            import winreg

            key_path = r"Software\Microsoft\Windows\CurrentVersion\Run"
            with winreg.OpenKey(winreg.HKEY_CURRENT_USER, key_path, 0, winreg.KEY_SET_VALUE) as k:
                if self.config.get("auto_start_windows"):
                    if getattr(sys, "frozen", False):
                        cmd = f'"{sys.executable}" --tray-only'
                        winreg.SetValueEx(k, "WorkBuddyMultiSync", 0, winreg.REG_SZ, cmd)
                else:
                    try:
                        winreg.DeleteValue(k, "WorkBuddyMultiSync")
                    except FileNotFoundError:
                        pass
        except Exception:
            pass

    # ------------------------------------------------------------------ actions
    def on_sync_now(self):
        def job():
            rep = self.daemon.sync_now("手动全量同步", force_full=True)
            self.log_q.put(("OK" if not rep.get("errors") else "ERROR", f"全量同步完成：写入 {rep.get('sessions', {}).get('sessions_written', 0)} 项次，延后活跃 {rep.get('sessions', {}).get('deferred_active', 0)}，Skills 更新 {rep.get('skills', {}).get('skills_updated', 0)}"))
            self.ui_q.put(("refresh_cards", None))
            self.ui_q.put(("refresh_sessions", None))

        self._run_bg(job, "开始手动全量同步…")

    def on_refresh_windows(self):
        def job():
            rt = self.daemon.get_runtime(force_poll=True)
            any_ok = False
            for key, p in self.profiles.items():
                if not p.is_clone:
                    continue
                if rt.get(key, {}).get("running"):
                    port = CLONE_DEBUG_PORTS.get(key)
                    ok, msg = reload_profile_window(port) if port else (False, "未配置调试端口")
                    self.log_q.put(("OK" if ok else "WARN", f"{p.label}: {msg}"))
                    any_ok = any_ok or ok
            if not any_ok:
                self.log_q.put(("WARN", "没有可刷新的运行中分身（原版无调试端口，可重启原版或等待其自行刷新列表）"))

        self._run_bg(job)

    def on_open_backups(self):
        try:
            os.startfile(str(self.engine.backups_root))
        except Exception as e:
            self._log("WARN", f"无法打开备份目录: {e}")

    def on_prepare_clone(self, key: str):
        def job():
            rt = self.daemon.get_runtime(force_poll=True)
            res = self.engine.ensure_clone_ready(key, runtime=rt)
            self.log_q.put(("OK", f"{self.profiles[key].label} 环境初始化/修复完成"))
            self.ui_q.put(("refresh_cards", None))

        self._run_bg(job, f"正在初始化/修复 {self.profiles[key].label} 环境（复制 keyblob/配置/技能并同步会话）…")

    def on_launch_clone(self, key: str):
        def job():
            p = self.profiles[key]
            rt = self.daemon.get_runtime(force_poll=True)
            if rt.get(key, {}).get("running"):
                self.log_q.put(("INFO", f"{p.label} 已在运行（PID {rt[key]['pids']}）"))
                if p.is_clone:
                    port = CLONE_DEBUG_PORTS.get(key)
                    if port:
                        ok, msg = reload_profile_window(port)
                        self.log_q.put(("OK" if ok else "WARN", f"{p.label}: {msg}"))
                self.ui_q.put(("refresh_cards", None))
                return
            res = launch_with_sync(self.engine, key, log=lambda lv, m: self.log_q.put((lv, m)), config=self.config)
            self.ui_q.put(("refresh_cards", None))
            if res.get("already_running"):
                self.log_q.put(("INFO", f"{p.label} 已在运行"))

        self._run_bg(job, f"准备 {self.profiles[key].label}：同步数据并启动…")

    def on_close_clone(self, key: str):
        def job():
            ok = close_profile(self.engine, key, log=lambda lv, m: self.log_q.put((lv, m)))
            if ok:
                self.daemon.sync_now(f"{self.profiles[key].label}退出后回写同步", force_full=False)
            self.ui_q.put(("refresh_cards", None))

        self._run_bg(job)

    def on_audit(self):
        def job():
            self.log_q.put(("INFO", "开始对 4 个实例进行会话体检（只读快照，不影响运行中的客户端）…"))
            results = {}
            total_issues = 0
            for key, p in self.profiles.items():
                try:
                    aud = audit_profile(self.engine, p, log=lambda lv, m: self.log_q.put((lv, m)))
                except Exception as e:
                    aud = {"profile": key, "label": p.label, "issues": [], "summary": {}, "sessions_total": 0, "db_ok": False, "db_msg": str(e)}
                results[key] = aud
                total_issues += len(aud.get("issues") or [])
            self.last_audit = results
            self.ui_q.put(("audit_done", results))
            self.log_q.put(("OK" if total_issues == 0 else "WARN", f"体检完成：共发现 {total_issues} 个异常会话" if total_issues else "体检完成：4 个实例全部健康，未发现损坏会话 ✓"))

        self._run_bg(job)

    def on_repair(self):
        if not self.last_audit:
            self.log_q.put(("INFO", "请先点击「开始体检」"))
            return

        def job():
            fixed = 0
            for key, p in self.profiles.items():
                aud = self.last_audit.get(key)
                if not aud or not aud.get("issues"):
                    continue
                others = [q for k, q in self.profiles.items() if k != key]
                res = repair_profile(self.engine, p, audit=aud, other_profiles=others, log=lambda lv, m: self.log_q.put((lv, m)))
                fixed += res.get("repaired", 0)
            self.log_q.put(("OK", f"修复完成：共修复 {fixed} 个会话（修复前均已备份到 backups/repairs/）"))
            # re-audit
            results = {}
            for key, p in self.profiles.items():
                try:
                    results[key] = audit_profile(self.engine, p, log=lambda lv, m: self.log_q.put((lv, m)))
                except Exception as e:
                    results[key] = {"profile": key, "label": p.label, "issues": [], "summary": {}, "sessions_total": 0, "db_ok": False, "db_msg": str(e)}
            self.last_audit = results
            self.ui_q.put(("audit_done", results))
            self.ui_q.put(("refresh_cards", None))

        self._run_bg(job, "开始修复检测出的问题（自动备份 → 修复 → 复检）…")

    def on_continue_task(self):
        sel = self.sess_tree.selection()
        if not sel:
            self.log_q.put(("WARN", "请先在列表中选择一个要接手续聊的会话"))
            return
        sid = sel[0]
        target_key = self._target_key_from_label(self.var_target.get())
        tp = self.profiles[target_key]
        rep = next((x for x in self.session_catalog if x["id"] == sid), None)
        title = (rep.get("custom_title") or rep.get("title") or sid[:8]) if rep else sid[:8]

        def job():
            self.log_q.put(("INFO", f"正在把会话「{title[:24]}」同步到 {tp.label} 并做跨账号模型适配…"))
            res = self.daemon.sync_now(f"跨账号接手：{title[:16]} → {tp.label}", force_full=True)
            maps = res.get("model_mappings") or {}
            note_txt = "；".join(f"{k}（{v.get('note','')}）" for k, v in maps.items()) or "模型在目标账号可用或无需变更"
            rt = self.daemon.get_runtime(force_poll=True)
            running = rt.get(target_key, {}).get("running")
            launched = False
            if not running:
                launch_with_sync(self.engine, target_key, log=lambda lv, m: self.log_q.put((lv, m)), config=self.config)
                launched = True
                self.log_q.put(("OK", f"已启动 {tp.label}，会话已包含在其列表中"))
            elif tp.is_clone:
                port = CLONE_DEBUG_PORTS.get(target_key)
                ok, msg = reload_profile_window(port) if port else (False, "")
                self.log_q.put(("OK" if ok else "INFO", f"{tp.label}: {msg}"))
            self.ui_q.put(("continue_done", {"title": title, "target": tp.label, "model_note": note_txt, "launched": launched, "running": running}))
            self.ui_q.put(("refresh_cards", None))

        self._run_bg(job)

    # ------------------------------------------------------------------ pump
    def _pump(self):
        # drain logs
        try:
            while True:
                lv, msg = self.log_q.get_nowait()
                self._append_log(lv, msg)
        except queue.Empty:
            pass
        # drain ui events
        try:
            while True:
                ev, payload = self.ui_q.get_nowait()
                if ev == "status":
                    self.refresh_cards(payload)
                elif ev == "refresh_cards":
                    self.refresh_cards()
                elif ev == "refresh_sessions":
                    self.refresh_session_catalog()
                elif ev == "audit_done":
                    self._render_audit(payload)
                elif ev == "continue_done":
                    self._show_continue_done(payload)
        except queue.Empty:
            pass
        if not self._closing:
            self.root.after(150, self._pump)

    def _append_log(self, lv: str, msg: str):
        ts = time.strftime("%H:%M:%S")
        self.log_text.configure(state="normal")
        self.log_text.insert("end", f"[{ts}] ", "TS")
        self.log_text.insert("end", f"[{lv}] ", lv if lv in ("INFO", "OK", "WARN", "ERROR") else "INFO")
        self.log_text.insert("end", f"{msg}\n")
        # limit lines
        if int(self.log_text.index("end-1c").split(".")[0]) > 1200:
            self.log_text.delete("1.0", "200.0")
        self.log_text.see("end")
        self.log_text.configure(state="disabled")

    def _render_audit(self, results: dict):
        tree = self.audit_tree
        tree.delete(*tree.get_children())
        total = 0
        code_names = {
            "cwd_missing": "工作目录缺失(4011静默打不开)",
            "transcript_missing": "正文文件缺失",
            "transcript_invalid": "正文损坏/结构非法",
            "stale_copies": "多目录副本不一致",
            "uid_mismatch": "user_id不匹配(列表不可见)",
            "space_orphan": "所属空间不存在",
        }
        for key, aud in results.items():
            for iss in aud.get("issues") or []:
                total += 1
                codes = "、".join(code_names.get(c, c) for c in iss["codes"])
                detail = str(iss.get("detail") or "")
                if "reason" in iss.get("detail", {}):
                    detail = iss["detail"]["reason"]
                tree.insert("", "end", values=(aud.get("label", key), str(iss.get("title"))[:28], codes, detail[:120]))
        if total == 0:
            self.audit_summary.configure(text="✓ 4 个实例全部健康：数据库完整、正文可读、工具配对与父链完整、cwd 有效、归属一致", fg="#4ade80")
        else:
            self.audit_summary.configure(text=f"发现 {total} 个异常会话（可点击「一键修复检测出的问题」，修复前自动备份）", fg=AMBER)

    def _show_continue_done(self, info: dict):
        tk = self.tk
        from tkinter import messagebox

        msg = (
            f"会话「{info['title'][:30]}」已同步到【{info['target']}】。\n\n"
            f"模型适配：{info['model_note']}\n\n"
            "已保留的无损上下文：\n"
            "  ✓ 完整历史消息与推理过程（单链 parentId，walkBranch 100% 可达）\n"
            "  ✓ 全部工具调用与结果（callId 配对完整）\n"
            "  ✓ 计划文件（plans）与 Todo 任务进度（tasks）\n"
            "  ✓ 工作目录文件产物（同一台电脑共享同一 cwd，AI 直接原地继续）\n\n"
            + ("目标实例已启动，请在列表打开该会话继续发送即可。" if info.get("launched") else "目标实例正在运行：已尝试刷新其界面，请在列表打开该会话继续发送即可。")
            + "\n\n提示：同一会话同一时间只在一个实例里发消息；若遇 4013「该会话正被其他实例占用」，请先关闭原实例中该会话页再发送。"
        )
        messagebox.showinfo("跨账号接手续聊已就绪", msg, parent=self.root)

    # ------------------------------------------------------------------ close
    def _on_close(self):
        if self.config.get("auto_daemon", True) and self.tray_icon is not None and not self._closing:
            self.root.withdraw()
            if not self._tray_tip_shown:
                self._tray_tip_shown = True
                try:
                    self.tray_icon.notify("已最小化到托盘，四端同步守护继续在后台运行。右键托盘图标可退出。", APP_DISPLAY_NAME)
                except Exception:
                    pass
            return
        self._quit_app()

    def _quit_app(self):
        if self._closing:
            return
        self._closing = True
        try:
            self.daemon.stop()
        except Exception:
            pass
        try:
            self.daemon.sync_now("退出前最终同步", force_full=False)
        except Exception:
            pass
        try:
            if self.tray_icon:
                self.tray_icon.stop()
        except Exception:
            pass
        try:
            self.root.quit()
            self.root.destroy()
        except Exception:
            pass

    def run(self):
        self.root.mainloop()


# ======================================================================
# Tray-only guard mode used by --launch cn|ai desktop shortcuts
# ======================================================================
def run_tray_guard(engine: SyncEngine, config: dict, clone_key: Optional[str] = None) -> None:
    """Headless tray daemon that keeps 4-way sync alive after launching a clone."""
    logs: list[str] = []

    def log_cb(lv, msg):
        ts = time.strftime("%H:%M:%S")
        line = f"[{ts}] [{lv}] {msg}"
        logs.append(line)
        del logs[:-200]

    engine.log_cb = log_cb
    daemon = SyncDaemon(engine, config, on_log=log_cb)
    daemon.start()

    try:
        import pystray
        from PIL import Image
    except Exception:
        # No tray support: keep process alive in background thread loop
        try:
            while True:
                time.sleep(1)
        except KeyboardInterrupt:
            pass
        return

    icon_name = f"clone_{engine.profiles[clone_key].brand}" if clone_key else "manager"
    image = Image.open(_png_path(icon_name))
    title = f"{APP_DISPLAY_NAME}"
    if clone_key:
        title = f"{engine.profiles[clone_key].label} · 四端同步守护中"

    def do_sync(icon=None, item=None):
        threading.Thread(target=lambda: daemon.sync_now("托盘手动同步", force_full=True), daemon=True).start()

    def open_manager(icon=None, item=None):
        _spawn_manager_gui()

    def open_clone(icon=None, item=None):
        if clone_key:
            p = engine.profiles[clone_key]
            rt = daemon.get_runtime(force_poll=True)
            if not rt.get(clone_key, {}).get("running"):
                threading.Thread(target=lambda: launch_with_sync(engine, clone_key, log=log_cb, config=config), daemon=True).start()

    def do_quit(icon=None, item=None):
        try:
            daemon.stop()
            daemon.sync_now("守护退出前最终同步", force_full=False)
        finally:
            icon.stop()

    items = [
        pystray.MenuItem("打开分身管理器", open_manager, default=True),
        pystray.MenuItem("立即全量同步", do_sync),
    ]
    if clone_key:
        items.append(pystray.MenuItem(f"打开{engine.profiles[clone_key].label}", open_clone))
    items += [pystray.Menu.SEPARATOR, pystray.MenuItem("退出同步守护", do_quit)]
    icon = pystray.Icon("wbms_guard", image, title, pystray.Menu(*items))
    try:
        icon.run()
    finally:
        daemon.stop()
