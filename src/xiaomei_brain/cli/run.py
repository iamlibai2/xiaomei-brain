"""xiaomei-brain run — 启动并交互式运行 Agent。

Usage:
    xiaomei-brain run <agent_id> [--cli | --headless] [--no-consciousness] [--legacy] [--port <port>]
"""

from __future__ import annotations

import argparse
import atexit
import logging
import os
import shutil
import sys
import threading
import time

from xiaomei_brain.cli.platform_utils import (
    import_readline,
    get_single_char,
    get_single_char_timeout,
    stdin_has_data,
    register_signal_handlers,
)

from xiaomei_brain.agent.agent_manager import AgentManager
from xiaomei_brain.llm.client import FatalLLMError
from xiaomei_brain.base.message_utils import estimate_tokens
from xiaomei_brain.consciousness.conscious_living import ConsciousLiving
from xiaomei_brain.consciousness.living_commands import load_ears_enabled, load_eyes_enabled

logger = logging.getLogger(__name__)


def _show_dream_progress(record: logging.LogRecord) -> bool:
    """Regular CLI: warnings plus the three dream phases, not internal tool traces."""
    return record.levelno >= logging.WARNING or record.name in {
        "xiaomei_brain.consciousness.dream.dream_engine",
        "xiaomei_brain.consciousness.dream.dream1",
        "xiaomei_brain.consciousness.dream.dream2",
    }

# ── 提示符（纯 ASCII，WSL 下 readline 无法正确计算中文 prompt 宽度）──
PROMPT = "❯ "

# ── 项目主体色（256 色）────────────────────────────────────
C_ACCENT = "\033[38;5;203m"   # coral pink（主体色：退出/交互提示）
C_ACCENT2 = "\033[38;5;73m"  # dusty teal（搭配色：身份/标题）
C_CONTENT = "\033[38;5;250m" # light silver gray（Agent 输出）

# ── Tab 命令补齐 ───────────────────────────────────────────
_COMMANDS = [
    "/intent", "/fuel", "/flame", "/tick", "/think", "/identity",
    "/drive", "/purpose", "/plan", "/intask", "/inchat",
    "/db", "/memory", "/context", "/dag", "/summarize", "/periodic", "/dream",
    "/tool ", "/tool list",
    "/export", "/model",
    "/help", "/exit", "/quit",
    "/clear", "/new", "/users",
    "/sessions", "/switch ",
    "/eyes", "/ears", "/see ", "/hear ", "/l", "/touch",
    "/mcp",
]


def _completer(text: str, state: int) -> str | None:
    matches = [c for c in _COMMANDS if c.startswith(text)]
    if state < len(matches):
        return matches[state]
    return None


_readline = import_readline()
if _readline is not None:
    try:
        _readline.parse_and_bind("tab: complete")
        _readline.parse_and_bind("set enable-bracketed-paste on")
        _readline.parse_and_bind("set input-meta on")
        _readline.parse_and_bind("set output-meta on")
        _readline.parse_and_bind("set convert-meta off")
        _readline.set_completer(_completer)
    except Exception:
        pass  # macOS libedit / Windows pyreadline3 可能不支持某些 bind


# ── 多行粘贴检测 ─────────────────────────────────────────

def _read_multiline(first_line: str, timeout: float = 0.05) -> str:
    """检测粘贴多行文本并一次性读取。"""
    if not stdin_has_data(timeout):
        return first_line

    lines = [first_line]
    while True:
        if not stdin_has_data(timeout):
            break
        line = sys.stdin.readline()
        if not line:
            break
        line = line.rstrip('\n')
        lines.append(line)

    result = '\n'.join(lines)
    if len(lines) > 1 and _readline is not None:
        try:
            _readline.add_history(result)
        except Exception:
            pass
    return result


# ── 单字符读取（空格/Tab 快捷登录）─────────────────────────

def _read_char() -> str | None:
    """读取单个字符，不回显。仅登录阶段使用。"""
    return get_single_char()


def _read_char_timeout(timeout: float = 0.1) -> str | None:
    """非阻塞读取单个字符。timeout 秒内无输入返回 None。"""
    return get_single_char_timeout(timeout)


# ── Token 估算 ─────────────────────────────────────────────

def _count_context_tokens(all_messages) -> int:
    """估算消息列表的总 token 数（CJK * 1.5 + ASCII / 4）"""
    total = 0
    for m in all_messages:
        content = m.get("content", "")
        if isinstance(content, str):
            total += estimate_tokens(content)
        for tc in m.get("tool_calls", []):
            args = str(tc.get("function", {}).get("arguments", ""))
            total += estimate_tokens(args)
    return total


def _status_line(living) -> str:
    """生成提示符上方的状态行"""
    parts = []

    purpose = living.purpose
    if purpose and purpose.current_goal:
        g = purpose.current_goal
        if g.parent_id:
            siblings = purpose.get_sub_goals(g.parent_id)
            done = sum(1 for s in siblings if s.is_completed())
            total = len(siblings)
            bar_w = 8
            filled = int(bar_w * done / total) if total else 0
            bar = "█" * filled + "░" * (bar_w - filled)
            parts.append(f"{g.description[:25]} {bar} {done}/{total}")
        else:
            parts.append(g.description[:25])

    if hasattr(living, '_load_consciousness') and living._load_consciousness:
        si = living.consciousness.get_self_image()
        if si:
            parts.append(f"🔥{si.perception.agent_state} e:{si.body.energy:.1f}")

    drive = getattr(living, 'drive', None)
    if drive and hasattr(drive, 'desire'):
        d = drive.desire
        parts.append(f"b:{d.belonging:.1f} c:{d.cognition:.1f}")

    try:
        db = getattr(living.agent, 'conversation_db', None)
        if db:
            stats = db.get_today_code_stats()
            if stats["added"] or stats["removed"]:
                parts.append(f"code:+{stats['added']}/-{stats['removed']}")
    except Exception:
        pass

    try:
        core = living.agent._get_agent()
        msgs = getattr(core, '_last_all_messages', None)
        if msgs:
            tokens = _count_context_tokens(msgs)
            parts.append(f"上下文:{tokens//1000}k")
    except Exception:
        pass

    if not parts:
        return ""
    return "  ".join(parts)


# ── 启动 Agent ────────────────────────────────────────────────

def _run_agent(
    living: ConsciousLiving,
    agent,
    agent_id: str,
    agent_name: str,
    no_consciousness: bool = False,
    legacy: bool = False,
    headless: bool = False,
) -> None:
    """启动 Agent 主循环。

    ``headless`` is used by the lifecycle ``start`` command. It deliberately
    skips login and stdin handling; external identities enter through Gateway.
    """
    # Gateway-hosted remote bodies also need the human-facing name for wake
    # word attention, including headless Agents without local ears.
    living._display_name = agent_name
    _stream_lock = threading.Lock()
    _login_done = threading.Event()
    _pending_proactive: list[tuple[str, str]] = []  # [(content, user_id), ...]
    _MAX_PENDING = 200  # 防止长时间未登录积压大量消息

    _in_thinking = False  # 跟踪 LLM 输出是否处于思考段
    _para_buf = ""        # 段落缓冲（按 \n\n 拆分渲染）

    # Rich console for markdown rendering
    from rich.console import Console as _RichConsole
    from rich.markdown import Markdown as _RichMarkdown

    def _get_term_width() -> int:
        try:
            return os.get_terminal_size().columns
        except Exception:
            return 78

    _rich_console = _RichConsole(highlight=False)

    def _render_proactive(content: str) -> None:
        """以对话回复统一格式渲染主动消息。"""
        import io
        bar_w = _get_term_width()
        # Rich 分段渲染时会和 logger (stderr) 竞争终端 → 先渲染到内存，再原子输出
        buf = io.StringIO()
        cap_console = _RichConsole(file=buf, highlight=False, force_terminal=True, color_system="auto", width=bar_w)
        cap_console.print(_RichMarkdown(content, code_theme="monokai"))
        rendered = buf.getvalue()
        # 一次性输出，防止 logger 插入
        print(f"\n\033[90m{'─' * bar_w}\033[0m\n  \033[38;5;203m{agent_name}\033[0m:\n{rendered}", end="", flush=True)

    def on_proactive(content, user_id=""):
        with _stream_lock:
            if _login_done.is_set():
                _render_proactive(content)
            else:
                if len(_pending_proactive) >= _MAX_PENDING:
                    _pending_proactive.pop(0)
                _pending_proactive.append((content, user_id))

    def _count_open_fences(text: str) -> int:
        """统计代码围栏是否打开。返回1表示当前在围栏内（奇数个```）。"""
        count = 0
        for line in text.split("\n"):
            stripped = line.strip()
            if stripped.startswith("```") or stripped.startswith("~~~"):
                count += 1
        return count & 1

    def _split_stable(text: str) -> tuple[str, str]:
        """在代码围栏外的第一个 \\n\\n 处切分。返回 (paragraph, rest)。"""
        idx = 0
        while True:
            pos = text.find("\n\n", idx)
            if pos == -1:
                return text, ""
            before = text[:pos]
            if not _count_open_fences(before):
                return before, text[pos + 2:]
            idx = pos + 2

    def _render_para(text: str) -> None:
        """渲染一个段落。"""
        t = text.strip()
        if t:
            _rich_console.print(_RichMarkdown(t, code_theme="monokai"))

    def _flush_para():
        nonlocal _para_buf
        _render_para(_para_buf)
        _para_buf = ""

    def on_chat_chunk(chunk):
        nonlocal _in_thinking, _para_buf
        with _stream_lock:
            # 思考段由 stream_iter 用 \033[2m (dim) 标记，保持原样
            if "\033[2m" in chunk:
                _in_thinking = True
            if "\033[0m" in chunk:
                _in_thinking = False

            if _in_thinking or "\033" in chunk:
                # 思考内容 / ANSI 控制码：先 flush 缓冲的段落，再原样输出
                _flush_para()
                print(chunk, end="", flush=True)
            else:
                _para_buf += chunk
                # 段落边界：只在代码围栏外切分
                while True:
                    para, rest = _split_stable(_para_buf)
                    if rest:
                        _render_para(para)
                        _rich_console.print()
                        _para_buf = rest
                    else:
                        break

    living.on_proactive = on_proactive
    living.on_chat_chunk = on_chat_chunk
    living.on_chat_flush = _flush_para

    # This local operator console may show details from every Person. Never
    # attach it to a background service or redirected startup log.
    def _dream_detail(text: str) -> None:
        with _stream_lock:
            print(text, flush=True)

    living._dream_engine.display = _dream_detail if not headless and sys.stdout.isatty() else None

    thread = threading.Thread(target=living.run, daemon=False)
    thread.start()

    if headless:
        try:
            thread.join()
        except KeyboardInterrupt:
            living.stop()
            thread.join(timeout=10)
        return

    try:
        time.sleep(2)

        # ── 登录 ──────────────────────────────────────────────
        from xiaomei_brain.contacts.manager import IdentityManager
        contacts_dir = os.path.expanduser(f"~/.xiaomei-brain/{agent_id}/contacts")
        identity_mgr = IdentityManager(contacts_dir)
        ids = identity_mgr.list_ids()
        ears_enabled = load_ears_enabled(agent_id)
        living._ears_enabled = ears_enabled
        eyes_enabled = load_eyes_enabled(agent_id)
        living._eyes_enabled = eyes_enabled

        login_listener = None
        cli_session_id = f"cli-{agent_id}"

        def _apply_login(_user_id, identity):
            display_name = identity["name"]
            print(f"\n  {C_ACCENT}你好，{display_name}\033[0m\n")
            ltm = getattr(agent, 'longterm_memory', None)
            if ltm and not ltm.is_embedder_ready():
                print(f"  \033[90m[....] Embedding 模型加载中（首次约 20 秒），请稍候...\033[0m", flush=True)
                ltm.wait_embedder()
                print(f"  \033[90m[ OK ] Embedding 模型就绪\033[0m", flush=True)
            restored = living.load_fresh_tail(cli_session_id, user_id=_user_id)
            if hasattr(living, '_attention') and living._attention:
                context_key = f"person:{_user_id}"
                living._attention.preload_loaded(context_key, restored)
            if hasattr(living, '_router') and living._router:
                living._router.register_peer(
                    peer_type="human", peer_id=_user_id, channel="cli",
                    session_id=cli_session_id,
                    output_type="cli", output_target="stdout",
                    priority=10,
                )

        def _switch_user(_user_id):
            """Change the CLI speaker without mutating an active Turn."""
            identity = identity_mgr.resolve(_user_id)
            if not identity:
                return
            display_name = identity["name"]
            print(f"\n  {C_ACCENT2}⇄ 对话切换至 {display_name}\033[0m\n", flush=True)

        def _try_face_login():
            body = getattr(living, 'body', None)
            if not body or not body.eyes:
                print("  ❌ 摄像头未配置，请手动登录", flush=True)
                return None
            eyes = body.eyes
            if not eyes.enabled:
                print("  ❌ 视觉感知已关闭，请手动登录", flush=True)
                return None
            if not eyes.is_available():
                eyes._device.open()
                eyes.online = True
            if not eyes.is_available():
                print("  ❌ 摄像头不可用，请手动登录", flush=True)
                return None
            print("  📷 拍照识别中...", end="", flush=True)
            try:
                faces = eyes.recognize_faces()
            except Exception as e:
                print(f"\n  ❌ 拍照失败: {e}", flush=True)
                return None
            if not faces:
                print("  ❌ 未检测到人脸，请重试或按[回车]手动登录", flush=True)
                return None
            name = faces[0].get("name")
            if not name:
                print("  ❌ 未识别出身份，请重试或按[回车]手动登录", flush=True)
                return None
            identity = identity_mgr.resolve(name)
            if not identity:
                print(f"  ❌ 人脸匹配到 '{name}' 但身份不存在，请手动登录", flush=True)
                return None
            print(f"  ✅ \033[32m人脸识别成功\033[0m", flush=True)
            return name

        def _try_voice_login():
            body = getattr(living, 'body', None)
            if not body or not body.ears:
                print("  ❌ 麦克风未配置，请手动登录", flush=True)
                return None
            ears = body.ears
            if not ears.is_available():
                ears._device.open()
                ears.online = True
            if not ears.is_available():
                print("  ❌ 麦克风不可用，请手动登录", flush=True)
                return None
            print("  🎙 录音识别中 5s，请说话...", flush=True)
            try:
                voice_id = ears.recognize_voice()
            except Exception as e:
                print(f"  ❌ 录音失败: {e}", flush=True)
                return None
            if not voice_id:
                print("  ❌ 未识别出声纹，请重试或按[回车]手动登录", flush=True)
                return None
            identity = identity_mgr.resolve(voice_id)
            if not identity:
                print(f"  ❌ 声纹匹配到 '{voice_id}' 但身份不存在，请手动登录", flush=True)
                return None
            print(f"  ✅ \033[32m声纹识别成功\033[0m", flush=True)
            return voice_id

        if ids:
            print()
            face_hint = f"按 {C_ACCENT}[空格]\033[90m 拍照登录 " if eyes_enabled else ""
            voice_hint = f"{C_ACCENT}[Tab]\033[90m 声纹登录，" if ears_enabled else ""
            if face_hint or voice_hint:
                if not face_hint:
                    voice_hint = "按 " + voice_hint
                print(f"  \033[90m{face_hint}{voice_hint}或按 {C_ACCENT}[回车]\033[90m 输入身份ID/序号手动登录\033[0m")
            else:
                print(f"  \033[90m按 {C_ACCENT}[回车]\033[90m 输入身份ID/序号手动登录\033[0m")
            parts = []
            for i, uid in enumerate(ids, 1):
                info = identity_mgr._identities.get(uid, {})
                name = info.get("name", uid)
                parts.append(f"{C_ACCENT2}{i}. {name}\033[0m\033[90m({uid})\033[0m")
            print(f"  \033[90m可用登录身份：\033[0m " + " ".join(parts))
            print()

        # ── 声纹自动登录：后台监听 + 跨片段累积匹配 ──
        auto_login_user_id = [None]
        body = getattr(living, 'body', None)
        if body and body.ears and ids and ears_enabled:
            from xiaomei_brain.body.perception.voice_listener import VoiceListener

            sp_id = identity_mgr.speaker_id
            if sp_id.known_voices:
                body.ears.inject_speaker_id(sp_id)

                def _on_voiceprint(name: str) -> None:
                    auto_login_user_id[0] = name

                mic = body.ears.device
                if not mic.is_operational():
                    mic.open()
                if mic.start_stream():
                    login_listener = VoiceListener(
                        body,
                        on_speech=lambda t, p, e: None,
                        on_voiceprint=_on_voiceprint,
                        speaker_id=sp_id,
                    )
                    login_listener.start()
                    print(f"  \033[90m正在听... 请说话进行声纹登录（或按键手动登录）\033[0m")

        _login_exit_window = False
        _login_last_ctrlc = 0.0
        user_id = None
        sys.stdout.write("  login: ")
        sys.stdout.flush()
        while not user_id:
            # 超时自动重置退出窗口，防止误触一次 Ctrl+C 后永久生效
            if _login_exit_window and time.time() - _login_last_ctrlc > 5.0:
                _login_exit_window = False

            # ── 检查人脸自动登录（ExpressionMonitor 后台持续识别）──
            em = getattr(living, '_expression_monitor', None)
            if em:
                familiar = em.recent_familiar(within_seconds=5.0)
                if familiar:
                    identity = identity_mgr.resolve(familiar)
                    if identity:
                        user_id = familiar
                        print(f"\r\033[K  ✅ \033[32m人脸自动识别成功：{identity.get('name', familiar)}\033[0m", flush=True)
                        _apply_login(user_id, identity)
                        break

            # ── 检查声纹自动登录 ──
            if auto_login_user_id[0]:
                name = auto_login_user_id[0]
                identity = identity_mgr.resolve(name)
                if identity:
                    user_id = name
                    print(f"\r\033[K  ✅ \033[32m声纹自动识别成功\033[0m", flush=True)
                    _apply_login(user_id, identity)
                    break
                else:
                    logger.warning("声纹匹配到 '%s' 但 identity_mgr.resolve() 返回 None（身份不存在？）", name)
                    auto_login_user_id[0] = None

            try:
                ch = _read_char_timeout(0.1)
            except KeyboardInterrupt:
                ch = '\x03'  # 统一走 Ctrl+C 处理
            except Exception:
                ch = None

            if ch is None:
                continue  # 无按键，继续监听
            elif ch in ('\r', '\n'):
                sys.stdout.write("\r  login: ")
                sys.stdout.flush()
                continue  # 空回车，同行刷新提示，不换行
            elif ch == '\x03':  # Ctrl+C
                now = time.time()
                if _login_exit_window or (now - _login_last_ctrlc < 5.0):
                    print("\r\033[K" + C_ACCENT + "  再见\033[0m", flush=True)
                    if login_listener:
                        login_listener.stop()
                    living.stop()
                    thread.join(timeout=5)
                    import sys as _sys
                    _sys.exit(0)
                _login_last_ctrlc = now
                _login_exit_window = True
                if login_listener:
                    login_listener.stop()
                print("\r\033[K" + C_ACCENT + "  再按一次 Ctrl+C 退出\033[0m", flush=True)
                continue
            elif ch == ' ':
                if not eyes_enabled:
                    continue
                user_id = _try_face_login()
                if user_id:
                    identity = identity_mgr.resolve(user_id)
                    if identity:
                        _apply_login(user_id, identity)
                        break
                continue
            elif ch == '\t':
                if not ears_enabled:
                    continue
                # 暂停自动登录监听，避免与手动声纹登录冲突
                if login_listener:
                    login_listener.stop()
                user_id = _try_voice_login()
                if user_id:
                    identity = identity_mgr.resolve(user_id)
                    if identity:
                        _apply_login(user_id, identity)
                        break
                # 重启自动登录监听
                if login_listener and not user_id:
                    login_listener.start()
                continue
            else:
                # 逐字读取完整输入行，自己处理退格，避免 input() 不知道 getwch() 吃掉的首字符
                buffer = [ch]
                sys.stdout.write(ch)
                sys.stdout.flush()
                while True:
                    c = get_single_char()
                    if c is None:
                        continue
                    if c in ('\r', '\n'):
                        print()
                        break
                    if c in ('\x08', '\x7f'):  # Backspace / DEL
                        if buffer:
                            buffer.pop()
                            sys.stdout.write('\b \b')
                            sys.stdout.flush()
                    elif c == '\x03':  # Ctrl+C
                        raise KeyboardInterrupt
                    elif c == '\t':
                        continue  # Tab 忽略
                    elif c and ord(c) >= 32:  # 可打印字符
                        buffer.append(c)
                        sys.stdout.write(c)
                        sys.stdout.flush()
                user_id = ''.join(buffer).strip()

            if not user_id:
                try:
                    user_id = input("  login: ").strip()
                except (KeyboardInterrupt, EOFError):
                    now = time.time()
                    if _login_exit_window or (now - _login_last_ctrlc < 5.0):
                        print("\r\033[K" + C_ACCENT + "  再见\033[0m", flush=True)
                        if login_listener:
                            login_listener.stop()
                        living.stop()
                        thread.join(timeout=5)
                        import sys as _sys
                        _sys.exit(0)
                    _login_last_ctrlc = now
                    _login_exit_window = True
                    if login_listener:
                        login_listener.stop()
                    print("\r\033[K" + C_ACCENT + "  再按一次 Ctrl+C 退出\033[0m", flush=True)
                    continue

            if not user_id:
                continue

            try:
                idx = int(user_id) - 1
                if 0 <= idx < len(ids):
                    user_id = ids[idx]
            except ValueError:
                pass

            identity = identity_mgr.resolve(user_id)
            if identity:
                _apply_login(user_id, identity)
            else:
                print(f"  \033[31m用户 '{user_id}' 不存在\033[0m", flush=True)
                user_id = None
    except KeyboardInterrupt:
        now = time.time()
        if _login_exit_window or (now - _login_last_ctrlc < 5.0):
            print("\r\033[K" + C_ACCENT + "  再见\033[0m", flush=True)
            if login_listener:
                login_listener.stop()
            living.stop()
            thread.join(timeout=5)
            import sys as _sys
            _sys.exit(0)
        _login_last_ctrlc = now
        _login_exit_window = True
        if login_listener:
            login_listener.stop()
        print("\r\033[K" + C_ACCENT + "  再按一次 Ctrl+C 退出\033[0m", flush=True)
        # 重新进入登录循环
        user_id = None
        while not user_id:
            if _login_exit_window and time.time() - _login_last_ctrlc > 5.0:
                _login_exit_window = False
            try:
                user_id = input("  login: ").strip()
            except (KeyboardInterrupt, EOFError):
                now2 = time.time()
                if _login_exit_window or (now2 - _login_last_ctrlc < 5.0):
                    print("\r\033[K" + C_ACCENT + "  再见\033[0m", flush=True)
                    living.stop()
                    thread.join(timeout=5)
                    import sys as _sys
                    _sys.exit(0)
                _login_last_ctrlc = now2
                _login_exit_window = True
                print("\r\033[K" + C_ACCENT + "  再按一次 Ctrl+C 退出\033[0m", flush=True)
                continue
            if not user_id:
                continue
            try:
                idx = int(user_id) - 1
                if 0 <= idx < len(ids):
                    user_id = ids[idx]
            except ValueError:
                pass
            identity = identity_mgr.resolve(user_id)
            if identity:
                _apply_login(user_id, identity)
            else:
                print(f"  \033[31m用户 '{user_id}' 不存在\033[0m", flush=True)
                user_id = None

    # ── 停止登录 VoiceListener ──
    if login_listener:
        login_listener.stop()

    # ── 注意力门控 ──────────────────────────────
    attention_gate = None
    if body and body.ears and identity_mgr and ears_enabled:
        from xiaomei_brain.body.perception.attention_gate import AttentionGate

        sp_id = getattr(body.ears, 'speaker_id', None)
        if sp_id:
            attention_gate = AttentionGate(sp_id, identity_mgr, wake_words=[agent_name])
            attention_gate.set_current_user(user_id)
            living._attention_gate = attention_gate
            attention_gate.set_on_user_change(_switch_user)
            print(f"  \033[90m🚪 注意力门控已就绪（唤醒词：{agent_name}，对话超时：3分钟）\033[0m", flush=True)

    # ── 启动语音监听（能量 VAD 持续监听）─────────────
    voice_listener = None
    if body and body.ears:
        from xiaomei_brain.body.perception.voice_listener import VoiceListener

        def _on_voice(text: str, pcm: bytes, emotion: str) -> None:
            if getattr(living, '_suppress_voice', False):
                return
            if not getattr(living, '_ears_enabled', False):
                return

            # 注意力门控
            if attention_gate:
                should_pass, target_user = attention_gate.process(text, pcm, emotion)
                logger = logging.getLogger(__name__)
                logger.warning("_on_voice attention: should_pass=%s target_user=%s", should_pass, target_user)
                if not should_pass:
                    return
                if target_user and target_user != attention_gate.current_user_id:
                    _switch_user(target_user)

            if not getattr(living, '_chatting', False):
                with _stream_lock:
                    print(f"\n  🎙  \033[90m{text}\033[0m", flush=True)
            living.put_message(
                text,
                source="voice",
                user_id=attention_gate.current_user_id if attention_gate else user_id,
                session_id=cli_session_id,
            )

        voice_listener = VoiceListener(body, on_speech=_on_voice)
        living._voice_listener = voice_listener
        if ears_enabled:
            if voice_listener.start():
                print(f"  \033[90m👂 语音监听已启动...\033[0m", flush=True)

    # 登录完成，重放登录期间缓冲的主动输出（仅当前用户）
    _login_done.set()
    with _stream_lock:
        own, others = [], []
        for content, uid in _pending_proactive:
            if uid == user_id or not uid or uid == "global":
                own.append(content)
            else:
                others.append((content, uid))
        _pending_proactive[:] = others
    for content in own:
        _render_proactive(content)

    _exiting = False  # 防止退出阶段重复触发
    _DOUBLE_PRESS_WINDOW = 2.0
    _last_interrupt = 0.0
    _in_exit_window = False  # 第一次 Ctrl+C 后跳过 status/分隔线
    _skip_separator = False  # 命令触发了新消息时，跳过本轮分隔线（_run_react 会打印）

    def _do_exit(reason: str = "再见") -> None:
        """退出：保存关键状态，通知 living 线程停止，等待清理后退出。

        living 线程是非 daemon，主线程退出前会等它完成 _on_stop() 清理。
        全程捕获 KeyboardInterrupt，任何阶段 Ctrl+C 都直接 os._exit(0)，
        防止漏到 main() → sys.exit(0) 卡在非 daemon 线程上。
        """
        import os as _os
        nonlocal _exiting
        if _exiting:
            return
        _exiting = True

        try:
            # \033[1A 上移一行（覆盖 "再按 Ctrl+C 退出"），\r\033[K 清到行尾
            print(f"\r\033[K\033[1A\r\033[K{C_ACCENT}  {reason}\033[0m", flush=True)

            # 主线程保存关键状态
            if voice_listener:
                voice_listener.stop()
            em = getattr(living, '_expression_monitor', None)
            if em:
                em.stop()
            # 立即释放摄像头硬件（cv2.VideoCapture 不在 daemon 线程退出时自动释放）
            body = getattr(living, 'body', None)
            if body and body.eyes and body.eyes._device:
                body.eyes._device.close()
            if living.drive:
                living.drive.save()
            if living.purpose:
                living.purpose.save()

            # 通知 living 线程停止并等待清理
            living.stop()
            thread.join(timeout=10)
        except KeyboardInterrupt:
            # 任何阶段 Ctrl+C → 直接强制退出，不等待
            _os._exit(0)

        # 清理 PID 文件
        from xiaomei_brain.cli.lifecycle import remove_pid_file
        remove_pid_file(agent_id)

        # living 线程正常退出 → 优雅退出（走 atexit，保存 readline 历史）
        # living 线程超时/被中断 → 强制退出，避免 _shutdown 死等
        if not thread.is_alive():
            import sys as _sys
            _sys.exit(0)
        else:
            logger = logging.getLogger(__name__)
            logger.warning("living 线程未退出，强制终止")
            _os._exit(0)

    def _handle_clarify_if_needed() -> bool:
        """处理 clarify 请求（如果有）。返回 True 表示处理了请求。"""
        from xiaomei_brain.tools.builtin.clarify import poll_clarify_request, answer_clarify_request
        req = poll_clarify_request()
        if req is None:
            return False
        question = req.get("question", "")
        choices = req.get("choices")
        print()
        print(f"  ❓ {question}")
        if choices:
            for i, c in enumerate(choices, 1):
                print(f"     {i}. {c}")
            print(f"     {len(choices) + 1}. 其他（请输入你的答案）")
            print()
        try:
            response = input("  > ").strip()
        except (KeyboardInterrupt, EOFError):
            response = ""
        answer_clarify_request(response)
        return True

    while living.is_running:
        try:
            # 第一次 Ctrl+C 后跳过 status/分隔线，保持界面干净
            # 命令触发了新消息（如 /l）也跳过，_run_react 会打印分隔线
            if not _in_exit_window and not _skip_separator:
                status = _status_line(living)
                if status:
                    print(f"\n\033[90m{status}\033[0m", flush=True)
                try:
                    bar_w = os.get_terminal_size().columns
                except Exception:
                    bar_w = 78
                print("\033[90m" + "─" * bar_w + "\033[0m")
            _skip_separator = False
            # 超时自动重置退出窗口，防止误触一次 Ctrl+C 后永久生效
            if _in_exit_window and time.time() - _last_interrupt > 5.0:
                _in_exit_window = False
            first_line = input(PROMPT)
            msg = _read_multiline(first_line)
            _in_exit_window = False

            msg = msg.strip()
            if msg.lower() in ("exit", "quit", "stop"):
                _do_exit("正在停止...")
            if not msg:
                continue

            # /image <path> [text] — 发送图片
            images = []
            if msg.startswith("/image "):
                parts = msg[7:].strip()
                space_idx = parts.find(" ")
                if space_idx > 0:
                    img_path = parts[:space_idx]
                    text = parts[space_idx:].strip()
                else:
                    img_path = parts
                    text = ""
                images.append(img_path)
                msg = text or "请看这张图片"
                print(f"[图片] {img_path}")

            if msg.startswith("/"):
                from xiaomei_brain.cli.local_commands import execute_local_command

                command_result = execute_local_command(
                    living,
                    msg,
                    user_id=user_id or "cli-user",
                    session_id=cli_session_id,
                    identity_mgr=identity_mgr,
                )
                if command_result.handled:
                    if command_result.output:
                        print(f"\n{command_result.output}", flush=True)
                    if command_result.user_id:
                        user_id = command_result.user_id
                        if attention_gate:
                            attention_gate.set_current_user(user_id)
                    if command_result.session_id:
                        cli_session_id = command_result.session_id
                    if command_result.user_id or command_result.session_id:
                        restored = living.load_fresh_tail(
                            cli_session_id,
                            user_id=user_id or "cli-user",
                        )
                        if hasattr(living, '_attention') and living._attention:
                            living._attention.preload_loaded(
                                f"session:{cli_session_id}", restored,
                            )
                        if hasattr(living, '_router') and living._router:
                            living._router.register_peer(
                                peer_type="human",
                                peer_id=user_id or "cli-user",
                                channel="cli",
                                session_id=cli_session_id,
                                output_type="cli",
                                output_target="stdout",
                                priority=10,
                            )
                    _skip_separator = True
                    continue

            gw = getattr(living, '_gateway_inbound', None)
            if gw:
                from xiaomei_brain.gateway.inbound import RawMessage
                result = gw.accept(RawMessage(
                    content=msg, source="human", channel="cli",
                    peer_id=user_id or "cli-user", peer_type="human",
                    images=images, session_id=cli_session_id,
                ))
                if hasattr(result, 'reason'):
                    if getattr(result, 'silent', False):
                        pass  # EMPTY / HANDLED — 不打扰用户
                    else:
                        print(f"\n[Gateway] 消息被拒绝: {result.reason}", flush=True)
            else:
                living.put_message(msg, images=images, session_id=cli_session_id)

            from xiaomei_brain.tools.builtin.clarify import _clarify_request_ready

            if living._clarify_listening.wait(timeout=3):
                while living._clarify_listening.is_set():
                    if _clarify_request_ready.wait(timeout=1):
                        _handle_clarify_if_needed()

        except (KeyboardInterrupt, EOFError):
            # 清掉当前行（❯ 提示符），不残留
            print("\r\033[K", end="", flush=True)
            now = time.time()
            if _in_exit_window or (now - _last_interrupt < _DOUBLE_PRESS_WINDOW):
                _do_exit("再见")
            _last_interrupt = now
            _in_exit_window = True
            living.cancel()
            print(C_ACCENT + "  再按一次 Ctrl+C 退出\033[0m", flush=True)
            continue


# ── CLI 入口 ─────────────────────────────────────────────

def cmd_run(args: list[str]) -> None:
    """`xiaomei-brain run` 命令入口。

    Args:
        args: sys.argv 中 "run" 之后的参数列表
    """
    parser = argparse.ArgumentParser(
        prog="xiaomei-brain run",
        description="启动并交互式运行 Agent",
    )
    parser.add_argument("agent_id", nargs="?", default="xiaomei", help="Agent ID")
    parser.add_argument("--cli", action="store_true", default=True, help="CLI 交互模式（默认）")
    parser.add_argument(
        "--headless",
        action="store_true",
        help="后台服务模式：不登录、不读取终端输入",
    )
    parser.add_argument("-n", "--no-consciousness", action="store_true", help="无意识模式")
    parser.add_argument("--legacy", action="store_true", help="旧版上下文模式")
    parser.add_argument("--port", "-p", type=int, default=0, help="通讯端口（0=自动, -1=禁用）")
    parser.add_argument(
        "-v",
        "--verbose",
        action="store_true",
        help="在终端显示 INFO 级别运行日志",
    )
    parsed = parser.parse_args(args)

    agent_id = parsed.agent_id

    # ── 日志配置 ──────────────────────────────────────────────
    logging.basicConfig(
        level=logging.DEBUG,
        format="%(asctime)s [%(name)s] %(levelname)s %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
        stream=sys.stderr,
    )
    # Console output stays concise by default. Verbose only changes the
    # terminal handler; the file handler below still follows logging.level.
    console = logging.getLogger().handlers[0]
    console.removeFilter(_show_dream_progress)
    console.setLevel(logging.INFO if parsed.verbose or not parsed.headless else logging.WARNING)
    if not parsed.verbose and not parsed.headless:
        console.addFilter(_show_dream_progress)

    agent_log_dir = os.path.expanduser(f"~/.xiaomei-brain/{agent_id}/logs")
    os.makedirs(agent_log_dir, exist_ok=True)

    # 文件日志级别：跟随 config.json 的 logging.level，默认 INFO
    try:
        from xiaomei_brain.base.config import Config
        _cfg = Config.from_json()
        _file_level = getattr(logging, _cfg.log_level.upper(), logging.INFO)
    except Exception:
        _file_level = logging.INFO

    _file_handler = logging.FileHandler(os.path.join(agent_log_dir, "agent.log"), encoding="utf-8")
    _file_handler.setLevel(_file_level)
    _file_handler.setFormatter(logging.Formatter(
        "%(asctime)s [%(name)s] %(levelname)s %(message)s", datefmt="%Y-%m-%d %H:%M:%S"
    ))
    logging.getLogger().addHandler(_file_handler)

    # 压制第三方库 DEBUG 噪音
    for _noisy in ["markdown_it", "httpx", "httpcore", "urllib3", "asyncio"]:
        logging.getLogger(_noisy).setLevel(logging.WARNING)

    from xiaomei_brain.llm.client import set_log_agent as _set_llm_log
    from xiaomei_brain.consciousness.goal_manager import set_log_agent as _set_intent_log
    _set_llm_log(agent_id)
    _set_intent_log(agent_id)

    _hist_path = os.path.join(agent_log_dir, "cli_history")
    if _readline is not None:
        if os.path.exists(_hist_path):
            try:
                _readline.read_history_file(_hist_path)
            except Exception:
                pass
        atexit.register(lambda p=_hist_path: _readline.write_history_file(p))

    # ── PID 锁：防止重复启动 ─────────────────────────────────
    from xiaomei_brain.cli.lifecycle import write_pid_file, read_pid_file
    existing = read_pid_file(agent_id)
    if existing:
        print(f"\033[31m[错误] agent '{agent_id}' 已在运行 (PID {existing['pid']})。"
              f"请先停止或等待退出后再启动。\033[0m")
        sys.exit(1)
    write_pid_file(agent_id)

    # ── 验证 agent ──────────────────────────────────────────
    manager = AgentManager()
    available = [a.id for a in manager.list()]
    if agent_id not in available:
        print(f"\033[31m[错误] agent '{agent_id}' 不存在。可用: {', '.join(available)}\033[0m")
        sys.exit(1)

    # CLI and Desktop share one host-wide embedding process. Do not load a
    # private model inside every Agent process when the shared service is down.
    from xiaomei_brain.runtime_services.manager import LocalAIRuntimeError, LocalAIRuntimeManager
    embedding_runtime = LocalAIRuntimeManager()
    embedding_status = embedding_runtime.status("embedding")
    if embedding_status["state"] != "online":
        print("  → 正在启动共享向量服务…", flush=True)
    try:
        embedding_runtime.ensure_running("embedding")
    except LocalAIRuntimeError as exc:
        print(f"\033[31m[错误] 共享向量服务不可用：{exc}\033[0m")
        sys.exit(1)
    os.environ["XIAOMEI_EMBED_REMOTE_REQUIRED"] = "1"

    # ── 连接 Embedding（banner 之前，确保后续能力和记忆初始化可用）───
    from xiaomei_brain.base.config import Config as _Config
    from xiaomei_brain.base.shared_embedder import SharedEmbedder
    _emb_cfg = _Config.from_json()
    SharedEmbedder.get_or_create(model_name=_emb_cfg.embedding_model if _emb_cfg else "BAAI/bge-m3")

    # 获取 agent 名称（在 build 之前，避免 boot 信息夹在 banner 中间）
    agent_info = next(a for a in manager.list() if a.id == agent_id)
    agent_name = agent_info.name or agent_id

    from xiaomei_brain.cli.boot import boot_banner
    model = getattr(agent_info, 'model', '')
    extra = []
    if parsed.no_consciousness:
        extra.append("[无意识模式]")
    if parsed.legacy:
        extra.append("[Legacy 上下文模式]")
    boot_banner(
        agent_name=agent_name,
        agent_id=agent_id,
        model=model,
        extra_lines=extra or None,
    )

    agent = manager.build_agent(agent_id)

    # ── 通讯端口 ──────────────────────────────────────────
    comms_port = parsed.port
    if comms_port == 0:
        config_json = os.path.expanduser("~/.xiaomei-brain/config.json")
        if os.path.exists(config_json):
            try:
                import json
                with open(config_json) as f:
                    data = json.load(f)
                agents_cfg = data.get("xiaomei_brain", {}).get("agents", {})
                agent_cfg = agents_cfg.get(agent_id, {})
                comms_port = agent_cfg.get("comms_port", 0)
            except Exception:
                pass

    from xiaomei_brain.config.agent_config import load_agent_config
    agent_cfg = load_agent_config(agent_id)
    cfg = agent_cfg.consciousness
    cfg.living.comms_port = comms_port
    living = ConsciousLiving(agent, load_consciousness=not parsed.no_consciousness, config=cfg)

    # 音乐生成完成通知 → 推入 living 消息队列
    try:
        from xiaomei_brain.plugins.tools.music_minimax.tool import set_generation_callback
        def _on_music_done(filename: str, success: bool, message: str):
            living.put_message(message, source="system")
        set_generation_callback(_on_music_done)
    except Exception:
        pass

    # ── 上线标语 ──────────────────────────────────────────
    from xiaomei_brain.cli.boot import C_OK, C_DIM, BOLD, RESET, boot_sep
    si = living.consciousness.self_image if hasattr(living, 'consciousness') and living.consciousness else None
    name = si.being.name if si else agent_name

    parts = []
    ltm = getattr(agent, 'longterm_memory', None)
    if ltm:
        try:
            mem_count = ltm.count()
            parts.append(f"{mem_count} 条记忆")
        except Exception:
            pass
    purpose = getattr(living, 'purpose', None)
    if purpose:
        n_goals = len(getattr(purpose, 'goals', {}))
        if n_goals:
            parts.append(f"{n_goals} 个目标")
    essence = getattr(agent, 'essence', None)
    if essence:
        try:
            n_essence = essence.count()
            if n_essence:
                parts.append(f"{n_essence} 条底色")
        except Exception:
            pass

    tagline = f"{name}大脑系统已上线"
    if parts:
        tagline += f"，现有{' · '.join(parts)}"
    boot_sep(tagline)

    living.assemble_context = True
    living._show_prompt = False  # CLI 模式：主循环统一管理提示符

    if parsed.legacy:
        living.force_mode = "legacy"

    # ── 生命周期管理 ──────────────────────────────────────────
    from xiaomei_brain.cli.lifecycle import write_pid_file, setup_signal_handlers, remove_pid_file
    write_pid_file(agent_id)
    setup_signal_handlers(living)

    try:
        _run_agent(living, agent, agent_id, agent_name,
                   no_consciousness=parsed.no_consciousness,
                   legacy=parsed.legacy,
                   headless=parsed.headless)
    except FatalLLMError as e:
        ts = time.strftime("%H:%M:%S")
        print(f"\n\033[91m[FATAL] {ts} LLM API 致命错误，程序终止\033[0m", flush=True)
        print(f"\033[91m[FATAL] HTTP {e.status_code}: {e}\033[0m", flush=True)
        sys.exit(1)
