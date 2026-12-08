import argparse
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path
from tempfile import TemporaryDirectory


SITE = Path(__file__).resolve().parents[2]


def local_settings():
    settings = {}
    env_file = SITE / ".env"
    if env_file.is_file():
        for line in env_file.read_text(encoding="utf-8").splitlines():
            if line.lstrip().startswith("#"):
                continue
            key, separator, value = line.partition("=")
            if separator:
                value = value.strip()
                if len(value) >= 2 and value[0] in ("'", '"') and value[0] == value[-1]:
                    value = value[1:-1]
                settings[key.strip()] = value
    retained_keys = ("NOTION_DATA_SOURCE_ID", "NOTION_TOKEN", "HUGO_BIN", "HUGO_PREVIEW_PORT")
    return {key: os.environ.get(key, settings.get(key, "")) for key in retained_keys}


def main():
    parser = argparse.ArgumentParser(description="Sync and preview Notion posts locally.")
    parser.parse_args()
    settings = local_settings()
    missing = [key for key in ("NOTION_DATA_SOURCE_ID", "NOTION_TOKEN") if not settings[key].strip()]
    if missing:
        sys.exit(f"Set {', '.join(missing)} in the repository's .env file.")
    hugo = shutil.which(settings["HUGO_BIN"] or "hugo")
    if hugo is None:
        sys.exit("Hugo was not found. Set HUGO_BIN in .env to the path of your Hugo executable.")

    preview_root = SITE / ".preview"
    if preview_root.is_symlink():
        sys.exit("The .preview directory must be inside the repository.")
    preview_root.mkdir(mode=0o700, exist_ok=True)

    with TemporaryDirectory(prefix="run-", dir=preview_root) as directory:
        preview = Path(directory)
        posts = preview / "posts"
        posts.mkdir()
        temporary_files = preview / "tmp"
        temporary_files.mkdir()
        preview_env = {
            **os.environ,
            "TMPDIR": str(temporary_files),
            "TMP": str(temporary_files),
            "TEMP": str(temporary_files),
        }
        print(f"Preview files: {preview}", flush=True)
        notion_env = {
            **preview_env,
            "NOTION_DATA_SOURCE_ID": settings["NOTION_DATA_SOURCE_ID"],
            "NOTION_TOKEN": settings["NOTION_TOKEN"],
        }
        subprocess.run(
            [sys.executable, str(Path(__file__).with_name("sync_notion.py")), str(posts)],
            env=notion_env,
            check=True,
        )

        mounts = [
            {"source": "content", "target": "content"},
            {"source": str(posts), "target": "content/posts"},
        ]
        config = preview / "mounts.json"
        config.write_text(json.dumps({"module": {"mounts": mounts}}), encoding="utf-8")

        hugo_env = {**preview_env, "HUGO_RESOURCEDIR": str(preview / "resources")}
        hugo_env.pop("NOTION_TOKEN", None)
        subprocess.run(
            [
                hugo, "server",
                "--config", str(config),
                "--configDir", str(SITE / "config"),
                "--bind", "127.0.0.1",
                "--baseURL", "http://127.0.0.1",
                "--port", settings["HUGO_PREVIEW_PORT"] or "1313",
                "--cacheDir", str(preview / "cache"), "--renderToMemory", "--noBuildLock",
            ],
            cwd=SITE,
            env=hugo_env,
            check=True,
        )


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        sys.exit(130)
    except subprocess.CalledProcessError as error:
        sys.exit(error.returncode)
