"""本地 BGE 编码器。仅命令行安装函数可下载文件，推理只读本机模型。"""

import hashlib
import shutil
from functools import lru_cache
from pathlib import Path
from tempfile import TemporaryDirectory

REPO = "Xenova/bge-small-zh-v1.5"
REVISION = "75c43b069aac4d136ba6bc1122f995fedcfd2781"
FILES = {
    "onnx/model_quantized.onnx": "15b717c382bcb518ba457b93ea6850ede7f4f1cd8937454aa06972366cd19bcc",
    "tokenizer.json": "48cea5d44424912a6fd1ea647bf4fe50b55ab8b1e5879c3275f80e339e8fae26",
}
DIM = 512
# 修改文档编码、池化方式或向量存储格式时需要换版本，防止混用不同空间的向量。
MODEL_ID = f"{REPO}@{REVISION}/cls-f32le-v1"
QUERY_PREFIX = "为这个句子生成表示以用于检索相关文章："


class VectorUnavailable(RuntimeError):
    """模型、运行依赖或向量索引不可用。调用方仍可独立使用词项检索。"""


def model_dir(index: Path) -> Path:
    return index.parent / "models" / REVISION


def _verify(folder: Path, files=FILES):
    for name, digest in files.items():
        with (folder / Path(name).name).open("rb") as f:
            if hashlib.file_digest(f, "sha256").hexdigest() != digest:
                raise VectorUnavailable(f"{Path(name).name} 文件校验失败")


def install_model(index: Path, source: Path | None = None):
    install_files(index, source, REPO, REVISION, FILES)


def install_files(index: Path, source: Path | None, repo: str, revision: str, files: dict):
    """从指定目录导入，或显式从固定 HF 仓库下载。先验完全部文件，再替换。"""
    folder = index.parent / "models" / revision
    folder.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory(dir=folder) as work:
        staging = Path(work)
        for name in files:
            if source is None:
                try:
                    from huggingface_hub import hf_hub_download

                    src = Path(hf_hub_download(repo, name, revision=revision, token=False))
                except Exception as exc:
                    raise VectorUnavailable("模型下载失败，可改用 --from-dir 导入本地模型") from exc
            else:
                src = source / name
                if not src.is_file():
                    src = source / Path(name).name
            shutil.copyfile(src, staging / Path(name).name)
        _verify(staging, files)
        for file in staging.iterdir():
            file.replace(folder / file.name)


class BGE:
    def __init__(self, folder: Path):
        import numpy as np
        import onnxruntime as ort
        from tokenizers import Tokenizer

        self.np = np
        tokenizer = Tokenizer.from_file(str(folder / "tokenizer.json"))
        self.tokenizer = tokenizer.compile() if hasattr(tokenizer, "compile") else tokenizer
        options = ort.SessionOptions()
        options.intra_op_num_threads = 2
        self.session = ort.InferenceSession(
            str(folder / "model_quantized.onnx"),
            sess_options=options,
            providers=["CPUExecutionProvider"],
        )

    def encode(self, text: str, *, query: bool = False):
        """问题和原文使用同一模型。仅问题带检索指令，向量归一化后点积即余弦。"""
        try:
            return self._encode((QUERY_PREFIX if query else "") + text)
        except VectorUnavailable:
            raise
        except Exception as exc:
            # tokenizer 和 ONNX Runtime 都有自己的本地异常类型。
            raise VectorUnavailable("本地模型推理失败") from exc

    def _encode(self, text: str):
        np = self.np
        encoded = self.tokenizer.encode(text)
        if len(encoded.ids) > 512:
            raise VectorUnavailable("片段超过 512 tokens，请先分段再构建向量")
        inputs = {
            "input_ids": np.array([encoded.ids], dtype=np.int64),
            "attention_mask": np.array([encoded.attention_mask], dtype=np.int64),
            "token_type_ids": np.array([encoded.type_ids], dtype=np.int64),
        }
        hidden = self.session.run(["last_hidden_state"], inputs)[0]
        vector = hidden[0, 0, :]
        norm = np.linalg.norm(vector)
        if vector.shape != (DIM,) or not np.isfinite(norm) or norm == 0:
            raise VectorUnavailable("模型输出向量无效")
        return (vector / norm).astype("<f4", copy=False)


@lru_cache(maxsize=1)
def _load(folder: Path, fingerprint: tuple) -> BGE:
    _verify(folder)
    return BGE(folder)


def fingerprint(folder: Path, files: dict) -> tuple:
    stats = [(folder / Path(name).name).stat() for name in files]
    return tuple((s.st_size, s.st_mtime_ns, s.st_ctime_ns, s.st_ino) for s in stats)


def encoder(index: Path) -> BGE:
    folder = model_dir(index)
    try:
        # 会话复用。文件被替换后必须重新校验，再创建新的 ONNX 会话。
        return _load(folder, fingerprint(folder, FILES))
    except FileNotFoundError as exc:
        raise VectorUnavailable("本机尚未安装检索模型") from exc
    except ImportError as exc:
        raise VectorUnavailable("缺少本地向量运行依赖，请安装 rag 或 desktop 扩展") from exc
    except VectorUnavailable:
        raise
    except Exception as exc:
        raise VectorUnavailable("本地检索模型加载失败") from exc
