"""Install a deployment ZIP with the real AstrBot plugin manager in an isolated process."""

from __future__ import annotations

import asyncio
import importlib.metadata
import json
import os
import shutil
import subprocess
import sys
import tempfile
import zipfile
from pathlib import Path
from types import SimpleNamespace


async def probe(archive: Path) -> None:
    import yaml
    from astrbot.core import astrbot_config, db_helper, pip_installer
    from astrbot.core.provider.register import llm_tools
    from astrbot.core.star.context import Context
    from astrbot.core.star.star_manager import PluginManager

    with zipfile.ZipFile(archive) as contents:
        metadata_path = next(
            name for name in contents.namelist() if name.endswith("/metadata.yaml")
        )
        metadata = yaml.safe_load(contents.read(metadata_path))

    versions = {
        name: importlib.metadata.version(name)
        for name in ("astrbot", "httpx", "httpcore", "certifi")
    }
    await db_helper.initialize()
    try:
        pip_installer.pip_install_arg = "--no-index --disable-pip-version-check"
        context = Context(
            event_queue=asyncio.Queue(),
            config=astrbot_config,
            db=db_helper,
            provider_manager=SimpleNamespace(provider_insts=[], llm_tools=llm_tools),
            platform_manager=SimpleNamespace(platform_insts=[], get_insts=lambda: []),
            conversation_manager=None,
            message_history_manager=None,
            persona_manager=None,
            astrbot_config_mgr=SimpleNamespace(get_conf=lambda umo=None: astrbot_config),
            knowledge_base_manager=None,
            cron_manager=None,
        )
        manager = PluginManager(context, astrbot_config)
        Path(manager.plugin_store_path).mkdir(parents=True, exist_ok=True)
        Path(manager.plugin_config_path).mkdir(parents=True, exist_ok=True)
        upload = Path.cwd() / "upload.zip"
        # The host consumes and removes the uploaded archive.
        shutil.copyfile(archive, upload)
        await manager.install_plugin_from_file(str(upload))
        plugin = context.get_registered_star(metadata["name"])
        assert plugin is not None and plugin.activated and plugin.star_cls is not None
        assert plugin.version == str(metadata["version"])
        assert not manager.failed_plugin_dict, manager.failed_plugin_dict
        requirements = Path(manager.plugin_store_path) / plugin.root_dir_name / "requirements.txt"
        # Also exercise pip with core constraints when the precheck skips satisfied dependencies.
        await pip_installer.install(requirements_path=str(requirements))
        assert {name: importlib.metadata.version(name) for name in versions} == versions
        instance = plugin.star_cls
        await manager.turn_off_plugin(plugin.name)
        assert not plugin.activated and instance._terminated
        print("ZIP INSTALL/LOAD/STOP OK", json.dumps(versions))
    finally:
        await db_helper.engine.dispose()


def main() -> int:
    if len(sys.argv) == 3 and sys.argv[1] == "--probe":
        sys.path.insert(0, str(Path.cwd()))
        asyncio.run(probe(Path(sys.argv[2])))
        return 0
    if len(sys.argv) != 2:
        print("Usage: python scripts/install_check.py <plugin.zip>", file=sys.stderr)
        return 2
    archive = Path(sys.argv[1]).resolve(strict=True)
    with tempfile.TemporaryDirectory(prefix="astrbot-install-") as workdir:
        result = subprocess.run(
            [
                sys.executable,
                "-X",
                "utf8",
                "-B",
                str(Path(__file__).resolve()),
                "--probe",
                str(archive),
            ],
            cwd=workdir,
            env={
                **os.environ,
                "ASTRBOT_ROOT": workdir,
                "ASTRBOT_DISABLE_METRICS": "1",
                "PYTHONDONTWRITEBYTECODE": "1",
                "TEMP": workdir,
                "TMP": workdir,
                "TMPDIR": workdir,
            },
            timeout=600,
        )
        return result.returncode


if __name__ == "__main__":
    raise SystemExit(main())
