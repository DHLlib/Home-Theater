"""本地语义检索（可选 embedding 组件）的安装/启停/自检脚本。

默认关闭：不运行本脚本时，基础安装不包含 onnxruntime、numpy、tokenizers，
也没有模型文件。启用会：
1. 安装可选的 embedding 依赖；
2. 下载 bge-small-zh-v1.5 的 ONNX int8 模型（约 24 MB）；
3. 运行一次小规模编码自检；
4. 在 backend/.env 写入 EMBEDDING_ENABLED=true。

之后的建索引由应用后台 worker 负责；本脚本不建索引。
"""

from __future__ import annotations

import argparse
import hashlib
import importlib.util
import os
import re
import shutil
import subprocess
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

BACKEND_DIR = Path(__file__).resolve().parent.parent
ROOT_DIR = BACKEND_DIR.parent
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))
# app.config 的 .env 按当前工作目录解析。
os.chdir(BACKEND_DIR)

MODEL_REPO = "Xenova/bge-small-zh-v1.5"
MODEL_FILES = {
    "model_quantized.onnx": (
        "onnx/model_quantized.onnx",
        "15b717c382bcb518ba457b93ea6850ede7f4f1cd8937454aa06972366cd19bcc",
    ),
    "tokenizer.json": (
        "tokenizer.json",
        "48cea5d44424912a6fd1ea647bf4fe50b55ab8b1e5879c3275f80e339e8fae26",
    ),
    "tokenizer_config.json": (
        "tokenizer_config.json",
        "e6f3b96db926a37d4039995fbf5ad17de158dfb8f6343d607e4dbaad18d75f5a",
    ),
    "config.json": (
        "config.json",
        "d4193ead3a810fd694fa8a31d7fc72fbaebc0668b603e398734bf2f6538ff42f",
    ),
}
OPTIONAL_MODULES = ("onnxruntime", "numpy", "tokenizers")


def _log(message: str = "") -> None:
    print(message, flush=True)


def _read_env_flag(env_path: Path, key: str) -> bool:
    if not env_path.is_file():
        return False
    pattern = re.compile(rf"^\s*{re.escape(key)}\s*=\s*(.*?)\s*$")
    for line in env_path.read_text(encoding="utf-8").splitlines():
        match = pattern.match(line)
        if match:
            return match.group(1).strip().lower() in {"true", "1", "yes", "on"}
    return False


def _set_env_flag(env_path: Path, key: str, enabled: bool) -> None:
    value = "true" if enabled else "false"
    lines = (
        env_path.read_text(encoding="utf-8").splitlines()
        if env_path.is_file()
        else []
    )
    pattern = re.compile(rf"^\s*{re.escape(key)}\s*=")
    replaced = False
    result: list[str] = []
    for line in lines:
        if pattern.match(line):
            if not replaced:
                result.append(f"{key}={value}")
                replaced = True
            continue
        result.append(line)
    if not replaced:
        result.append(f"{key}={value}")
    env_path.write_text("\n".join(result) + "\n", encoding="utf-8")


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _model_files_ok() -> bool:
    from app.services.embedding.model import resolve_model_dir

    model_dir = resolve_model_dir()
    for name, (_, expected) in MODEL_FILES.items():
        path = model_dir / name
        if not path.is_file() or _sha256(path) != expected:
            return False
    return True


def _download_model() -> None:
    from app.services.embedding.model import resolve_model_dir

    model_dir = resolve_model_dir()
    model_dir.mkdir(parents=True, exist_ok=True)
    endpoint = os.environ.get("HF_ENDPOINT", "https://huggingface.co").rstrip("/")
    for name, (source_path, expected_sha) in MODEL_FILES.items():
        destination = model_dir / name
        if destination.is_file() and _sha256(destination) == expected_sha:
            _log(f"  已就绪: {name}")
            continue
        url = f"{endpoint}/{MODEL_REPO}/resolve/main/{source_path}"
        part_path = destination.with_name(destination.name + ".part")
        _log(f"  下载 {name} ...")
        request = urllib.request.Request(
            url,
            headers={"User-Agent": "Home-Theater-Embedding-Setup/1.0"},
        )
        try:
            with urllib.request.urlopen(request, timeout=120) as response:
                with part_path.open("wb") as fh:
                    shutil.copyfileobj(response, fh)
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            if part_path.exists():
                part_path.unlink()
            raise RuntimeError(f"下载 {name} 失败: {exc}") from exc
        digest = _sha256(part_path)
        if digest != expected_sha:
            part_path.unlink()
            raise RuntimeError(
                f"{name} 校验失败（期望 {expected_sha[:12]}…，实际 {digest[:12]}…）"
            )
        part_path.replace(destination)
    _log(f"模型已就绪: {model_dir}")


def _missing_modules() -> list[str]:
    return [name for name in OPTIONAL_MODULES if importlib.util.find_spec(name) is None]


def _install_optional_dependencies() -> None:
    _log("安装 embedding 可选依赖（onnxruntime / numpy / tokenizers）...")
    command = [sys.executable, "-m", "pip", "install", "-e", ".[embedding]"]
    result = subprocess.run(command, cwd=str(BACKEND_DIR), check=False)
    if result.returncode != 0:
        raise RuntimeError(
            "安装可选依赖失败。请确认当前 Python 环境有 pip，并检查网络/镜像配置。"
        )


def _count_tmdb_works() -> int | None:
    """只为自检提供首次索引规模估算；数据库不可用时返回 None。"""
    try:
        import asyncio

        import asyncpg

        from app.config import settings

        dsn = settings.database_url.replace("postgresql+asyncpg://", "postgresql://")

        async def run() -> int | None:
            connection = await asyncpg.connect(dsn, timeout=5)
            try:
                return int(
                    await connection.fetchval(
                        "SELECT count(DISTINCT external_id || '|' || media_type) "
                        "FROM video_meta_external WHERE provider = 'tmdb'"
                    )
                    or 0
                )
            finally:
                await connection.close()

        return asyncio.run(run())
    except Exception:
        return None


def _preflight() -> int:
    from app.services.embedding.model import check_availability, get_embedder

    availability = check_availability()
    _log(f"Python: {sys.version.split()[0]}")
    _log(f"模型目录: {availability.model_dir}")
    _log(
        "依赖: "
        + ("就绪" if availability.dependencies_ok else f"缺少 {list(availability.missing_dependencies)}")
    )
    _log(
        "模型文件: "
        + ("就绪" if availability.model_files_ok else f"缺少 {list(availability.missing_model_files)}")
    )
    if not availability.available:
        return 1

    base = (
        "一个宇航员在太空站里寻找回到地球的方法，却发现时间已经过去了数年。"
        "一群孩子在小镇寻找失踪的朋友时，发现实验室通往另一个世界。"
        "一名化学老师被诊断出癌症，为了家人开始制造毒品。"
        "两个被各自配偶背叛的邻居，在缓慢的相处中产生了感情。"
        "一名刑警与一个鱼贩相识二十年，最终分道扬镳。"
        "一个孩子无意间拍到了谋杀现场，随后卷入几个家庭的秘密。"
    )
    # 接近真实检索文档（标题+类型+关键词+简介）的长度；太短的样本会高估吞吐。
    samples = [f"{base} 第{i + 1}个测试样例。" for i in range(8)]
    try:
        embedder = get_embedder()
        started = time.perf_counter()
        vectors = embedder.embed_passages(samples)
        elapsed = time.perf_counter() - started
        query_started = time.perf_counter()
        embedder.embed_query("一群人困在时间循环里，想要逃出去")
        query_elapsed = time.perf_counter() - query_started
    except Exception as exc:
        _log(f"模型自检失败: {exc}")
        return 1

    rate = len(samples) / max(elapsed, 1e-6)
    _log(f"自检通过: 维度={vectors.shape[1]}，文档编码 {rate:.1f} 条/秒，单条查询约 {query_elapsed * 1000:.0f} ms")
    count = _count_tmdb_works()
    if count:
        hours = count / max(rate, 1e-6) / 3600
        _log(
            f"检测到 {count} 部已补全作品；按此速度首次建索引约 {hours:.1f} 小时"
            "（仅作量级参考；实际速率受文档长度、线程、播放和其他后台任务影响）。"
        )
    return 0


def _run_check() -> int:
    _log("本地语义搜索自检")
    return _preflight()


def _enable(skip_deps: bool, skip_model: bool) -> int:
    env_path = BACKEND_DIR / ".env"
    if _missing_modules() and skip_deps:
        _log("缺少可选依赖，但指定了 --skip-deps-install；将只写入开关并跳过自检。")
    elif _missing_modules():
        _install_optional_dependencies()

    if not skip_model:
        try:
            _download_model()
        except RuntimeError as exc:
            _log(f"模型准备失败: {exc}")
            _log("可手动把四个模型文件放入模型目录后再运行 --check。")
            return 1

    check = subprocess.run(
        [sys.executable, str(Path(__file__).resolve()), "--check"],
        cwd=str(BACKEND_DIR),
        check=False,
    )
    if check.returncode != 0:
        _log("自检未通过，尚未写入 EMBEDDING_ENABLED=true。")
        return 1

    _set_env_flag(env_path, "EMBEDDING_ENABLED", True)
    _log("已写入 backend/.env: EMBEDDING_ENABLED=true")
    _log("请重启应用（或重新运行 start 命令）；首次后台建索引可能较慢，进度见 /api/embedding/status。")
    return 0


def _disable() -> int:
    env_path = BACKEND_DIR / ".env"
    _set_env_flag(env_path, "EMBEDDING_ENABLED", False)
    _log("已写入 backend/.env: EMBEDDING_ENABLED=false（不会卸载依赖和模型）")
    _log("如需回收磁盘，可手动删除 backend/models 并卸载 embedding 可选依赖。")
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(
        description="安装、启停或自检 Home Theater 的本地语义搜索（embedding）组件"
    )
    group = parser.add_mutually_exclusive_group()
    group.add_argument("--enable", action="store_true", help="启用（会安装依赖、下载模型并自检）")
    group.add_argument("--disable", action="store_true", help="停用（只改 .env，不卸载）")
    group.add_argument("--check", action="store_true", help="只做依赖/模型/编码自检")
    parser.add_argument("--skip-deps-install", action="store_true", help="不自动 pip install 可选依赖")
    parser.add_argument("--skip-model", action="store_true", help="不下载模型（自行提供文件）")
    args = parser.parse_args()

    if args.check:
        return _run_check()
    if args.disable:
        return _disable()
    if args.enable:
        return _enable(args.skip_deps_install, args.skip_model)

    if not sys.stdin.isatty():
        _log("非交互环境下请使用 --enable / --disable / --check。")
        return 2

    env_path = BACKEND_DIR / ".env"
    currently_enabled = _read_env_flag(env_path, "EMBEDDING_ENABLED")
    if currently_enabled:
        _log("本地语义搜索当前已启用。")
        answer = input("是否停用？[y/N] ").strip().lower()
        if answer in {"y", "yes"}:
            return _disable()
        return _run_check()

    _log("本地语义搜索当前未启用。启用会安装可选依赖、下载约 24 MB 的模型文件，")
    _log("并且运行期间会占用 CPU/内存；首次建索引可能需要较长时间。")
    answer = input("是否启用本地语义搜索（embedding）？[y/N] ").strip().lower()
    if answer not in {"y", "yes"}:
        _log("保持关闭。之后可随时重新运行本脚本进行选择。")
        return 0
    return _enable(False, False)


if __name__ == "__main__":
    raise SystemExit(main())
