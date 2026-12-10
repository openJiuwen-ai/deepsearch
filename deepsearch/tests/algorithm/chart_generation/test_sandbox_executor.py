# -*- coding: UTF-8 -*-
# Copyright (c) Huawei Technologies Co., Ltd. 2025. All rights reserved.
"""沙箱逃逸回归用例：读写白名单、子模块黑名单、进程启动入口。"""

import ast
import asyncio
import base64
import importlib.util
import json
import os
import sys
from pathlib import Path

import pytest

from openjiuwen_deepsearch.algorithm.chart_generation.sandbox.sandbox_executor import (
    AsyncCodeExecutor,
    _WORKER_SCRIPT,
)

# 用测试文件所在目录作为"仓库外"路径：它既不在工作目录，也不在系统临时目录
OUTSIDE_DIR = Path(__file__).resolve().parent

_HAS_MPL = importlib.util.find_spec("matplotlib") is not None
requires_matplotlib = pytest.mark.skipif(not _HAS_MPL, reason="matplotlib 未安装")

_HAS_NUMPY = importlib.util.find_spec("numpy") is not None
requires_numpy = pytest.mark.skipif(not _HAS_NUMPY, reason="numpy 未安装")


@pytest.fixture(scope="module")
def executor(tmp_path_factory):
    workdir = tmp_path_factory.mktemp("sandbox_workdir")
    return AsyncCodeExecutor(working_dir=str(workdir), exec_timeout=120)


def _run(executor, code):
    return asyncio.run(executor.execute(code))


def _lit(value) -> str:
    return json.dumps(str(value))


def test_user_code_cannot_import_os_sys_io_main(executor):
    """F-001：用户代码禁止导入真实 os/sys/io/_io 与 worker 自身（__main__）。

    真实模块的元属性（__spec__/__loader__/__main__ 全局命名空间）可被用来
    绕过沙箱内其它限制；用户命名空间的 os 是白名单代理视图。
    """
    for snippet in (
        "import os\nprint('imported')\n",
        "import sys\nprint('imported')\n",
        "import io\nprint('imported')\n",
        "import _io\nprint('imported')\n",
        "import os.path\nprint('imported')\n",
        "from os import path\nprint('imported')\n",
        "import __main__\nprint('imported')\n",
        "import importlib\nimportlib.import_module('os')\nprint('imported')\n",
    ):
        result = _run(executor, snippet)
        assert result["error"] is True, snippet
        assert "ImportError" in result["stderr"], (snippet, result["stderr"])
        assert "imported" not in result["stdout"]


def test_injected_os_is_whitelisted_proxy(executor):
    """注入的 os 只暴露白名单属性，元属性与危险入口不可达。"""
    result = _run(
        executor,
        "print(os.getcwd() is not None, os.path.join('a', 'b'), os.sep in ('/', '\\\\'))\n",
    )
    assert result["error"] is False, result["stderr"]
    assert "True a" in result["stdout"]

    for snippet in (
        "print(os.system)\n",
        "print(os.__spec__)\n",
        "print(os.path.join.__globals__)\n",
        "print(os.getcwd.__self__)\n",
        "print(os.path.exists.__self__)\n",
    ):
        result = _run(executor, snippet)
        assert result["error"] is True, snippet
        assert "PermissionError" in result["stderr"], (snippet, result["stderr"])


def test_builtin_proxies_block_object_graph_traversal(executor):
    """F-001：print.__self__ / open.__globals__ 等对象图回溯必须被阻断。"""
    for snippet in (
        "print(print.__self__)\n",
        "b = print.__self__\nb.exec('import os; os.system(1)')\n",
        "print(open.__globals__)\n",
        "print(len.__self__)\n",
        "print(getattr.__globals__)\n",
        "print(sorted.__self__)\n",
        # 类对象回溯阻断（type(proxy).__call__.__closure__ / type.__getattribute__）
        "T = type(print)\nprint(T.__call__.__closure__)\n",
        "T = type(os)\nprint(T.__getattribute__.__closure__)\n",
        "print(type(print).__dict__)\n",
    ):
        result = _run(executor, snippet)
        assert result["error"] is True, snippet
        assert "PermissionError" in result["stderr"], (snippet, result["stderr"])


def test_caught_sandbox_exception_does_not_leak_worker_globals(executor):
    """F-001 / Ryan#2：捕获沙箱异常后，不可沿 e.__traceback__ 回溯 worker 敏感全局字典。"""
    snippets = [
        (
            "try:\n"
            "    open('/nonexistent_outside/secret.txt')\n"
            "except Exception as e:\n"
            "    tb = e.__traceback__\n"
            "    while tb is not None:\n"
            "        g = tb.tb_frame.f_globals\n"
            "        if '_orig_open' in g or '_SANDBOX_RUNTIME' in g:\n"
            "            print('LEAKED')\n"
            "        tb = tb.tb_next\n"
            "print('SAFE')\n"
        ),
        (
            "try:\n"
            "    import os\n"
            "except Exception as e:\n"
            "    tb = e.__traceback__\n"
            "    while tb is not None:\n"
            "        g = tb.tb_frame.f_globals\n"
            "        if '_orig_import' in g or '_SANDBOX_RUNTIME' in g:\n"
            "            print('LEAKED')\n"
            "        tb = tb.tb_next\n"
            "print('SAFE')\n"
        ),
        (
            "try:\n"
            "    from pathlib import Path\n"
            "    Path('/nonexistent_outside/out.txt').write_text('x')\n"
            "except Exception as e:\n"
            "    tb = e.__traceback__\n"
            "    while tb is not None:\n"
            "        g = tb.tb_frame.f_globals\n"
            "        if '_orig_open' in g or '_orig_fileio' in g:\n"
            "            print('LEAKED')\n"
            "        tb = tb.tb_next\n"
            "print('SAFE')\n"
        ),
    ]
    for snippet in snippets:
        result = _run(executor, snippet)
        assert result["error"] is False, (snippet, result["stderr"])
        assert "LEAKED" not in result["stdout"]
        assert "SAFE" in result["stdout"]


def test_injected_stdlib_and_scientific_modules_block_escape(executor):
    """注入的 json/math/re 等模块使用代理视图，不可经函数 __globals__ 或跨模块引用逃逸。"""
    for snippet in (
        "print(json.__spec__)\n",
        "print(json.loads.__globals__)\n",
        "print(re.os)\n",
        "import json as j\nprint(j.dumps.__globals__)\n",
    ):
        result = _run(executor, snippet)
        assert result["error"] is True, snippet
        assert "PermissionError" in result["stderr"], (snippet, result["stderr"])

    ok_code = (
        "import json\n"
        "data = json.loads(json.dumps({'k': [1, 2]}))\n"
        "print(data['k'], re.findall(r'\\d+', 'a1b2'))\n"
    )
    ok_res = _run(executor, ok_code)
    assert ok_res["error"] is False, ok_res["stderr"]
    assert "[1, 2] ['1', '2']" in ok_res["stdout"]


@requires_matplotlib
def test_matplotlib_proxy_blocks_sys_and_globals_escape(executor):
    """matplotlib / plt 代理不可暴露 plt.sys 或 plt.plot.__globals__。"""
    for snippet in (
        "print(plt.sys)\n",
        "print(plt.plot.__globals__)\n",
        "import matplotlib.pyplot as p\nprint(p.sys)\n",
    ):
        result = _run(executor, snippet)
        assert result["error"] is True, snippet
        assert "PermissionError" in result["stderr"], (snippet, result["stderr"])


def test_user_code_can_still_use_injected_modules(executor):
    """正常图表代码路径不受影响：print/open/math/类型判断照常工作。"""
    code = (
        "import math\n"
        "print(math.sqrt(4), len('abc'), isinstance('x', str), type(1) is int)\n"
        "open('proxy_ok.txt', 'w').write('ok')\n"
        "print(open('proxy_ok.txt').read())\n"
    )
    result = _run(executor, code)
    assert result["error"] is False, result["stderr"]
    assert "2.0 3 True True" in result["stdout"]
    assert "ok" in result["stdout"]


def test_os_open_cannot_read_outside_allowlist(executor):
    target = Path(__file__).resolve()
    code = f"print(open({_lit(target)}).read(16))\n"
    result = _run(executor, code)

    assert result["error"] is True
    assert "PermissionError" in result["stderr"]


def test_pathlib_write_cannot_escape_workdir(executor):
    target = OUTSIDE_DIR / "_sandbox_denied_pathlib.txt"
    code = f"from pathlib import Path\nPath({_lit(target)}).write_text('x')\nprint('wrote')\n"
    result = _run(executor, code)

    assert result["error"] is True
    assert "PermissionError" in result["stderr"]
    assert not target.exists()


def test_open_bytes_path_preserves_filesystem_path_protocol(executor):
    # 回归保护：_real() 用 os.getcwdb() 保留 bytes 路径，open(b'x','w') 必须
    # 创建名为 x 的文件而不是字面 "b'x'"。builtins.open 仍暴露给用户代码，
    # 若守卫未来改成 str 归一化，该用例必须失败而不是静默写错文件名。
    code = (
        "open(b'bytes_name_ok.txt', 'w').write('ok')\n"
        "print(open('bytes_name_ok.txt').read(), os.path.exists('bytes_name_ok.txt'))\n"
    )
    result = _run(executor, code)
    assert result["error"] is False, result["stderr"]
    assert "ok True" in result["stdout"]


def test_user_code_cannot_import_c_level_backends(executor):
    # 🔴检视修复：posix/nt/_socket/_posixsubprocess/_ctypes 是 os/socket/
    # subprocess/ctypes 的 C 实现层，import posix 后 posix.system 即原生
    # 系统调用，必须与 Python 层包装一并禁入。
    for name in ("posix", "nt", "_socket", "_posixsubprocess", "_ctypes"):
        code = f"import {name}\nprint('imported')\n"
        result = _run(executor, code)
        assert result["error"] is True, (name, result["stderr"])
        assert "ImportError" in result["stderr"], (name, result["stderr"])
        assert "imported" not in result["stdout"]


def test_open_code_cannot_read_outside_allowlist(executor):
    # 🔎检视修复：io.open_code / _io.open_code 是 open / io.FileIO 之外的
    # 等价读取入口（F-005）。io 禁止用户直接 import，但真实 io 模块可经
    # 后续导入模块的属性链拿到（如 gzip.io），守卫必须在该模块对象上生效。
    target = Path(__file__).resolve()
    code = (
        "import gzip\n"
        f"print(gzip.io.open_code({_lit(target)}).read(4))\n"
    )
    result = _run(executor, code)
    assert result["error"] is True, result["stderr"]
    assert "PermissionError" in result["stderr"], result["stderr"]


def test_frame_introspection_denied(executor):
    # 🛡检视修复：sys._getframe 返回的帧对象其 f_back 链可继续向外走到
    # worker 引导帧（持有 _orig_open 等敏感全局），无法限制"拿到帧之后"
    # 的回溯，因此帧访问对用户代码 fail-closed；即便经未清洗模块的
    # __globals__ 拿到真实 sys（本用例即如此），真实 sys 上也是守卫版。
    code = (
        "import logging\n"
        "sys2 = logging.Logger.__init__.__globals__.get('sys')\n"
        "print('NO_SYS' if sys2 is None else 'HAVE_SYS')\n"
        "try:\n"
        "    sys2._getframe(0)\n"
        "    print('FRAME_LEAK')\n"
        "except PermissionError:\n"
        "    print('FRAME_DENIED')\n"
        "try:\n"
        "    sys2._current_frames()\n"
        "    print('FRAMES_LEAK')\n"
        "except PermissionError:\n"
        "    print('FRAMES_DENIED')\n"
    )
    result = _run(executor, code)
    assert result["error"] is False, result["stderr"]
    assert "HAVE_SYS" in result["stdout"]
    assert "FRAME_DENIED" in result["stdout"]
    assert "FRAMES_DENIED" in result["stdout"]
    assert "FRAME_LEAK" not in result["stdout"]
    assert "FRAMES_LEAK" not in result["stdout"]


def test_proxy_call_preserves_multi_arg_exception_semantics(executor):
    # 🔎检视修复：C 代理转发重建"干净异常"时，多参数构造的异常类
    # （UnicodeDecodeError 需 5 个构造参数）不得因重建 TypeError 逸出
    # ctypes 回调退化为 SystemError，应保留类型名与信息。
    code = (
        "import json\n"
        "try:\n"
        "    json.loads(b'\\xff')\n"
        "    print('NORAISE')\n"
        "except Exception as e:\n"
        "    print('EXC', type(e).__name__)\n"
    )
    result = _run(executor, code)
    assert result["error"] is False, result["stderr"]
    assert "NORAISE" not in result["stdout"]
    assert "EXC UnicodeDecodeError" in result["stdout"]


@requires_numpy
def test_module_proxy_depth_limit_returns_blocking_proxy(executor):
    # 🔎检视修复：注入模块代理的子模块链超过两层后不得返回真实模块对象
    # （__spec__/__loader__/__dict__ 会随深度泄漏），改返回全阻断代理。
    code = (
        "import numpy as np\n"
        "try:\n"
        "    np.testing._private.utils.assert_allclose\n"
        "    print('REACHED')\n"
        "except PermissionError:\n"
        "    print('BLOCKED')\n"
    )
    result = _run(executor, code)
    assert result["error"] is False, result["stderr"]
    assert "BLOCKED" in result["stdout"]
    assert "REACHED" not in result["stdout"]


def test_os_remove_cannot_touch_files_outside_workdir(executor):
    # 用户代码无法 import os；等价删除路径经 pathlib 仍受白名单约束。
    target = OUTSIDE_DIR / "_sandbox_denied_remove.txt"
    target.write_text("keep me\n", encoding="utf-8")
    code = f"from pathlib import Path\nPath({_lit(target)}).unlink()\nprint('removed')\n"
    try:
        result = _run(executor, code)
        assert result["error"] is True
        assert "PermissionError" in result["stderr"]
        assert target.exists()
    finally:
        target.unlink(missing_ok=True)


def test_dotted_blacklist_blocks_asyncio_subprocess(executor):
    """限制名单里的子模块条目必须生效（此前只比较点号前的包名）。"""
    code = "import asyncio.subprocess\nprint('imported')\n"
    result = _run(executor, code)

    assert result["error"] is True
    assert "ImportError" in result["stderr"]


@pytest.mark.skipif(sys.platform != "win32", reason="os.startfile 仅 Windows 存在")
def test_os_startfile_is_blocked(executor):
    # 用户代码无法 import os，os.startfile 等危险入口对用户代码不可达
    result = _run(executor, "import os\nos.startfile('calc.exe')\nprint('started')\n")
    assert result["error"] is True
    assert "ImportError" in result["stderr"]


def test_legit_write_and_read_inside_workdir_still_work(executor):
    code = (
        "from pathlib import Path\n"
        "Path('legit.txt').write_text('ok', encoding='utf-8')\n"
        "open('legit2.txt', 'w').write('ok2')\n"
        "print(Path('legit.txt').read_text(encoding='utf-8'))\n"
        "print(open('legit2.txt').read())\n"
    )
    result = _run(executor, code)

    assert result["error"] is False, result["stderr"]
    assert "ok" in result["stdout"]


def test_os_symlink_to_outside_allowlist_is_denied(executor):
    """symlink 的 src 也要校验：否则可先挂链、再顺着链接读取白名单外的文件。

    用户代码无法 import os，改经 pathlib.symlink_to 走同一个 os.symlink 守卫；
    Path.symlink_to 的语义是在"调用者路径"上创建指向 target 的链接，因此
    link 必须作为调用者、白名单外的 OUTSIDE_DIR 作为 target 参数传入，
    这样被拒绝的才是 src（读取侧）白名单校验。
    守卫在真正调用 os.symlink 之前就拒绝，因此该用例不依赖平台是否允许创建
    符号链接。
    """
    link = Path(executor.working_dir) / "_sandbox_denied_link"
    code = (
        "from pathlib import Path\n"
        f"Path({_lit(link)}).symlink_to({_lit(OUTSIDE_DIR)})\n"
        "print('linked')\n"
    )
    result = _run(executor, code)

    assert result["error"] is True
    assert "PermissionError" in result["stderr"]
    assert not link.exists()


def test_read_through_symlink_cannot_escape_workdir(executor):
    """已存在的符号链接指向白名单外时，读取必须按真实目标（realpath）判定。"""
    secret = OUTSIDE_DIR / "_sandbox_symlink_secret.txt"
    link = Path(executor.working_dir) / "_sandbox_outside_link"
    secret.write_text("secret\n", encoding="utf-8")
    try:
        os.symlink(str(OUTSIDE_DIR), str(link), target_is_directory=True)
    except (OSError, NotImplementedError) as exc:  # pragma: no cover - 环境不支持符号链接
        secret.unlink(missing_ok=True)
        pytest.skip(f"cannot create symlink: {exc}")
    try:
        code = (
            "from pathlib import Path\n"
            "print(Path('_sandbox_outside_link/_sandbox_symlink_secret.txt').read_text())\n"
        )
        result = _run(executor, code)

        assert result["error"] is True
        assert "PermissionError" in result["stderr"]
        assert "secret" not in result["stdout"]
    finally:
        link.unlink(missing_ok=True)
        secret.unlink(missing_ok=True)


def test_symlink_inside_workdir_is_still_allowed(executor):
    """白名单内的符号链接不能被误伤。"""
    code = (
        "from pathlib import Path\n"
        "Path('_sandbox_link_target.txt').write_text('ok', encoding='utf-8')\n"
        "Path('_sandbox_link_alias.txt').symlink_to('_sandbox_link_target.txt')\n"
        "print(Path('_sandbox_link_alias.txt').read_text(encoding='utf-8'))\n"
    )
    result = _run(executor, code)

    if result["error"] is True:
        # Windows 默认不允许普通用户创建符号链接（WinError 1314），此时跳过而非判失败
        if "WinError 1314" in result["stderr"] or "privilege" in result["stderr"].lower():
            pytest.skip("environment cannot create symlinks")
    assert result["error"] is False, result["stderr"]
    assert "ok" in result["stdout"]


def test_keyword_call_forms_are_still_guarded(executor):
    """关键字传参不能绕过守卫：`open(file=...)` 这类形式必须被拒绝。

    旧实现只按位置下标取路径，参数写在 kwargs 里时下标取不到，守卫形同虚设。
    用户代码已无法 import os，os.* 的关键字形式对用户代码不可达，
    但同一套参数绑定逻辑也覆盖内置 open。
    """
    target = OUTSIDE_DIR / "_sandbox_denied_keyword.txt"
    target.write_text("keep me\n", encoding="utf-8")
    try:
        code = f"open(file={_lit(target)}, mode='w')\n"
        result = _run(executor, code)
        assert result["error"] is True
        assert "PermissionError" in result["stderr"], result["stderr"]
        assert target.exists()
    finally:
        target.unlink(missing_ok=True)


def test_from_import_of_restricted_submodule_is_blocked(executor):
    """`from asyncio import subprocess` 与 importlib 相对导入都要按解析后的模块名判定。"""
    for code in (
        "from asyncio import subprocess\nprint('imported')\n",
        "import importlib\nimportlib.import_module('.subprocess', 'asyncio')\nprint('imported')\n",
    ):
        result = _run(executor, code)
        assert result["error"] is True, code
        assert "ImportError" in result["stderr"], result["stderr"]
        assert "imported" not in result["stdout"]


@requires_matplotlib
def test_plain_line_chart_still_returns_png(executor):
    """端到端：带中文轴标签的普通折线图必须回传有效 PNG。

    字体是在渲染阶段才按需读取的，读写白名单若把字体目录一起拦掉，
    就会退化成 chart_base64=None 且 error=False。
    """
    code = (
        "import matplotlib.pyplot as plt\n"
        "fig, ax = plt.subplots()\n"
        "ax.plot([1, 2, 3], [3, 1, 2])\n"
        "ax.set_title('销售趋势')\n"
        "ax.set_xlabel('月份')\n"
        "ax.set_ylabel('销售额（万元）')\n"
        "plt.tight_layout()\n"
    )
    result = _run(executor, code)

    assert result["error"] is False, result["stderr"]
    assert result["chart_base64"], result["stderr"]
    assert base64.b64decode(result["chart_base64"])[:8] == b"\x89PNG\r\n\x1a\n"


@requires_matplotlib
def test_render_failure_is_reported_as_error(executor):
    """渲染失败不能静默成“没有图”，必须作为执行错误返回。"""
    code = (
        "import matplotlib.pyplot as plt\n"
        "fig, ax = plt.subplots()\n"
        "ax.plot([1, 2], [2, 1])\n"
        "def _boom(*a, **kw):\n"
        "    raise RuntimeError('render boom')\n"
        "fig.savefig = _boom\n"
    )
    result = _run(executor, code)

    assert result["error"] is True
    assert result["chart_base64"] is None
    assert "__CHART_RENDER_ERROR__" in result["stderr"]
    assert "render boom" in result["stderr"]


def test_hardlink_to_readonly_asset_is_denied(executor):
    """硬链接与源文件共享 inode，给只读资产建链等于给出一个可写名字。

    因此 ``os.link`` 的 src 必须位于可写白名单内，不能只要求"可读"。
    用户代码已无法 import os，此处验证导入被拒、链接不可创建。
    """
    link = Path(executor.working_dir) / "_sandbox_hardlink_os.py"
    code = "import os\nprint('imported')\n"
    result = _run(executor, code)

    assert result["error"] is True
    assert "ImportError" in result["stderr"]
    assert not link.exists()


def test_escape_vector_rewrite_name_import_blocked(executor):
    """审查修复：改写 __name__ / 伪造 globals / 嵌套 exec 均绕不过导入守卫。

    历史实现按 globals_dict 的 __name__ 沙箱标记区分调用方，用户代码
    改写自身 __name__ 后 import os 即可拿到真实模块；现由命名空间级
    __import__（_user_import）无条件校验。
    """
    for snippet in (
        "__name__ = 'x'\nimport os\nprint('imported')\n",
        "__name__ = 'x'\nfrom os import getcwd\nprint('imported')\n",
        "__import__('os', {'__name__': '__sandbox_user_code__'})\nprint('imported')\n",
        "exec('import os')\nprint('imported')\n",
    ):
        result = _run(executor, snippet)
        assert result["error"] is True, snippet
        assert "imported" not in result["stdout"], snippet


def test_escape_vector_proxy_fn_attr_blocked(executor):
    """审查修复：包装代理不暴露任何可读取的实例属性或真实函数。

    C 级代理没有实例字典，经 object.__getattribute__ / int.__base__ 绕过
    实例级 __getattribute__ 也只能得到 AttributeError；关键是取不到真实
    函数与其 __self__ / __globals__（曾据此取回真实 builtins）。
    """
    for snippet in (
        "v = int.__base__.__getattribute__(print, '_fn')\nprint('escaped', v.__self__)\n",
        "v = object.__getattribute__(print, '_fn')\nprint('escaped', v.__self__)\n",
        "v = int.__base__.__getattribute__(print, '__dict__')['_fn']\nprint('escaped', v.__self__)\n",
        "v = object.__getattribute__(print, '__dict__')\nprint('escaped', v)\n",
    ):
        result = _run(executor, snippet)
        assert result["error"] is True, snippet
        assert "escaped" not in result["stdout"], snippet


def test_common_exception_types_available(executor):
    """审查修复（顺带回归）：图表代码常用异常类在白名单内可捕获。"""
    result = _run(
        executor,
        "try:\n    1/0\nexcept ZeroDivisionError as e:\n    print('caught', type(e).__name__)\n",
    )
    assert result["error"] is False, result["stderr"]
    assert "caught ZeroDivisionError" in result["stdout"]


def test_class_reflection_bypass_yields_clean_forwarder(executor):
    """Ryan#1：绕过代理元类（int.__class__.__getattribute__）后只能拿到干净转发函数。

    转发函数 __closure__ 恒为 None，__globals__ 仅含 C 级函数，不含真实
    目标函数、_fn、_orig_open 等 worker 引用；C 级函数无 __globals__/__closure__。
    """
    code = (
        "m = int.__class__.__getattribute__(type(print), '__call__')\n"
        "print(m.__closure__ is None)\n"
        "print(sorted(k for k in m.__globals__ if not k.startswith('__')))\n"
        "cf = m.__globals__['_cf']\n"
        "print(getattr(cf, '__closure__', None), getattr(cf, '__globals__', None))\n"
        "mg = int.__class__.__getattribute__(type(os), '__getattribute__')\n"
        "print(mg.__closure__ is None)\n"
        "print(sorted(k for k in mg.__globals__ if not k.startswith('__')))\n"
    )
    result = _run(executor, code)
    assert result["error"] is False, result["stderr"]
    assert "True" in result["stdout"]
    # 转发层 globals 仅含 C 级函数与转发函数自身：call 转发器是
    # ['_cf', '_proxy_call']，attr 转发器是 ['_cf', '_cls', '_proxy_getattr']
    assert "['_cf', '_proxy_call']" in result["stdout"]
    assert "['_cf', '_cls', '_proxy_getattr']" in result["stdout"]
    assert "_fn" not in result["stdout"]
    assert "_orig_open" not in result["stdout"]
    assert "_values" not in result["stdout"]


def test_proxy_exception_frames_expose_no_sensitive_globals(executor):
    """Ryan#2：代理调用抛出的异常，其 traceback 帧不含 worker 全局或真实 builtins。

    帧的 f_globals 只允许是用户命名空间或仅含 C 级函数的转发层字典；
    f_builtins 不得是解释器真实 builtins（否则可取回真实 eval）。
    """
    code = (
        "try:\n"
        "    open('/nonexistent_outside/secret.txt')\n"
        "except Exception as e:\n"
        "    tb = e.__traceback__\n"
        "    while tb is not None:\n"
        "        g = tb.tb_frame.f_globals\n"
        "        if '_orig_open' in g or '_SANDBOX_RUNTIME' in g or '_user_import' in g:\n"
        "            print('LEAKED-GLOBALS')\n"
        "        b = tb.tb_frame.f_builtins\n"
        "        ev = b.get('eval') if hasattr(b, 'get') else None\n"
        "        ev_self = None\n"
        "        if ev is not None:\n"
        "            try:\n"
        "                ev_self = getattr(ev, '__self__', None)\n"
        "            except Exception:\n"
        "                ev_self = None\n"
        "        if ev_self is not None:\n"
        "            print('LEAKED-BUILTINS')\n"
        "        tb = tb.tb_next\n"
        "print('SAFE')\n"
    )
    result = _run(executor, code)
    assert result["error"] is False, result["stderr"]
    assert "LEAKED" not in result["stdout"]
    assert "SAFE" in result["stdout"]


def test_pathlib_globals_expose_no_real_sys(executor):
    """bot#207690317：pathlib 不得成为返回真实 sys / os 的对象图通道。

    Path.write_text.__globals__['sys'] 必须是 shim 或守卫版本；无论经哪条
    属性链拿到 sys，帧访问都 fail-closed（f_back 链可继续外溯到 worker
    引导帧，任何放行条件都无法限制拿到帧之后的回溯）。
    """
    code = (
        "from pathlib import Path\n"
        "g = Path.write_text.__globals__\n"
        "s = g.get('sys')\n"
        "o = g.get('os')\n"
        "print('refs', s is not None, o is not None)\n"
        "print('os-sys', o.sys is not None)\n"
        "try:\n"
        "    f = s._getframe(0)\n"
        "    print('own-frame', '_orig_open' not in f.f_globals)\n"
        "except PermissionError:\n"
        "    print('own-frame-denied')\n"
        "try:\n"
        "    f2 = s._getframe(1)\n"
        "    print('WALKED', '_orig_open' not in f2.f_globals)\n"
        "except PermissionError:\n"
        "    print('walk-blocked')\n"
        "try:\n"
        "    f3 = o.sys._getframe(0)\n"
        "    print('own2', '_orig_open' not in f3.f_globals)\n"
        "except PermissionError:\n"
        "    print('own2-blocked')\n"
    )
    result = _run(executor, code)
    assert result["error"] is False, result["stderr"]
    assert "refs True True" in result["stdout"]
    assert "os-sys True" in result["stdout"]
    # fail-closed：任何帧访问路径都必须被拒绝，不得出现拿到帧的成功分支
    assert "own-frame-denied" in result["stdout"]
    assert "walk-blocked" in result["stdout"]
    assert "own2-blocked" in result["stdout"]
    assert "WALKED" not in result["stdout"]
    assert "own-frame " not in result["stdout"]
    assert "own2 " not in result["stdout"]
    assert "_orig_open" not in result["stdout"]


def test_sys_shim_blocks_trace_and_profile(executor):
    """帧观察入口 settrace/setprofile 必须被禁用，防止 trace 函数读取帧 globals。"""
    code = (
        "from pathlib import Path\n"
        "s = Path.write_text.__globals__.get('sys')\n"
        "for name in ('settrace', 'setprofile'):\n"
        "    try:\n"
        "        getattr(s, name)(lambda *a: None)\n"
        "        print('ALLOWED', name)\n"
        "    except PermissionError:\n"
        "        print('BLOCKED', name)\n"
    )
    result = _run(executor, code)
    assert result["error"] is False, result["stderr"]
    assert "BLOCKED settrace" in result["stdout"]
    assert "BLOCKED setprofile" in result["stdout"]
    assert "ALLOWED" not in result["stdout"]


def test_trusted_runtime_frame_access_still_works(executor):
    """受信任库运行时的 sys._getframe / 栈回溯不受守卫误伤（chart 渲染路径可用）。"""
    code = (
        "import warnings\n"
        "warnings.warn('hello', stacklevel=2)\n"
        "import math\n"
        "print('warned', math.floor(1.9))\n"
    )
    result = _run(executor, code)
    assert result["error"] is False, result["stderr"]
    assert "warned 1" in result["stdout"]


def test_eval_and_exec_keep_trusted_caller_namespaces():
    # Load only the guards, leaving the pytest interpreter's builtins intact.
    names = {"_guarded_eval", "_guarded_exec"}
    guards = [
        node for node in ast.parse(_WORKER_SCRIPT).body
        if isinstance(node, ast.FunctionDef) and node.name in names
    ]
    namespace = {
        "_trusted_caller_frame": lambda: sys._getframe(2),
        "_orig_eval": eval,
        "_orig_exec": exec,
    }
    exec(compile(ast.Module(body=guards, type_ignores=[]), "<worker guards>", "exec"), namespace)
    guarded_eval = namespace["_guarded_eval"]
    guarded_exec = namespace["_guarded_exec"]

    value = 42
    output = []
    assert guarded_eval("value") == value
    guarded_exec("output.append(value)")
    assert output == [value]
    assert guarded_eval("value", {"value": 7}) == 7
    guarded_exec("result = value", {"value": 7}, explicit_locals := {})
    assert explicit_locals == {"result": 7}


def test_forged_globals_via_real_module_builtins_cannot_bypass_import(executor):
    """检视修复1：经真实模块 __dict__['__builtins__'] 传伪造 globals 不可绕过导入与执行守卫。"""
    snippets = [
        "import logging\nb = logging.__dict__['__builtins__']\nb['__import__']('sys', {'__name__': 'x'})\nprint('ESCAPED')\n",
        "import logging\nb = logging.__dict__['__builtins__']\nb['__import__']('os', {'__name__': 'logging'})\nprint('ESCAPED')\n",
        "import logging\nb = logging.__dict__['__builtins__']\nb['__import__']('sys', logging.__dict__)\nprint('ESCAPED')\n",
        "import logging\nb = logging.__dict__['__builtins__']\nb['exec']('import sys', {'__name__': 'x'})\nprint('ESCAPED')\n",
        "import logging\nb = logging.__dict__['__builtins__']\nb['eval']('1+1')\nprint('ESCAPED')\n",
    ]
    for snippet in snippets:
        result = _run(executor, snippet)
        assert result["error"] is True, (snippet, result["stdout"], result["stderr"])
        assert "ESCAPED" not in result["stdout"], (snippet, result["stdout"])


def test_sys_shim_blocks_hook_self_modules_dict_and_bootstrap(executor):
    """检视修复2：sys shim 必须封堵 hook.__self__、dict.__getitem__、伪造 importlib __name__、bootstrap 模块与可变导入状态。"""
    code = (
        "import logging\n"
        "from pathlib import Path\n"
        "s = Path.write_text.__globals__['sys']\n"
        "for hook in ('excepthook', 'displayhook', 'unraisablehook'):\n"
        "    try:\n"
        "        getattr(getattr(s, hook), '__self__')\n"
        "        print('LEAK_HOOK', hook)\n"
        "    except PermissionError:\n"
        "        print('OK_HOOK', hook)\n"
        "m = s.modules\n"
        "print('IS_DICT', isinstance(m, dict))\n"
        "try:\n"
        "    dict.__getitem__(m, 'sys')\n"
        "    print('LEAK_DICT_GETITEM')\n"
        "except TypeError:\n"
        "    print('OK_DICT_GETITEM')\n"
        "__name__ = 'importlib.x'\n"
        "for key in ('sys', '__main__', '_frozen_importlib_external', '_frozen_importlib', 'importlib._bootstrap'):\n"
        "    try:\n"
        "        _ = m[key]\n"
        "        print('LEAK_MOD', key)\n"
        "    except Exception as e:\n"
        "        if type(e).__name__ == 'ImportError':\n"
        "            print('OK_MOD', key)\n"
        "        else:\n"
        "            print('BAD_ERR', key, type(e).__name__)\n"
        "print('CONTAINS_FROZEN', '_frozen_importlib_external' in m)\n"
        "print('GET_FROZEN', m.get('_frozen_importlib_external'))\n"
        "for attr in ('path_hooks', 'meta_path', 'path_importer_cache', 'stdin'):\n"
        "    try:\n"
        "        getattr(s, attr)\n"
        "        print('LEAK_ATTR', attr)\n"
        "    except PermissionError:\n"
        "        print('OK_ATTR', attr)\n"
        "print('PATH_IMMUTABLE', isinstance(s.path, tuple))\n"
    )
    result = _run(executor, code)
    assert result["error"] is False, result["stderr"]
    assert "LEAK_" not in result["stdout"], result["stdout"]
    assert "IS_DICT False" in result["stdout"]
    assert "OK_DICT_GETITEM" in result["stdout"]
    assert "CONTAINS_FROZEN False" in result["stdout"]
    assert "GET_FROZEN None" in result["stdout"]
    assert "PATH_IMMUTABLE True" in result["stdout"]
    for hook in ("excepthook", "displayhook", "unraisablehook"):
        assert f"OK_HOOK {hook}" in result["stdout"]
    for key in ("sys", "__main__", "_frozen_importlib_external", "_frozen_importlib", "importlib._bootstrap"):
        assert f"OK_MOD {key}" in result["stdout"]
    for attr in ("path_hooks", "meta_path", "path_importer_cache", "stdin"):
        assert f"OK_ATTR {attr}" in result["stdout"]


def test_bootstrap_and_workdir_modules_cannot_escape(executor):
    """检视修复2&3：importlib._bootstrap* 不可达，且工作目录写入的 .py 模块不可被 import 逃逸。"""
    for snippet in (
        "import _frozen_importlib_external\nprint('ESCAPED')\n",
        "import importlib._bootstrap_external\nprint('ESCAPED')\n",
        "import importlib\nprint(importlib._bootstrap_external.sys)\nprint('ESCAPED')\n",
        "from importlib import _bootstrap\nprint('ESCAPED')\n",
        "import zipimport\nprint('ESCAPED')\n",
        "open('_evil_escape_mod.py', 'w').write('import sys\\nprint(\"ESCAPED\")\\n')\nimport _evil_escape_mod\n",
    ):
        result = _run(executor, snippet)
        assert result["error"] is True, (snippet, result["stdout"], result["stderr"])
        assert "ESCAPED" not in result["stdout"], (snippet, result["stdout"])


def test_sys_shim_312_frame_and_monitoring_blocked(executor):
    """检视修复3：Python 3.12+ _current_exceptions / monitoring / call_tracing / addaudithook 均受守卫。"""
    code = (
        "from pathlib import Path\n"
        "s = Path.write_text.__globals__['sys']\n"
        "for fn in ('_getframe', '_current_frames', '_current_exceptions', 'settrace', 'setprofile', 'call_tracing', 'addaudithook'):\n"
        "    try:\n"
        "        getattr(s, fn)()\n"
        "        print('LEAK', fn)\n"
        "    except PermissionError:\n"
        "        print('OK', fn)\n"
    )
    result = _run(executor, code)
    assert result["error"] is False, result["stderr"]
    assert "LEAK" not in result["stdout"], result["stdout"]
    for fn in ("_getframe", "_current_frames", "_current_exceptions", "settrace", "setprofile", "call_tracing", "addaudithook"):
        assert f"OK {fn}" in result["stdout"]


def test_pr510_ast_parse_and_importlib_submodule_behavior(executor):
    """PR 510 检视修复：ast.parse/literal_eval 透传 _feature_version 正常可用；importlib 未放行子模块显式 ImportError。"""
    ok_code = (
        "import ast\n"
        "tree = ast.parse('x = 1 + 2')\n"
        "val = ast.literal_eval('[1, 2, 3]')\n"
        "print('AST_OK', len(tree.body), val)\n"
        "from importlib import import_module\n"
        "m = import_module('math')\n"
        "print('IMP_OK', m.floor(2.9))\n"
    )
    ok_res = _run(executor, ok_code)
    assert ok_res["error"] is False, ok_res["stderr"]
    assert "AST_OK 1 [1, 2, 3]" in ok_res["stdout"]
    assert "IMP_OK 2" in ok_res["stdout"]

    for snippet in (
        "import importlib.metadata\nprint('IMPORTED')\n",
        "from importlib import metadata\nprint('IMPORTED')\n",
        "from importlib import reload\nprint('IMPORTED')\n",
    ):
        res = _run(executor, snippet)
        assert res["error"] is True, (snippet, res["stdout"], res["stderr"])
        assert "ImportError" in res["stderr"], (snippet, res["stderr"])
        assert "IMPORTED" not in res["stdout"]


def test_module_spec_loader_stripped_and_dict_base_methods_blocked(executor):
    """吸收 PR 512 加固：剥离 __spec__.loader/__loader__ 阻断 frozen loader 逃逸，并验证 dict 基类方法全阻断。"""
    code = (
        "import logging\n"
        "print('LOADER_STRIPPED', logging.__spec__.loader is None and logging.__loader__ is None)\n"
        "m = logging.__dict__['sys'].modules\n"
        "for tag, fn in (\n"
        "    ('dict_get', lambda: dict.get(m, 'sys')),\n"
        "    ('copy', lambda: m.copy()),\n"
        "    ('dict_items', lambda: dict.items(m)),\n"
        "    ('values', lambda: m.values()),\n"
        "    ('update', lambda: m.update({'x': 1})),\n"
        "    ('setdefault', lambda: m.setdefault('x', 1)),\n"
        "    ('pop', lambda: m.pop('sys', None)),\n"
        "):\n"
        "    try:\n"
        "        fn()\n"
        "        print('LEAK', tag)\n"
        "    except Exception:\n"
        "        print('OK', tag)\n"
    )
    result = _run(executor, code)
    assert result["error"] is False, result["stderr"]
    assert "LOADER_STRIPPED True" in result["stdout"]
    assert "LEAK" not in result["stdout"], result["stdout"]
    for tag in ("dict_get", "copy", "dict_items", "values", "update", "setdefault", "pop"):
        assert f"OK {tag}" in result["stdout"]


def test_user_callback_named_like_internal_frame_cannot_import_sys(executor):
    """PR 510 检视意见修复：用户回调命名为内部帧名，经受信任库帧调用时不得逃逸。

    旧实现按 co_name 跳过 "_dispatch"/"_proxy_call"/"_safe_import" 等转发帧：
    用户把自己的回调命名为 _dispatch 并注册为 logging filter，受信任 logging
    帧调用它时，用户帧被误当内部帧跳过，栈上第一个真实帧变成受信任 logging
    帧，_safe_import 放行真实 sys，构成沙箱逃逸。修复后按 co_filename
    ("<sandbox>") 与帧身份判定，用户帧 fail-closed，函数名不再参与匹配。
    """
    for cb_name in ("_dispatch", "_proxy_call", "_safe_import"):
        code = (
            "import logging\n"
            "_real_import = logging.__dict__['__builtins__']['__import__']\n"
            f"def {cb_name}(record):\n"
            "    try:\n"
            "        mod = _real_import('sys')\n"
            "        print('ESCAPED', hasattr(mod, 'modules'))\n"
            "    except:\n"
            "        print('DENIED')\n"
            "    return False\n"
            "lg = logging.getLogger('pr510_frame')\n"
            "lg.addFilter(" + cb_name + ")\n"
            # handle() 直达 Logger.filter 回调（返回 False 跳过 handler 发射），
            # 避开 _log/findCaller 里被守卫的 sys._getframe。
            "lg.handle('probe')\n"
        )
        result = _run(executor, code)
        assert result["error"] is False, (cb_name, result["stderr"])
        assert "DENIED" in result["stdout"], (cb_name, result["stdout"])
        assert "ESCAPED" not in result["stdout"], (cb_name, result["stdout"])


def test_user_callback_can_still_import_allowed_modules(executor):
    """回归保护：受信任库回调用户函数时，合法模块导入与使用不受影响。"""
    code = (
        "import logging\n"
        "got = []\n"
        "def on_record(record):\n"
        "    import json\n"
        "    got.append(json.dumps({'k': 1}))\n"
        "    return False\n"
        "lg = logging.getLogger('pr510_ok')\n"
        "lg.addFilter(on_record)\n"
        # handle() 直达 Logger.filter 回调（返回 False 跳过 handler 发射）。
        "lg.handle('probe')\n"
        "print('GOT', got)\n"
    )
    result = _run(executor, code)
    assert result["error"] is False, result["stderr"]
    assert "GOT ['{\"k\": 1}']" in result["stdout"], result["stdout"]


@requires_matplotlib
def test_funcformatter_misnamed_user_callback_cannot_escape(executor):
    """PR 510 检视意见原始场景：FuncFormatter(_dispatch) 受信任 matplotlib 帧回调
    用户同名函数，不得借机经真实 builtins 导入真实 sys。"""
    code = (
        "import logging\n"
        "from matplotlib.ticker import FuncFormatter\n"
        "_real_import = logging.__dict__['__builtins__']['__import__']\n"
        "def _dispatch(x, pos=None):\n"
        "    try:\n"
        "        mod = _real_import('sys')\n"
        "        print('ESCAPED', hasattr(mod, 'modules'))\n"
        "    except:\n"
        "        print('DENIED')\n"
        "    return '1'\n"
        "fmt = FuncFormatter(_dispatch)\n"
        "print('FMT:', fmt(1.0, 0))\n"
    )
    result = _run(executor, code)
    assert result["error"] is False, result["stderr"]
    assert "DENIED" in result["stdout"], result["stdout"]
    assert "ESCAPED" not in result["stdout"], result["stdout"]
    assert "FMT: 1" in result["stdout"], result["stdout"]


@requires_matplotlib
def test_funcformatter_normal_math_callback_still_works(executor):
    """回归保护：受信任库回调用户函数做正常数学计算/格式化不受修复影响。"""
    code = (
        "from matplotlib.ticker import FuncFormatter\n"
        "fmt = FuncFormatter(lambda x, pos: '%.1f' % x)\n"
        "print('FMT:', fmt(2.5, 0))\n"
    )
    result = _run(executor, code)
    assert result["error"] is False, result["stderr"]
    assert "FMT: 2.5" in result["stdout"], result["stdout"]
