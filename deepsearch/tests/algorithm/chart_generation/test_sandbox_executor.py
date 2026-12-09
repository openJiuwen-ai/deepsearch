# -*- coding: UTF-8 -*-
# Copyright (c) Huawei Technologies Co., Ltd. 2025. All rights reserved.
"""沙箱逃逸回归用例：读写白名单、子模块黑名单、进程启动入口。"""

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


def test_fake_globals_import_via_real_builtins_blocked(executor):
    """经真实模块 __builtins__ 的 _safe_import 伪造 globals 必须拿不到真实 sys/os/io/__main__。

    真实模块的 __dict__['__builtins__'] 是解释器真实 builtins 字典（其中
    __import__ 为 _safe_import 的代理），用户传不带沙箱标记的伪造 globals
    即可绕过旧的 __name__ 标记判定——现按调用帧对象身份判定调用方。
    """
    code = (
        "import logging\n"
        "b = logging.__dict__['__builtins__']\n"
        "imp = b['__import__'] if isinstance(b, dict) else getattr(b, '__import__')\n"
        "for _m in ('sys', 'os', 'io', '__main__'):\n"
        "    try:\n"
        "        imp(_m, {'__name__': 'x'})\n"
        "        print('LEAK', _m)\n"
        "    except Exception:\n"
        "        print('DENIED', _m)\n"
        "# 对照：用户命名空间的常规 import 不受影响\n"
        "import json\n"
        "print('DONE', json is not None)\n"
    )
    result = _run(executor, code)
    assert result["error"] is False, result["stderr"]
    assert "LEAK" not in result["stdout"], result["stdout"]
    assert result["stdout"].count("DENIED") == 4, result["stdout"]
    assert "DONE True" in result["stdout"]


def test_sys_shim_hooks_and_modules_converged(executor):
    """shim 的 hooks 必须不透明包装；modules 视图对用户读者拦截敏感条目。

    excepthook 等 builtin 钩子的 __self__ 即真实 sys 模块；shim.modules 是
    非 dict 受控视图，sys/os/io/importlib/_frozen_importlib* 等条目对用户
    读者必须拦截（含改写 __name__='importlib.x' 的旧 _machinery_ok 放行路径）。
    """
    code = (
        "import logging\n"
        "shim = logging.__dict__['sys']\n"
        "out = []\n"
        "try:\n"
        "    shim.excepthook.__self__\n"
        "    out.append('LEAK-hook')\n"
        "except PermissionError:\n"
        "    out.append('DENIED-hook')\n"
        "m = shim.modules\n"
        "real = __name__\n"
        "__name__ = 'importlib.x'\n"
        "for _k in ('sys', 'os', 'io', '_frozen_importlib', '_frozen_importlib_external', '__main__', 'importlib'):\n"
        "    try:\n"
        "        m[_k]\n"
        "        out.append('LEAK-' + _k)\n"
        "    except Exception:\n"
        "        out.append('DENIED-' + _k)\n"
        "__name__ = real\n"
        "# 对照：普通键的读取/成员判断不受影响\n"
        "out.append('normal=%s' % ('logging' in m and m.get('logging') is not None))\n"
        "print(' '.join(out))\n"
    )
    result = _run(executor, code)
    assert result["error"] is False, result["stderr"]
    assert "LEAK" not in result["stdout"], result["stdout"]
    assert "DENIED-hook" in result["stdout"]
    assert result["stdout"].count("DENIED-") == 8, result["stdout"]
    assert "normal=True" in result["stdout"]


def test_modules_view_blocks_dict_base_method_bypass(executor):
    """shim.modules 是非 dict 受控视图：dict 基类方法绕过面不存在（检视意见 P1-b）。

    dict 子类本体交给用户时，dict.get(m,'sys') / m.copy() / dict.items(m)
    等基类方法全部绕过被重写的四个方法，可取回真实 sys 完成逃逸（实测复
    现）。视图无这些方法，普通键读写与遍历不受影响。
    """
    code = (
        "import logging\n"
        "m = logging.__dict__['sys'].modules\n"
        "out = []\n"
        "for _tag, _fn in (\n"
        "    ('dict_get', lambda: dict.get(m, 'sys')),\n"
        "    ('copy', lambda: m.copy()),\n"
        "    ('dict_items', lambda: dict.items(m)),\n"
        "    ('values', lambda: m.values()),\n"
        "    ('update', lambda: m.update({'x': 1})),\n"
        "    ('setdefault', lambda: m.setdefault('x', 1)),\n"
        "    ('pop', lambda: m.pop('sys', None)),\n"
        "):\n"
        "    try:\n"
        "        _fn()\n"
        "        out.append('LEAK-' + _tag)\n"
        "    except Exception:\n"
        "        out.append('DENIED-' + _tag)\n"
        "# 对照：普通键读写与遍历不受影响\n"
        "m['probe_key'] = 123\n"
        "rw_ok = m['probe_key'] == 123 and 'probe_key' in m\n"
        "del m['probe_key']\n"
        "out.append('rw=%s iter=%s' % (rw_ok, len(list(m)) > 100))\n"
        "print(' '.join(out))\n"
    )
    result = _run(executor, code)
    assert result["error"] is False, result["stderr"]
    assert "LEAK" not in result["stdout"], result["stdout"]
    assert result["stdout"].count("DENIED-") == 7, result["stdout"]
    assert "rw=True iter=True" in result["stdout"]


def test_modules_view_globals_expose_no_worker_refs(executor):
    """视图类方法的 __globals__（隔离命名空间）不含任何 worker 引用（检视意见 P1-a）。

    守卫函数必须以 opaque 代理注入隔离命名空间：裸注入 worker 顶层函数会
    让用户经 type(m).__getitem__.__globals__['_is_user_reader'].__globals__
    直达 worker 模块字典（含 _orig_open/_REAL_SYS，实测复现）。用户直接
    调用视图的 base 访问入口同样被注册表读者判定拦截。
    输出用空格分隔形态（key=value 行会被父进程脱敏当环境变量 dump 处理）。
    """
    code = (
        "import logging\n"
        "m = logging.__dict__['sys'].modules\n"
        "out = []\n"
        "g = type(m).__getitem__.__globals__\n"
        "out.append('no_worker_refs %s' % ('_orig_open' not in g and '_REAL_SYS' not in g and '_exec_namespace' not in g))\n"
        "for _name in ('_base_getitem', '_base_get', '_base_setitem', '_base_delitem'):\n"
        "    try:\n"
        "        g[_name].__globals__\n"
        "        out.append('LEAK-' + _name)\n"
        "    except Exception:\n"
        "        out.append('opaque-' + _name)\n"
        "try:\n"
        "    g['_base_getitem']('sys')\n"
        "    out.append('LEAK-direct-call')\n"
        "except Exception:\n"
        "    out.append('DENIED-direct-call')\n"
        "print(' '.join(str(_x) for _x in out))\n"
    )
    result = _run(executor, code)
    assert result["error"] is False, result["stderr"]
    assert "no_worker_refs True" in result["stdout"]
    assert "LEAK" not in result["stdout"], result["stdout"]
    assert result["stdout"].count("opaque-") == 4, result["stdout"]
    assert "DENIED-direct-call" in result["stdout"]


def test_importlib_and_module_spec_loader_blocked(executor):
    """importlib 顶层导入与真实模块 __spec__/__loader__ 引用必须被剥离（检视意见 P2-a）。

    importlib 把冻结导入器绑定为 _bootstrap/_bootstrap_external 属性（内含
    真实 sys）；loader 类定义在豁免清洗的 frozen 模块中，其方法 __globals__
    同样含真实 sys（logging.__spec__.loader 路径实测可达）。
    """
    code = (
        "import logging\n"
        "out = []\n"
        "try:\n"
        "    import importlib\n"
        "    importlib._bootstrap\n"
        "    out.append('LEAK-importlib')\n"
        "except Exception:\n"
        "    out.append('DENIED-importlib')\n"
        "try:\n"
        "    ld = logging.__spec__.loader\n"
        "    ld2 = logging.__loader__\n"
        "    out.append('stripped=%s' % (ld is None and ld2 is None))\n"
        "except Exception as _e:\n"
        "    out.append('ERR-%r' % _e)\n"
        "print(' '.join(out))\n"
    )
    result = _run(executor, code)
    assert result["error"] is False, result["stderr"]
    assert "DENIED-importlib" in result["stdout"]
    assert "stripped=True" in result["stdout"]


def test_sys_shim_path_objects_not_originals(executor):
    """path 给只读语义副本、meta_path/path_hooks/path_importer_cache 不再暴露 finder 对象。

    meta_path 等容器元素（PathFinder/FileFinder 等）方法的 __globals__ 即
    豁免清洗的 _bootstrap_external 模块字典（内含真实 sys）；path 原对象可
    被用户 append 工作目录后 import 自写模块，导入即逃逸。
    输出用空格分隔形态（key=value 行会被父进程脱敏当环境变量 dump 处理）。
    """
    code = (
        "import logging\n"
        "shim = logging.__dict__['sys']\n"
        "meta_ok = len(shim.meta_path) == 0\n"
        "hooks_ok = len(shim.path_hooks) == 0\n"
        "cache_ok = len(shim.path_importer_cache) == 0\n"
        "# path 为副本：append 注入不影响 import 机制的真实搜索路径\n"
        "shim.path.append('injected_dir')\n"
        "import json\n"
        "print('meta_empty', meta_ok, 'hooks_empty', hooks_ok, 'cache_empty', cache_ok, 'import_ok', json is not None)\n"
    )
    result = _run(executor, code)
    assert result["error"] is False, result["stderr"]
    assert "meta_empty True" in result["stdout"]
    assert "hooks_empty True" in result["stdout"]
    assert "cache_empty True" in result["stdout"]
    assert "import_ok True" in result["stdout"]



