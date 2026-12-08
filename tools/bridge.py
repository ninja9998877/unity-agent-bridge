#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
bridge.py —— 从命令行驱动 Unity 编辑器里的 AgentBridge。

AgentBridge 在 Unity 侧监听一个指令文件、回写一个结果文件（详见 docs/architecture.md）。
这个脚本把那套文件协议包装成好用的命令行，并额外提供：

  * 每一步都记进 session 日志
  * 把一条**跑通过**的链路存成 recipe，以后可整条或分段复用

只依赖 Python 标准库，无第三方包。

用法示例：
    python bridge.py actions
    python bridge.py send ping
    python bridge.py send probe --arg type=GameStateManager --arg member=curState --arg via=Instance
    python bridge.py recipe run recipes/enter-battle.json --var ACCOUNT=test01
    python bridge.py recipe save my-flow
    python bridge.py log --tail 80
"""

import argparse
from contextlib import nullcontext
import json
import os
import re
import subprocess
import sys
import time

HERE = os.path.dirname(os.path.abspath(__file__))
DEFAULT_RECIPE_DIR = os.path.join(HERE, "recipes")

# Windows 控制台默认不是 UTF-8，中文输出会乱码
for _stream in (sys.stdout, sys.stderr):
    try:
        _stream.reconfigure(encoding="utf-8")
    except (AttributeError, ValueError):
        pass

# 缺省约定：可用 --project / 环境变量覆盖
ENV_PROJECT = "AGENTBRIDGE_PROJECT"
ENV_PREFIX = "AGENTBRIDGE_PREFIX"


def _run_ps(script, *args):
    """运行 PowerShell 脚本（仅 Windows）。"""
    if not sys.platform.startswith("win"):
        return None
    cmd = ["powershell", "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", script] + list(args)
    try:
        # ⚠️ 必须显式指定 utf-8：Windows 默认用 GBK 解码子进程输出，
        # 脚本里一旦有中文（按钮文本等）就会 UnicodeDecodeError。
        r = subprocess.run(cmd, capture_output=True, text=True,
                           encoding="utf-8", errors="replace", timeout=40)
        return (r.stdout or "").strip() or (r.stderr or "").strip()
    except Exception:
        return None


def dismiss_unity_modal():
    """
    关掉卡住 Unity 的原生模态对话框（如「Save Changes?」）。
    ⚠️ Unity 的模态框会让编辑器**整个卡住**，桥完全无响应 —— 表现为指令超时，
    从外部看像"Unity 没反应"，极易误判成网络/编译问题。
    脚本只点「不保存/否/取消」这类非提交按钮，绝不点「保存」。
    """
    script = os.path.join(HERE, "dismiss_unity_modal.ps1")
    if not os.path.isfile(script):
        return None
    return _run_ps(script, "-Json")


# ─────────────────────────────────────────────────────────────────────
# 基础工具
# ─────────────────────────────────────────────────────────────────────

def die(msg, code=1, error_code=None):
    """失败退出。给了 error_code 就打码——调用方和 Agent 都能按码分流。"""
    if error_code:
        print("[bridge] " + str(BridgeError(error_code, msg)), file=sys.stderr)
    else:
        print("[bridge] 错误: %s" % msg, file=sys.stderr)
    sys.exit(code)


def info(msg):
    print("[bridge] %s" % msg, file=sys.stderr)


def editor_log_path():
    """Unity 编辑器日志的默认位置（按平台）"""
    if sys.platform.startswith("win"):
        base = os.environ.get("LOCALAPPDATA") or os.path.expanduser("~\\AppData\\Local")
        return os.path.join(base, "Unity", "Editor", "Editor.log")
    if sys.platform == "darwin":
        return os.path.expanduser("~/Library/Logs/Unity/Editor.log")
    return os.path.expanduser("~/.config/unity3d/Editor.log")


# 轮询退避参数。
#
# 为什么不是固定值：Unity 侧收到指令后写结果通常只要几十毫秒，
# 固定 0.2s 意味着**每次调用都白等** 0.1~0.2s。探查时连发十条就是一秒多的纯浪费。
# 先密后疏：10ms 起，翻倍到 100ms 封顶 —— 快的那几轮几乎零成本，
# 慢的时候也不会把 CPU 打满（探查链路动辄要等几秒）。
POLL_MIN = 0.01
POLL_MAX = 0.10

# wait_for 轮询的是**游戏状态**（可能导致下一帧才变），比桥本身慢，
# 所以起点高一些，封顶也高一些，避免把 Unity 打得太频繁。
POLL_WAIT_MIN = 0.10
POLL_WAIT_MAX = 0.50

# 编译日志落盘的等待上限。以前是固定 sleep 2.0s。
LOG_FLUSH_MAX = 3.0


def poll_sleep(delay, lo=POLL_MIN, hi=POLL_MAX):
    """睡 delay 秒，返回下一次该睡多久（翻倍，封顶 hi）。"""
    time.sleep(delay)
    return min(delay * 2, hi)


def next_poll_delay(delay, lo=POLL_MIN, hi=POLL_MAX):
    """只算下一次的间隔（不睡）—— 便于单测。"""
    return min(delay * 2, hi)


def wait_for_log_signal(log, mark, budget=LOG_FLUSH_MAX):
    """等日志在 mark 之后出现编译相关的新内容，最多等 budget 秒。

    返回新日志文本（可能为空）。编译成功时调用方根本不需要它，
    所以这个函数只在「需要看日志」的路径上跑，成功路径 0 等待。
    """
    deadline = time.time() + budget
    text = ""
    while True:
        text = _new_log_text(log, mark)
        if text and ("script compilation" in text or "error CS" in text):
            return text
        if time.time() >= deadline:
            return text
        time.sleep(POLL_MIN)


def write_atomic(path, text):
    """先写临时文件再替换，避免 Unity 读到写了一半的指令"""
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        f.write(text)
    os.replace(tmp, path)


# 全局开关：--json 时 stdout 只吐一个 JSON 对象，方便程序解析。
# 用模块级变量而不是到处传参 —— 输出点太多，逐个透传反而更容易漏。
JSON_OUT = False


def emit_json(payload):
    """--json 模式下的唯一输出口。"""
    sys.stdout.write(json.dumps(payload, ensure_ascii=False, indent=2) + "\n")


def out(payload, text_fn):
    """二选一：--json 输出结构体，否则调 text_fn 打印给人看。

    text_fn 只在非 json 模式下执行，所以里面的 print 不用关心 json 模式。
    """
    if JSON_OUT:
        emit_json(payload)
    else:
        text_fn()
    return 0


def parse_arg_pairs(pairs):
    """--arg k=v → {"k": "v"}，自动把数字/bool 还原成 JSON 类型"""
    out = {}
    for item in pairs or []:
        if "=" not in item:
            die("--arg 需要 k=v 形式，收到: %s" % item, error_code="ZB-CLI-003")
        k, v = item.split("=", 1)
        out[k.strip()] = coerce(v)
    return out


def coerce(v):
    if v.lower() in ("true", "false"):
        return v.lower() == "true"
    if re.fullmatch(r"-?\d+", v):
        return int(v)
    if re.fullmatch(r"-?\d+\.\d+", v):
        return float(v)
    return v


def dig(obj, path):
    """按 "state.foo.bar" 取值，取不到返回 None"""
    cur = obj
    for part in path.split("."):
        if cur is None:
            return None
        if isinstance(cur, dict):
            cur = cur.get(part)
        elif isinstance(cur, list) and part.isdigit():
            idx = int(part)
            cur = cur[idx] if idx < len(cur) else None
        else:
            return None
    return cur


# ─────────────────────────────────────────────────────────────────────
# 桥接客户端
# ─────────────────────────────────────────────────────────────────────

# ---------------------------------------------------------------------
# 错误码
#
# 为什么需要：以前失败只回一段自由文本（"找不到类型: XXX" / "超时"），
# 人和 Agent 都只能读全文来判断该重试、该修代码，还是该去开 Unity。
# 加码之后可以程序化分流：ZB-CLI-* 改命令；ZB-BRIDGE-* 修环境；
# ZB-ACT-* 才是真正的业务/代码问题。
#
# 分段：
#   ZB-CLI-0xx     命令行层：参数/环境不对，请求根本没发出去
#   ZB-BRIDGE-0xx  桥链路层：发出去了但没通（超时、编译拦截、模态框）
#   ZB-ACT-0xx     action 层：Unity 收到了并执行了，但执行失败
#
# 注意：ACT 段的码是从 C# 侧的自由文本「归类」出来的（见 classify_error），
#       不是 Unity 直接返回的。所以只保证类别对，具体文案仍以 message 为准。
# ---------------------------------------------------------------------

ERROR_CODES = {
    # ---- 命令行 ----
    "ZB-CLI-001": ("没指定工程目录", "加 --project <Unity 工程根目录>，或设环境变量 AGENTBRIDGE_PROJECT"),
    "ZB-CLI-002": ("工程目录下没有 Temp/", "--project 必须指向 Unity 工程根目录（含 Assets/ 和 ProjectSettings/ 的那一层）"),
    "ZB-CLI-003": ("参数格式不对", "参数必须是 k=v 形式"),
    "ZB-CLI-004": ("找不到 recipe", "用 `recipe list` 看已有 recipe；路径要写对"),
    "ZB-CLI-005": ("recipe 步骤编号越界", "检查 --from / --only 的值是否超过步骤总数"),
    "ZB-CLI-006": ("找不到日志文件", "用 --path 指定 Editor.log 的实际位置"),
    "ZB-CLI-007": ("子命令失败", "见 message；unblock 只支持 Windows"),
    "ZB-CLI-008": ("Android 命令参数无效", "检查应用 ID、通道名及 --payload 指定的 JSON 对象"),

    # ---- 桥链路 ----
    "ZB-BRIDGE-001": ("Unity 没响应（超时）", "1) 看屏幕有没有原生弹窗（bridge.py unblock） 2) send frame 量循环 3) send compile_status 看编译 4) 编辑器是否失焦"),
    "ZB-BRIDGE-002": ("编译失败，拒绝驱动", "先修编译错误再驱动 —— 否则 Unity 仍在用上一次成功的程序集，拿到的是旧代码的结果"),
    "ZB-BRIDGE-003": ("Unity 处于播放模式", "新程序集不会换到正在运行的代码上：先 `send stop`，再驱动"),
    "ZB-BRIDGE-004": ("桥不支持该能力", "Unity 侧 AgentBridge.cs / TestActions.cs 版本偏旧，需要更新后重新编译"),
    "ZB-BRIDGE-005": ("检测到 Unity 模态对话框", "已自动尝试关闭；没关掉就手动点掉，再重发"),
    "ZB-BRIDGE-006": ("Android 运行时通道失败", "检查设备授权、开发包应用 ID、通道名和客户端运行状态"),

    # ---- action 执行 ----
    "ZB-ACT-001": ("找不到类型", "类名写错，或该类型所在的程序集没被加载；用 list_actions / probe 核对"),
    "ZB-ACT-002": ("找不到成员", "字段/属性/方法名写错，或访问级别不是 public/protected"),
    "ZB-ACT-003": ("实例为空", "前置状态没到（如还没登录、还没进战斗、面板没打开）。先跑对应的准备步骤"),
    "ZB-ACT-004": ("前置界面没打开", "先用 open_panel 打开目标面板，再用这个 action"),
    "ZB-ACT-005": ("不在播放模式", "先 `send play` 进入播放模式"),
    "ZB-ACT-006": ("找不到资源/配置", "检查 ID 是否正确、配置表是否已加载"),
    "ZB-ACT-007": ("状态不允许该操作", "先看当前状态读取类 action（如 *_state）再决定下一步"),
    "ZB-ACT-999": ("未归类的执行失败", "看 message 原文"),
}


def code_help(code):
    """返回 (标题, 处理建议)；未知码返回 (None, None)"""
    return ERROR_CODES.get(code, (None, None))


# 归类规则：按顺序匹配，第一个命中即用。
# ⚠️ 顺序很重要：**专用规则必须排在通用规则前面**。
#    比如 TestActions 里大量用 Err("找不到 " + 名字)，既有「找不到类型」也有
#    「找不到 towerId」；通用规则若排在前面，会把后者也吃成 ACT-001。
# 文案取自 TestActions.cs 里的 Err(...)，实际日志出现新说法时往这里补。
_ACT_RULES = [
    ("ZB-ACT-006", ("找不到 towerId", "找不到塔位", "配置不存在", "找不到配置")),
    ("ZB-ACT-002", ("找不到 CreateHero", "找不到成员", "没有这个成员", "找不到方法")),
    ("ZB-ACT-004", ("面板没打开", "面板未打开", "还没有打开", "界面未打开")),
    ("ZB-ACT-005", ("未进入播放模式", "不在播放模式", "not in play mode")),
    ("ZB-ACT-003", ("为 null", "为空", "实例不存在", "instance 为 null", "不存在（")),
    ("ZB-ACT-001", ("找不到类型", "类型未找到", "找不到 LoginState 枚举", "找不到 ")),
    ("ZB-ACT-007", ("状态不允许", "条件不满足", "拒绝", "还没到")),
]


def classify_error(message):
    """把 C# 侧的自由文本归类成错误码。

    认不出来就返回 None —— 宁可留空，也不要瞎猜一个码，
    那样会让「按码分流」的调用方走错分支。
    """
    if not message:
        return None
    text = str(message)
    m = re.search(r"\bZB-(CLI|BRIDGE|ACT)-\d{3}\b", text)
    if m:
        return m.group(0)
    low = text.lower()
    for code, needles in _ACT_RULES:
        for n in needles:
            if n.lower() in low:
                return code
    return None


class BridgeError(Exception):
    """带错误码的失败。调用方可以按 code 分流，不用解析文本。"""

    def __init__(self, code, message, detail=None):
        self.code = code
        self.message = message
        self.detail = detail
        super(BridgeError, self).__init__(message)

    def to_dict(self):
        title, hint = code_help(self.code)
        out = {"code": self.code, "message": self.message}
        if title:
            out["title"] = title
        if hint:
            out["hint"] = hint
        if self.detail:
            out["detail"] = self.detail
        return out

    def __str__(self):
        title, hint = code_help(self.code)
        s = "[%s] %s" % (self.code, title or "失败")
        # message 和 title 经常高度重合（如两者都是「没指定工程目录」），
        # 重复打印一遍只会让输出更难读，所以重合时省掉 message。
        msg = str(self.message) if self.message else ""
        if msg and msg != (title or ""):
            s += "：" + msg
        if hint:
            s += "\n  -> " + hint
        return s


def annotate(result):
    """给 action 结果补错误码（成功则原样返回）。

    成功判定要看 state.ok：桥本身跑通了但 action 内部失败时，
    外层 ok=true、state.ok=false —— 只看外层会把失败当成成功。
    """
    if not isinstance(result, dict):
        return result
    if result.get("ok"):
        state = result.get("state")
        if isinstance(state, dict) and state.get("ok") is False:
            err = state.get("error")
            code = classify_error(err)
            if code:
                result["code"] = code
            result["ok"] = False
        return result
    code = result.get("code") or classify_error(result.get("error"))
    if code:
        result["code"] = code
    return result


SESSION_TEXT_LIMIT = 500          # session 里单个文本字段保留的最大字符数

# session 文件上限。探查时每条指令都记一行，跑一天几万行很正常；
# session() 是**全量读进内存**的，不限的话 stats/show 会越来越慢、越来越吃内存。
# 超过上限时把当前文件轮转成 .1，只保留一代 —— 够回溯最近的工作，又不会无限涨。
SESSION_MAX_BYTES = 8 * 1024 * 1024


def summarize_result(result):
    """把返回结果压成一个可落盘的短摘要（None 表示没有内容可记）。"""
    if not result:
        return None
    state = result.get("state")
    if state is None:
        return None
    try:
        text = json.dumps(state, ensure_ascii=False)
    except (TypeError, ValueError):
        text = str(state)
    if len(text) > SESSION_TEXT_LIMIT:
        text = text[:SESSION_TEXT_LIMIT] + "...(truncated)"
    return text


class Bridge(object):
    def __init__(self, project, prefix, timeout):
        self.project = os.path.abspath(project)
        self.prefix = prefix
        self.timeout = timeout
        self.temp = os.path.join(self.project, "Temp")
        self.cmd_path = os.path.join(self.temp, prefix + "_cmd.json")
        self.result_path = os.path.join(self.temp, prefix + "_result.json")
        self.session_path = os.path.join(self.temp, prefix + "_session.jsonl")
        # 请求序号：同名 action 连发时用来区分「这是哪一次的返回」。
        # 不依赖时钟（Windows 时间戳精度和回拨都可能出问题），纯递增。
        self._seq = 0

        if not os.path.isdir(self.temp):
            die("找不到 %s —— --project 指向的是 Unity 工程根目录吗？" % self.temp,
                error_code="ZB-CLI-002")

    # ---------- 核心收发 ----------

    def send(self, action, args=None, timeout=None, record=True, quiet=False):
        """发一条指令并等结果。返回结果 dict；超时返回 None。"""
        timeout = timeout if timeout is not None else self.timeout
        _t0 = time.time()

        # 清掉上一轮结果，避免读到陈旧数据
        if os.path.exists(self.result_path):
            try:
                os.remove(self.result_path)
            except OSError:
                pass

        self._seq += 1
        seq = self._seq
        write_atomic(self.cmd_path, json.dumps(
            {"action": action, "args": args or {}, "seq": seq}, ensure_ascii=False))

        deadline = time.time() + timeout
        result = None
        delay = POLL_MIN
        while time.time() < deadline:
            if os.path.exists(self.result_path):
                try:
                    with open(self.result_path, "r", encoding="utf-8") as f:
                        data = json.load(f)
                except (ValueError, OSError):
                    data = None      # 还没写完，下一轮再读
                if data is not None:
                    # ⚠ 必须校验 action：只等文件出现是不够的。
                    #   两个进程共用同一 prefix、或上一次超时后 Unity 才写回结果时，
                    #   会把别人的结果当成自己的（实测：请求 ping 却收到别的 action 的数据）。
                    #   不匹配就当陈旧结果丢弃，继续等自己那条。
                    got_action = data.get("action")
                    got_seq = data.get("seq")
                    # 新桥会回显 seq：有就精确比较，同名 action 连发也能分清。
                    # 旧桥不回显 seq（got_seq is None）→ 退回按 action 名比较；
                    # 那种情况下同名连发仍可能串，属于已知限制（见 pitfalls 第 11 条）。
                    if got_seq is not None:
                        matched = (got_seq == seq)
                    else:
                        # 旧桥不回显 seq。它若是 Unity 收到指令后**重启**才留下的结果，
                        # 里面的 seq 其实是从我们发出的 cmd 文件里照抄的，正好等于本次
                        # seq —— 被误认成自己的。所以 action 名对不上就坚决丢弃。
                        matched = (got_action == action)
                    if matched:
                        result = data
                        break
                    try:
                        os.remove(self.result_path)
                    except OSError:
                        pass
            delay = poll_sleep(delay)

        if result is None:
            if not quiet:
                info("超时 %ss 未收到结果：action=%s" % (timeout, action))
                # 最常见且最隐蔽的原因：Unity 弹了原生模态框，编辑器整个卡住。
                # 超时后主动查一次（并顺手关掉非提交类对话框），不让人干等。
                hint = dismiss_unity_modal()
                if hint and '"dismissed":0' not in hint and '"dismissed": 0' not in hint:
                    info("⚠️ 检测到 Unity 模态对话框（会让编辑器整个卡住），已尝试关闭：%s" % hint)
                    info("   → 已关闭，重发一次通常就能通。")
                # 具体排查顺序由 ZB-BRIDGE-001 的 hint 统一给出，这里不重复打印
            return None

        result = annotate(result)
        if record:
            self._record(action, args or {}, result, elapsed=time.time() - _t0)
        return result

    def _record(self, action, args, result, elapsed=None):
        """把每一步落进 session 日志 —— recipe save 就是从它生成。

        除 ok 外还记 result 摘要与 error：只记「发了什么、成没成」不够用——
        复盘时最常问的是「上次这步到底返回了什么」，没有它只能重跑一遍。
        result 会截断，避免 session 文件被大对象撑爆。
        """
        # ⚠ ok 有两种来源：桥本身拒发/超时是外层 ok=false；
        #   而 action 内部失败（如 probe 找不到成员）是 state.ok=false、外层仍 ok=true。
        #   只看外层会把「调用成功但执行失败」记成成功，stats 与 recipe save 都会失真。
        state = result.get("state")
        state_ok = state.get("ok") if isinstance(state, dict) else None
        entry = {
            "ts": time.strftime("%Y-%m-%dT%H:%M:%S"),
            "action": action,
            "args": args,
            "ok": bool(result.get("ok")) and state_ok is not False,
        }
        if elapsed is not None:
            entry["elapsed"] = round(elapsed, 3)
        summary = summarize_result(result)
        if summary is not None:
            entry["result"] = summary
        err = result.get("error")
        if not err and isinstance(state, dict):
            err = state.get("error")
        if err:
            entry["error"] = str(err)[:SESSION_TEXT_LIMIT]
        if result.get("code"):
            entry["code"] = result["code"]
        self._rotate_session_if_needed()
        try:
            with open(self.session_path, "a", encoding="utf-8") as f:
                f.write(json.dumps(entry, ensure_ascii=False) + "\n")
        except OSError:
            pass

    def _rotate_session_if_needed(self):
        """超过上限就把当前 session 轮转成 .1（只留一代）。"""
        try:
            if os.path.getsize(self.session_path) < SESSION_MAX_BYTES:
                return
        except OSError:
            return
        rotated = self.session_path + ".1"
        try:
            if os.path.exists(rotated):
                os.remove(rotated)
            os.replace(self.session_path, rotated)
        except OSError:
            pass

    def session(self):
        if not os.path.exists(self.session_path):
            return []
        out = []
        with open(self.session_path, "r", encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if line:
                    try:
                        out.append(json.loads(line))
                    except ValueError:
                        pass
        return out

    def clear_session(self):
        if os.path.exists(self.session_path):
            os.remove(self.session_path)

    # ---------- 语义化等待 ----------

    def wait_for(self, poll_action, poll_args, path, equals, timeout):
        """反复调 poll_action，直到 dig(result, path) == equals"""
        deadline = time.time() + timeout
        last = None
        delay = POLL_WAIT_MIN
        while time.time() < deadline:
            last = self.send(poll_action, poll_args, record=False, quiet=True)
            if last is not None:
                got = dig(last, path)
                if got is not None and str(got) == str(equals):
                    return True, last
            delay = poll_sleep(delay, POLL_WAIT_MIN, POLL_WAIT_MAX)
        return False, last


# ─────────────────────────────────────────────────────────────────────
# recipe
# ─────────────────────────────────────────────────────────────────────

VAR_RE = re.compile(r"\$\{([A-Za-z_][A-Za-z0-9_]*)\}")


def substitute(value, variables):
    """对 args 里的字符串做 ${VAR} 替换；整串就是一个变量时保留原类型"""
    if isinstance(value, str):
        m = VAR_RE.fullmatch(value.strip())
        if m:
            return variables.get(m.group(1), value)
        return VAR_RE.sub(lambda m: str(variables.get(m.group(1), m.group(0))), value)
    if isinstance(value, dict):
        return {k: substitute(v, variables) for k, v in value.items()}
    if isinstance(value, list):
        return [substitute(v, variables) for v in value]
    return value


def recipe_path(name_or_path, recipe_dir=None):
    if os.path.isfile(name_or_path):
        return name_or_path
    base = recipe_dir or DEFAULT_RECIPE_DIR
    for cand in (name_or_path, name_or_path + ".json"):
        p = os.path.join(base, cand)
        if os.path.isfile(p):
            return p
    die("找不到 recipe: %s（也不在 %s 下）" % (name_or_path, base))


def load_recipe(name_or_path, recipe_dir=None):
    path = recipe_path(name_or_path, recipe_dir)
    with open(path, "r", encoding="utf-8") as f:
        data = json.load(f)
    if "steps" not in data or not isinstance(data["steps"], list):
        die("recipe 缺少 steps 数组: %s" % path)
    return path, data


def cmd_recipe_run(bridge, args):
    path, recipe = load_recipe(args.name, args.recipe_dir)

    variables = {}
    variables.update({k: v for k, v in (recipe.get("vars") or {}).items()})
    variables.update(parse_arg_pairs(args.var))
    # 环境变量兜底（例如口令不写进 recipe）
    for key in list(VAR_RE.findall(json.dumps(recipe, ensure_ascii=False))):
        if key not in variables and key in os.environ:
            variables[key] = os.environ[key]

    steps = recipe["steps"]
    total = len(steps)

    # --from / --only 用来「只复用链路里的某几段」
    if args.only is not None:
        picked = [args.only]
    else:
        start = args.__dict__.get("from_step") or 1
        picked = list(range(start, total + 1))

    info("执行 recipe: %s（共 %d 步%s）" % (
        recipe.get("name", path), total,
        "" if len(picked) == total else "，本次执行 " + ",".join(map(str, picked))))

    failed = 0
    for idx in picked:
        if idx < 1 or idx > total:
            die("步骤编号越界: %s（共 %d 步）" % (idx, total))
        step = steps[idx - 1]
        action = step.get("action")
        if not action:
            die("第 %d 步缺少 action 字段" % idx)

        step_args = substitute(step.get("args") or {}, variables)
        label = step.get("label") or action
        print("\n── [%d/%d] %s" % (idx, total, label))

        expect = step.get("expect")
        if expect:
            # 带期望的步骤：先触发，再轮询到满足为止
            trigger = bridge.send(action, step_args)
            if trigger is None or not trigger.get("ok"):
                print("   ✗ 触发失败: %s" % json.dumps(trigger, ensure_ascii=False)[:300])
                failed += 1
                if not args.keep_going:
                    break
                continue

            poll_action = expect.get("action", "editor_info")
            poll_args = substitute(expect.get("args") or {}, variables)
            ok, last = bridge.wait_for(
                poll_action, poll_args, expect["path"], expect["equals"],
                expect.get("timeout", 60))
            if ok:
                print("   ✓ 已满足 %s == %s" % (expect["path"], expect["equals"]))
            else:
                print("   ✗ 超时：%s 未达到 %s（当前 %s）" % (
                    expect["path"], expect["equals"],
                    dig(last, expect["path"]) if last else "无结果"))
                failed += 1
                if not args.keep_going:
                    break
        else:
            result = bridge.send(action, step_args)
            if result is None:
                print("   ✗ 无响应（Unity 那边是不是没开 / 没编译完？）")
                failed += 1
                if not args.keep_going:
                    break
                continue
            print("   %s %s" % ("✓" if result.get("ok") else "✗",
                                json.dumps(result, ensure_ascii=False)[:400]))
            if not result.get("ok"):
                failed += 1
                if not args.keep_going:
                    break

        if step.get("wait"):
            time.sleep(float(step["wait"]))

    if failed:
        info("结束：%d 步失败" % failed)
        return 1
    info("结束：全部成功 ✓")
    return 0


# ─────────────────────────────────────────────────────────────────────
# 子命令分发
#
# 以前 main() 是一串 if args.cmd == "x"，130 行，加命令容易漏改分支。
# 现在每条命令登记成「名字 → (处理函数, 是否需要工程目录)」，
# main() 只管前置检查、分发和退出码。
# ─────────────────────────────────────────────────────────────────────

def cmd_actions(bridge, args):
    result = bridge.send("list_actions")
    if result is None:
        die("Unity 没响应。确认编辑器已打开、AgentBridge.cs 已编译（看 Console 里有没有 "
            "[AgentBridge] 已就绪）", error_code="ZB-BRIDGE-001")
    if not result.get("ok"):
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return 1
    actions = result["state"]["actions"]
    if JSON_OUT:
        emit_json({"ok": True, "count": len(actions), "actions": actions})
        return 0
    for n in actions:
        print(n)
    return 0


def cmd_send(bridge, args):
    if not args.no_guard:
        blocked = guard_before_drive(bridge)
        if blocked:
            die(blocked, error_code="ZB-BRIDGE-002")
    action_args = {}
    if getattr(args, "args_file", None):
        with open(args.args_file, encoding="utf-8-sig") as source:
            action_args = json.load(source)
        if not isinstance(action_args, dict):
            die("--args-file must contain a JSON object", error_code="ZB-CLI-001")
    action_args.update(parse_arg_pairs(args.arg))
    result = bridge.send(args.action, action_args, timeout=args.timeout)
    if result is None:
        die("超时，没收到结果", error_code="ZB-BRIDGE-001")
    print(json.dumps(result, ensure_ascii=False, indent=2))
    if not result.get("ok"):
        code = result.get("code")
        title, hint = code_help(code) if code else (None, None)
        if title:
            info("失败原因 [%s] %s" % (code, title))
        if hint:
            info("  -> " + hint)
    chain_failed = args.action == "reflect_chain" and isinstance(result.get("state"), dict) and result["state"].get("ok") is False
    return 0 if result.get("ok") and not chain_failed else 1


def cmd_chain(bridge, args):
    blocked = guard_before_drive(bridge)
    if blocked:
        die(blocked, error_code="ZB-BRIDGE-002")
    with open(args.file, encoding="utf-8-sig") as source:
        request = json.load(source)
    if not isinstance(request, dict) or not isinstance(request.get("steps"), list):
        die("chain file must contain an object with a steps array", error_code="ZB-CLI-001")
    response = bridge.send("reflect_chain_start", {"request": request}, timeout=args.timeout)
    if not response or not response.get("ok"):
        print(json.dumps(response, ensure_ascii=False, indent=2))
        return 1
    job_id = response.get("state", {}).get("jobId")
    if not job_id:
        print(json.dumps(response, ensure_ascii=False, indent=2))
        return 1
    deadline = time.monotonic() + args.timeout
    while time.monotonic() < deadline:
        response = bridge.send("reflect_chain_status", {"id": job_id}, timeout=min(bridge.timeout, max(1, deadline - time.monotonic())), record=False, quiet=True)
        if not response or not response.get("ok"):
            print(json.dumps(response, ensure_ascii=False, indent=2))
            return 1
        status = response.get("state", {}).get("status")
        if status in ("completed", "failed"):
            print(json.dumps(response, ensure_ascii=False, indent=2))
            return 0 if status == "completed" else 1
        time.sleep(0.25)
    cancelled = bridge.send("reflect_chain_cancel", {"id": job_id}, timeout=5, record=False, quiet=True)
    print(json.dumps({"ok": False, "jobId": job_id, "error": "chain polling timed out", "cancel": cancelled}, ensure_ascii=False))
    return 1


def cmd_compile(bridge, args):
    r = compile_check(bridge, timeout=args.timeout, log_path=args.log)
    if JSON_OUT:
        emit_json({"ok": bool(r["ok"]), **r})
    if not r["ok"]:
        print("编译失败 ✗ —— Unity 仍在用上一次成功的程序集运行，"
              "此时驱动得到的是旧代码的结果。", file=sys.stderr)
        for e in r["errors"]:
            print("  " + e, file=sys.stderr)
        if not r["errors"]:
            print("  （没能从日志提取到 error CS 行，请直接看 Editor.log）", file=sys.stderr)
        return 1
    if r.get("playing"):
        print("编译通过，但**当前在播放模式** ⚠️", file=sys.stderr)
        print("  新编译出来的程序集不会换到正在运行的代码上，"
              "此时驱动到的仍是旧代码。先 `send stop` 再驱动。", file=sys.stderr)
        return 3
    notes = []
    if r["compiled"] is False:
        notes.append("未检测到新的编译发生（源码没变？或刷新没生效）")
    if r["triggered"] is False:
        notes.append("⚠️ 桥不支持 refresh，无法主动触发编译，请先聚焦编辑器")
    print("编译通过 ✓" + ("　·　" + "；".join(notes) if notes else ""))
    return 0


def cmd_wait(bridge, args):
    ok, last = bridge.wait_for(args.action, parse_arg_pairs(args.arg),
                               args.path, args.equals, args.timeout)
    if JSON_OUT:
        emit_json({"ok": bool(ok), "last": last})
        return 0 if ok else 1
    print(json.dumps(last, ensure_ascii=False, indent=2) if last else "(无结果)")
    return 0 if ok else 1


def cmd_session(bridge, args):
    if args.session_cmd == "clear":
        bridge.clear_session()
        if JSON_OUT:
            emit_json({"ok": True, "cleared": True})
        else:
            print("已清空 session 记录")
    elif args.session_cmd == "stats":
        return session_stats(bridge)
    elif args.session_cmd == "tail":
        return session_tail(bridge, args.n)
    elif JSON_OUT:
        emit_json({"ok": True, "steps": bridge.session()})
    else:
        for i, e in enumerate(bridge.session(), 1):
            print("%2d. %-9s %-24s %s" % (
                i, "ok" if e.get("ok") else "FAIL",
                e["action"], json.dumps(e.get("args") or {}, ensure_ascii=False)))
    return 0


def cmd_explain(_bridge, args):
    """纯本地命令：不需要 Unity，也不该要求 --project。"""
    if args.code:
        code = args.code.upper()
        title, hint = code_help(code)
        if not title:
            die("没有这个错误码: %s（用 `explain` 不带参数列出全部）" % code,
                error_code="ZB-CLI-007")
        if JSON_OUT:
            emit_json({"ok": True, "code": code, "title": title, "hint": hint})
        else:
            print("%s  %s" % (code, title))
            if hint:
                print("  " + hint)
    elif JSON_OUT:
        emit_json({"ok": True, "codes": [
            {"code": c, "title": ERROR_CODES[c][0], "hint": ERROR_CODES[c][1]}
            for c in sorted(ERROR_CODES)]})
    else:
        for c in sorted(ERROR_CODES):
            title, _hint = ERROR_CODES[c]
            print("%-14s %s" % (c, title))
    return 0


def cmd_log(_bridge, args):
    path = args.path or editor_log_path()
    if not os.path.isfile(path):
        die("找不到日志: %s（用 --path 指定）" % path, error_code="ZB-CLI-006")
    pat = re.compile(args.grep) if args.grep else None
    with open(path, "r", encoding="utf-8", errors="replace") as f:
        lines = f.readlines()
    if pat:
        lines = [l for l in lines if pat.search(l)]
    tail = lines[-args.tail:]
    if JSON_OUT:
        emit_json({"ok": True, "path": path, "lines": tail})
    else:
        sys.stdout.write("".join(tail))
    return 0


def cmd_unblock(_bridge, args):
    if not sys.platform.startswith("win"):
        die("unblock 目前只实现了 Windows（macOS/Linux 需要人工点掉对话框）",
            error_code="ZB-CLI-007")
    out_text = dismiss_unity_modal()
    if out_text is None:
        die("找不到 dismiss_unity_modal.ps1，或 PowerShell 执行失败",
            error_code="ZB-CLI-007")
    ok = '"ok":true' in out_text or '"ok": true' in out_text
    if JSON_OUT:
        emit_json({"ok": ok, "raw": out_text})
    else:
        print(out_text)
    return 0 if ok else 1


# 名字 → (处理函数, 是否需要 Unity 工程目录)
COMMANDS = {
    "actions": (cmd_actions, True),
    "send": (cmd_send, True),
    "chain": (cmd_chain, True),
    "compile": (cmd_compile, True),
    "wait": (cmd_wait, True),
    "recipe": (None, True),          # recipe 有自己的二级分发，见 main()
    "session": (cmd_session, True),
    "log": (cmd_log, False),         # 只读 Editor.log，不需要桥
    "unblock": (cmd_unblock, False), # 只点对话框
    "explain": (cmd_explain, False), # 纯本地
}


def session_stats(bridge):
    """按 action 汇总：调用次数、失败数、平均耗时 —— 快速看出哪步最费时/最不稳"""
    rows = bridge.session()
    if not rows:
        if JSON_OUT:
            emit_json({"ok": True, "total": 0, "failed": 0, "actions": []})
        else:
            info("session 里还没有记录")
        return 0
    agg = {}
    for e in rows:
        a = e.get("action", "?")
        d = agg.setdefault(a, {"n": 0, "fail": 0, "t": 0.0, "tn": 0})
        d["n"] += 1
        if not e.get("ok"):
            d["fail"] += 1
        if isinstance(e.get("elapsed"), (int, float)):
            d["t"] += e["elapsed"]
            d["tn"] += 1
    ordered = sorted(agg.items(), key=lambda kv: (-kv[1]["fail"], -kv[1]["n"]))
    total = len(rows)
    failed = sum(1 for e in rows if not e.get("ok"))
    if JSON_OUT:
        emit_json({
            "ok": True,
            "total": total,
            "failed": failed,
            "actions": [
                {"action": a, "count": d["n"], "fail": d["fail"],
                 "avg": round(d["t"] / d["tn"], 3) if d["tn"] else None}
                for a, d in ordered],
        })
        return 0
    print("%-28s %6s %6s %10s" % ("action", "count", "fail", "avg(s)"))
    for a, d in ordered:
        avg = ("%.2f" % (d["t"] / d["tn"])) if d["tn"] else "-"
        print("%-28s %6d %6d %10s" % (a, d["n"], d["fail"], avg))
    print("\n合计 %d 步，失败 %d 步" % (total, failed))
    return 0


def session_tail(bridge, n=10):
    """看最近 n 步，带返回值摘要 —— 比 session show 更适合事后排查"""
    rows = bridge.session()[-n:]
    if not rows:
        if JSON_OUT:
            emit_json({"ok": True, "steps": []})
        else:
            info("session 里还没有记录")
        return 0
    if JSON_OUT:
        emit_json({"ok": True, "steps": rows})
        return 0
    for e in rows:
        head = "%s %-9s %-22s" % (e.get("ts", ""), "ok" if e.get("ok") else "FAIL", e.get("action"))
        if e.get("args"):
            head += " " + json.dumps(e["args"], ensure_ascii=False)
        print(head)
        if e.get("error"):
            print("    error: " + str(e["error"]))
        if e.get("result"):
            print("    -> " + str(e["result"]))
    return 0


def cmd_recipe_save(bridge, args):
    """把 session 日志里**成功**的步骤固化成 recipe"""
    entries = [e for e in bridge.session() if e.get("ok")]
    if not entries:
        die("session 日志里没有成功的步骤，先跑通一遍再保存")

    if args.action_prefix:
        entries = [e for e in entries if e["action"].startswith(args.action_prefix)]
        if not entries:
            die("过滤后没有步骤了")

    steps = []
    for e in entries:
        step = {"action": e["action"]}
        if e.get("args"):
            step["args"] = e["args"]
        steps.append(step)

    recipe = {
        "name": args.name,
        "description": args.description or "由 session 日志生成（%d 步）" % len(steps),
        "steps": steps,
    }

    out_dir = args.recipe_dir or DEFAULT_RECIPE_DIR
    os.makedirs(out_dir, exist_ok=True)
    out = os.path.join(out_dir, args.name + ".json")
    with open(out, "w", encoding="utf-8") as f:
        json.dump(recipe, f, ensure_ascii=False, indent=2)

    print("已保存: %s（%d 步）" % (out, len(steps)))
    print("提示：链路里若有随机因素，请手动给相关步骤补 seed 参数；"
          "需要等待的步骤可补 wait / expect 字段。")
    return 0


def cmd_recipe_list(_bridge, args):
    out_dir = args.recipe_dir or DEFAULT_RECIPE_DIR
    os.makedirs(out_dir, exist_ok=True)
    names = sorted(n for n in os.listdir(out_dir) if n.endswith(".json"))
    rows = []
    for n in names:
        path = os.path.join(out_dir, n)
        try:
            with open(path, "r", encoding="utf-8") as f:
                data = json.load(f)
            rows.append({"name": n, "steps": len(data.get("steps", [])),
                         "description": data.get("description", ""), "ok": True})
        except (ValueError, OSError) as e:
            rows.append({"name": n, "ok": False, "error": str(e)})
    if JSON_OUT:
        emit_json({"ok": True, "recipes": rows})
        return 0
    if not rows:
        print("(还没有 recipe，跑通一遍后执行 `recipe save <名字>` 生成)")
        return 0
    for r in rows:
        if r["ok"]:
            print("%-28s %2d 步  %s" % (r["name"], r["steps"], r["description"]))
        else:
            print("%-28s (读取失败)" % r["name"])
    return 0


# ─────────────────────────────────────────────────────────────────────
# 编译守卫
#
# ⚡ C# 编译失败时，Unity 会继续用**上一次成功的程序集**运行 ——
#    所有 action 照常响应，但跑的是旧代码。于是驱动「成功」了，拿到的却是旧结果。
#    这是最隐蔽的一类误判，必须由工具兜住，而不是每个调用方自己记得检查。
# ─────────────────────────────────────────────────────────────────────

def recent_compile_errors(log_path=None, limit=30):
    """从 Editor.log 里取最后一次编译失败的错误行"""
    path = log_path or editor_log_path()
    if not os.path.isfile(path):
        return []
    with open(path, "r", encoding="utf-8", errors="replace") as f:
        lines = f.readlines()
    start = 0
    for i in range(len(lines) - 1, -1, -1):       # 定位最后一次编译开始
        if "Starting script compilation" in lines[i]:
            start = i
            break
    errs = [l.strip() for l in lines[start:] if "error CS" in l]
    return sorted(set(errs))[:limit]


def _log_size(path):
    try:
        return os.path.getsize(path)
    except OSError:
        return 0


def _new_log_text(path, mark):
    """取 mark（字节偏移）之后新增的日志文本。
    必须用二进制模式 seek —— 文本模式的 seek 只接受 tell() 返回的 opaque cookie，
    直接给字节偏移会读到错误位置（表现为"没检测到编译"，假阴性）。"""
    if not os.path.isfile(path):
        return ""
    try:
        with open(path, "rb") as f:
            f.seek(mark)
            return f.read().decode("utf-8", "replace")
    except (OSError, ValueError):
        return ""


def compile_check(bridge, timeout=60.0, log_path=None, trigger=True):
    """
    触发一次刷新 → 等编译结束 → 返回结果 dict：
      {ok, triggered, compiled, errors}

    ⚡ 只"等"是不够的：编辑器失焦时不会自动刷新资源，编译压根不会启动。
    更隐蔽的是 —— `compilationFailed` 反映的是**上一次**编译的状态，
    没有新编译发生时它就是个陈旧值，会让人误以为"刚编译过且通过"。
    所以这里额外回报 triggered / compiled，让调用方能分辨真假。
    """
    log = log_path or editor_log_path()
    mark = _log_size(log)

    triggered = None                      # None = 桥不支持 refresh，无法主动触发
    if trigger:
        r = bridge.send("refresh", record=False, quiet=True)
        triggered = bool(r and r.get("ok"))

    st = bridge.send("compile_status", record=False, quiet=True)
    if st is None or not st.get("ok"):
        # 旧版桥没有 compile_status —— 判断不了编译状态，退回只看日志
        errs = recent_compile_errors(log)
        return {"ok": not errs, "triggered": triggered, "compiled": None,
                "playing": False, "errors": errs}

    deadline = time.time() + timeout
    state = st.get("state") or {}
    saw_compiling = bool(state.get("isCompiling"))

    # 第一步：等 refresh 引发的编译**真正开始**。
    # ⚠️ 不能只等它结束 —— AssetDatabase.Refresh() 之后编译启动有延迟，
    #    轮询窗口太短会在编译还没开始时就判定"编译完了"，于是报出假的"通过"。
    start_deadline = min(deadline, time.time() + 20.0)
    while not saw_compiling and time.time() < start_deadline:
        time.sleep(0.3)
        again = bridge.send("compile_status", record=False, quiet=True)
        if again and again.get("ok"):
            state = again.get("state") or {}
            saw_compiling = bool(state.get("isCompiling") or state.get("isUpdating"))
    if saw_compiling:
        time.sleep(0.3)

    # 第二步：等编译结束（连续几次都空闲）
    stable = 0
    while time.time() < deadline:
        again = bridge.send("compile_status", record=False, quiet=True)
        if again and again.get("ok"):
            state = again.get("state") or {}
        if state.get("isCompiling") or state.get("isUpdating"):
            saw_compiling = True
            stable = 0
        else:
            stable += 1
            if stable >= 3:
                break
        time.sleep(0.4)

    # 判断「是否真的发生了编译」：isCompiling 翻转是权威信号；
    # 日志作为兜底，但 Unity 的日志有缓冲，不能只靠它（会假阴性）。
    #
    # ⚠ 以前这里固定 sleep 2.0s「给日志落盘时间」，但：
    #   - 看到 isCompiling 翻转时，compiled 已经是确定的，日志只在失败时用来抓 error CS；
    #   - 成功路径等这 2 秒纯浪费，占了一次 compile 校验的大半时间。
    #   改成按需等：成功不等，失败才等（且有上限）。
    if saw_compiling:
        compiled = True
        if state.get("compilationFailed"):
            wait_for_log_signal(log, mark)
    else:
        new_text = wait_for_log_signal(log, mark)
        compiled = ("script compilation" in new_text) or ("error CS" in new_text)

    failed = bool(state.get("compilationFailed"))
    return {
        "ok": not failed,
        "triggered": triggered,
        "compiled": compiled,
        "playing": bool(state.get("isPlaying")),
        "errors": recent_compile_errors(log) if failed else [],
    }


def guard_before_drive(bridge, log_path=None):
    """发送前守卫：编译失败就返回提示语，否则 None"""
    st = bridge.send("compile_status", record=False, quiet=True)
    if st is None or not st.get("ok"):
        return None                                # 桥不支持 —— 跳过守卫
    if (st.get("state") or {}).get("compilationFailed"):
        errs = recent_compile_errors(log_path)
        detail = ("\n  " + "\n  ".join(errs[:10])) if errs else ""
        return ("编译失败，拒绝驱动：Unity 仍在用上一次成功的程序集运行，"
                "此时拿到的会是旧代码的结果。" + detail)
    return None




# ─────────────────────────────────────────────────────────────────────
# 命令行
# ─────────────────────────────────────────────────────────────────────

def cmd_device(args):
    from android_bridge import AndroidBridge, AndroidBridgeError

    try:
        bridge = AndroidBridge(args.adb, args.serial, args.package, args.channel)
        fields = None
        if args.payload:
            with open(args.payload, encoding="utf-8-sig") as source:
                fields = json.load(source)
            if not isinstance(fields, dict):
                raise ValueError("Payload must be a JSON object")
        with bridge.reserve():
            if args.enable or args.action == "enable":
                bridge.enable()
            if args.action == "enable":
                result = {"ok": True, "action": "enable"}
            else:
                with bridge.events() if args.events else nullcontext(None) as events:
                    result = bridge.send(args.action, fields, args.timeout, event_stream=events)
    except (OSError, ValueError) as exc:
        result = {"ok": False, "code": "ZB-CLI-008", "error": str(exc)}
    except AndroidBridgeError as exc:
        result = {"ok": False, "code": "ZB-BRIDGE-006", "error": str(exc)}
    emit_json(annotate(result))
    return 0 if result.get("ok") else 1


def cmd_device_wait(args):
    from android_bridge import AndroidBridge, AndroidBridgeError

    try:
        bridge = AndroidBridge(args.adb, args.serial, args.package, args.channel)
        with bridge.events() as events:
            event = events.wait_for(
                lambda item: item.get("session") == args.session and
                item.get("sequence", 0) > args.after_sequence and
                (not args.type or item.get("type") == args.type) and
                (not args.state or item.get("state") == args.state) and
                (not args.login_state or item.get("loginState") == args.login_state) and
                (not args.target or item.get("target") == args.target), args.timeout)
        result = {"ok": True, "event": event}
    except (OSError, ValueError) as exc:
        result = {"ok": False, "code": "ZB-CLI-008", "error": str(exc)}
    except AndroidBridgeError as exc:
        result = {"ok": False, "code": "ZB-BRIDGE-006", "error": str(exc)}
    emit_json(annotate(result))
    return 0 if result.get("ok") else 1


def build_parser():
    p = argparse.ArgumentParser(
        prog="bridge.py",
        description="驱动 Unity 编辑器和 Android 开发包里的 AgentBridge",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=__doc__)
    p.add_argument("--project", default=os.environ.get(ENV_PROJECT),
                   help="Unity 工程根目录（默认取环境变量 %s）" % ENV_PROJECT)
    p.add_argument("--prefix", default=os.environ.get(ENV_PREFIX, "agentbridge"),
                   help="指令文件前缀，默认 agentbridge")
    p.add_argument("--timeout", type=float, default=60.0,
                   help="单条指令等待秒数，默认 60")
    p.add_argument("--recipe-dir", default=None,
                   help="recipe 存放目录（默认 tools/recipes，不同项目可用不同目录）")
    p.add_argument("--json", action="store_true",
                   help="机器可读输出：stdout 只输出一个 JSON 对象（诊断信息仍走 stderr）")

    sub = p.add_subparsers(dest="cmd", required=True)

    dp = sub.add_parser("device", help="通过 USB 调用正在运行的 Android 开发包")
    dp.add_argument("--adb", default="adb", help="ADB 可执行文件")
    dp.add_argument("--serial", required=True, help="指定 ADB 设备序列号")
    dp.add_argument("--package", required=True, help="开发包的应用 ID")
    dp.add_argument("--channel", default="agentbridge", help="应用私有通道名")
    dp.add_argument("--enable", action="store_true", help="写入通道启用标记")
    dp.add_argument("--events", action="store_true", help="等待游戏主动回传结果事件")
    dp.add_argument("--payload", help="传给 Player 的 JSON 对象文件")
    dp.add_argument("action", help="Player 注册的动作，例如 describe 或 plan")

    ep = sub.add_parser("device-wait", help="等待 Android 开发包主动发出的事件")
    ep.add_argument("--adb", default="adb", help="ADB 可执行文件")
    ep.add_argument("--serial", required=True, help="指定 ADB 设备序列号")
    ep.add_argument("--package", required=True, help="开发包的应用 ID")
    ep.add_argument("--channel", default="agentbridge", help="应用私有通道名")
    ep.add_argument("--session", required=True, help="status 返回的 eventSession")
    ep.add_argument("--after-sequence", type=int, default=0, help="只接收此序号之后的事件")
    ep.add_argument("--type", choices=("state", "step", "response"), help="事件类型")
    ep.add_argument("--state", help="要求的游戏状态")
    ep.add_argument("--login-state", help="要求的登录状态")
    ep.add_argument("--target", help="要求的路线步骤")

    sub.add_parser("actions", help="列出 Unity 侧已注册的 action")

    sp = sub.add_parser("send", help="发一条指令")
    sp.add_argument("action")
    sp.add_argument("--arg", action="append", default=[], metavar="k=v")
    sp.add_argument("--args-file", help="从 JSON 文件读取动作参数，--arg 可覆盖同名字段")
    # SUPPRESS：不给就沿用全局 --timeout，不要用 None 覆盖掉
    sp.add_argument("--timeout", type=float, default=argparse.SUPPRESS)
    sp.add_argument("--no-guard", action="store_true",
                    help="跳过编译守卫（默认：编译失败时拒绝发送，避免拿到旧程序集的假结果）")

    chain = sub.add_parser("chain", help="提交反射调用链并等待完成")
    chain.add_argument("file", help="包含 steps 数组的 JSON 文件")
    chain.add_argument("--timeout", type=float, default=90.0, help="等待上限秒数")

    cp = sub.add_parser("compile", help="等 Unity 编译结束并报结果；编译失败时退出码非 0")
    cp.add_argument("--timeout", type=float, default=180.0, help="等待上限秒数，默认 180")
    cp.add_argument("--log", default=None, help="手动指定 Editor.log 路径")

    sub.add_parser("unblock",
                   help="检查并关闭卡住 Unity 的原生模态框（如 Save Changes?）"
                        "——它会让编辑器整个卡住，桥完全无响应")

    sp = sub.add_parser("wait", help="反复轮询直到某个路径满足条件")
    sp.add_argument("--action", required=True, help="用来轮询的 action（应是只读的）")
    sp.add_argument("--arg", action="append", default=[], metavar="k=v")
    sp.add_argument("--path", required=True, help="结果里的路径，如 state.curState")
    sp.add_argument("--equals", required=True)
    sp.add_argument("--timeout", type=float, default=60.0)

    rec = sub.add_parser("recipe", help="链路的保存与复用").add_subparsers(
        dest="recipe_cmd", required=True)

    r = rec.add_parser("list", help="列出已有 recipe")
    r.set_defaults(func=cmd_recipe_list)

    r = rec.add_parser("run", help="执行 recipe")
    r.add_argument("name", help="recipe 名或 json 路径")
    r.add_argument("--var", action="append", default=[], metavar="k=v", help="变量替换")
    r.add_argument("--from", dest="from_step", type=int, default=1, metavar="N",
                   help="从第 N 步开始（复用链路中的某一段）")
    r.add_argument("--only", type=int, default=None, metavar="N", help="只跑第 N 步")
    r.add_argument("--keep-going", action="store_true", help="失败也继续往下跑")
    r.set_defaults(func=cmd_recipe_run)

    r = rec.add_parser("save", help="把本次 session 里成功的步骤存成 recipe")
    r.add_argument("name")
    r.add_argument("--description", default=None)
    r.add_argument("--action-prefix", default=None, help="只保留某前缀的 action")
    r.set_defaults(func=cmd_recipe_save)

    ses = sub.add_parser("session", help="查看/清空本次执行记录").add_subparsers(
        dest="session_cmd", required=True)
    ses.add_parser("show", help="显示已记录的步骤")
    ses.add_parser("clear", help="清空记录（建议开始一轮新复现前清一次）")
    ses.add_parser("stats", help="按 action 汇总调用次数 / 失败数 / 耗时")
    st = ses.add_parser("tail", help="只看最近 N 步（含返回值摘要）")
    st.add_argument("-n", type=int, default=10)

    ex = sub.add_parser("explain", help="查错误码的含义和处理办法（不带参数则列出全部）")
    ex.add_argument("code", nargs="?", default=None, help="如 ZB-ACT-001")

    lg = sub.add_parser("log", help="看 Unity 编辑器日志尾部")
    lg.add_argument("--tail", type=int, default=60)
    lg.add_argument("--grep", default=None, help="只显示匹配的行（正则）")
    lg.add_argument("--path", default=None, help="手动指定日志文件")

    return p


def main():
    global JSON_OUT
    parser = build_parser()
    args = parser.parse_args()
    JSON_OUT = bool(getattr(args, "json", False))

    if args.cmd == "device":
        return cmd_device(args)
    if args.cmd == "device-wait":
        return cmd_device_wait(args)

    handler, needs_project = COMMANDS.get(args.cmd, (None, False))

    # recipe 有自己的二级分发
    if args.cmd == "recipe":
        bridge = _make_bridge(args, parser)
        return args.func(bridge, args)

    if handler is None:
        parser.print_help()
        return 1

    if not needs_project:
        # explain / log / unblock：纯本地能力，不该因为没给 --project 就失败
        return handler(None, args)

    bridge = _make_bridge(args, parser)
    return handler(bridge, args)


def _make_bridge(args, parser):
    if not args.project:
        die("加 --project <Unity 工程根目录>，或设环境变量 %s" % ENV_PROJECT,
            error_code="ZB-CLI-001")
    return Bridge(args.project, args.prefix, args.timeout)



if __name__ == "__main__":
    sys.exit(main())
