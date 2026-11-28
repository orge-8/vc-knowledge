"""测试公共夹具：加载插件包、读 fixture、假 transport。

关键：插件必须按**包**加载（与真机 Runner 一致）。
`tests/` 自己也在包内，所以这里用 conftest 把插件目录注册成包，
各测试文件 `from vc_knowledge import ...` 即可。

这条加载方式不是可选项：实测 `import client` 这种绝对导入在包式加载下
会 ModuleNotFoundError（Host 1.4.8 直接加载失败），相对导入才正确。
"""

import importlib.util
import json
import pathlib
import sys

import pytest

PLUGIN_DIR = pathlib.Path(__file__).resolve().parent.parent
FIXTURE_DIR = pathlib.Path(__file__).resolve().parent / "fixtures"

PACKAGE_NAME = "vc_knowledge"


def _ensure_package() -> None:
    if PACKAGE_NAME in sys.modules:
        return
    spec = importlib.util.spec_from_file_location(
        PACKAGE_NAME,
        PLUGIN_DIR / "plugin.py",
        submodule_search_locations=[str(PLUGIN_DIR)],
    )
    assert spec is not None and spec.loader is not None, "无法构造插件包 spec"
    module = importlib.util.module_from_spec(spec)
    sys.modules[PACKAGE_NAME] = module
    spec.loader.exec_module(module)


@pytest.fixture(scope="session", autouse=True)
def plugin_package():
    """确保插件包已注册。

    真正的注册发生在 conftest **模块导入时**（见文件末尾），
    因为测试模块的 `from vc_knowledge import client` 在 collection 阶段
    就会执行，那时 fixture 还没机会运行。这个 fixture 只是兜底的显式依赖。
    """
    _ensure_package()


def load_fixture(name: str) -> dict:
    """读 fixtures/ 下的真实响应。文件名不带 .json 也可以。"""
    path = FIXTURE_DIR / (name if name.endswith(".json") else name + ".json")
    with path.open(encoding="utf-8") as handle:
        return json.load(handle)


class RecordingTransport:
    """按顺序吐出预置响应，并记录每次调用的参数。

    与 services 里 `transport.get_json(params)` 的签名对齐，
    不继承 Transport —— 测试要的是「编排逻辑」，不是「网络逻辑」。
    """

    def __init__(self, responses: list) -> None:
        self.responses = list(responses)
        self.calls: list[dict] = []
        self.parallel_calls: list[list[dict]] = []

    def get_json(self, params: dict, retry: int = 1):
        del retry
        self.calls.append(params)
        if not self.responses:
            raise AssertionError("Transport 被调用次数超出预置响应数")
        item = self.responses.pop(0)
        if isinstance(item, Exception):
            raise item
        return item

    def get_json_parallel(self, param_sets: list[dict], retry: int = 1):
        del retry
        self.parallel_calls.append(param_sets)
        results = []
        for _ in param_sets:
            if not self.responses:
                results.append(None)
                continue
            item = self.responses.pop(0)
            if isinstance(item, Exception):
                results.append(None)
            else:
                results.append(item)
        return results


@pytest.fixture
def recording_transport():
    return RecordingTransport


@pytest.fixture
def fixture_dir():
    return FIXTURE_DIR


# 必须在 import 阶段就执行：pytest 先 import 测试模块（触发 `from vc_knowledge import ...`）
# 再运行 fixture，晚一步就 ModuleNotFoundError。
_ensure_package()