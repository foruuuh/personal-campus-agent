"""在 run_compat 创建的临时工作目录中执行。只用虚构数据，禁止探针发出真实请求。"""

import asyncio
import json
import os
import socket
import sys
from functools import partial
from pathlib import Path
from unittest.mock import patch

DOCS = json.loads(Path(__file__).with_name("interests.json").read_text(encoding="utf-8"))


def mem0():
    from mem0 import Memory
    from mem0.embeddings.mock import MockEmbeddings

    store = Memory.from_config(
        {
            "vector_store": {
                "provider": "qdrant",
                "config": {
                    "path": str(Path("qdrant").absolute()),
                    "on_disk": True,
                    "collection_name": "campus",
                    "embedding_model_dims": 10,
                },
            },
            "llm": {"provider": "openai", "config": {"api_key": "offline"}},
            "embedder": {
                "provider": "openai",
                "config": {"api_key": "offline", "embedding_dims": 10},
            },
            "history_db_path": str(Path("history.db").absolute()),
        }
    )
    store.embedding_model = MockEmbeddings()

    def search(user):
        return store.search("观鸟", filters={"user_id": user})["results"]

    try:
        store.add(DOCS["bird"], user_id="a", infer=False)
        (item,) = search("a")
        assert item["memory"] == DOCS["bird"]
        assert not search("b")
        store.update(item["id"], text=DOCS["art"])
        assert store.get(item["id"])["memory"] == DOCS["art"]
        assert len(store.history(item["id"])) >= 2
        store.delete(item["id"])
        assert not search("a")
    finally:
        store.vector_store.client.close()


async def reme():
    from reme.components.keyword_index.bm25_index import BM25Index

    async with BM25Index() as index:
        await index.add_docs(DOCS)
        for query, expected in [("观鸟", "bird"), ("版画", "art")]:
            assert list(await index.retrieve(query, limit=1)) == [expected]
        assert list(await index.retrieve("我之前说过喜欢哪类版画？", limit=1)) == ["art"]
        await index.delete_docs(["art"])
        assert not await index.retrieve("版画")


async def openviking():
    import httpx
    from openviking_sdk.client import AsyncHTTPClient

    requests = []

    def handler(request):
        requests.append(request)
        result = {"memories": [{"abstract": DOCS["bird"]}]}
        return httpx.Response(200, json={"status": "ok", "result": result})

    client = AsyncHTTPClient(url="https://campus.invalid", api_key="offline", user_id="a")
    # 仅替换网络传输，保留 SDK 的身份头、请求序列化和应答解析。
    factory = partial(httpx.AsyncClient, transport=httpx.MockTransport(handler))
    with patch.object(httpx, "AsyncClient", factory):
        await client.initialize()
    try:
        result = await client.search("观鸟", target_uri="viking://user/memories", limit=3)
        assert result["memories"][0]["abstract"] == DOCS["bird"]
        (request,) = requests
        assert request.method == "POST" and request.url.path == "/api/v1/search/search"
        assert request.headers["X-OpenViking-User"] == "a"
        body = json.loads(request.content)
        assert body["limit"] == 3 and body["query"] == "观鸟"
        assert "viking://user/memories" in body["target_uri"]
    finally:
        await client.close()


def deerflow():
    sys.path.insert(0, str(Path("src").resolve()))
    from deermem.relevance import rank_facts
    from deermem.retrieval import FTS5RetrievalAdapter

    facts = [
        {"id": key, "content": value, "confidence": 0.9, "category": "interest"}
        for key, value in reversed(DOCS.items())
    ]
    assert rank_facts(facts, "我之前说过喜欢哪类版画？")[0]["id"] == "art"
    scope = {"userId": "a", "agentName": "campus"}
    index = FTS5RetrievalAdapter("fts.db")
    try:
        for fact in facts:
            index.upsert(fact, scope=scope, path="")
    finally:
        index.close()
    index = FTS5RetrievalAdapter("fts.db")

    def search(query, user="a"):
        hits = index.search(
            query, scopes=[{**scope, "userId": user}], top_k=3, mode="fts5", filters=None
        )
        return [hit["fact"]["id"] for hit in hits]

    try:
        assert search("版画") == ["art"]
        assert search("观鸟") == ["bird"]
        assert not search("版画", "b")
        index.remove("art", scope=scope)
        assert not search("版画")
    finally:
        index.close()


if __name__ == "__main__":
    if not __debug__ or Path(os.environ["HOME"]).resolve() != Path.cwd():
        sys.exit("须通过 run_compat 在隔离目录运行并启用断言")

    def deny(*args, **kwargs):
        raise AssertionError("禁止兼容性探针联网")

    socket.socket.connect = socket.socket.connect_ex = socket.getaddrinfo = deny
    result = {"mem0": mem0, "openviking": openviking, "reme": reme, "deerflow": deerflow}[
        sys.argv[1]
    ]()
    if result is not None:
        asyncio.run(result)
