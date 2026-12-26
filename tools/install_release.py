"""Install built exe + assets to %LOCALAPPDATA%/Programs/WorkBuddyMultiSync and create shortcuts."""
import os
import shutil
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "tools"))
from make_shortcuts import create_shortcut  # noqa: E402

EXE_NAME = "WorkBuddy分身管家"
INSTALL_DIR = Path(os.environ.get("LOCALAPPDATA") or (Path.home() / "AppData" / "Local")) / "Programs" / "WorkBuddyMultiSync"
DESKTOP = Path(os.environ.get("USERPROFILE") or str(Path.home())) / "Desktop"
START_MENU = Path(os.environ.get("APPDATA") or (Path.home() / "AppData" / "Roaming")) / "Microsoft" / "Windows" / "Start Menu" / "Programs" / "WorkBuddy分身"


def readme_text() -> str:
    return """WorkBuddy 分身同步管家 v1.0.0 使用说明
==========================================

一、桌面图标
  • WorkBuddy 分身管家      —— 打开管理界面（四端状态、同步、体检修复、跨账号接手续聊）
  • WorkBuddy 国内分身      —— 先自动同步，再启动国内版分身（蓝色角标），并常驻托盘守护同步
  • WorkBuddy 国际分身      —— 先自动同步，再启动国际版分身（紫色角标），并常驻托盘守护同步
  原版桌面图标保持不变，继续正常使用即可。

二、四个实例的数据目录
  国内原版：C:\\Users\\<你>\\.workbuddy        （不动原版，只读写会话/配置同步）
  国内分身：C:\\Users\\<你>\\.workbuddy-2      （独立数据目录，与原版并行运行，不冲突）
  国际原版：C:\\Users\\<你>\\.workbuddy-ai
  国际分身：C:\\Users\\<你>\\.workbuddy-ai-2

三、登录态与账号（免重复登录）
  • 分身启动前会自动从同品牌原版复制 keyblob（登录凭证解密钥匙）、device-id、login-device-nonce、
    用户配置、SOUL.md/USER.md 身份文件、全局记忆、local_storage 配置项。
  • 登录凭证文件由同品牌原版与分身共享（国内：workbuddy-desktop.info；国际：workbuddy-desktop-ai.info），
    客户端自带文件监视器会在 token 刷新时自动同步——只需在原版登录一次，分身永久保持同一账号。
  • 重要：不要在任何一端点“退出登录”！退出登录会写 .logged-out 标记并吊销 token，导致同品牌所有实例一起登出。
    如确实需要重新登录，请只在原版登录，分身会自动跟随。

四、四端会话互通与无损续聊
  • 默认开启 4 个实例共享会话记录（可在管理器“四端互通”复选框关闭为仅同品牌同步）。
  • 同步内容：会话数据库行（自动映射 user_id 为目标当前账号、transport=local、清理云端绑定）、
    正文 .jsonl（按轮次合并、按 id 去重、重建单链 parentId、校验工具调用配对，校验不过绝不写入）、
    子代理/工具结果目录、plans、tasks（Todo 进度）、artifact-index、changes-index/detail、blobs、file-history。
  • 跨账号模型适配：目标账号有同 ID 模型则原样保留（如 hy4flash-free、kimi-k3.2-flash 两端通用）；
    没有则自动映射同族模型或目标默认模型，并修正 context_window，避免“无该模型权限(11136)”或窗口不匹配。
  • 同一台电脑 4 个实例共用同一份工作目录（cwd），任务产物文件原地共享，换账号续聊时 AI 直接接着做。
  • 续聊小贴士：同一会话同一时间只在一个实例里发消息；如遇 4013“该会话正被其他 WorkBuddy 实例占用”，
    请先关闭原实例里该会话页面或退出原实例再发送。

五、安全与备份
  • 所有写入采用 SQLite 事务 / 临时文件原子替换；正在生成或刚写入 4 秒内的会话自动跳过延后同步。
  • 写库前用 SQLite backup API 生成一致性整库快照；覆盖正文/技能前均自动备份。
  • 备份位置：%LOCALAPPDATA%\\WorkBuddyMultiSync\\backups\\
      db\\        每次写库前的整库快照（保留最近 20 次）
      jsonl\\     被替换前的正文文件
      skills\\    修改前的技能目录（保留最近 15 次）
      repairs\\   体检修复前的备份
  • 恢复方法：先关闭对应 WorkBuddy 实例，再把备份文件复制回对应目录。
  • 日志位置：%LOCALAPPDATA%\\WorkBuddyMultiSync\\logs\\sync.log

六、体检与修复
  管理器「对话体检与修复」可检查并修复：工作目录缺失（4011 静默打不开）、正文缺失/损坏、重复 id、
  工具调用不配对、parentId 断链、user_id 不匹配、多目录副本不一致、空间不存在等问题。
  对以前其他同步工具造成的损坏会话，可尝试“打捞修复”（坏行会完整保留在备份里）。

七、注意
  • 首次启动分身时如果分身尚未登录（极少数情况），请直接在分身窗口用原账号登录一次，或在原版重新登录。
  • 同步不包含定时任务（automations）定义，避免 4 个实例重复执行同一计划任务；任务产生的历史会话会正常同步。
"""


def main():
    exe_src = ROOT / "dist" / f"{EXE_NAME}.exe"
    if not exe_src.is_file():
        print("ERROR: exe not built yet:", exe_src)
        return 1
    INSTALL_DIR.mkdir(parents=True, exist_ok=True)
    exe_dst = INSTALL_DIR / f"{EXE_NAME}.exe"
    shutil.copy2(exe_src, exe_dst)
    assets_dst = INSTALL_DIR / "assets"
    assets_dst.mkdir(exist_ok=True)
    for f in (ROOT / "assets").iterdir():
        if f.is_file():
            shutil.copy2(f, assets_dst / f.name)
    (INSTALL_DIR / "使用说明.txt").write_text(readme_text(), encoding="utf-8-sig")

    icon_manager = str(INSTALL_DIR / "assets" / "manager.ico")
    icon_cn = str(INSTALL_DIR / "assets" / "clone_cn.ico")
    icon_ai = str(INSTALL_DIR / "assets" / "clone_ai.ico")
    workdir = str(INSTALL_DIR)

    shortcuts = [
        (DESKTOP / "WorkBuddy 分身管家.lnk", str(exe_dst), "", icon_manager, workdir, "WorkBuddy 分身同步管家 - 四端互通/体检修复/跨账号接手续聊"),
        (DESKTOP / "WorkBuddy 国内分身.lnk", str(exe_dst), "--launch cn", icon_cn, workdir, "启动国内版 WorkBuddy 分身（先自动同步，常驻托盘守护）"),
        (DESKTOP / "WorkBuddy 国际分身.lnk", str(exe_dst), "--launch ai", icon_ai, workdir, "启动国际版 WorkBuddy 分身（先自动同步，常驻托盘守护）"),
    ]
    for name, target, args, icon, wd, desc in shortcuts:
        ok = create_shortcut(str(name), target, args=args, icon=icon, workdir=wd, desc=desc)
        print(f"[{'OK' if ok else 'FAIL'}] {name}")
        # Start Menu copies
        sm = START_MENU / Path(name).name
        ok2 = create_shortcut(str(sm), target, args=args, icon=icon, workdir=wd, desc=desc)
        print(f"[{'OK' if ok2 else 'FAIL'}] {sm}")
    print("Installed to:", INSTALL_DIR)
    print("Exe:", exe_dst, exe_dst.stat().st_size, "bytes")
    return 0


if __name__ == "__main__":
    sys.exit(main())
