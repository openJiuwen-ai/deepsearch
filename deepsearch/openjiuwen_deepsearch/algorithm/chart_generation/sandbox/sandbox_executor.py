# -*- coding: UTF-8 -*-
# Copyright (c) Huawei Technologies Co., Ltd. 2025. All rights reserved.
"""
沙箱代码执行器 — 子进程隔离版

通过独立 Python 子进程执行 LLM 生成的代码，确保主进程的环境隔离与安全。

安全机制：
1. 进程隔离  — 代码在独立子进程中运行，崩溃 / 内存泄漏不影响主进程
2. 模块限制  — import hook 拦截危险模块（subprocess, shutil, ctypes 等）
3. 写入限制  — 仅允许向工作目录及系统临时目录写入文件；覆盖 open / io.open /
               os.open / os.remove 等删除改名类 os.* 接口（不只拦 builtins.open）
4. 读取限制  — 仅允许读取工作目录、临时目录、系统库目录等安全白名单路径
               禁止读取 /etc、/root、/home 等系统敏感路径
               白名单比较使用 realpath（而非 abspath），避免符号链接指到白名单外
5. 系统调用限制 — 禁用 os.system, os.popen, os.startfile, os.posix_spawn, os.fork
               等可执行外部命令的接口
6. 超时控制  — 执行超时自动 SIGKILL 终止子进程
7. HMAC 验证  — 使用 HMAC 签名验证结果文件完整性，防止子进程伪造输出
               文件路径由父进程预先确定，不从子进程 stdout 解析
8. 环境隔离  — 子进程使用最小化环境变量，防止敏感信息泄露
9. 输出脱敏  — stdout/stderr 过滤敏感信息，防止通过错误反馈链外传
10. 对象图隔离 — 用户命名空间内的可调用对象均为属性不可访问的代理，
               阻断 __self__/__globals__ 对象图回溯；注入的 os 为白名单
               代理视图，用户代码禁止 import os/sys/io/_io 与 __main__
11. 资源硬限制 — POSIX 下限制 CPU 时间 / 内存地址空间 / 单文件大小，
               禁止 core dump，超限由内核终止子进程
"""

import asyncio
import hashlib
import hmac
import json
import logging
import os
import re
import sys
import uuid
from typing import Any, Dict, List

_sandbox_logger = logging.getLogger(__name__)

# ════════════════════════════════════════════════════════════════
# 安全常量配置
# ════════════════════════════════════════════════════════════════

# 子进程运行所需的最小环境变量白名单
# 仅包含 Python 运行和科学计算库所需的关键变量
SAFE_ENV_WHITELIST: List[str] = [
    "PATH",
    "PYTHONPATH",
    "PYTHONHOME",
    "PYTHONIOENCODING",
    "LANG",
    "LC_ALL",
    "LC_CTYPE",
    "HOME",
    "TMP",
    "TMPDIR",
    "TEMP",
    "MPLCONFIGDIR",      # matplotlib 配置目录
    "OPENBLAS_NUM_THREADS",  # numpy 性能优化
    "OMP_NUM_THREADS",       # OpenMP 线程数
    # Windows 系统环境变量：matplotlib 的 Path.home() / get_configdir() 依赖这些变量
    "USERPROFILE",       # Windows 用户目录（C:\Users\Username）
    "HOMEDRIVE",         # Windows 主目录驱动器（C:）
    "HOMEPATH",          # Windows 主目录路径（\Users\Username）
    "APPDATA",           # Windows 应用数据目录
    "LOCALAPPDATA",      # Windows 本地应用数据目录
]

# 敏感信息匹配模式（用于脱敏 stdout/stderr）
SENSITIVE_PATTERNS: List[tuple] = [
    # API keys and tokens
    (re.compile(r'(api[_-]?key|apikey|token|secret|password|passwd|pwd|credential)[\s=:]+[^\s]+', re.IGNORECASE),
     r'\1=<REDACTED>'),
    # AWS credentials
    (re.compile(r'(aws[_-]?access[_-]?key[_-]?id|aws[_-]?secret[_-]?access[_-]?key)[\s=:]+[^\s]+', re.IGNORECASE),
     r'\1=<REDACTED>'),
    # Database URLs
    (re.compile(r'(postgres|mysql|mongodb|redis)://[^\s]+', re.IGNORECASE),
     r'\1://<REDACTED>@<REDACTED>'),
    # JWT tokens
    (re.compile(r'eyJ[a-zA-Z0-9_-]*\.eyJ[a-zA-Z0-9_-]*\.[a-zA-Z0-9_-]*'), '<JWT_REDACTED>'),
    # Private keys markers
    (re.compile(
        r'-----BEGIN\s+(RSA\s+|DSA\s+|EC\s+|OPENSSH\s+)?'
        r'PRIVATE\s+KEY-----[\s\S]*-----END\s+.*PRIVATE\s+KEY-----'
    ), '<PRIVATE_KEY_REDACTED>'),
]

RESTRICTED_MODULES = frozenset(
    {
        # 命令执行相关
        "subprocess",
        "shutil",
        "ctypes",
        "pty",
        "pexpect",
        "paramiko",
        "asyncio.subprocess",
        # 进程控制相关
        "signal",
        "multiprocessing",
        "threading",  # 可能被用于创建恶意线程
        # 网络/通信相关
        "socket",
        "http.server",
        "xmlrpc",
        "ftplib",
        "smtplib",
        "webbrowser",
        "telnetlib",
        "poplib",
        "imaplib",
        "nntplib",
        "urllib.request",  # 可用于下载恶意内容
        "requests",       # HTTP 客户端
        "aiohttp",
        # 代码执行相关
        "code",
        "codeop",
        "compileall",
        "exec",
        "builtins",  # 防止重新导入原始 builtins
        # 动态执行相关
        "pickle",     # pickle 可执行任意代码
        "shelve",
        "marshal",
        "importlib.util",  # 可用于动态导入
        # 文件系统危险操作
        "tempfile",   # 虽然我们允许临时目录，但不允许直接使用 tempfile 模块
        # 其他危险模块
        "gc",         # gc 可能影响内存管理
        "traceback",  # traceback.print_tb 可能泄露信息
        "dis",        # 反汇编模块
        # C 级后端模块：os / socket / subprocess / ctypes 的实际实现层。
        # 直接 import 可完全绕过上述 Python 层包装（posix.system 即原生
        # 系统调用，_posixsubprocess 可直接拉起子进程），必须一并禁入。
        "posix",             # os 的 POSIX 实现层
        "nt",                # os 的 Windows 实现层
        "_socket",           # socket 的 C 实现层
        "_posixsubprocess",  # subprocess 的 C 实现层
        "_ctypes",           # ctypes 的 C 实现层
    }
)

DEFAULT_EXEC_TIMEOUT = 120

_FONT_CANDIDATES = [
    os.path.join(os.path.dirname(__file__), "..", "fonts", "kt_font.ttf"),
    os.path.join(
        "openjiuwen_deepsearch", "algorithm", "chart_generation", "fonts", "kt_font.ttf"
    ),
]

# ────────────────────────────────────────────────────────────────
# Worker script — 在隔离子进程中执行，通过 stdin 注入
# ────────────────────────────────────────────────────────────────
_WORKER_SCRIPT = r'''
import sys, os, io, json, builtins, traceback, tempfile
import importlib, importlib.util, hashlib, hmac

_cfg = json.loads(os.environ["_SANDBOX_CFG"])
# 子进程短命：引导期即关闭自动 GC，循环垃圾随进程退出由操作系统回收。
import gc as _gc_mod
_gc_mod.disable()
_working_dir = os.path.abspath(_cfg["working_dir"])
_variables   = _cfg.get("variables", {})
_restricted  = frozenset(_cfg.get("restricted_modules", []))
_font_path   = _cfg.get("font_path", "")
_code_path   = _cfg["code_path"]
_chart_result_path = _cfg.get("chart_result_path", "")
_hmac_secret = _cfg.get("hmac_secret", "")

# ── 资源硬限制（POSIX）：CPU / 单文件大小 / core dump ─────────────
# 进程内限制不能替代 OS 级隔离，但能在逃逸发生时显著抬高代价：
# 超限由内核直接终止子进程（SIGXCPU / EFBIG）。
# Windows 没有 resource 模块，跳过（超时由父进程 SIGKILL 兜底）。
# 注意：RLIMIT_AS 在受信任库预加载完成后再设置（见 Phase 2）——
# numpy(OpenBLAS)/pandas/matplotlib 初始化可能保留超过 1GB 的虚拟
# 地址空间，过早设置会导致预加载 MemoryError（静默失败 → 出图失败）。
try:
    import resource as _resource_mod
except ImportError:
    _resource_mod = None
if _resource_mod is not None:
    _cpu_seconds = max(1, int(_cfg.get("exec_timeout_s", 120)))
    _fsize_bytes = 100 * 1024 * 1024      # 单个文件写入上限 100MB
    for _rlimit_id, _rlimit_value in (
        (getattr(_resource_mod, "RLIMIT_CPU", None), (_cpu_seconds, _cpu_seconds + 5)),
        (getattr(_resource_mod, "RLIMIT_FSIZE", None), (_fsize_bytes, _fsize_bytes)),
        (getattr(_resource_mod, "RLIMIT_CORE", None), (0, 0)),
    ):
        if _rlimit_id is not None:
            try:
                _resource_mod.setrlimit(_rlimit_id, _rlimit_value)
            except Exception:
                pass


def _is_restricted(name):
    """判断模块名是否被限制。

    _restricted 里既有顶层包名（socket），也有子模块名（asyncio.subprocess、
    urllib.request）。只比较 name.split(".")[0] 会让子模块条目永远匹配不上，
    例如 import asyncio.subprocess 可以拿到 create_subprocess_shell。
    这里按点分段前缀逐个比较。
    """
    parts = _name_parts(name)
    for _i in range(1, len(parts) + 1):
        if ".".join(parts[:_i]) in _restricted:
            return True
    return False


def _name_parts(name):
    return [p for p in str(name).split(".") if p]

# ════════════════════════════════════════════════════════════════
# Phase 1: 在无任何限制的环境下预加载所有受信任的科学计算库
#   matplotlib / numpy / pandas / seaborn 等库在初始化时会内部
#   import shutil, ctypes, signal 等模块；这些属于库的实现细节，
#   必须在安全限制激活之前完成加载。
#   每个库独立 try/except，避免一个失败导致后续库都跳过。
# ════════════════════════════════════════════════════════════════
import os as _os
_orig_open = builtins.open


def _warn_preload_failure(lib_name, exc):
    """预加载失败不再静默：记录到 stderr 便于排查（不影响继续执行）。"""
    print(f"[sandbox] warning: preload of '{lib_name}' failed: {exc!r}", file=sys.stderr)


try:
    import matplotlib
    matplotlib.use("Agg")
    import matplotlib.pyplot as plt
    from matplotlib import font_manager as _fm
    if _font_path and _os.path.isfile(_font_path):
        _fm.fontManager.addfont(_font_path)
        _font_name = _fm.FontProperties(fname=_font_path).get_name()
        plt.rcParams["font.family"] = _font_name
    matplotlib.rcParams["axes.unicode_minus"] = False
except Exception as _exc:
    _warn_preload_failure("matplotlib", _exc)

try:
    import numpy
except Exception as _exc:
    _warn_preload_failure("numpy", _exc)

try:
    import pandas
except Exception as _exc:
    _warn_preload_failure("pandas", _exc)

try:
    import seaborn
except Exception as _exc:
    _warn_preload_failure("seaborn", _exc)

# ════════════════════════════════════════════════════════════════
# Phase 2: 所有受信任库已加载完毕，现在激活安全限制
#   限制只约束后续执行的"用户代码"，不影响已加载的库内部逻辑。
# ════════════════════════════════════════════════════════════════

# ── 地址空间硬限制：预加载完成后再设置，避免误伤受信任库初始化 ──
# 上限不能硬编码：预加载完成后进程虚拟地址空间已因 OpenBLAS 线程池、
# matplotlib 字体缓存等预留接近甚至超过 1GB（Linux CI 实测预加载后
# VmSize 即逼近上限，固定值会让此后所有分配立刻 MemoryError，正常
# 出图全挂）。以预加载完成后的实际占用为基线加固定余量；读不到
# 基线的环境（非 Linux POSIX）退回宽松静态上限，拦截失控分配仍有效。
if _resource_mod is not None:
    _rlimit_as = getattr(_resource_mod, "RLIMIT_AS", None)
    if _rlimit_as is not None:
        _as_baseline = 0
        try:
            _page_size = os.sysconf("SC_PAGE_SIZE")
            with open("/proc/self/statm", "rb") as _statm:
                _as_baseline = int(_statm.read().split()[0]) * _page_size
        except Exception:
            _as_baseline = 0
        _as_headroom = 2 * 1024 * 1024 * 1024    # 渲染缓冲/字体缓存余量 2GB
        if _as_baseline > 0:
            _as_bytes = _as_baseline + _as_headroom
        else:
            _as_bytes = 6 * 1024 * 1024 * 1024  # 静态兜底上限 6GB
        try:
            _resource_mod.setrlimit(_rlimit_as, (_as_bytes, _as_bytes))
        except Exception as _exc:
            print(f"[sandbox] warning: setrlimit(RLIMIT_AS) failed: {_exc!r}", file=sys.stderr)


# ── Import restriction ──────────────────────────────────────────
# 限制判断必须发生在"模块名解析之后"：相对导入（".subprocess"）与
# "from pkg import submodule" 拿到的原始名字都不等于最终模块名，
# 只看原始字符串会漏掉 asyncio.subprocess 这类子模块条目。
_orig_import = builtins.__import__
_orig_import_module = importlib.import_module
_orig_eval = builtins.eval
_orig_exec = builtins.exec
_orig_compile = builtins.compile
_real_gcd_import = getattr(getattr(importlib, "_bootstrap", None), "_gcd_import", None)
_real_invalidate_caches = importlib.invalidate_caches

# 预加载完成后移除 sys.path 中的工作目录 / 空串 / 当前目录，防止用户代码往
# 工作目录写入 .py 文件后通过 import 加载从而绕过受限命名空间。
_cwd_real = os.path.realpath(os.getcwd())
_workdir_real = os.path.realpath(_working_dir)
if os.name == "nt":
    _cwd_real = os.path.normcase(_cwd_real)
    _workdir_real = os.path.normcase(_workdir_real)
_filtered_sys_path = []
for _sp in sys.path:
    if _sp in ("", "."):
        continue
    _sp_real = os.path.realpath(_sp)
    if os.name == "nt":
        _sp_real = os.path.normcase(_sp_real)
    if _sp_real in (_cwd_real, _workdir_real):
        continue
    _filtered_sys_path.append(_sp)
sys.path[:] = _filtered_sys_path
del _cwd_real, _workdir_real, _filtered_sys_path, _sp

# 捕获受信任库目录（stdlib + site-packages）与引导期已加载模块字典身份，
# 用于不依赖可伪造 globals 参数的真实调用帧鉴权。
_TRUSTED_ORIGIN_DIRS = []
_os_file_dir = os.path.dirname(getattr(_os, "__file__", "") or "")
if _os_file_dir and os.path.isdir(_os_file_dir):
    _rp = os.path.realpath(_os_file_dir)
    _TRUSTED_ORIGIN_DIRS.append(os.path.normcase(_rp) if os.name == "nt" else _rp)
try:
    import site as _site_mod
    for _sp_cand in list(_site_mod.getsitepackages() or ()) + [_site_mod.getusersitepackages()]:
        if _sp_cand and os.path.isdir(_sp_cand):
            _rp = os.path.realpath(_sp_cand)
            _TRUSTED_ORIGIN_DIRS.append(os.path.normcase(_rp) if os.name == "nt" else _rp)
except Exception:
    pass
_TRUSTED_ORIGIN_DIRS = tuple(dict.fromkeys(_TRUSTED_ORIGIN_DIRS))
del _os_file_dir

_REAL_SYS = sys
_REAL_GETFRAME = sys._getframe
_BOOTSTRAP_TRUSTED_DICT_IDS = set()
for _boot_mod in list(_REAL_SYS.modules.values()):
    if _boot_mod is not None:
        _boot_dict = getattr(_boot_mod, "__dict__", None)
        if isinstance(_boot_dict, dict):
            _BOOTSTRAP_TRUSTED_DICT_IDS.add(id(_boot_dict))
del _boot_mod, _boot_dict
# 守卫/转发帧只按不可伪造身份放行：code 对象 id + 代理层 globals 字典 id。
# 禁止按 co_name 字符串跳过——用户可将自己的回调命名为 _dispatch/_proxy_call
# 并借受信任库回调绕过栈帧鉴权（PR #510 检视意见）。
_INTERNAL_GUARD_CODE_IDS = set()
_PROXY_DISPATCH_DICT_IDS = set()


def _absolute_module_name(name, package=None, level=0):
    """把导入名解析成绝对模块名；解析失败时原样返回，交给 import 机制报错。"""
    _name = str(name)
    if not package:
        return _name
    if _name.startswith("."):
        try:
            return importlib.util.resolve_name(_name, package)
        except Exception:
            return _name
    if level:
        try:
            return importlib.util.resolve_name("." * level + _name, package)
        except Exception:
            return _name
    return _name


def _build_sanitized_exception(exc):
    """剥离异常上的 traceback 与上下文链，阻断 ``e.__traceback__.tb_frame.f_globals`` 逃逸。

    Python 帧对象携带 ``f_globals``，若用户代码 ``except PermissionError as e:`` 捕获
    沙箱守卫抛出的异常，可直接沿 ``e.__traceback__.tb_frame.f_globals`` 访问
    worker 模块的全局命名空间（含 ``_orig_open``、``sys``、真实 ``builtins``）。
    通过在安全闭包中执行异常清理并剥离因果链，同时为受保护代理调用在极简无敏命名
    空间中执行，使任何被用户代码捕获的异常均无法回溯到 worker 敏感全局字典。
    """
    _exc_type = type(exc)
    _msg = str(exc)
    try:
        _clean = _exc_type(_msg)
    except Exception:
        # 多参数构造的异常类（json.JSONDecodeError / UnicodeDecodeError /
        # SyntaxError 等）无法用单字符串重建：先按原始 args 全参重建保住
        # 类型与信息；仍失败再退化为 RuntimeError。重建本身抛 TypeError
        # 会让守卫失效并叠加出 SystemError。
        try:
            _clean = _exc_type(*exc.args)
        except Exception:
            _clean = RuntimeError("%s: %s" % (_exc_type.__name__, _msg))
    _clean.__cause__ = None
    _clean.__context__ = None
    _clean.__suppress_context__ = True
    return _clean


# ── C 级代理工厂 ────────────────────────────────────────────────
# 纯 Python 闭包代理存在无法修补的逃逸：类属性访问走 type.__getattribute__，
# 用户代码经 type(proxy).__call__.__closure__[0].cell_contents 即可取回真实
# 函数与 worker 全局（bot#207690304 / Ryan#1）。这里改用 ctypes.pythonapi
# 的 PyCFunction_NewEx 构造真正的 C 级可调用对象：
#   1. 真实目标函数只存在于 C 回调（_dispatch）的 Python 闭包链中，而该闭包
#      对象本身不暴露给任何用户可达对象；
#   2. 暴露给用户的代理，其 __call__ / __getattribute__ 是 __closure__ 为
#      None、__globals__ 仅含 C 级函数的极薄转发函数——即便用户用
#      int.__class__.__getattribute__ 绕过代理元类拿到它们，也只能看到一个
#      无敏感引用的转发层；
#   3. C 回调捕获目标函数的全部异常并替换为剥离 traceback 的干净异常，
#      因此异常回溯只含"用户帧 + 转发帧"，worker / 工厂帧永不进入
#      e.__traceback__（Ryan#2 修复）。
def _init_c_proxy_factory():
    import ctypes as _ct
    _keep = []

    class _PyMethodDef(_ct.Structure):
        _fields_ = [
            ("ml_name", _ct.c_char_p),
            ("ml_meth", _ct.c_void_p),
            ("ml_flags", _ct.c_int),
            ("ml_doc", _ct.c_char_p),
        ]

    _METH_VARARGS = 0x0001
    _METH_KEYWORDS = 0x0002
    _cb_type = _ct.PYFUNCTYPE(_ct.c_void_p, _ct.c_void_p, _ct.py_object, _ct.c_void_p)
    _api = _ct.pythonapi
    _PyCFunction_NewEx = _api.PyCFunction_NewEx
    _PyCFunction_NewEx.restype = _ct.py_object
    _PyCFunction_NewEx.argtypes = [_ct.POINTER(_PyMethodDef), _ct.py_object, _ct.py_object]
    _Py_IncRef = _api.Py_IncRef
    _Py_IncRef.restype = None
    _Py_IncRef.argtypes = [_ct.py_object]
    _cast = _ct.cast
    _py_object = _ct.py_object
    _c_void_p = _ct.c_void_p
    _byref = _ct.byref

    def _make_cfunc(py_fn, name=b"_sandbox_proxy"):
        def _dispatch(_self, args, kwargs_ptr):
            try:
                kw = _cast(kwargs_ptr, _py_object).value if kwargs_ptr else {}
                pair = (True, py_fn(*args, **kw))
            except BaseException as exc:
                try:
                    clean = type(exc)(str(exc))
                except Exception:
                    # 多参数构造的异常类按原始 args 全参重建；仍失败退化为
                    # RuntimeError 保留类型名与信息。若让重建异常逸出 ctypes
                    # 回调，用户只会看到 "returned NULL without setting an
                    # exception" 的 SystemError。
                    try:
                        clean = type(exc)(*exc.args)
                    except Exception:
                        clean = RuntimeError("%s: %s" % (type(exc).__name__, exc))
                clean.__cause__ = None
                clean.__context__ = None
                clean.__suppress_context__ = True
                pair = (False, clean)
            _Py_IncRef(pair)
            return id(pair)

        _INTERNAL_GUARD_CODE_IDS.add(id(_dispatch.__code__))
        cb = _cb_type(_dispatch)
        mdef = _PyMethodDef(
            name, _cast(cb, _c_void_p).value, _METH_VARARGS | _METH_KEYWORDS, None
        )
        cfunc = _PyCFunction_NewEx(_byref(mdef), None, None)
        # cb / mdef / _dispatch 必须与 cfunc 同生命周期，否则 C 函数指针悬空；
        # 仅保存在本闭包内，绝不进入用户可达命名空间。
        _keep.append((cb, mdef, _dispatch))
        return cfunc

    # 极薄转发层：__closure__ 恒为 None；__globals__ 仅含 C 级函数。
    # __builtins__ 必须显式置空并保留：帧对象在 globals 缺少 __builtins__ 时
    # 会回退到解释器真实 builtins，可经 e.__traceback__.tb_frame.f_builtins
    # 取回真实 eval（Ryan#2 修复）。
    _CALL_SRC = (
        "def _proxy_call(self, *args, **kwargs):\n"
        "    ok, val = _cf(*args, **kwargs)\n"
        "    if ok:\n"
        "        return val\n"
        "    raise val\n"
    )
    _GETATTR_SRC = (
        "def _proxy_getattr(self, name):\n"
        "    if name == '__class__' and _cls:\n"
        "        return _cls[0]\n"
        "    ok, val = _cf(name)\n"
        "    if ok:\n"
        "        return val\n"
        "    raise val\n"
    )

    # 代理元类：阻断 type(proxy).__call__ 等类属性回溯（__setattr__ 同理）。
    # 允许 __name__/__qualname__/__module__/__class__ 以维持 type() 基本可用。
    # 注意：class 语句经 LOAD_BUILD_CLASS 从帧的 f_builtins 取 __build_class__，
    # 因此必须放进 __builtins__ 字典而非 globals。
    _META_G = {
        "__builtins__": {"__build_class__": __build_class__},
        # type.__new__ 会从调用方 globals 读取 __name__ 作为 cls.__module__
        "__name__": "sandbox_proxy",
        "type": type,
        "PermissionError": PermissionError,
    }
    exec(
        "def _meta_getattribute(cls, name):\n"
        "    if name in ('__name__', '__qualname__', '__module__', '__class__'):\n"
        "        return type.__getattribute__(cls, name)\n"
        "    raise PermissionError(\"Class attribute access '%s' is not allowed "
        "on sandbox proxy types.\" % name)\n"
        "def _meta_readonly(*args, **kwargs):\n"
        "    raise PermissionError('Modifying sandbox proxy types is not allowed.')\n"
        "class _ProxyMeta(type):\n"
        "    __getattribute__ = _meta_getattribute\n"
        "    __setattr__ = _meta_readonly\n"
        "    __delattr__ = _meta_readonly\n",
        _META_G,
    )
    _ProxyMeta = _META_G["_ProxyMeta"]

    def _build_proxy_class(cls_name, call_fn, attr_fn):
        cf_call = _make_cfunc(call_fn, b"_sandbox_proxy_call")
        cf_attr = _make_cfunc(attr_fn, b"_sandbox_proxy_attr")
        cls_holder = []
        g_call = {"__builtins__": {}, "_cf": cf_call}
        g_attr = {"__builtins__": {}, "_cf": cf_attr, "_cls": cls_holder}
        _orig_exec(_CALL_SRC, g_call)
        _orig_exec(_GETATTR_SRC, g_attr)
        _INTERNAL_GUARD_CODE_IDS.add(id(g_call["_proxy_call"].__code__))
        _INTERNAL_GUARD_CODE_IDS.add(id(g_attr["_proxy_getattr"].__code__))
        _PROXY_DISPATCH_DICT_IDS.add(id(g_call))
        _PROXY_DISPATCH_DICT_IDS.add(id(g_attr))
        cls = _ProxyMeta(
            cls_name,
            (),
            {
                "__call__": g_call["_proxy_call"],
                "__getattribute__": g_attr["_proxy_getattr"],
            },
        )
        cls_holder.append(cls)
        return cls()

    def _make_opaque_callable(fn):
        def _attr_deny(name):
            # 无害元数据放行（staticmethod() 构造、类型检查等会探测它们）
            if name == "__isabstractmethod__":
                return False
            if name in ("__module__", "__doc__"):
                return None
            raise PermissionError(
                "Attribute access '%s' is not allowed on sandbox-wrapped callables." % name
            )

        return _build_proxy_class("_OpaqueCallable", fn, _attr_deny)

    def _make_value_proxy(values):
        def _call_deny(*args, **kwargs):
            raise PermissionError("This sandbox proxy object is not callable.")

        def _attr_lookup(name):
            try:
                return values[name]
            except KeyError:
                raise PermissionError(
                    "'%s' is not allowed in the sandbox (whitelisted proxy object)." % name
                ) from None

        return _build_proxy_class("_ValueProxy", _call_deny, _attr_lookup)

    def _make_mapping_proxy(real_mapping, is_blocked_fn, overrides=None):
        """构造非 dict 子类的 C 级只读映射代理，阻断 dict.__getitem__ 绕过。"""
        _overrides = overrides or {}
        cf_call = _make_cfunc(
            lambda *a, **kw: (_ for _ in ()).throw(
                PermissionError("This sandbox mapping proxy is not callable.")
            ),
            b"_sandbox_map_call",
        )

        def _get_item(key):
            if is_blocked_fn(key):
                raise _build_sanitized_exception(
                    ImportError(f"Access to module '{key}' is blocked in sandbox.")
                ) from None
            if key in _overrides:
                return _overrides[key]
            return real_mapping[key]

        def _contains(key):
            if is_blocked_fn(key):
                return False
            return bool(key in real_mapping)

        def _safe_get(key, default=None):
            if is_blocked_fn(key):
                return default
            if key in _overrides:
                return _overrides[key]
            return real_mapping.get(key, default)

        def _safe_keys():
            return tuple(k for k in list(real_mapping.keys()) if not is_blocked_fn(k))

        def _safe_len():
            return len(_safe_keys())

        def _safe_iter():
            return iter(_safe_keys())

        _methods = {
            "get": _make_opaque_callable(_safe_get),
            "keys": _make_opaque_callable(_safe_keys),
        }

        def _attr_lookup(name):
            try:
                return _methods[name]
            except KeyError:
                raise PermissionError(
                    "'%s' is not allowed on sandbox mapping proxy." % name
                ) from None

        cf_attr = _make_cfunc(_attr_lookup, b"_sandbox_map_attr")
        cf_getitem = _make_cfunc(_get_item, b"_sandbox_map_getitem")
        cf_contains = _make_cfunc(_contains, b"_sandbox_map_contains")
        cf_len = _make_cfunc(_safe_len, b"_sandbox_map_len")
        cf_iter = _make_cfunc(_safe_iter, b"_sandbox_map_iter")

        cls_holder = []
        g_call = {"__builtins__": {}, "_cf": cf_call}
        g_attr = {"__builtins__": {}, "_cf": cf_attr, "_cls": cls_holder}
        g_getitem = {"__builtins__": {}, "_cf": cf_getitem}
        g_contains = {"__builtins__": {}, "_cf": cf_contains}
        g_len = {"__builtins__": {}, "_cf": cf_len}
        g_iter = {"__builtins__": {}, "_cf": cf_iter}
        _orig_exec(_CALL_SRC, g_call)
        _orig_exec(_GETATTR_SRC, g_attr)
        _orig_exec(
            "def _proxy_getitem(self, key):\n"
            "    ok, val = _cf(key)\n"
            "    if ok:\n"
            "        return val\n"
            "    raise val\n",
            g_getitem,
        )
        _orig_exec(
            "def _proxy_contains(self, key):\n"
            "    ok, val = _cf(key)\n"
            "    if ok:\n"
            "        return val\n"
            "    raise val\n",
            g_contains,
        )
        _orig_exec(
            "def _proxy_len(self):\n"
            "    ok, val = _cf()\n"
            "    if ok:\n"
            "        return val\n"
            "    raise val\n",
            g_len,
        )
        _orig_exec(
            "def _proxy_iter(self):\n"
            "    ok, val = _cf()\n"
            "    if ok:\n"
            "        return val\n"
            "    raise val\n",
            g_iter,
        )
        for _g_dict, _fn_name in (
            (g_call, "_proxy_call"),
            (g_attr, "_proxy_getattr"),
            (g_getitem, "_proxy_getitem"),
            (g_contains, "_proxy_contains"),
            (g_len, "_proxy_len"),
            (g_iter, "_proxy_iter"),
        ):
            _INTERNAL_GUARD_CODE_IDS.add(id(_g_dict[_fn_name].__code__))
            _PROXY_DISPATCH_DICT_IDS.add(id(_g_dict))
        cls = _ProxyMeta(
            "_ReadOnlyModulesProxy",
            (),
            {
                "__call__": g_call["_proxy_call"],
                "__getattribute__": g_attr["_proxy_getattr"],
                "__getitem__": g_getitem["_proxy_getitem"],
                "__contains__": g_contains["_proxy_contains"],
                "__len__": g_len["_proxy_len"],
                "__iter__": g_iter["_proxy_iter"],
            },
        )
        cls_holder.append(cls)
        return cls()

    return _make_opaque_callable, _make_value_proxy, _make_mapping_proxy


_make_opaque_callable, _make_value_proxy, _make_mapping_proxy = _init_c_proxy_factory()
# ctypes 仅在工厂构造期需要，之后从 sys.modules 移除（用户 import 另有拦截）。
for _c_proxy_mod_name in ("ctypes", "_ctypes"):
    sys.modules.pop(_c_proxy_mod_name, None)
del _c_proxy_mod_name


def _deny_restricted_module(name):
    raise _build_sanitized_exception(
        ImportError(f"Importing '{name}' is not allowed in the code sandbox.")
    ) from None


# 用户命名空间额外禁入的模块：真实 os / sys / io 模块的元属性
# （__spec__、__loader__、sys.modules['__main__'] 等）可被用来绕过沙箱
# 内的其它限制；__main__ 即 worker 引导脚本，其全局命名空间内含原始
# open、真实 builtins 等敏感引用；_frozen_importlib* / _imp / zipimport
# 是导入机制 C 级实现层。预加载的第三方库内部仍会自由使用 os/sys/io，
# 因此该限制只对用户代码生效——判定依据是真实调用帧 f_globals 的对象
# 身份（引导期捕获的模块字典集合 / 注册表 + 可信来源目录），而非任何
# 可被用户伪造的 globals 参数（详见 _trusted_caller_frame）。
_USER_EXTRA_RESTRICTED = frozenset({
    "os", "sys", "io", "_io", "__main__",
    "_frozen_importlib", "_frozen_importlib_external", "_imp", "zipimport",
})
_USER_EXTRA_DOTTED = frozenset({
    "importlib._bootstrap",
    "importlib._bootstrap_external",
    "importlib.machinery",
})
_INJECTED_SAFE_TOP_MODULES = frozenset({"json", "math", "re", "matplotlib", "numpy", "pandas", "seaborn"})
_SANDBOX_USER_MARKER = "__sandbox_user_code__"
_SANDBOX_RUNTIME = {}


def _is_user_extra_restricted(absolute_name):
    _parts = _name_parts(absolute_name)
    if not _parts:
        return False
    if _parts[0] in _USER_EXTRA_RESTRICTED:
        return True
    for _i in range(1, len(_parts) + 1):
        if ".".join(_parts[:_i]) in _USER_EXTRA_DOTTED:
            return True
    return False


def _is_trusted_origin(path):
    if not path or not isinstance(path, str):
        return False
    if path in ("built-in", "frozen") or path.startswith("<frozen "):
        return True
    _rp = os.path.realpath(path)
    if os.name == "nt":
        _rp = os.path.normcase(_rp)
    return any(_rp == _d or _rp.startswith(_d + os.sep) for _d in _TRUSTED_ORIGIN_DIRS)


def _is_trusted_caller_globals(g):
    if not isinstance(g, dict):
        return False
    if id(g) in _BOOTSTRAP_TRUSTED_DICT_IDS:
        return True
    _mname = g.get("__name__")
    if not isinstance(_mname, str) or not _mname or _mname == _SANDBOX_USER_MARKER:
        return False
    _mod = _REAL_SYS.modules.get(_mname)
    if _mod is None or getattr(_mod, "__dict__", None) is not g:
        return False
    _spec = getattr(_mod, "__spec__", None)
    _origin = getattr(_spec, "origin", None) if _spec is not None else getattr(_mod, "__file__", None)
    if _is_trusted_origin(_origin):
        _BOOTSTRAP_TRUSTED_DICT_IDS.add(id(g))
        return True
    return False


def _trusted_caller_frame():
    """返回经真实调用栈验证的系统或库调用帧，拒绝时返回 None。

    帧跳过只认不可伪造的身份标识——守卫函数 code 对象 id 与代理转发层
    globals 字典 id（见 _INTERNAL_GUARD_CODE_IDS / _PROXY_DISPATCH_DICT_IDS），
    绝不按 co_name 字符串匹配：用户可把自己的回调命名为 _dispatch/_proxy_call
    等（如 FuncFormatter(_dispatch)），受信任库回调该函数时若按名字跳过，
    攻击者帧会被误当内部帧放行（PR #510 检视意见修复）。
    沙箱用户帧（co_filename == "<sandbox>"）在跳过之前优先判定；
    任何未识别帧一律按不可信处理（fail-closed）。
    """
    try:
        _f = _REAL_GETFRAME(1)
    except ValueError:
        return None
    while _f is not None:
        if _f.f_code.co_filename == "<sandbox>":
            return None
        if (
            id(_f.f_code) in _INTERNAL_GUARD_CODE_IDS
            or id(_f.f_globals) in _PROXY_DISPATCH_DICT_IDS
        ):
            _f = _f.f_back
            continue
        return _f if _is_trusted_caller_globals(_f.f_globals) else None
    return None


def _check_user_import(absolute_name, fromlist=None, enforce=False):
    """用户代码额外禁入模块校验（不信任可伪造的 globals 参数）。

    ``enforce=True`` 用于无调用方信息的用户命名空间专用入口（_user_import /
    importlib.import_module），无条件按用户代码校验；``enforce=False`` 用于
    真实 builtins 的 __import__ 代理（_safe_import），受信任库内部 import
    放行，用户帧（含经真实模块 __builtins__ 转发来的伪造 globals 调用）
    一律施加额外禁入名单。
    """
    if enforce or _trusted_caller_frame() is None:
        if _is_user_extra_restricted(absolute_name):
            _deny_restricted_module(absolute_name)
        for _item in fromlist or ():
            if isinstance(_item, str) and _item and _item != "*":
                _sub = absolute_name + "." + _item
                if _is_user_extra_restricted(_sub):
                    _deny_restricted_module(_sub)


def _check_import_target(absolute_name, fromlist=None):
    """按绝对模块名校验导入目标，含 fromlist 里的包成员。"""
    if _is_restricted(absolute_name):
        _deny_restricted_module(absolute_name)
    for _item in fromlist or ():
        if isinstance(_item, str) and _item and _item != "*":
            if _is_restricted(absolute_name + "." + _item):
                _deny_restricted_module(absolute_name + "." + _item)


def _safe_import(name, globals=None, locals=None, fromlist=(), level=0):
    _pkg = None
    if level and isinstance(globals, dict):
        _pkg = globals.get("__package__") or globals.get("__name__")
    _absolute_name = _absolute_module_name(name, _pkg, level)
    _check_user_import(_absolute_name, fromlist=fromlist, enforce=False)
    _check_import_target(_absolute_name, fromlist)
    return _orig_import(name, globals, locals, fromlist, level)


builtins.__import__ = _make_opaque_callable(_safe_import)


def _build_safe_importlib_proxy():
    return _make_value_proxy({
        "__name__": "importlib",
        "import_module": importlib.import_module,
        "invalidate_caches": _make_opaque_callable(_real_invalidate_caches),
    })


def _user_import(name, globals=None, locals=None, fromlist=(), level=0):
    """用户命名空间专用导入入口（无条件用户级校验）。

    该函数只挂在用户命名空间的 ``__import__``（globals 注入 + 受限
    builtins dict），不挂在真实 builtins 模块上，因此经它触发的导入
    必然来自用户代码（含用户 exec 出的子命名空间——子命名空间的
    ``__builtins__`` 指向同一个受限 dict）。不再依赖 ``__name__`` 沙箱
    标记：用户代码可任意改写自身 globals 的 ``__name__``（或显式传入
    伪造 globals），按标记判定会被 ``__name__='x'; import os`` 绕过。
    """
    _pkg = None
    if level and isinstance(globals, dict):
        _pkg = globals.get("__package__") or globals.get("__name__")
    _absolute_name = _absolute_module_name(name, _pkg, level)
    _parts = _name_parts(_absolute_name)
    _check_user_import(_absolute_name, fromlist=fromlist, enforce=True)
    _check_import_target(_absolute_name, fromlist)
    if _parts and _parts[0] == "importlib":
        # importlib 仅开放 import_module / invalidate_caches 顶层白名单，
        # 其余未放行子模块（如 importlib.metadata / resources / reload）显式拒绝，
        # 避免导入"成功"却被静默替换为父级代理导致后续属性访问才报错。
        if len(_parts) > 1:
            _deny_restricted_module(_absolute_name)
        for _item in fromlist or ():
            if isinstance(_item, str) and _item and _item not in (
                "import_module", "invalidate_caches", "__name__"
            ):
                _deny_restricted_module(f"importlib.{_item}")
    _mod = _orig_import(name, globals, locals, fromlist, level)
    # importlib 仅暴露白名单接口（import_module/invalidate_caches），阻断
    # importlib._bootstrap / _bootstrap_external / sys / reload。
    if _parts and _parts[0] == "importlib":
        return _build_safe_importlib_proxy()
    # 若用户导入的是已注入的科学计算或标准库模块（如 import matplotlib.pyplot as plt / import json），
    # 返回其白名单代理视图，防止通过 import 重新拿回带 plt.sys / __spec__ 的真实模块对象。
    if _parts and _parts[0] in _INJECTED_SAFE_TOP_MODULES:
        _proxy_builder = _SANDBOX_RUNTIME.get("build_safe_module_proxy")
        if _proxy_builder is not None:
            if not fromlist:
                return _proxy_builder(
                    sys.modules.get(_parts[0], _mod), _parts[0]
                )
            return _proxy_builder(_mod, _absolute_name)
    # 新导入的模块也做字典清理：模块属性引用的真实 sys / 受限模块
    # 是既有的对象图逃逸通道（bot#207690317 修复）。
    for _i in range(len(_parts), 0, -1):
        _parent_mod = sys.modules.get(".".join(_parts[:_i]))
        if _parent_mod is not None:
            _sanitize_module_dict(_parent_mod)
    return _mod


def _safe_import_module(name, package=None):
    _absolute_name = _absolute_module_name(name, package)
    _check_user_import(_absolute_name, enforce=True)
    _check_import_target(_absolute_name)
    if _real_gcd_import is not None:
        _level = 0
        _sname = str(name)
        if _sname.startswith("."):
            if not package:
                raise TypeError(
                    "the 'package' argument is required to perform "
                    f"a relative import for {_sname!r}"
                )
            for _ch in _sname:
                if _ch != ".":
                    break
                _level += 1
        _mod = _real_gcd_import(_sname[_level:], package, _level)
    else:
        _mod = _orig_import_module(name, package)
    # 注意：importlib.import_module 也被受信任库（如 matplotlib 的 backend 加载）
    # 内部调用，这里绝不能返回代理视图——库代码对模块对象有真实调用约定
    # （type(x)(...)、hasattr 等），代理会破坏渲染路径。白名单代理只由
    # _user_import 提供给用户命名空间。
    _parts = _name_parts(_absolute_name)
    for _i in range(len(_parts), 0, -1):
        _parent_mod = sys.modules.get(".".join(_parts[:_i]))
        if _parent_mod is not None:
            _sanitize_module_dict(_parent_mod)
    return _mod


importlib.import_module = _make_opaque_callable(_safe_import_module)


def _find_spec_guarded(fullname, path=None, target=None):
    # __main__ 是 worker 引导脚本自身，其全局命名空间内含原始 open、
    # 真实 builtins 等敏感引用，禁止用户代码以任何方式导入。
    if fullname == "__main__" or _is_restricted(fullname):
        _deny_restricted_module(fullname)
    return None


class _RestrictedModuleFinder:
    """兜底守卫：import 系统解析出的每个绝对模块名都要过一遍限制名单。

    __import__ / import_module 两个入口之外，还有 "from pkg import sub"、
    importlib 内部按绝对名补全等路径；meta_path 是它们共同的必经点，
    因此把判断集中在这里，再做前缀匹配。
    find_spec 以 C 级代理暴露：拒绝导入时的 ImportError 经 C 边界剥离
    traceback，import 机制帧与守卫帧不会出现在用户可捕获的异常上。
    """

    find_spec = _make_opaque_callable(_find_spec_guarded)


sys.meta_path.insert(0, _RestrictedModuleFinder)

# ── sys.modules cleanup and encapsulation ───────────────────────────
# Phase 1 可能已经预加载了某些危险模块（如 ctypes，某些库内部使用）
# 需要从 sys.modules 中移除并封装，防止用户代码通过 sys.modules 访问
_dangerous_loaded_modules = []
for _mod_name in ['ctypes', '_ctypes', 'subprocess', 'shutil', 'pickle', 'marshal']:
    if _mod_name in sys.modules:
        _dangerous_loaded_modules.append((_mod_name, sys.modules[_mod_name]))
        del sys.modules[_mod_name]

# 封装 sys.modules，防止用户代码直接访问危险模块
def _deny_module_access(key):
    raise ImportError(f"Access to module '{key}' is blocked in sandbox.")


# 类定义放在剥离全部 worker 引用的最小命名空间中执行：__getitem__ 抛出的
# ImportError 的 traceback 帧可见 f_globals 仅有 C 级代理与 frozenset 数据，
# 无法经 e.__traceback__.tb_frame.f_globals 回溯 worker 全局（Ryan#2 修复）。
# 导入机制（importlib._bootstrap / _bootstrap_external）自己也通过真实
# sys.modules 读写模块注册表，必须放行受限条目；区分方式按调用帧
# f_globals 对象身份对照引导期捕获的 importlib._bootstrap* 真实模块字典
# （不再依赖可伪造的 __name__ 字符串）。
_trusted_importlib_ids = frozenset(
    id(_m.__dict__)
    for _k in (
        "_frozen_importlib",
        "_frozen_importlib_external",
        "importlib._bootstrap",
        "importlib._bootstrap_external",
    )
    for _m in (_REAL_SYS.modules.get(_k),)
    if _m is not None
)
_safe_machinery_checker_globals = {
    "__builtins__": {},
    "id": id,
    "_getframe": _REAL_GETFRAME,
    "_trusted_importlib_ids": _trusted_importlib_ids,
}
_orig_exec(
    "def _machinery_ok():\n"
    "    try:\n"
    "        f = _getframe(2)\n"
    "    except ValueError:\n"
    "        return False\n"
    "    return id(f.f_globals) in _trusted_importlib_ids\n",
    _safe_machinery_checker_globals,
)
_machinery_ok = _safe_machinery_checker_globals["_machinery_ok"]

_safe_modules_dict_globals = {
    "__builtins__": {
        "__build_class__": __build_class__,
        "staticmethod": staticmethod,
        "range": range,
        "len": len,
    },
    "__name__": "sandbox_proxy",
    "dict": dict,
    "str": str,
    "_restricted": _restricted,
    "_user_extra_restricted": _USER_EXTRA_RESTRICTED,
    "_user_extra_dotted": _USER_EXTRA_DOTTED,
    "_deny": _make_opaque_callable(_deny_module_access),
    "_machinery_ok": _machinery_ok,
}
_orig_exec(
    """
def _is_restricted_name(name):
    parts = [p for p in str(name).split(".") if p]
    if not parts:
        return False
    if parts[0] in _user_extra_restricted:
        return True
    for i in range(1, len(parts) + 1):
        prefix = ".".join(parts[:i])
        if prefix in _restricted or prefix in _user_extra_dotted:
            return True
    return False


class _SafeModulesDict(dict):
    \"\"\"安全的 sys.modules 包装器，阻止用户访问危险模块与 worker 自身（__main__）\"\"\"

    @staticmethod
    def _blocked(key):
        return key == "__main__" or key == "builtins" or _is_restricted_name(key)

    def __getitem__(self, key):
        if self._blocked(key) and not _machinery_ok():
            _deny(key)
        return dict.__getitem__(self, key)

    def get(self, key, default=None):
        if self._blocked(key) and not _machinery_ok():
            return default
        return dict.get(self, key, default)

    def __contains__(self, key):
        if self._blocked(key) and not _machinery_ok():
            return False
        return dict.__contains__(self, key)
""",
    _safe_modules_dict_globals,
)
_SafeModulesDict = _safe_modules_dict_globals["_SafeModulesDict"]

# 创建安全包装的 sys.modules
_safe_modules = _SafeModulesDict(sys.modules)
sys.modules = _safe_modules

# 清理临时变量，防止用户代码通过 inspect.getsource() 等方式访问
del _dangerous_loaded_modules
del _SafeModulesDict
del _safe_modules
del _trusted_importlib_ids

# ── Preloaded modules security encapsulation ───────────────────────
# 预加载模块在安全限制激活前加载，可能包含危险的入口点。
# 尝试对预加载模块进行安全封装，禁用可能导致命令执行的功能。
# matplotlib: switch_backend() 可加载其他 backend，可能执行代码
# pandas: eval() 可执行任意表达式
# numpy: ctypeslib 可调用 C 函数
try:
    import matplotlib.pyplot as _plt_ref
    import matplotlib.backends as _backends
    # 安全 backend 白名单：只允许非交互式 backend
    # Agg 系列是纯图像渲染 backend，不会打开 GUI 窗口或执行系统命令
    _SAFE_BACKENDS = frozenset(['agg', 'module://backend_interagg', 'module://matplotlib_backend_interagg'])

    # 获取原始的 switch_backend 函数
    _orig_switch_backend = _plt_ref.switch_backend

    def _safe_switch_backend(name=None):
        """安全的 backend 切换：只允许非交互式 backend"""
        # 如果没有指定 name，使用默认行为（通常是检查当前 backend）
        if name is None:
            return _orig_switch_backend(name)
        # 检查 backend 名称是否在安全白名单中
        backend_name = name.lower() if isinstance(name, str) else str(name).lower()
        if backend_name in _SAFE_BACKENDS or backend_name.replace('module://', '') in _SAFE_BACKENDS:
            return _orig_switch_backend(name)
        # 危险 backend：GUI backend 可能执行系统命令或打开窗口
        raise PermissionError(
            f"matplotlib backend '{name}' is not allowed in sandbox. "
            f"Only non-interactive backends ({_SAFE_BACKENDS}) are permitted."
        )
    _plt_ref.switch_backend = _make_opaque_callable(_safe_switch_backend)

    # 禁用 ion/ioff 交互模式切换（防止意外交互行为）
    # 这些替换值均以 C 级代理暴露，真实函数 __globals__（worker 全局）不可达。
    _plt_ref.ion = _make_opaque_callable(lambda: None)
    _plt_ref.ioff = _make_opaque_callable(lambda: None)
    # 禁用 show()（虽然是 Agg backend，但防止意外调用）
    _plt_ref.show = _make_opaque_callable(lambda *a, **kw: None)
except Exception:
    pass

try:
    import pandas as _pd_ref
    # 禁用 pd.eval()，防止执行任意表达式
    def _blocked_eval(*a, **kw):
        raise PermissionError("pandas.eval() is not allowed in sandbox.")
    _pd_ref.eval = _make_opaque_callable(_blocked_eval)
    # 禁用 pd.DataFrame.query() 的 parser='python' 模式
    # 通过覆盖默认 parser 参数实现限制。
    # query 是实例方法，必须以函数（描述符）形式替换才能正确绑定 self；
    # 函数在剥离 worker 引用的最小命名空间中定义，避免
    # DataFrame.query.__globals__ 暴露 worker 全局。
    _original_query = _pd_ref.DataFrame.query
    _query_guard_globals = {
        "__builtins__": {},
        "str": str,
        "_original_query": _original_query,
    }
    exec(
        "def _safe_query(self, expr, **kwargs):\n"
        "    kwargs['parser'] = 'numexpr' if 'numexpr' in "
        "str(_original_query.__code__.co_varnames) else 'pandas'\n"
        "    return _original_query(self, expr, **kwargs)\n",
        _query_guard_globals,
    )
    _pd_ref.DataFrame.query = _query_guard_globals["_safe_query"]
except Exception:
    pass

try:
    import numpy as _np_ref
    # 禁用 numpy.ctypeslib 相关功能（防止调用 C 函数）
    if hasattr(_np_ref, 'ctypeslib'):
        _np_ref.ctypeslib = None
except Exception:
    pass

# ── File write restriction ──────────────────────────────────────
_write_dirs = [_working_dir, os.path.abspath(tempfile.gettempdir())]
# 获取用户目录（Windows 兼容）
try:
    _home_dir = os.path.expanduser("~")
    if _home_dir and os.path.isdir(_home_dir):
        _home_cache = os.path.join(_home_dir, ".cache")
        if os.path.isdir(_home_cache):
            _write_dirs.append(os.path.abspath(_home_cache))
except Exception:
    pass  # Windows 系统可能无法获取 home 目录，跳过

# ── File read restriction ──────────────────────────────────────
# 安全读取路径白名单：只允许读取工作目录、临时目录、系统库目录等
_read_dirs = [_working_dir, os.path.abspath(tempfile.gettempdir())]
# 添加 matplotlib 配置目录（Windows 兼容）
try:
    _home_dir = os.path.expanduser("~")
    if _home_dir and os.path.isdir(_home_dir):
        _home_cache = os.path.join(_home_dir, ".cache")
        if os.path.isdir(_home_cache):
            _read_dirs.append(os.path.abspath(_home_cache))
except Exception:
    pass  # Windows 系统可能无法获取 home 目录，跳过
# 添加 Python 标准库路径（允许 import 加载模块）
# 注意：不把整个 sys.prefix 加入白名单 —— 那会把 Python 安装目录下的
# bin/share/etc 等全部暴露给用户代码；标准库目录由 os.__file__ 精确覆盖，
# 第三方库目录由下方 getsitepackages 覆盖。
_stdlib_paths = []
# os.__file__ 指向标准库目录
if hasattr(os, '__file__') and os.__file__:
    _stdlib_paths.append(os.path.abspath(os.path.dirname(os.__file__)))
for _p in _stdlib_paths:
    if os.path.isdir(_p) and _p not in _read_dirs:
        _read_dirs.append(_p)
# 添加第三方库安装路径（允许 import matplotlib/numpy/pandas 等）
_site_packages = []
try:
    import site
    _site_packages = site.getsitepackages()
except Exception:
    pass
for _p in _site_packages:
    if os.path.isdir(_p):
        _abs_p = os.path.abspath(_p)
        if _abs_p not in _read_dirs:
            _read_dirs.append(_abs_p)
# 允许读取字体资产（只读）
# matplotlib 的字体是在渲染阶段才按需打开的（fontManager 懒加载），而不是在
# Phase 1 导入库时。只放行 kt_font.ttf 自身的目录会让默认字体、数学字体与
# fontconfig 缓存全部读不到，parse/渲染直接失败，而上层又把它当成"没有图"。
_font_dirs = []
if _font_path:
    _font_dirs.append(os.path.dirname(_font_path))
try:
    import matplotlib as _mpl_ref_fonts
    _font_dirs.append(os.path.join(_mpl_ref_fonts.get_data_path(), "fonts"))
except Exception:
    pass
if os.name == "nt":
    _windir = os.environ.get("WINDIR") or os.environ.get("SystemRoot") or r"C:\Windows"
    _font_dirs.append(os.path.join(_windir, "Fonts"))
    _local_appdata = os.environ.get("LOCALAPPDATA")
    if _local_appdata:
        # 用户安装的字体（Windows 10+ 允许无管理员权限装字体）
        _font_dirs.append(os.path.join(_local_appdata, "Microsoft", "Windows", "Fonts"))
else:
    _font_dirs.extend([
        "/usr/share/fonts",
        "/usr/local/share/fonts",
        os.path.expanduser("~/.fonts"),
        os.path.expanduser("~/.local/share/fonts"),
    ])
for _font_dir in _font_dirs:
    if not _font_dir:
        continue
    _abs_font_dir = os.path.abspath(_font_dir)
    if os.path.isdir(_abs_font_dir) and _abs_font_dir not in _read_dirs:
        _read_dirs.append(_abs_font_dir)

def _real(_p):
    """解析出真实目标路径：展开符号链接后再做平台归一化。

    abspath 只做字符串拼接、不展开符号链接，因此"先 os.symlink("/etc", "d")，
    再 open("d/hostname")"这类两行代码即可让 abspath 落在工作目录内从而放行，
    而内核跟随符号链接后实际打开的是 /etc/hostname。白名单必须比较 realpath。

    返回值保留入参的路径类型（str / bytes）：路径协议允许 bytes，若这里用
    ``str()`` 归一化再交给 open()，``os.open(b"data.txt")`` 会真的创建一个名为
    ``b'data.txt'`` 的文件——被校验的目标和实际写入的目标变成两个对象。
    """
    _path = os.fspath(_p)
    if isinstance(_path, bytes):
        # bytes 相对路径不能用 str 类型的 cwd 拼接（TypeError: Can't mix
        # strings and bytes），先按 bytes 形式的 cwd 补全。
        _path = os.path.join(os.getcwdb(), _path)
    _rp = os.path.realpath(os.path.abspath(_path))
    return os.path.normcase(_rp) if os.name == "nt" else _rp


def _real_entry(_p):
    """解析"目录项"本身：只展开父目录的符号链接，保留最后一段不跟随。

    删除/改名/建目录等操作作用于目录项而不是它指向的文件：``os.remove("link")``
    删除的是链接本身。若这里也做 realpath，就会变成删除链接指向的目标；
    而完全不解析父目录又会让 ``..`` 或父级链接把操作带到白名单外。
    """
    _path = os.fspath(_p)
    if isinstance(_path, bytes):
        _path = os.path.join(os.getcwdb(), _path)
    _parent, _name = os.path.split(_path)
    _real_parent = _real(_parent if _parent else os.curdir)
    return os.path.join(_real_parent, _name)


# 白名单目录本身也按真实路径归一化（macOS 的 tmpdir、Windows 的大小写/8.3 名）
_write_dirs = [_real(_d) for _d in _write_dirs]
_read_dirs = [_real(_d) for _d in _read_dirs]

_high_risk_paths = [
    "/etc", "/root", "/home", "/var/log", "/var/lib",
    "/proc", "/sys", "/dev", "/run", "/opt",
    "/usr/share", "/usr/local/etc",
]


def _is_under(_abs, _dirs):
    return any(_abs == d or _abs.startswith(d + os.sep) for d in _dirs)


def _deny_read(_abs, file):
    for _risk in _high_risk_paths:
        if _abs.startswith(_risk + "/") or _abs == _risk:
            raise PermissionError(
                f"Reading system path '{file}' is not allowed in sandbox. "
                f"Possible security violation detected."
            )
    raise PermissionError(
        f"Reading '{file}' is not allowed. "
        f"Sandbox reads restricted to safe directories."
    )


def _check_write(file, what="Writing"):
    """写入/删除类操作统一校验：只允许工作目录与临时目录。"""
    _abs = _real(file)
    if not _is_under(os.fsdecode(_abs), _write_dirs):
        raise PermissionError(
            f"{what} to '{os.fsdecode(file)}' is not allowed. "
            f"Sandbox writes restricted to: {_write_dirs}"
        )
    return _abs


def _check_write_entry(file, what="Writing"):
    """写目录项（删除/改名/建目录）的校验：只展开父目录，保留最后一段。"""
    _abs = _real_entry(file)
    if not _is_under(os.fsdecode(_abs), _write_dirs):
        raise PermissionError(
            f"{what} to '{os.fsdecode(file)}' is not allowed. "
            f"Sandbox writes restricted to: {_write_dirs}"
        )
    return _abs


def _check_read(file):
    """读取类操作统一校验，返回解析后的真实路径。"""
    _abs = _real(file)
    _key = os.fsdecode(_abs)
    if not _is_under(_key, _read_dirs):
        _deny_read(_key, os.fsdecode(file))
    return _abs


def _bind_path_call(_fn_name, _pos_names, _kwonly_names, _required_names, _args, _kwargs):
    """按被包装函数的真实参数名绑定实参。

    只按位置下标取 path 会漏掉 `os.remove(path=...)`、`os.rename(src=..., dst=...)`、
    `open(file=...)` 这类关键字调用：参数在 kwargs 里，下标取不到，守卫等于
    直接放行。这里先做参数绑定，取不到目标路径的调用形式一律拒绝，
    不把未校验的调用转交给底层。
    """
    _allowed = set(_pos_names) | set(_kwonly_names)
    if len(_args) > len(_pos_names):
        raise PermissionError(
            f"{_fn_name}() called with too many positional arguments; "
            f"the target path cannot be verified in the sandbox."
        )
    _unknown = [k for k in _kwargs if k not in _allowed]
    if _unknown:
        raise PermissionError(
            f"{_fn_name}() got unsupported argument(s) {_unknown}; "
            f"the target path cannot be verified in the sandbox."
        )
    _bound = {}
    for _i, _value in enumerate(_args):
        _bound[_pos_names[_i]] = _value
    for _key, _value in _kwargs.items():
        if _key in _bound:
            raise TypeError(
                f"{_fn_name}() got multiple values for argument '{_key}'"
            )
        _bound[_key] = _value
    # dir_fd 类参数会把相对路径解析到别的目录，无法校验，直接拒绝
    for _fd_name in ("dir_fd", "src_dir_fd", "dst_dir_fd"):
        if _bound.get(_fd_name) is not None:
            raise PermissionError(
                f"{_fn_name}({_fd_name}=...) is not allowed in the sandbox."
            )
    for _name in _required_names:
        if _name not in _bound:
            raise TypeError(f"{_fn_name}() missing required argument: '{_name}'")
    return _bound


def _safe_open(file, mode="r", buffering=-1, encoding=None, errors=None,
               newline=None, closefd=True, opener=None):
    try:
        # 已经拿到的文件描述符不是路径，无法也不需要在路径层面校验
        if isinstance(file, int):
            return _orig_open(file, mode, buffering, encoding, errors, newline, closefd)
        if opener is not None:
            # opener 可以忽略传入路径、直接返回任意 fd，校验不到真实目标
            raise PermissionError("open(opener=...) is not allowed in the sandbox.")
        if any(m in mode for m in ("w", "a", "x", "+")):
            # 写入限制：只允许写入工作目录和临时目录；校验与打开使用同一路径
            _target = _check_write(file)
        elif "r" in mode:
            # 读取限制：只允许读取安全白名单路径
            # 允许读取不存在的文件（后续操作会自然报错），但禁止读取敏感路径
            _target = _check_read(file)
        else:
            _target = _real(file)
        return _orig_open(_target, mode, buffering, encoding, errors, newline, closefd)
    except BaseException as _exc:
        raise _build_sanitized_exception(_exc) from None


# 守卫函数一律经 C 级代理暴露：真实函数 __globals__ / __closure__ 不可达，
# 且异常经 C 边界剥离 traceback，worker 帧不出现在用户可捕获的异常上
#（Ryan#2 修复）。
builtins.open = _make_opaque_callable(_safe_open)
# pathlib.Path.open / Path.read_text / Path.write_text 都走 io.open，
# 只包 builtins.open 会留下 os.open + io.open 两条绕过路径。
io.open = _make_opaque_callable(_safe_open)

# _io 是 io 的 C 实现模块，"import _io" 可直接取到未包装的 open；
# io.FileIO / _io.FileIO 是 open() 的底层类，也是同一能力的等价入口。
# 不一并打补丁，"import _io; _io.open('/etc/passwd')" 即可绕过读写白名单
# （F-005：文件限制必须覆盖所有等价入口）。
_orig_fileio = io.FileIO
try:
    import _io as _io_c_module
except ImportError:
    _io_c_module = None
else:
    _io_c_module.open = _make_opaque_callable(_safe_open)


def _safe_fileio(file, mode="r", closefd=True, opener=None):
    """FileIO 等价入口守卫：与 open / os.open 使用同一套读写白名单。"""
    try:
        if isinstance(file, int):
            # 文件描述符不携带路径信息；其来源（os.open / FileIO）均已受控
            return _orig_fileio(file, mode, closefd)
        if opener is not None:
            raise PermissionError("FileIO(opener=...) is not allowed in the sandbox.")
        if any(m in mode for m in ("w", "a", "x", "+")):
            _target = _check_write(file)
        else:
            _target = _check_read(file)
        return _orig_fileio(_target, mode, closefd)
    except BaseException as _exc:
        raise _build_sanitized_exception(_exc) from None


io.FileIO = _make_opaque_callable(_safe_fileio)
if _io_c_module is not None:
    _io_c_module.FileIO = _make_opaque_callable(_safe_fileio)


def _safe_open_code(path):
    """open_code 等价入口守卫：只读二进制打开，走同一读取白名单。

    io.open_code / _io.open_code（CPython 3.8+）不经过 open / io.FileIO，
    是 F-005 读取白名单之外的等价入口；io 虽禁止用户直接 import，但真实
    io 模块可经后续导入模块的属性链拿到（如 gzip.io / logging.io）。
    """
    try:
        _target = _check_read(path)
        return _orig_open(_target, "rb")
    except BaseException as _exc:
        raise _build_sanitized_exception(_exc) from None


io.open_code = _make_opaque_callable(_safe_open_code)
if _io_c_module is not None:
    _io_c_module.open_code = _make_opaque_callable(_safe_open_code)

_orig_os_open = _os.open
_WRITE_FLAGS = (
    getattr(_os, "O_WRONLY", 0) | getattr(_os, "O_RDWR", 0)
    | getattr(_os, "O_CREAT", 0) | getattr(_os, "O_APPEND", 0)
    | getattr(_os, "O_TRUNC", 0)
)


def _safe_os_open(path, flags, mode=0o777, *, dir_fd=None):
    """os.open 必须和 open 走同一套读写策略。

    builtins.open 只是 Python 层的一层包装：此前 os.open 完全没被拦截，可以
    以任意方式打开任意路径（读敏感文件、在仓库外写文件）。
    dir_fd 会把相对路径解析到别的目录，直接拒绝。
    """
    if dir_fd is not None:
        raise PermissionError("os.open(dir_fd=...) is not allowed in the sandbox.")
    if flags & _WRITE_FLAGS:
        _target = _check_write(path)
    else:
        _target = _check_read(path)
    return _orig_os_open(_target, flags, mode)


_os.open = _make_opaque_callable(_safe_os_open)

# 删除/改名/建目录等写操作同样受写入白名单约束：
# 否则 os.remove / os.rename 可以删掉或覆盖任意文件。
# 每个条目：(位置参数顺序, 仅关键字参数, 写路径参数, 读路径参数)
_PATH_OP_SPECS = {
    "remove": (("path",), ("dir_fd",), ("path",), ()),
    "unlink": (("path",), ("dir_fd",), ("path",), ()),
    "rmdir": (("path",), ("dir_fd",), ("path",), ()),
    "removedirs": (("name",), (), ("name",), ()),
    "mkdir": (("path", "mode"), ("dir_fd",), ("path",), ()),
    "makedirs": (("name", "mode", "exist_ok"), (), ("name",), ()),
    "truncate": (("path", "length"), (), ("path",), ()),
    "chmod": (("path", "mode"), ("dir_fd", "follow_symlinks"), ("path",), ()),
    "utime": (("path", "times"), ("ns", "dir_fd", "follow_symlinks"), ("path",), ()),
    "rename": (("src", "dst"), ("src_dir_fd", "dst_dir_fd"), ("src", "dst"), ()),
    "renames": (("old", "new"), (), ("old", "new"), ()),
    "replace": (("src", "dst"), ("src_dir_fd", "dst_dir_fd"), ("src", "dst"), ()),
    # symlink/link 的 src 是之后会被读取的真实目标：只校验 dst 等于允许在沙箱内
    # 挂一个指向 /etc 的链接，再 open("link/hostname") 即绕过读取白名单。
    "symlink": (("src", "dst", "target_is_directory"), ("dir_fd",), ("dst",), ("src",)),
    # link 的两个名字共享同一个 inode：src 只要可读就能在写目录里建出一个可写
    # 名字，进而改写只读资产（/usr/share 下的文件、字体等）。因此硬链接的源
    # 必须本身位于可写白名单内，不能只要求"可读"。
    "link": (("src", "dst"), ("src_dir_fd", "dst_dir_fd"), ("src", "dst"), ()),
}


# 该操作作用于目录项本身（不跟随最后一段的符号链接）还是其指向的目标。
# None 表示由 follow_symlinks 参数决定（chmod/utime）。
_FOLLOW_FINAL = {
    "remove": False,
    "unlink": False,
    "rmdir": False,
    "removedirs": False,
    "mkdir": False,
    "makedirs": False,
    "rename": False,
    "renames": False,
    "replace": False,
    "chmod": None,
    "utime": None,
}


def _make_path_guard(_fn_name, _orig_fn, _spec):
    _pos_names, _kwonly_names, _write_names, _read_names = _spec
    _required_names = tuple(_write_names) + tuple(_read_names)

    def _guarded(*a, **kw):
        try:
            _bound = _bind_path_call(
                _fn_name, _pos_names, _kwonly_names, _required_names, a, kw
            )
            _follow = _FOLLOW_FINAL.get(_fn_name, True)
            if _follow is None:
                _follow = _bound.get("follow_symlinks", True) is not False
            _check_write_fn = _check_write if _follow else _check_write_entry
            _resolved = {}
            for _name in _write_names:
                _resolved[_name] = _check_write_fn(_bound[_name], what=_fn_name)
            for _name in _read_names:
                _resolved[_name] = _check_read(_bound[_name])
            # 授权与操作必须落在同一个对象上：此前校验完用户给的字符串、底层再按
            # 原始参数重新解析，两步之间把路径换成指向白名单外的符号链接即可绕过。
            # 这里把校验得到的路径直接交给底层调用（目录项操作保留最后一段名字，
            # 只固定父目录），使"校验的对象"和"操作的对象"是同一个路径。
            _skip = set()
            # symlink 的 src 只是"以后再解析"的目标规格，改成绝对路径会改变链接语义。
            if _fn_name == "symlink":
                _skip.add("src")
            _new_a = list(a)
            for _i, _name in enumerate(_pos_names[:len(_new_a)]):
                if _name in _resolved and _name not in _skip:
                    _new_a[_i] = _resolved[_name]
            _new_kw = dict(kw)
            for _name, _value in _resolved.items():
                if _name in _new_kw and _name not in _skip:
                    _new_kw[_name] = _value
            return _orig_fn(*_new_a, **_new_kw)
        except BaseException as _exc:
            raise _build_sanitized_exception(_exc) from None

    _guarded.__name__ = _fn_name
    return _make_opaque_callable(_guarded)


for _fn_name, _spec in _PATH_OP_SPECS.items():
    _orig_fn = getattr(_os, _fn_name, None)
    if _orig_fn is not None:
        setattr(_os, _fn_name, _make_path_guard(_fn_name, _orig_fn, _spec))

# ── Dangerous os functions ──────────────────────────────────────
for _fn_name in (
    "system", "popen",
    "execl", "execle", "execlp", "execlpe",
    "execv", "execve", "execvp", "execvpe",
    "spawnl", "spawnle", "spawnlp", "spawnlpe",
    "spawnv", "spawnve", "spawnvp", "spawnvpe",
    "kill", "killpg",
    # 进程/程序启动：startfile 用系统默认程序打开目标（等于执行任意程序），
    # posix_spawn/fork 绕开 exec* 系列把命令跑起来
    "startfile", "posix_spawn", "posix_spawnp", "fork", "forkpty",
):
    if hasattr(_os, _fn_name):
        def _blocked(*a, _n=_fn_name, **kw):
            raise PermissionError(f"os.{_n}() is not allowed in the sandbox.")
        setattr(_os, _fn_name, _make_opaque_callable(_blocked))

# ════════════════════════════════════════════════════════════════
# Phase 3: 构建 exec 命名空间并执行用户代码
#   使用隔离命名空间和受限 builtins 执行用户代码，
#   防止访问沙箱内部变量和危险内置函数。
# ════════════════════════════════════════════════════════════════

# 保存原始 open 函数供 finally 块使用（在隔离命名空间外）
__sandbox_orig_open_ref__ = _orig_open

# ── 构建 exec 命名空间（先创建，供安全函数引用） ──────────────
_exec_namespace = {}

# ── 构建受限 builtins ──────────────────────────────────────────
_safe_builtins = {}

# 安全的内置函数白名单
_SAFE_BUILTINS_WHITELIST = frozenset([
    # 基本类型和转换
    'int', 'float', 'str', 'bool', 'list', 'dict', 'tuple', 'set', 'frozenset',
    'bytes', 'bytearray', 'complex', 'range', 'slice',
    # 数学和逻辑
    'abs', 'all', 'any', 'bin', 'chr', 'ord', 'divmod', 'hex', 'oct',
    'max', 'min', 'pow', 'round', 'sum', 'len', 'sorted', 'reversed',
    # 类型检查
    'isinstance', 'issubclass', 'type', 'callable', 'hasattr',
    # 迭代和生成器
    'iter', 'next', 'enumerate', 'zip', 'map', 'filter',
    # 字符串处理
    'format', 'repr', 'ascii', 'print',
    # 属性访问
    'getattr', 'setattr', 'delattr',
    # 常量
    'None', 'True', 'False', 'Ellipsis',
    # 异常（图表代码可能需要捕获）
    'Exception', 'ValueError', 'TypeError', 'KeyError', 'IndexError',
    'AttributeError', 'RuntimeError', 'StopIteration',
    'ZeroDivisionError', 'ArithmeticError', 'OverflowError', 'FloatingPointError',
    'OSError', 'IOError', 'LookupError', 'UnicodeError', 'NameError',
    'NotImplementedError', 'MemoryError', 'RecursionError',
    # 沙箱守卫本身以 PermissionError 拒绝越权访问，用户代码必须能捕获它
    'PermissionError',
])

# 从当前 builtins 中复制白名单函数
for _name in _SAFE_BUILTINS_WHITELIST:
    if hasattr(builtins, _name):
        _safe_builtins[_name] = getattr(builtins, _name)

# 使用安全封装的 open 和 __import__
_safe_builtins['open'] = builtins.open
# __import__ 用用户级守卫：任何经用户命名空间（含其 exec 子命名空间）
# 触发的 import 都无条件执行额外禁入名单校验，不依赖可被改写的
# __name__ 标记（详见 _user_import docstring）。
_safe_builtins['__import__'] = _user_import

# 禁用危险函数
def _blocked_builtin(*a, **kw):
    raise PermissionError("This built-in function is not allowed in sandbox.")
for _name in ['eval', 'exec', 'compile', 'breakpoint', 'input']:
    _safe_builtins[_name] = _blocked_builtin

# 安全的 globals/locals/dir/vars - 只返回用户命名空间
_safe_builtins['globals'] = lambda: dict(_exec_namespace)
_safe_builtins['locals'] = lambda: dict(_exec_namespace)
_safe_builtins['dir'] = lambda obj=None: sorted(_exec_namespace.keys()) if obj is None else [_n for _n in dir(obj) if not _n.startswith('_sandbox_')]
_safe_builtins['vars'] = lambda obj=None: dict(_exec_namespace) if obj is None else vars(obj) if hasattr(obj, '__dict__') else None

# ── 对象图回溯阻断：代理所有进入用户命名空间的可调用对象 ──────────
# 白名单复制的真实内置函数带有 __self__（指向真实 builtins 模块），
# Python 层包装函数带有 __globals__（指向 worker 全局命名空间，内含
# 原始 open、真实 builtins 等敏感引用）。不隔离这些属性，用户代码即可
# 通过 print.__self__.exec(...) 或 open.__globals__[...] 取回真实能力。
# 代理类在剥离全部引用的最小命名空间中定义，使代理自身方法的
# __globals__ 为空；实例的一切属性访问都被拒绝，仅保留调用语义
# （调用经类型槽分发，不经过实例属性查找）。
# 白名单函数统一在出口处一次性包装为 C 级不透明代理（_make_opaque_callable
# 已在 Phase 2 由 _init_c_proxy_factory 构造，见文件头部）：
# - 函数对象（内置函数 / Python 函数 / lambda）的 __self__/__globals__/
#   __closure__/__code__ 全部不可达；
# - 类型（int/str/dict/...）与异常类必须保留原样，否则 isinstance / except
#   匹配失效；None/True/False 等常量没有可回溯的属性；
# - 循环里所有值都是未包装的原始对象，无需跳过已包装项。
for _sb_name, _sb_value in list(_safe_builtins.items()):
    if callable(_sb_value) and not isinstance(_sb_value, type):
        _safe_builtins[_sb_name] = _make_opaque_callable(_sb_value)
del _sb_name, _sb_value

# 完成命名空间构建
_exec_namespace["__builtins__"] = _safe_builtins
# 用户命名空间打上沙箱标记：真实 builtins 的 _safe_import 据此对用户
# 代码施加额外禁入名单（深度防御；主守卫为注入的 __import__，见下）
_exec_namespace["__name__"] = _SANDBOX_USER_MARKER
# globals 级 __import__：import 语句优先查 globals 的 __import__，
# 用户改写 __name__ / 伪造 globals 都绕不过该守卫（F-001 审查修复）
_exec_namespace["__import__"] = _safe_builtins['__import__']
# 注册用户命名空间：供运行期识别用户命名空间对象（帧访问已 fail-closed，见 _guarded_getframe）
_SANDBOX_RUNTIME["exec_namespace"] = _exec_namespace

# 注入常用科学计算模块到隔离命名空间
# os 注入白名单代理视图而不是真实模块：真实 os 模块即使已补丁危险入口，
# 其 __spec__/__loader__ 等元属性仍可被用来绕过模块限制；代理只暴露
# 路径工具与少量安全属性，属性访问一律走白名单。
def _build_os_namespace_proxy():
    _os_mod = _REAL_SYS.modules.get("os") or _os
    if _os_mod is None:
        return None
    _os_path_values = {}
    for _path_name in (
        "join", "dirname", "basename", "abspath", "realpath", "normpath",
        "normcase", "split", "splitext", "splitdrive", "exists", "isfile",
        "isdir", "isabs", "islink", "getsize", "getmtime", "getctime",
        "getatime", "relpath", "commonpath", "expanduser", "expandvars",
    ):
        _path_attr = getattr(_os_mod.path, _path_name, None)
        if callable(_path_attr):
            _os_path_values[_path_name] = _make_opaque_callable(_path_attr)
    _os_values = {
        "sep": _os_mod.sep,
        "linesep": _os_mod.linesep,
        "curdir": _os_mod.curdir,
        "pardir": _os_mod.pardir,
        "extsep": _os_mod.extsep,
        "pathsep": _os_mod.pathsep,
        "name": _os_mod.name,
        # environ 以数据副本暴露（只含父进程筛选过的最小白名单变量）
        "environ": dict(_os_mod.environ),
        "getcwd": _make_opaque_callable(_os_mod.getcwd),
        "cpu_count": _make_opaque_callable(_os_mod.cpu_count),
        "getenv": _make_opaque_callable(_os_mod.getenv),
        "path": _make_value_proxy(_os_path_values),
    }
    return _make_value_proxy(_os_values)


# ── sys 模块安全 shim 与全模块字典清理 ──────────────────────────
# 用户代码可能经由任何真实模块属性（如 pathlib.Path.write_text.__globals__['sys']、
# plt.os）拿到真实 sys / 受限模块，再经 sys._getframe 沿帧链回溯 worker 全局
#（bot#207690317 / Ryan#2 修复）。策略是"替换"而非"删除"：受信任库在函数体内
# 大量使用 sys / os / io，直接删除会破坏渲染路径，替换则两全。
# _REAL_SYS / _REAL_GETFRAME / _REAL_CURRENT_FRAMES 已在 Phase 2 前部捕获。


def _guarded_getframe(depth=0):
    # 一律拒绝（fail-closed）：无法限制"拿到帧对象之后"的行为——用户帧的
    # f_back 链可以继续向外走到 worker 引导帧（持有 _orig_open、真实
    # builtins 等敏感全局），任何放行条件都只能校验链上已经过的部分。
    # 因此帧访问对用户代码必须整体关闭。
    raise PermissionError("sys._getframe() is not allowed in the sandbox.")


def _guarded_current_frames():
    # 同 _guarded_getframe：帧对象一旦交给用户即不可控，整体拒绝。
    raise PermissionError("sys._current_frames() is not allowed in the sandbox.")


def _guarded_current_exceptions():
    # Python 3.12+：异常对象携带 __traceback__.tb_frame，同样禁止返回。
    raise PermissionError("sys._current_exceptions() is not allowed in the sandbox.")


def _blocked_sys_trace(*args, **kwargs):
    raise PermissionError("sys.settrace()/setprofile() is not allowed in the sandbox.")


def _is_shim_module_blocked(key):
    if not isinstance(key, str):
        return True
    return key == "__main__" or key == "builtins" or _is_restricted(key) or _is_user_extra_restricted(key)


def _wrap_stdio_proxy(stream_obj):
    if stream_obj is None:
        return None
    _s_vals = {}
    for _mname in ("write", "writelines", "flush", "isatty"):
        _fn = getattr(stream_obj, _mname, None)
        if callable(_fn):
            _s_vals[_mname] = _make_opaque_callable(_fn)
    for _aname in ("encoding", "errors"):
        if hasattr(stream_obj, _aname):
            _s_vals[_aname] = getattr(stream_obj, _aname)
    return _make_value_proxy(_s_vals)


_SYS_MODULES_PROXY = _make_mapping_proxy(
    _REAL_SYS.modules,
    _is_shim_module_blocked,
    overrides={"importlib": _build_safe_importlib_proxy()},
)


def _build_sys_shim():
    """构建只暴露安全子集的 sys 代理视图（数据只读副本 + C 级守卫函数）。"""
    _values = {
        "argv": list(sys.argv),
        "byteorder": sys.byteorder,
        "maxsize": sys.maxsize,
        "version": sys.version,
        "version_info": sys.version_info,
        "hexversion": sys.hexversion,
        "api_version": sys.api_version,
        "platform": sys.platform,
        "executable": sys.executable,
        "prefix": sys.prefix,
        "base_prefix": sys.base_prefix,
        "exec_prefix": sys.exec_prefix,
        "base_exec_prefix": sys.base_exec_prefix,
        "dont_write_bytecode": sys.dont_write_bytecode,
        "builtin_module_names": sys.builtin_module_names,
        "copyright": sys.copyright,
        "float_info": sys.float_info,
        "int_info": sys.int_info,
        "flags": sys.flags,
        "implementation": sys.implementation,
        "warnoptions": tuple(sys.warnoptions),
        "tracebacklimit": getattr(sys, "tracebacklimit", None),
        "stdlib_module_names": frozenset(getattr(sys, "stdlib_module_names", ())),
        "platlibdir": getattr(sys, "platlibdir", ""),
        "thread_info": getattr(sys, "thread_info", None),
        "_xoptions": dict(getattr(sys, "_xoptions", {})),
        # path 为不可变 tuple 副本，modules 为 C 级只读非 dict 代理（无条件拦截），
        # 不暴露 path_hooks / meta_path / path_importer_cache / stdin 等可变或敏感状态。
        "path": tuple(sys.path),
        "modules": _SYS_MODULES_PROXY,
        "stdout": _wrap_stdio_proxy(sys.stdout),
        "stderr": _wrap_stdio_proxy(sys.stderr),
    }
    for _fn_name, _fn in (
        ("is_finalizing", sys.is_finalizing),
        ("excepthook", sys.excepthook),
        ("unraisablehook", getattr(sys, "unraisablehook", None)),
        ("displayhook", sys.displayhook),
        ("breakpointhook", _blocked_builtin),
        ("audit", sys.audit),
        ("intern", sys.intern),
        ("getfilesystemencoding", sys.getfilesystemencoding),
        ("getfilesystemencodeerrors", sys.getfilesystemencodeerrors),
        ("getdefaultencoding", sys.getdefaultencoding),
        ("getrecursionlimit", sys.getrecursionlimit),
        ("setrecursionlimit", sys.setrecursionlimit),
        ("getrefcount", sys.getrefcount),
        ("getsizeof", sys.getsizeof),
        ("exc_info", sys.exc_info),
        ("exception", getattr(sys, "exception", None)),
        ("exit", sys.exit),
        ("_getframe", _guarded_getframe),
        ("_current_frames", _guarded_current_frames),
        ("_current_exceptions", _guarded_current_exceptions),
        ("settrace", _blocked_sys_trace),
        ("setprofile", _blocked_sys_trace),
        ("call_tracing", _blocked_sys_trace),
        ("addaudithook", _blocked_sys_trace),
    ):
        if _fn is not None:
            _values[_fn_name] = _make_opaque_callable(_fn)
    return _make_value_proxy(_values)


_SYS_SHIM = _build_sys_shim()
_BLOCKING_MODULE_SHIM = _make_value_proxy({})

# 模块字典中指向这些受限模块的引用一律替换为全阻断代理；
# threading 为渲染路径所需（matplotlib 字体缓存），保留真实模块。
_DICT_BLOCK_TOPS = frozenset({
    "subprocess", "shutil", "ctypes", "socket", "multiprocessing", "tempfile",
    "signal", "pty", "pexpect", "paramiko", "webbrowser", "telnetlib", "poplib",
    "imaplib", "nntplib", "ftplib", "smtplib", "http", "xmlrpc", "pickle",
    "shelve", "marshal", "gc", "dis", "urllib",
    "_frozen_importlib", "_frozen_importlib_external", "_imp", "zipimport",
})
_DICT_BLOCK_FULL = frozenset({
    "urllib.request", "importlib.util",
    "importlib._bootstrap", "importlib._bootstrap_external", "importlib.machinery",
})


def _sanitize_module_dict(_mod):
    """清理单个模块字典：真实 sys 引用换为 shim，受限模块引用换为阻断代理，
    并剥离 __spec__.loader / __loader__ 以防经冻结导入器类方法回溯真实 sys。"""
    _d = getattr(_mod, "__dict__", None)
    if not isinstance(_d, dict):
        return
    for _attr in list(_d.keys()):
        _val = _d[_attr]
        if _attr in ("__spec__", "__loader__"):
            # loader 类定义在豁免清洗的 frozen 模块（_bootstrap/_bootstrap_external）
            # 中，其方法 __globals__ 含真实 sys（实测 logging.__spec__.loader
            # 路径可达）——剥离 loader 引用，spec 的 name/origin 等数据保留。
            if _attr == "__spec__" and _val is not None and hasattr(_val, "loader"):
                try:
                    _val.loader = None
                    continue
                except Exception:
                    pass
            _d[_attr] = None
            continue
        if _val is _REAL_SYS:
            _d[_attr] = _SYS_SHIM
        elif isinstance(_val, type(sys)):
            _vname = getattr(_val, "__name__", "")
            if _vname.split(".", 1)[0] in _DICT_BLOCK_TOPS or _vname in _DICT_BLOCK_FULL:
                _d[_attr] = _BLOCKING_MODULE_SHIM


def _sanitize_all_module_dicts():
    for _mod_name, _mod_obj in list(sys.modules.items()):
        if _mod_obj is None:
            continue
        # __main__ 是 worker 引导脚本自身：其代码（结果收集 / 进程退出等）
        # 依赖真实 sys，清洗会把引导逻辑自身打断，必须原样保留。
        if _mod_name == "__main__":
            continue
        # 导入机制自身的模块字典不能清理：_bootstrap._new_module 是
        # type(sys)(name)，sys 被替换成 shim 后 type(shim) 是代理类，
        # 所有新模块的创建都会抛 TypeError（受信任库经 importlib.import_module
        # 加载子模块的路径随即全断）。冻结导入器在 sys.modules 中的键名是
        # _frozen_importlib / _frozen_importlib_external（importlib._bootstrap
        # 仅是别名）；它们的字典已在引导期记入可信身份集合，且条目已被
        # _SafeModulesDict / shim modules 代理无条件拦截，用户不可触达。
        if _mod_name in ("_frozen_importlib", "_frozen_importlib_external", "zipimport") or (
            _mod_name.startswith("importlib._bootstrap")
        ):
            continue
        _sanitize_module_dict(_mod_obj)


# 真实 sys 的帧回溯 / 观测入口同样换成守卫版本（深度防御：即便用户经由未清理的
# 引用拿到真实 sys，也无法沿帧链走到 worker / 代理工厂帧）。
sys._getframe = _make_opaque_callable(_guarded_getframe)
sys._current_frames = _make_opaque_callable(_guarded_current_frames)
if hasattr(sys, "_current_exceptions"):
    sys._current_exceptions = _make_opaque_callable(_guarded_current_exceptions)
sys.settrace = _make_opaque_callable(_blocked_sys_trace)
sys.setprofile = _make_opaque_callable(_blocked_sys_trace)
if hasattr(sys, "call_tracing"):
    sys.call_tracing = _make_opaque_callable(_blocked_sys_trace)
if hasattr(sys, "addaudithook"):
    sys.addaudithook = _make_opaque_callable(_blocked_sys_trace)
if hasattr(sys, "monitoring"):
    sys.monitoring = _BLOCKING_MODULE_SHIM
_sanitize_all_module_dicts()


# 真实 builtins 上的 eval/exec/compile/breakpoint/input 也加上调用帧守卫，
# 防止用户经真实模块 __dict__['__builtins__'] 绕过 _safe_builtins 限制。
def _guarded_eval(source, globals=None, locals=None, /):
    caller = _trusted_caller_frame()
    if caller is None:
        raise PermissionError("eval() is not allowed in sandbox.")
    if globals is None:
        globals = caller.f_globals
        if locals is None:
            locals = caller.f_locals
    del caller
    return _orig_eval(source, globals, locals)


def _guarded_exec(source, globals=None, locals=None, /, *, closure=None):
    caller = _trusted_caller_frame()
    if caller is None:
        raise PermissionError("exec() is not allowed in sandbox.")
    if globals is None:
        globals = caller.f_globals
        if locals is None:
            locals = caller.f_locals
    del caller
    if closure is not None:
        return _orig_exec(source, globals, locals, closure=closure)
    return _orig_exec(source, globals, locals)


def _guarded_compile(source, filename, mode, flags=0, dont_inherit=False, optimize=-1, **kwargs):
    if _trusted_caller_frame() is None:
        raise PermissionError("compile() is not allowed in sandbox.")
    return _orig_compile(source, filename, mode, flags, dont_inherit, optimize, **kwargs)


builtins.eval = _make_opaque_callable(_guarded_eval)
builtins.exec = _make_opaque_callable(_guarded_exec)
builtins.compile = _make_opaque_callable(_guarded_compile)
builtins.breakpoint = _make_opaque_callable(_blocked_builtin)
builtins.input = _make_opaque_callable(_blocked_builtin)

# 模块级守卫函数同样只按 code 对象 id 注册跳过（不按 co_name）。
# 调用链：用户帧 -> _proxy_call -> _dispatch -> _safe_import -> _check_user_import
# -> _trusted_caller_frame；_dispatch 与 _proxy_* 帧已在代理工厂内注册。
for _guard_fn in (
    _trusted_caller_frame, _check_user_import, _safe_import,
    _guarded_eval, _guarded_exec, _guarded_compile,
):
    _INTERNAL_GUARD_CODE_IDS.add(id(_guard_fn.__code__))
del _guard_fn


def _build_safe_module_proxy(_mod_obj, _mod_name):
    """为预注入标准库与科学计算模块构建白名单属性代理视图。

    避免直接将真实模块对象（带 ``__spec__``/``__loader__``/``func.__globals__``）
    暴露给用户：
    - 可调用对象（非类）用 ``_make_opaque_callable`` 包装，阻断 ``__globals__`` /
      ``__closure__`` / traceback 帧回溯到真实模块命名空间（如 ``plt.plot.__globals__['sys']``）；
    - 子模块（如 ``matplotlib.pyplot``、``np.linalg`` 等）递归包装为代理；
    - 类、常量及非函数数据结构保持原有可用性；
    - 阻断一切对 ``sys``/``os``/``io``/``builtins``/``__spec__``/``__loader__`` 等元属性
      和敏感子模块属性的直接访问。
    """
    _blocked_attrs = {
        "__spec__", "__loader__", "__package__", "__file__", "__cached__",
        "__builtins__", "__dict__", "sys", "io", "_io", "builtins",
        "subprocess", "shutil", "socket", "ctypes", "importlib",
        "multiprocessing", "threading", "os",
    }
    _os_proxy = _build_os_namespace_proxy()

    def _wrap_mod(mod_obj, depth=0):
        if depth > 2:
            # 超过包装深度不得返回真实模块对象：__spec__ / __loader__ /
            # __dict__ 与模块内 os/sys 引用会随深度泄漏给用户，改返回
            # 全阻断代理（属性访问一律 PermissionError）。
            return _make_value_proxy({})
        _values = {}
        _mod_dict = getattr(mod_obj, "__dict__", None)
        if not isinstance(_mod_dict, dict):
            for _k in dir(mod_obj):
                if _k in _blocked_attrs or _k.startswith("__"):
                    continue
                try:
                    _v = getattr(mod_obj, _k)
                except Exception:
                    continue
                if callable(_v) and not isinstance(_v, type):
                    _values[_k] = _make_opaque_callable(_v)
                else:
                    _values[_k] = _v
            return _make_value_proxy(_values)

        for _k, _v in _mod_dict.items():
            if _k in _blocked_attrs:
                if _k == "os" and _os_proxy is not None:
                    _values[_k] = _os_proxy
                continue
            if _k.startswith("__") and _k not in ("__name__", "__doc__", "__version__"):
                continue
            if isinstance(_v, type(sys)):
                _v_name = getattr(_v, "__name__", "")
                if _v_name == "os" and _os_proxy is not None:
                    _values[_k] = _os_proxy
                elif _v_name.split(".", 1)[0] in ("json", "math", "re", "matplotlib", "numpy", "pandas", "seaborn"):
                    _values[_k] = _wrap_mod(_v, depth + 1)
                # 其他系统模块（sys / io / subprocess 等）一律不进白名单
                continue
            if _k in ("__globals__", "__closure__", "__code__", "__func__", "__self__"):
                continue
            if callable(_v) and not isinstance(_v, type):
                _values[_k] = _make_opaque_callable(_v)
            else:
                _values[_k] = _v
        if "__name__" not in _values:
            _values["__name__"] = getattr(mod_obj, "__name__", _mod_name)
        return _make_value_proxy(_values)

    return _wrap_mod(_mod_obj)


_SANDBOX_RUNTIME["build_safe_module_proxy"] = _build_safe_module_proxy

for _inject_alias, _inject_mod_name in {
    "os": "os", "json": "json", "math": "math", "re": "re",
    "matplotlib": "matplotlib",
    "plt": "matplotlib.pyplot",
    "fm": "matplotlib.font_manager",
    "font_manager": "matplotlib.font_manager",
    "np": "numpy", "numpy": "numpy",
    "pd": "pandas", "pandas": "pandas",
    "sns": "seaborn", "seaborn": "seaborn",
}.items():
    try:
        if _inject_mod_name == "os":
            _os_ns_proxy = _build_os_namespace_proxy()
            if _os_ns_proxy is not None:
                _exec_namespace[_inject_alias] = _os_ns_proxy
            continue
        if _inject_mod_name in _REAL_SYS.modules:
            _exec_namespace[_inject_alias] = _build_safe_module_proxy(
                _REAL_SYS.modules[_inject_mod_name], _inject_mod_name
            )
    except Exception:
        pass

# 注入用户变量到隔离命名空间
for _var_name, _var_value in _variables.items():
    _exec_namespace[_var_name] = _var_value

# 读取用户代码（使用原始 open，在隔离命名空间外）
with _orig_open(_code_path, "r", encoding="utf-8") as _code_file:
    _user_code_content = _code_file.read()

# 将引导期对象移入永久代，以免运行期间的显式 GC 遍历它们。
_gc_mod.freeze()

# 执行用户代码（使用隔离命名空间，不是 globals()）
# 关键安全点：用户代码无法访问沙箱内部变量如 _orig_open, _restricted 等
_status = 0
try:
    _orig_exec(_orig_compile(_user_code_content, "<sandbox>", "exec"), _exec_namespace)
except SystemExit as _exit_exc:
    _status = _exit_exc.code if isinstance(_exit_exc.code, int) else 1
except BaseException:
    traceback.print_exc()
    _status = 1

# 收集图表：渲染失败必须作为执行错误上报。
# 之前整段包在 try/except Exception: pass 里，字体读取被拒、渲染异常都变成
# "没有输出"，上层只看到 chart_base64=None 且 error=False，重试也拿不到原因。
# 未安装 matplotlib 时没有图表能力，按"无图"处理，不算执行错误。
try:
    import matplotlib.pyplot as _plt
except Exception:
    _plt = None

if _plt is not None:
    try:
        import base64 as _b64
        import io as _io
        # 获取所有活跃的figures并转换为base64
        _figs = [_plt.figure(i) for i in _plt.get_fignums()]
        if _figs:
            _buf = _io.BytesIO()
            _figs[0].savefig(_buf, format='png', bbox_inches='tight')
            _buf.seek(0)
            _chart_b64 = _b64.b64encode(_buf.read()).decode('utf-8')
            _buf.close()
            # 安全机制：只写入预固定路径，使用 HMAC 签名验证
            # 路径由父进程预先确定，子进程无法伪造
            if _chart_result_path:
                # 验证路径在工作目录内（防止路径穿越）
                _abs_chart_path = os.path.abspath(_chart_result_path)
                if _abs_chart_path.startswith(_working_dir + os.sep) or _abs_chart_path == _working_dir:
                    with __sandbox_orig_open_ref__(_chart_result_path, "w", encoding="utf-8") as _cf:
                        _cf.write(_chart_b64)
                    # 计算 HMAC 签名，证明文件内容完整性
                    # 父进程只信任 HMAC 签名，不信任任何 stdout 输出的路径字符串
                    if _hmac_secret:
                        _sig = hmac.new(_hmac_secret.encode(), _chart_b64.encode(), hashlib.sha256).hexdigest()
                        print(f"__CHART_RESULT_SIGNATURE__: {_sig}")
        _plt.close("all")
    except BaseException as _render_exc:
        print(
            "__CHART_RENDER_ERROR__: %s: %s" % (type(_render_exc).__name__, _render_exc),
            file=sys.stderr,
        )
        if _status == 0:
            _status = 3
# 图表文件已关闭，签名和错误信息仍可能在管道缓冲区中。先刷新管道，
# 再结束一次性 worker，避免解释器关停时 GC 遍历被沙箱改写的运行时。
for _stream in (sys.stdout, sys.stderr):
    try:
        _stream.flush()
    except (OSError, ValueError):
        _status = _status or 1
os._exit(_status)
'''


def _resolve_font_path() -> str:
    """定位 kt_font.ttf 字体文件，按候选路径依次查找。"""
    for candidate in _FONT_CANDIDATES:
        abs_path = os.path.abspath(candidate)
        if os.path.isfile(abs_path):
            return abs_path
    return ""


def _build_safe_env(working_dir: str = "") -> dict:
    """
    构建最小化的安全环境变量字典。

    只传递 Python 运行和科学计算库所需的关键环境变量，
    防止敏感信息（API keys、密钥等）通过环境变量泄露给子进程。
    同时确保 MPLCONFIGDIR 有值，避免 matplotlib 在 Windows 系统上
    因缺少 USERPROFILE/HOMEDRIVE/HOMEPATH 而 Path.home() 失败。

    Args:
        working_dir: 沙箱工作目录，用于设置 MPLCONFIGDIR 兜底值

    Returns:
        dict: 安全的环境变量字典
    """
    safe_env = {}
    for key in SAFE_ENV_WHITELIST:
        if key in os.environ:
            safe_env[key] = os.environ[key]
    # 确保 MPLCONFIGDIR 有值：matplotlib 用它定位配置目录，
    # 若缺失则回退 Path.home()，在 Windows 无 USERPROFILE 时会崩溃。
    # 使用工作目录作为兜底（安全：已在 _write_dirs 白名单中）。
    if "MPLCONFIGDIR" not in safe_env:
        mpl_dir = os.path.join(working_dir, ".matplotlib") if working_dir else ""
        if mpl_dir:
            os.makedirs(mpl_dir, exist_ok=True)
            safe_env["MPLCONFIGDIR"] = mpl_dir
    return safe_env


def _sanitize_output(text: str, max_length: int = 2000) -> str:
    """
    脱敏输出内容，移除敏感信息并限制长度。

    用于过滤子进程的 stdout/stderr，防止敏感信息通过错误反馈链
    泄露给 LLM 服务商。

    Args:
        text: 原始输出文本
        max_length: 最大输出长度（防止大量输出）

    Returns:
        str: 脱敏后的安全输出
    """
    if not text:
        return text

    sanitized = text

    # 应用敏感信息匹配模式
    for pattern, replacement in SENSITIVE_PATTERNS:
        sanitized = pattern.sub(replacement, sanitized)

    # 过滤可能包含大量环境变量 dump 的输出
    # 检测连续多行的 key=value 格式（可能是 os.environ 打印）
    lines = sanitized.split('\n')
    env_dump_count = 0
    filtered_lines = []
    for line in lines:
        # 检测类似环境变量打印的格式
        if re.match(r'^[A-Za-z_][A-Za-z0-9_]*=.+$', line.strip()):
            env_dump_count += 1
            if env_dump_count > 10:  # 超过10行视为环境变量dump，跳过
                continue
            # 对这些行也进行脱敏
            line = re.sub(
                r'^([A-Za-z_][A-Za-z0-9_]*=).+$',
                r'\1<REDACTED>',
                line
            )
        else:
            env_dump_count = 0  # 重置计数
        filtered_lines.append(line)

    sanitized = '\n'.join(filtered_lines)

    # 限制输出长度，防止大量输出造成问题
    if len(sanitized) > max_length:
        sanitized = sanitized[:max_length] + "\n... [OUTPUT TRUNCATED FOR SECURITY]"

    return sanitized


class AsyncCodeExecutor:
    """
    子进程隔离的 Python 代码沙箱。

    每次 execute() 启动一个独立 Python 子进程来执行代码:
    - 主进程环境不受污染（变量、模块、matplotlib 状态等）
    - 代码崩溃/段错误不影响主进程
    - 内存泄漏随子进程退出自动回收
    - 通过 set_variable() 注入的变量以 JSON 序列化方式传递给子进程
    """

    def __init__(self, working_dir: str, exec_timeout: float = DEFAULT_EXEC_TIMEOUT):
        self.working_dir = os.path.abspath(working_dir)
        self.exec_timeout = exec_timeout
        self.session_id = str(uuid.uuid4())
        self._variables: Dict[str, Any] = {}
        self._font_path = _resolve_font_path()
        os.makedirs(self.working_dir, exist_ok=True)

    def set_variable(self, name: str, value: Any):
        """注入变量到沙箱执行命名空间。"""
        self._variables[name] = value

    def get_variable(self, name: str) -> Any:
        """获取已注入的变量值。"""
        return self._variables.get(name)

    async def execute(self, code: str) -> dict:
        """
        在隔离子进程中执行代码。

        流程：
        1. 将用户代码写入临时 .py 文件
        2. 通过环境变量传递沙箱配置（变量、受限模块、字体路径等）
        3. 启动子进程，通过 stdin 注入 worker 引导脚本
        4. worker 在子进程中设置安全限制后执行用户代码
        5. 捕获 stdout/stderr，超时则 SIGKILL 终止
        6. 从预固定路径读取base64数据，使用 HMAC 验证完整性

        安全机制：
        - 文件路径由父进程预先确定，不从 stdout 解析
        - 使用 HMAC 签名验证文件内容完整性，防止子进程伪造

        Returns:
            {"stdout": str, "stderr": str, "error": bool, "chart_base64": str}
        """
        tag = uuid.uuid4().hex[:12]
        # 预固定路径 - 父进程控制，子进程无法覆盖
        code_path = os.path.join(self.working_dir, f"_sandbox_{tag}.py")
        chart_result_file = os.path.join(self.working_dir, f"_chart_result_{tag}.tmp")
        # 生成 HMAC 密钥用于验证结果文件完整性
        hmac_secret = uuid.uuid4().hex

        try:
            with open(code_path, "w", encoding="utf-8") as f:
                f.write(code)

            config = {
                "working_dir": self.working_dir,
                "variables": self._safe_serialize(self._variables),
                "restricted_modules": list(RESTRICTED_MODULES),
                "font_path": self._font_path,
                "code_path": os.path.abspath(code_path),
                "chart_result_path": chart_result_file,
                "hmac_secret": hmac_secret,  # HMAC 验证密钥
                # 供子进程设置 CPU 资源硬限制（RLIMIT_CPU）
                "exec_timeout_s": int(self.exec_timeout),
            }

            # 安全机制：使用最小化的环境变量，防止敏感信息泄露给子进程
            # 只传递 Python 运行必需的白名单变量，不传递 API keys 等敏感配置
            env = _build_safe_env(working_dir=self.working_dir)
            env["_SANDBOX_CFG"] = json.dumps(config, ensure_ascii=False, default=str)

            proc = await asyncio.create_subprocess_exec(
                sys.executable,
                "-",
                stdin=asyncio.subprocess.PIPE,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                env=env,
                cwd=self.working_dir,  # 子进程在工作目录运行，确保相对路径安全
            )

            try:
                stdout_raw, stderr_raw = await asyncio.wait_for(
                    proc.communicate(input=_WORKER_SCRIPT.encode("utf-8")),
                    timeout=self.exec_timeout,
                )
            except asyncio.TimeoutError:
                proc.kill()
                await proc.wait()
                return {
                    "stdout": "",
                    "stderr": (
                        f"ExecutionTimeout: code execution exceeded "
                        f"{self.exec_timeout}s limit\n"
                    ),
                    "error": True,
                    "chart_base64": None,
                }

            stdout = stdout_raw.decode("utf-8", errors="replace")
            stderr = stderr_raw.decode("utf-8", errors="replace")

            # 安全读取图表结果：使用预固定路径 + HMAC 验证
            chart_base64 = None
            signature_marker = "__CHART_RESULT_SIGNATURE__:"
            if signature_marker in stdout:
                # 提取 HMAC 签名（不是文件路径！）
                idx = stdout.find(signature_marker) + len(signature_marker)
                received_sig = stdout[idx:].strip().split('\n')[0]
                # 清理 stdout 中的签名标记
                stdout = stdout[:stdout.find(signature_marker)].strip()

                # 只读取预固定的路径（安全：路径由父进程控制）
                if os.path.exists(chart_result_file):
                    try:
                        # 验证路径在工作目录内（防御路径穿越）
                        abs_chart_path = os.path.abspath(chart_result_file)
                        if not (abs_chart_path.startswith(self.working_dir + os.sep) or
                                abs_chart_path == self.working_dir):
                            _sandbox_logger.warning(
                                "Security: chart result path escape attempt blocked: %s",
                                chart_result_file
                            )
                            return {
                                "stdout": stdout if stdout.strip() else "Run completed with no output.",
                                "stderr": stderr + "\nSecurity: invalid result path\n",
                                "error": True,
                                "chart_base64": None,
                            }

                        with open(chart_result_file, "r", encoding="utf-8") as cf:
                            content = cf.read()

                        # HMAC 验证：确保文件内容未被篡改
                        expected_sig = hmac.new(
                            hmac_secret.encode(),
                            content.encode(),
                            hashlib.sha256
                        ).hexdigest()

                        if hmac.compare_digest(received_sig, expected_sig):
                            # 验证通过：信任结果
                            chart_base64 = content
                        else:
                            # HMAC 不匹配：拒绝结果，可能是攻击尝试
                            _sandbox_logger.warning(
                                "Security: HMAC verification failed for chart result. "
                                "Possible tampering or forged output detected."
                            )
                            return {
                                "stdout": stdout if stdout.strip() else "Run completed with no output.",
                                "stderr": stderr + "\nSecurity: HMAC verification failed\n",
                                "error": True,
                                "chart_base64": None,
                            }
                    except Exception as e:
                        _sandbox_logger.warning("Failed to read chart result file: %s", e)

            # 安全机制：对 stdout/stderr 进行脱敏处理
            # 防止敏感信息（环境变量、密钥等）通过错误反馈链泄露给 LLM 服务商
            sanitized_stdout = _sanitize_output(stdout)
            sanitized_stderr = _sanitize_output(stderr)

            # 渲染阶段失败必须算执行失败：不能返回 error=False + chart_base64=None，
            # 否则上层只会以为"没有图"，拿不到字体/渲染这类真实原因。
            render_failed = "__CHART_RENDER_ERROR__" in stderr
            if proc.returncode != 0 and not sanitized_stderr.strip():
                sanitized_stderr = f"Sandbox worker exited with code {proc.returncode}.\n"

            return {
                "stdout": sanitized_stdout if sanitized_stdout.strip() else "Run completed with no output.",
                "stderr": sanitized_stderr,
                "error": proc.returncode != 0 or render_failed,
                "chart_base64": chart_base64,
            }

        except Exception as exc:
            _sandbox_logger.debug("Sandbox launch failed: %s", exc, exc_info=True)
            # 异常信息也需要脱敏
            sanitized_error_msg = _sanitize_output(f"SandboxError: [{type(exc).__name__}] {exc}\n")
            return {
                "stdout": "",
                "stderr": sanitized_error_msg,
                "error": True,
                "chart_base64": None,
            }
        finally:
            # 清理临时文件 - 只清理预固定的安全路径
            try:
                os.unlink(code_path)
            except OSError:
                pass
            try:
                if os.path.exists(chart_result_file):
                    os.unlink(chart_result_file)
            except OSError:
                pass

    @staticmethod
    def _safe_serialize(variables: Dict[str, Any]) -> dict:
        """将变量序列化为 JSON 兼容的 dict，不可序列化的值转为字符串表示。"""
        result = {}
        for name, value in variables.items():
            try:
                json.dumps(value, ensure_ascii=False)
                result[name] = value
            except (TypeError, ValueError):
                result[name] = str(value)
        return result

    def get_environment_info(self) -> str:
        """描述当前沙箱环境信息，用于 prompt 构建。"""
        parts = [
            "Sandbox environment (subprocess-isolated):",
            f"  working_dir: {self.working_dir}",
            f"  font_path: {self._font_path or '(not found)'}",
            "  pre-configured: matplotlib(Agg backend), Chinese font (kt_font.ttf)",
            "  available libraries: pandas, numpy, matplotlib, seaborn",
        ]
        if self._variables:
            parts.append("  injected variables:")
            for k, v in self._variables.items():
                parts.append(f"    {k} = {v!r}")
        return "\n".join(parts)
