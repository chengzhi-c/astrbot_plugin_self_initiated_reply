"""主模型直接接收缓存原图；判断识图和表情包开关保持独立。"""

from __future__ import annotations

import asyncio
import base64
import importlib
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from ._support import PNG_BYTES, PNG_DATA_URL, UMO, make_event
from .host_stubs import make_plugin, restore_path_functions
from .test_generation_runner import FakeRuntime


def _image_bytes(source: str) -> bytes:
    if source.startswith("base64://"):
        return base64.b64decode(source.removeprefix("base64://"))
    if source.startswith("data:"):
        return base64.b64decode(source.partition(",")[2])
    return Path(source).read_bytes()


@pytest.mark.parametrize("vision_provider", ["", "caption-provider"])
async def test_main_request_receives_images_or_explicit_captions(
    tmp_path, monkeypatch, vision_provider
):
    plugin, main = make_plugin(
        tmp_path,
        enabled_message_trigger=False,
        vision_main_enabled=True,
        vision_judge_enabled=False,
        vision_skip_stickers=True,
        vision_provider_id=vision_provider,
    )
    runtime = FakeRuntime()
    monkeypatch.setattr(main, "_AGENT_RUNTIME", runtime)
    caption_calls = []

    async def caption(**kwargs):
        caption_calls.append(kwargs)
        return SimpleNamespace(completion_text="一只坐在窗边的猫")

    async def resolve_provider(_umo, preferred):
        return preferred or "session-model"

    monkeypatch.setattr(plugin.bridge, "llm_generate_direct", caption)
    monkeypatch.setattr(plugin.bridge, "resolve_provider_id", resolve_provider)
    event = make_event(message_str="看看这张照片")
    photo_url = "https://cdn.example.test/photo.png"
    local_source = tmp_path / "host-photo.png"
    local_source.write_bytes(PNG_BYTES)
    event.get_platform_name = lambda: "aiocqhttp"
    event.message_obj.raw_message = {
        "message": [
            {"type": "image", "data": {"url": photo_url, "file": "photo.png", "subType": 0}},
            {
                "type": "image",
                "data": {"url": "https://cdn.example.test/sticker.png", "subType": 1},
            },
        ]
    }
    event.get_messages = lambda: [
        SimpleNamespace(
            type="image", url=str(local_source), file=str(local_source), path=str(local_source)
        ),
        SimpleNamespace(
            type="image",
            url="data:image/png;base64," + base64.b64encode(PNG_BYTES + b"sticker").decode(),
        ),
    ]

    async def download(url):
        assert url == photo_url
        return PNG_DATA_URL

    monkeypatch.setattr(plugin._vision.get_image_parser(), "_download_image_data_url", download)
    try:
        await plugin.on_message(event)
        # 确认已冻结，单独定位主 Agent 是否收到原图。
        captures = list(plugin._vision._captures)
        await asyncio.wait_for(asyncio.gather(*captures), timeout=2)
        reply, _ = await plugin._generation.generate(UMO, plugin._state_for(UMO), force=True)
        assert reply == "你好呀"
        req = runtime.built_reqs[0]
        assert "看看这张照片" in req.prompt
        if vision_provider:
            assert req.image_urls == []
            assert "一只坐在窗边的猫" in req.prompt
            assert len(caption_calls) == 1
            assert caption_calls[0]["provider_id"] == "caption-provider"
        else:
            assert len(req.image_urls) == 1, "主模型请求丢失缓存原图"
            assert _image_bytes(req.image_urls[0]) == PNG_BYTES
            assert caption_calls == [], "跟随主模型时应在同一次回复中直接识图"
    finally:
        await plugin.terminate()
        restore_path_functions(main)


@pytest.mark.parametrize("native", [False, True])
async def test_context_waits_for_its_pending_image_capture(tmp_path, monkeypatch, native):
    plugin, main = make_plugin(tmp_path, enabled_message_trigger=False, vision_main_enabled=True)
    image = importlib.import_module(f"{main.__package__}.image")
    parser = plugin._vision.get_image_parser()
    started, release = asyncio.Event(), asyncio.Event()
    prepare = parser.prepare_batch

    async def slow_prepare(images):
        started.set()
        await release.wait()
        return await prepare(images)

    async def resolve_provider(*_):
        return "caption-provider"

    async def caption(**_kwargs):
        return SimpleNamespace(completion_text="一只坐在窗边的猫")

    monkeypatch.setattr(parser, "prepare_batch", slow_prepare)
    monkeypatch.setattr(plugin.bridge, "resolve_provider_id", resolve_provider)
    monkeypatch.setattr(plugin.bridge, "llm_generate_direct", caption)
    active_at = time.time()
    pending = None
    try:
        await plugin._vision.capture(
            UMO,
            active_at=active_at,
            images=[image.ImageInfo(file_path=PNG_DATA_URL)],
        )
        await started.wait()
        pending = asyncio.create_task(
            plugin._vision.get_image_urls(UMO, before=active_at)
            if native
            else plugin._vision.build_context(UMO, enabled=True, before=active_at)
        )
        await asyncio.sleep(0)
        release.set()
        result = await pending
        if native:
            assert len(result) == 1
            assert _image_bytes(result[0]) == PNG_BYTES
        else:
            assert "一只坐在窗边的猫" in result, "下载尚未完成时图片被提前判为空"
    finally:
        release.set()
        if pending is not None:
            await asyncio.gather(pending, return_exceptions=True)
        await plugin.terminate()
        restore_path_functions(main)


@pytest.mark.parametrize("clear_session", [False, True])
async def test_pending_image_survives_new_messages_until_session_is_cleared(
    tmp_path, monkeypatch, clear_session
):
    plugin, main = make_plugin(
        tmp_path,
        enabled_message_trigger=False,
        vision_main_enabled=True,
        vision_judge_enabled=False,
        vision_skip_stickers=True,
        abandon_stale_on_new_message=True,
    )
    parser = plugin._vision.get_image_parser()
    started, release = asyncio.Event(), asyncio.Event()
    prepare = parser.prepare_batch

    async def slow_prepare(images):
        started.set()
        try:
            await release.wait()
        except asyncio.CancelledError:
            pass
        return await prepare(images)

    monkeypatch.setattr(parser, "prepare_batch", slow_prepare)
    photo = make_event(message_str="")
    photo.get_messages = lambda: [SimpleNamespace(type="image", url=PNG_DATA_URL)]
    sticker = make_event(message_str="")
    sticker.get_messages = lambda: [SimpleNamespace(type="image", url=PNG_DATA_URL, subType=1)]
    try:
        await plugin.on_message(photo)
        await started.wait()
        await plugin.on_message(make_event(message_str="看看刚才那张图"))
        await plugin.on_message(sticker)
        if clear_session:
            plugin._coordinator.invalidate(UMO)
        release.set()
        sources = await plugin._vision.get_image_urls(UMO, before=time.time())
        if clear_session:
            assert sources == []
        else:
            assert len(sources) == 1
            assert _image_bytes(sources[0]) == PNG_BYTES
    finally:
        release.set()
        await plugin.terminate()
        restore_path_functions(main)


async def test_native_images_filter_snapshot_and_keep_shared_capture_after_cancel(
    tmp_path, monkeypatch
):
    plugin, main = make_plugin(
        tmp_path,
        enabled_message_trigger=False,
        vision_main_enabled=True,
        vision_skip_stickers=True,
        vision_max_images=1,
    )
    image = importlib.import_module(f"{main.__package__}.image")
    parser = plugin._vision.get_image_parser()
    started, release = asyncio.Event(), asyncio.Event()
    prepare = parser.prepare_batch
    active_at = time.time()

    async def slow_prepare(images):
        started.set()
        await release.wait()
        return await prepare(images)

    monkeypatch.setattr(parser, "prepare_batch", slow_prepare)
    try:
        plugin._coordinator.capture_images(
            UMO,
            active_at + 1,
            [image.ImageInfo(prepared_source="future.png")],
        )
        plugin._coordinator.capture_images(
            UMO,
            active_at,
            [image.ImageInfo(prepared_source="sticker.gif", is_sticker=True)],
        )
        await plugin._vision.capture(
            UMO,
            active_at=active_at,
            images=[image.ImageInfo(file_path=PNG_DATA_URL)],
        )
        await started.wait()
        captures = list(plugin._vision._captures)
        assert await plugin._vision.get_image_urls("other-session", before=active_at) == []
        assert await plugin._vision.get_image_urls(UMO, before=active_at - 1) == []
        waiter = asyncio.create_task(plugin._vision.get_image_urls(UMO, before=active_at))
        await asyncio.sleep(0)
        waiter.cancel()
        with pytest.raises(asyncio.CancelledError):
            await waiter
        release.set()
        await asyncio.gather(*captures)
        sources = await plugin._vision.get_image_urls(UMO, before=active_at)
        assert len(sources) == 1
        assert _image_bytes(sources[0]) == PNG_BYTES
    finally:
        release.set()
        await plugin.terminate()
        restore_path_functions(main)


async def test_main_images_wait_for_pending_local_snapshot(tmp_path, monkeypatch):
    plugin, main = make_plugin(tmp_path, enabled_message_trigger=False, vision_main_enabled=True)
    image = importlib.import_module(f"{main.__package__}.image")
    parser = plugin._vision.get_image_parser()
    started, release = asyncio.Event(), asyncio.Event()
    snapshot = parser.snapshot_local_sources

    async def slow_snapshot(images):
        started.set()
        await release.wait()
        return await snapshot(images)

    monkeypatch.setattr(parser, "snapshot_local_sources", slow_snapshot)
    active_at = time.time()
    capture = asyncio.create_task(
        plugin._vision.capture(
            UMO,
            active_at=active_at,
            images=[image.ImageInfo(file_path=PNG_DATA_URL)],
        )
    )
    pending = None
    try:
        await started.wait()
        pending = asyncio.create_task(plugin._vision.get_image_urls(UMO, before=active_at))
        await asyncio.sleep(0)
        release.set()
        sources = await pending
        assert len(sources) == 1, "本地快照尚未完成时主模型图片被提前判为空"
        assert _image_bytes(sources[0]) == PNG_BYTES
    finally:
        release.set()
        await asyncio.gather(capture, return_exceptions=True)
        if pending is not None:
            await asyncio.gather(pending, return_exceptions=True)
        await plugin.terminate()
        restore_path_functions(main)


async def test_main_image_survives_cache_cleanup_during_request_hook(tmp_path, monkeypatch):
    plugin, main = make_plugin(
        tmp_path,
        enabled_message_trigger=False,
        vision_main_enabled=True,
        vision_image_age_sec=60,
        generation_timeout_sec=300,
    )
    runtime = FakeRuntime()
    monkeypatch.setattr(main, "_AGENT_RUNTIME", runtime)
    hook_started, release = asyncio.Event(), asyncio.Event()

    async def hook(*_):
        hook_started.set()
        await release.wait()
        return False

    monkeypatch.setattr(main, "call_event_hook", hook)
    event = make_event(message_str="看看这张照片")
    event.get_messages = lambda: [SimpleNamespace(type="image", url=PNG_DATA_URL)]
    task = None
    try:
        await plugin.on_message(event)
        await asyncio.gather(*list(plugin._vision._captures))
        task = asyncio.create_task(
            plugin._generation.generate(UMO, plugin._state_for(UMO), force=True)
        )
        await asyncio.wait_for(hook_started.wait(), timeout=2)
        req = runtime.built_reqs[0]
        assert _image_bytes(req.image_urls[0]) == PNG_BYTES
        assert not runtime.run_started.is_set()
        scheduler = importlib.import_module(f"{main.__package__}.scheduler")
        monkeypatch.setattr(scheduler, "now_ts", lambda: time.time() + 181)
        assert await plugin._scheduler.run_image_cleanup() == 1
        assert _image_bytes(req.image_urls[0]) == PNG_BYTES
        release.set()
        reply, _ = await task
        assert reply == "你好呀"
    finally:
        release.set()
        if task is not None:
            await task
        await plugin.terminate()
        restore_path_functions(main)
