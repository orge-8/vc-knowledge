"""冒烟测试：不启动 MaiBot，用 FakeHost 跑完插件生命周期与三个 Tool。

运行: python tests/smoke_test.py

与 pytest 测试的分工：
  - pytest（tests/test_*.py）用假 transport，**完全离线**，验逻辑
  - 本文件用 FakeHost + 真实 transport，**会连 vcpedia.cn**，验「装进 MaiBot 能跑」

两者都要跑：pytest 绿但冒烟挂，说明装配错（配置模型、ctx、生命周期）；
冒烟绿但 pytest 挂，说明边界逻辑有问题。
"""

import asyncio
import json
import pathlib
import sys

PLUGIN_DIR = pathlib.Path(__file__).resolve().parent.parent


def main() -> int:
    try:
        import maibot_sdk  # noqa: F401
    except Exception:
        print("SKIP: 未安装 maibot-plugin-sdk，跳过冒烟测试（这不代表通过）")
        return 0

    sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
    from fakehost import (
        FakeHost,
        bind_context,
        build_context,
        get_default_config,
        load_plugin_module,
    )

    module = load_plugin_module(PLUGIN_DIR)
    plugin = module.create_plugin()
    plugin_id = "org.orge-8.vc-knowledge"
    host = FakeHost(plugin_id=plugin_id)
    ctx = build_context(plugin_id, rpc_call=host.rpc_call)
    config = get_default_config(getattr(type(plugin), "config_model", None))
    # 冒烟只验查询链路：关掉本地索引，免得脚本里顺带跑一遍全量同步（22 请求）
    config.setdefault("index", {})["enabled"] = False
    bind_context(plugin, ctx, config)

    failures: list[str] = []

    def check(label: str, condition: bool, detail: str = "") -> None:
        if condition:
            print("  PASS  %s" % label)
        else:
            print("  FAIL  %s %s" % (label, detail))
            failures.append(label)

    async def run() -> None:
        print("[1] 生命周期")
        await plugin.on_load()
        # 不断言 config.plugin.enabled：`enabled` 是**宿主保留键**，由 Host 解释
        # （启动激活 / WebUI 启停），插件配置模型刻意不声明它。
        # 直接 bind_context 时没有 Host 的归一化过程，因此这个属性不存在是正常的。
        # 与 manifest 比对，而不是硬编码版本号：config.py 与 _manifest.json 必须同步，
        # 硬编码会让每次 bump 都要改测试，反而掩盖「两处不同步」这个真问题。
        manifest = json.loads((PLUGIN_DIR / "_manifest.json").read_text(encoding="utf-8"))
        check(
            "config_version 与 manifest 同步",
            plugin.config.plugin.config_version == manifest["version"],
            "config=%s manifest=%s" % (plugin.config.plugin.config_version, manifest["version"]),
        )
        check(
            "配置节齐全",
            all(
                hasattr(plugin.config, name)
                for name in ("site", "index", "network", "result", "tool")
            ),
        )
        check("超时默认 8 秒", plugin.config.network.timeout_seconds == 8)
        check("并发默认 3", plugin.config.network.max_parallel == 3)
        check("on_load 未调用宿主能力", host.calls == [], "实际调用: %s" % host.calls)

        print("[2] 工具 1: vc_lookup（真实网络）")
        result = await plugin.tool_vc_lookup(query="乐正绫")
        check("返回 dict", isinstance(result, dict))
        check("有 content", bool(result.get("content")))
        print("       ->", (result.get("content") or "")[:160].replace("\n", " | "))

        print("[2b] 歌曲词条的边界提示（真实网络）")
        song = await plugin.tool_vc_lookup(query="普通DISCO")
        check("歌曲词条含能力边界提示", "歌词原文" in (song.get("content") or ""))
        check("角色词条不含该提示", "歌词原文" not in (result.get("content") or ""))
        print("       ->", (song.get("content") or "")[:160].replace("\n", " | "))

        print("[3] 工具 2: vc_list（真实网络）")
        result = await plugin.tool_vc_list(category="VOCALOID中文殿堂曲", limit=5)
        check("返回 dict", isinstance(result, dict))
        check("有 content", bool(result.get("content")))
        print("       ->", (result.get("content") or "")[:160].replace("\n", " | "))

        print("[4] 工具 3: vc_works（真实网络）")
        result = await plugin.tool_vc_works(name="ilem", limit=5)
        check("返回 dict", isinstance(result, dict))
        check("有 content", bool(result.get("content")))
        print("       ->", (result.get("content") or "")[:160].replace("\n", " | "))

        print("[5] 空参数保护（不应发请求）")
        before = len(host.calls)
        result = await plugin.tool_vc_lookup(query="")
        check("空查询 success=False", result.get("success") is False)
        check("空查询未触发能力调用", len(host.calls) == before)

        print("[6] 卸载")
        await plugin.on_unload()
        check("卸载后 transport 已释放", plugin._transport is None)
        check("卸载后索引任务已停", plugin._index_task is None)

    asyncio.run(run())

    print()
    if failures:
        print("smoke: FAIL (%d 项)" % len(failures))
        for item in failures:
            print("  -", item)
        return 1
    print("smoke: OK")
    return 0


if __name__ == "__main__":
    sys.exit(main())