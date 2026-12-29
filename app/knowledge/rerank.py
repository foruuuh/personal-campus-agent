"""可选的本地交叉编码器。只精读融合后的候选，查询路径不下载模型。"""

import os
from functools import lru_cache
from pathlib import Path

from app.knowledge import embedding
from app.knowledge.embedding import VectorUnavailable

REPO = "Xenova/bge-reranker-base"
REVISION = "280bcc27a84e0b898c251e06fddb25171bd9b101"
FILES = {
    "onnx/model_quantized.onnx": "dd98f3e67837d23210a6b7550c08cced4f61845b940ac45be3565840a10f3244",
    "tokenizer.json": "48564c5c7d3fa64d85d95e65414a542385f88b0f128fd8d4163fd7a57f2be05c",
}


def install(index: Path, source: Path | None = None):
    embedding.install_files(index, source, REPO, REVISION, FILES)


@lru_cache(maxsize=1)
def _load(folder: Path, fingerprint: tuple):
    import onnxruntime as ort
    from tokenizers import Tokenizer

    embedding._verify(folder, FILES)
    tokenizer = Tokenizer.from_file(str(folder / "tokenizer.json"))
    # 这里只截取打分用的副本，模型和核验器仍读未改写的原段。
    if hasattr(tokenizer, "compile"):
        from tokenizers import Padding, Truncation

        tokenizer.truncation = Truncation(max_length=320)
        tokenizer.padding = Padding(pad_id=1, pad_token="<pad>")
        tokenizer = tokenizer.compile()
    else:
        tokenizer.enable_truncation(max_length=320)
        tokenizer.enable_padding(pad_id=1, pad_token="<pad>")
    options = ort.SessionOptions()
    # 交叉编码器批量精读多页，留出 CPU 给桌面渲染和后台任务。
    options.intra_op_num_threads = min(6, max(1, (os.process_cpu_count() or 2) // 2))
    session = ort.InferenceSession(
        str(folder / "model_quantized.onnx"), options, providers=["CPUExecutionProvider"]
    )
    return tokenizer, session


def score(index: Path, query: str, documents: list[str]) -> list[float]:
    """输入成对的 (问题, 页面)，返回原始 logit。仅在相同版本的模型内比较。"""
    folder = index.parent / "models" / REVISION
    try:
        tokenizer, session = _load(folder, embedding.fingerprint(folder, FILES))
        import numpy as np

        pairs = tokenizer.encode_batch([(query, document) for document in documents])
        inputs = {
            "input_ids": np.array([p.ids for p in pairs], dtype=np.int64),
            "attention_mask": np.array([p.attention_mask for p in pairs], dtype=np.int64),
        }
        logits = session.run(["logits"], inputs)[0].reshape(-1)
        if len(logits) != len(documents) or not np.isfinite(logits).all():
            raise VectorUnavailable("重排分数无效")
        return logits.tolist()
    except FileNotFoundError as exc:
        raise VectorUnavailable("未安装本地重排模型") from exc
    except VectorUnavailable:
        raise
    except Exception as exc:
        raise VectorUnavailable("本地重排不可用") from exc
