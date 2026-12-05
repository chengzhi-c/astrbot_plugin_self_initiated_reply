"""MessageRecorderBridge 分支。

覆盖 image/recorder_bridge.py 的全部分支：_ensure_api 的探测回退链、
get_local_image_path / resolve_relative_path / image_to_data_url 的
拒绝路径与成功路径（含 MIME 魔数校验）。
"""

from __future__ import annotations

import base64
import importlib
import inspect
import sqlite3
from contextlib import closing
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from .host_stubs import ROOT, load_package

PACKAGE_NAME = "selfreply_recorder_test_package"

# 1x1 透明 PNG
PNG_BYTES = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mP8z8BQDwAEhQGAhKmMIQAAAABJRU5ErkJggg=="
)


def _load_bridge():
    return load_package(PACKAGE_NAME, "image.recorder_bridge")


@pytest.fixture(scope="module")
def bridge_mod():
    from .host_stubs import install_astrbot_stubs

    install_astrbot_stubs()
    return _load_bridge()


def _api_with(record=None, resolver=None, *, record_result=None):
    """构造 recorder API 桩。"""

    class FakeRecorderApi:
        async def get_by_platform_message_id(self, message_id, platform=None):
            if record_result is not None:
                return record_result
            return record

        def get_media_absolute_path(self, value):
            if resolver is None:
                return None
            return resolver(value)

    return FakeRecorderApi()


def _context_with(api):
    class Meta:
        star_cls = type("Star", (), {"get_api": lambda self: api})()

    class FakeContext:
        def get_registered_star(self, name):
            return Meta()

    return FakeContext()


def _record_with(*images: dict[str, Any]) -> Any:
    class Record:
        def get_message_chain_list(self):
            return list(images)

    return Record()


# ============================================================================
# _ensure_api
# ============================================================================


def _star_context(star: Any) -> Any:
    """注册一个 star 的上下文：``get_registered_star`` 返回 meta.star_cls = star。"""
    return SimpleNamespace(get_registered_star=lambda _name: SimpleNamespace(star_cls=star))


def _raising_context() -> Any:
    def boom(_name):
        raise OSError("boom")

    return SimpleNamespace(get_registered_star=boom)


@pytest.mark.parametrize(
    "context",
    [
        pytest.param(None, id="without_context"),
        pytest.param(SimpleNamespace(), id="without_get_registered_star"),
        pytest.param(SimpleNamespace(get_registered_star=lambda _name: None), id="star_missing"),
        pytest.param(_star_context(SimpleNamespace()), id="no_api_method"),
        pytest.param(_raising_context(), id="probe_raises"),
        pytest.param(_star_context(SimpleNamespace(get_api=None)), id="get_api_not_callable"),
    ],
)
async def test_ensure_api_false_when_host_unusable(bridge_mod, context) -> None:
    """探测链任一环节不可用都判负，不抛给调用方，也不留下半成品 _api。"""
    bridge = bridge_mod.MessageRecorderBridge(context)
    assert await bridge._ensure_api() is False
    assert bridge._api is None


async def test_ensure_api_caches_result(bridge_mod) -> None:
    api = _api_with(record=None)
    ctx = _context_with(api)
    bridge = bridge_mod.MessageRecorderBridge(ctx)
    assert await bridge._ensure_api() is True
    assert bridge._api is api

    # 成功 API 仍正缓存：破坏探测源后二次调用不重新探测。
    def boom(name):
        raise OSError("probe must not rerun")

    ctx.get_registered_star = boom
    assert await bridge._ensure_api() is True


async def test_ensure_api_resolves_async_get_api(bridge_mod, tmp_path) -> None:
    """第三方 recorder 的 ``get_api`` 返回协程时，桥必须仍能取到本地图片路径。

    本模块对宿主 API 一律经 ``maybe_await`` 取值（``get_by_platform_message_id``
    同例），探测入口不得例外：coroutine 直接存进 ``self._api`` 时 ``is not None``
    判真，后续属性查找抛 ``AttributeError`` 又被调用点的 ``except`` 吞成 DEBUG，
    于是本地文件通道永久静默失效。
    """
    target = tmp_path / "recorded.png"
    target.write_bytes(PNG_BYTES)
    api = _api_with(
        record=_record_with(
            {"type": "image", "url": "https://x/y.png", "local_path": "media/a.png"}
        ),
        resolver=lambda _value: target,
    )

    class AsyncStar:
        async def get_api(self):
            return api

    class Context:
        def get_registered_star(self, _name):
            return SimpleNamespace(star_cls=AsyncStar())

    bridge = bridge_mod.MessageRecorderBridge(Context())

    found = await bridge.get_local_image_path("m1", "https://x/y.png")

    assert found == target
    assert not inspect.isawaitable(bridge._api)


async def test_ensure_api_retries_after_initial_miss(bridge_mod) -> None:
    api = _api_with(record=None)

    class Context:
        available = False

        def get_registered_star(self, name):
            return _context_with(api).get_registered_star(name) if self.available else None

    context = Context()
    bridge = bridge_mod.MessageRecorderBridge(context)

    assert await bridge._ensure_api() is False
    context.available = True
    assert await bridge._ensure_api() is True
    assert bridge._api is api


# ============================================================================
# get_local_image_path
# ============================================================================


async def test_get_local_image_path_empty_message_id(bridge_mod) -> None:
    bridge = bridge_mod.MessageRecorderBridge(_context_with(_api_with(record=None)))
    assert await bridge.get_local_image_path("") is None


async def test_get_local_image_path_no_record(bridge_mod) -> None:
    bridge = bridge_mod.MessageRecorderBridge(_context_with(_api_with(record=None)))
    assert await bridge.get_local_image_path("m1", "u1") is None


async def test_get_local_image_path_record_without_images(bridge_mod) -> None:
    record = _record_with({"type": "text", "content": "hi"})
    bridge = bridge_mod.MessageRecorderBridge(_context_with(_api_with(record=record)))
    assert await bridge.get_local_image_path("m1", "u1") is None


async def test_get_local_image_path_no_local_path(bridge_mod) -> None:
    record = _record_with({"type": "image", "url": "u1", "local_path": ""})
    bridge = bridge_mod.MessageRecorderBridge(_context_with(_api_with(record=record)))
    assert await bridge.get_local_image_path("m1", "u1") is None


async def test_get_local_image_path_url_match(bridge_mod, tmp_path) -> None:
    target = tmp_path / "target.png"
    target.write_bytes(PNG_BYTES)

    def resolver(value):
        return str(target)

    record = _record_with(
        {"type": "image", "url": "other", "local_path": "ignored"},
        {"type": "image", "url": "u1", "local_path": str(target)},
    )
    bridge = bridge_mod.MessageRecorderBridge(
        _context_with(_api_with(record=record, resolver=resolver))
    )
    result = await bridge.get_local_image_path("m1", "u1")
    assert result == target


@pytest.mark.parametrize("same_session", [True, False])
async def test_recorded_image_lookup_matches_platform_and_source(
    bridge_mod, tmp_path, monkeypatch, same_session
) -> None:
    image = importlib.import_module(f"{PACKAGE_NAME}.image")
    support = importlib.import_module(f"{PACKAGE_NAME}.image._support")
    media = tmp_path / "plugin_data" / bridge_mod.RECORDER_PLUGIN_NAME / "media"
    media.mkdir(parents=True)
    target_payload = PNG_BYTES + b"telegram"
    incoming_url = "https://telegram.test/image.png"
    if not same_session:
        incoming_url = "https://telegram.test/another-chat.png"
        target_payload = PNG_BYTES + b"another-chat"
    with closing(sqlite3.connect(":memory:")) as connection:
        connection.execute(
            "CREATE TABLE messages (platform, message_id, timestamp, url, local_path, "
            "UNIQUE(platform, message_id))"
        )
        for timestamp, platform in enumerate(("telegram", "discord")):
            (media / f"{platform}.png").write_bytes(PNG_BYTES + platform.encode())
            connection.execute(
                "INSERT INTO messages VALUES (?, ?, ?, ?, ?)",
                (
                    platform,
                    "42",
                    timestamp,
                    f"https://{platform}.test/image.png",
                    f"{platform}.png",
                ),
            )

        class RecorderApi:
            async def get_by_platform_message_id(self, message_id, platform=None):
                # 记录器按平台和消息 ID 唯一；未指定平台时取跨平台最新记录。
                row = connection.execute(
                    "SELECT url, local_path FROM messages WHERE message_id = ? "
                    "AND (? IS NULL OR platform = ?) ORDER BY timestamp DESC LIMIT 1",
                    (message_id, platform, platform),
                ).fetchone()
                return _record_with({"type": "image", "url": row[0], "local_path": row[1]})

            def get_media_absolute_path(self, value):
                return media / value

        event = SimpleNamespace(
            message_id="42",
            get_platform_name=lambda: "telegram",
            get_messages=lambda: [SimpleNamespace(type="image", url=incoming_url)],
        )
        extracted = image.ImageExtractor.extract_images(event)
        parser = image.ImageParser(
            object(),
            recorder_bridge=bridge_mod.MessageRecorderBridge(_context_with(RecorderApi())),
            data_root=tmp_path,
        )
        downloads = []

        async def fetch(url):
            downloads.append(url)
            return support.to_data_url("image/png", target_payload)

        monkeypatch.setattr(parser, "_fetch_image_data_url", fetch)

        result = await parser._resolve_image_url(extracted[0])

    assert result == support.to_data_url("image/png", target_payload)
    assert downloads == ([] if same_session else [incoming_url])


@pytest.mark.parametrize("urls", [("a",), ("a", "b")])
@pytest.mark.parametrize("image_url", ["", "unmatched"])
async def test_get_local_image_path_requires_source_match(
    bridge_mod, tmp_path, urls, image_url
) -> None:
    target = tmp_path / "first.png"
    target.write_bytes(PNG_BYTES)
    record = _record_with(
        *({"type": "image", "url": url, "local_path": str(target)} for url in urls)
    )
    bridge = bridge_mod.MessageRecorderBridge(
        _context_with(_api_with(record=record, resolver=lambda _value: target))
    )
    assert await bridge.get_local_image_path("m1", image_url) is None


async def test_get_local_image_path_resolution_failure(bridge_mod) -> None:
    record = _record_with({"type": "image", "url": "u1", "local_path": "missing.png"})
    bridge = bridge_mod.MessageRecorderBridge(
        _context_with(_api_with(record=record, resolver=lambda value: None))
    )
    assert await bridge.get_local_image_path("m1", "u1") is None


async def test_get_local_image_path_exception(bridge_mod) -> None:
    async def boom(message_id, platform=None):
        raise OSError("db down")

    api = SimpleNamespace(get_by_platform_message_id=boom)
    bridge = bridge_mod.MessageRecorderBridge(_context_with(api))
    assert await bridge.get_local_image_path("m1", "u1") is None


# ============================================================================
# resolve_relative_path
# ============================================================================


async def test_resolve_relative_path_empty(bridge_mod) -> None:
    bridge = bridge_mod.MessageRecorderBridge(_context_with(_api_with(record=None)))
    assert await bridge.resolve_relative_path("") is None


async def test_resolve_relative_path_without_resolver(bridge_mod) -> None:
    api = _api_with(record=None, resolver=None)
    bridge = bridge_mod.MessageRecorderBridge(_context_with(api))
    assert await bridge.resolve_relative_path("x.png") is None


async def test_resolve_relative_path_missing_file(bridge_mod) -> None:
    api = _api_with(record=None, resolver=lambda value: str(ROOT / "no_such.png"))
    bridge = bridge_mod.MessageRecorderBridge(_context_with(api))
    assert await bridge.resolve_relative_path("no_such.png") is None


async def test_resolve_relative_path_success(bridge_mod, tmp_path) -> None:
    target = tmp_path / "ok.png"
    target.write_bytes(PNG_BYTES)
    api = _api_with(record=None, resolver=lambda value: str(target))
    bridge = bridge_mod.MessageRecorderBridge(_context_with(api))
    assert await bridge.resolve_relative_path("ok.png") == target


async def test_resolve_relative_path_accepts_async_resolver(bridge_mod, tmp_path) -> None:
    """宿主 ``get_media_absolute_path`` 返回协程时也必须取到路径。

    裸调用会把协程对象交给 ``Path()``，抛 TypeError 后被就地 except 吞成 DEBUG，
    本地文件通道因此永久静默失效；本模块其余宿主调用一律经 ``maybe_await``。
    """
    target = tmp_path / "ok.png"
    target.write_bytes(PNG_BYTES)

    async def resolver(_value):
        return str(target)

    api = _api_with(record=None, resolver=resolver)
    bridge = bridge_mod.MessageRecorderBridge(_context_with(api))
    assert await bridge.resolve_relative_path("ok.png") == target


async def test_resolve_relative_path_exception(bridge_mod) -> None:
    def boom(value):
        raise OSError("boom")

    api = _api_with(record=None, resolver=boom)
    bridge = bridge_mod.MessageRecorderBridge(_context_with(api))
    assert await bridge.resolve_relative_path("x.png") is None


async def test_resolve_relative_path_resolver_not_callable(bridge_mod) -> None:
    """api 的 get_media_absolute_path 不可调用时判负。"""

    class StubApi:
        get_media_absolute_path = None

    bridge = bridge_mod.MessageRecorderBridge(_context_with(StubApi()))
    assert await bridge.resolve_relative_path("x.png") is None


# ============================================================================
# image_to_data_url
# ============================================================================


def test_image_to_data_url_missing_file(bridge_mod, tmp_path) -> None:
    assert bridge_mod.MessageRecorderBridge.image_to_data_url(tmp_path / "none.png") is None


def test_image_to_data_url_empty_or_oversized(bridge_mod, tmp_path) -> None:
    empty = tmp_path / "empty.png"
    empty.write_bytes(b"")
    assert bridge_mod.MessageRecorderBridge.image_to_data_url(empty) is None

    huge = tmp_path / "huge.png"
    huge.write_bytes(b"x" * (10 * 1024 * 1024 + 1))
    assert bridge_mod.MessageRecorderBridge.image_to_data_url(huge) is None


def test_image_to_data_url_rejects_non_image(bridge_mod, tmp_path) -> None:
    text = tmp_path / "secret.txt"
    text.write_bytes(b"not an image at all")
    assert bridge_mod.MessageRecorderBridge.image_to_data_url(text) is None


def test_image_to_data_url_success(bridge_mod, tmp_path) -> None:
    img = tmp_path / "img.png"
    img.write_bytes(PNG_BYTES)
    data_url = bridge_mod.MessageRecorderBridge.image_to_data_url(img)
    assert data_url is not None
    assert data_url.startswith("data:image/png;base64,")
    assert data_url.split(",", 1)[1] == base64.b64encode(PNG_BYTES).decode("ascii")


def test_image_to_data_url_os_error(bridge_mod, tmp_path, monkeypatch) -> None:
    # read_bytes 抛 OSError（模拟不可读文件）必须真实触发 except 分支。
    # 目录路径会被 is_file() 先行拒绝（那是拒绝路径，不是异常路径），
    # 原测试名为 os_error 实为 is_file 分支，属假断言，已改为真实触发。
    target = tmp_path / "locked.png"
    target.write_bytes(b"\x89PNG\r\n\x1a\n")

    def boom(self):
        raise OSError("access denied")

    monkeypatch.setattr(Path, "read_bytes", boom)
    assert bridge_mod.MessageRecorderBridge.image_to_data_url(target) is None


def test_image_parser_recorder_bridge_is_scoped_to_plugin_context(bridge_mod, tmp_path) -> None:
    vision_runtime = importlib.import_module(f"{PACKAGE_NAME}.image.vision_runtime")

    def service(context, cache_name):
        return vision_runtime.VisionService(
            settings=SimpleNamespace(vision_enabled=True, vision_timeout_sec=20),
            bridge=object(),
            context=context,
            source_cache_dir=tmp_path / cache_name,
            data_root=tmp_path,
            coordinator=object(),
            is_stopping=lambda: False,
            track_background_task=lambda task: task.close(),
            quarantine_task=lambda _task, _reason: None,
        )

    first_context = object()
    second_context = object()
    first = service(first_context, "a").get_image_parser()
    second = service(second_context, "b").get_image_parser()

    assert first is not None and second is not None
    assert first._recorder_bridge is not second._recorder_bridge
    assert first._recorder_bridge._context is first_context
    assert second._recorder_bridge._context is second_context
