# -*- coding: UTF-8 -*-
# Copyright (c) Huawei Technologies Co., Ltd. 2025-2025. All rights reserved.
from unittest.mock import AsyncMock

import pytest
from fastapi import FastAPI, status
from fastapi.testclient import TestClient
from pydantic import ValidationError

from server.local_retrieval.core.manager import knowledge_base as kb_manager
from server.routers.knowledge_base import knowledge_base_router
from server.schemas.common import ResponseModel
from server.schemas.knowledge_base import (
    DocumentDeleteRequest,
    DocumentGetRequest,
    DocumentListRequest,
    DocumentProcessRequest,
    DocumentStatusRequest,
    DocumentUpdateRequest,
    DocumentUploadRequest,
    EmbedModelConfig,
    IndexingStrategy,
    KnowledgeBaseCreate,
    KnowledgeBaseGet,
    KnowledgeBaseListRequest,
    KnowledgeBaseSearchRequest,
    KnowledgeBaseUpdateRequest,
    LLMConfig,
    ParsingStrategy,
    SegmentationStrategy,
    TaskProgressRequest,
)

# Windows 会忽略目录名结尾的空格和点："foo." / "foo " 与 "foo" 落到同一目录，
# ".. " / ". " / "..." 会落到上级目录
TRAILING_DOT_OR_SPACE_IDENTIFIERS = ["foo.", "foo ", ".. ", ". ", "...", "foo. "]

UNSAFE_IDENTIFIERS = [
    "..",
    ".",
    "../outside",
    r"..\outside",
    "/tmp/outside",
    "C:",
    r"C:\outside",
    r"\\server\share",
    "space\x00id",
    "kb.1",
    ".hidden",
    "a..b",
    "空间1",
    *TRAILING_DOT_OR_SPACE_IDENTIFIERS,
]

SAFE_IDENTIFIERS = ["space-1", "space_1", "kb-1"]

# 触及文件系统的用例只用相对值；绝对路径由各测试基于 tmp_path 构造，
# 这样即使校验失效，目录也只会落在测试临时目录内
UNSAFE_RELATIVE_IDENTIFIERS = [
    "..",
    ".",
    "../outside",
    r"..\outside",
    "C:",
    r"C:\outside",
    r"\\server\share",
    *TRAILING_DOT_OR_SPACE_IDENTIFIERS,
]

_EMBED_MODEL_CONFIG = EmbedModelConfig(
    model_name="embedding-model",
    base_url="https://embedding.example.test",
    max_batch_size=1,
)
_LLM_CONFIG = LLMConfig(model_name="llm-model")

# 所有带 space_id / kb_id 的请求模型及其最小合法入参
_REQUEST_MODELS = [
    (
        KnowledgeBaseCreate,
        {"name": "kb", "embed_model_config": _EMBED_MODEL_CONFIG, "llm_config": _LLM_CONFIG},
    ),
    (KnowledgeBaseGet, {}),
    (
        KnowledgeBaseUpdateRequest,
        {
            "name": "kb",
            "desc": "desc",
            "embed_model_config": _EMBED_MODEL_CONFIG,
            "llm_config": _LLM_CONFIG,
        },
    ),
    (DocumentUploadRequest, {}),
    (KnowledgeBaseSearchRequest, {"query": "finance"}),
    (KnowledgeBaseListRequest, {}),
    (DocumentGetRequest, {"doc_id": "doc-1"}),
    (DocumentStatusRequest, {"doc_id_list": ["doc-1"]}),
    (
        DocumentProcessRequest,
        {
            "doc_id_list": ["doc-1"],
            "parsing_strategy": ParsingStrategy(strategy_type="1"),
            "segmentation_strategy": SegmentationStrategy(strategy_type="1", strategy_config={}),
            "indexing_strategy": IndexingStrategy(),
        },
    ),
    (DocumentListRequest, {}),
    (DocumentUpdateRequest, {"document_id": "doc-1", "document_name": "report.txt"}),
    (DocumentDeleteRequest, {"document_ids": ["doc-1"]}),
    (TaskProgressRequest, {"task_id": "task-1"}),
]


def _request_kwargs(identifier: str):
    for model_class, kwargs in _REQUEST_MODELS:
        identifiers = {
            name: identifier for name in ("space_id", "kb_id") if name in model_class.model_fields
        }
        yield model_class, {**kwargs, **identifiers}


@pytest.fixture
def knowledge_base_root(tmp_path, monkeypatch):
    root = tmp_path / "backend" / "data" / "knowledge_base"
    monkeypatch.setattr(kb_manager, "_kb_storage_root", lambda: root)
    return root


@pytest.fixture
def unsafe_fs_identifiers(tmp_path):
    return UNSAFE_RELATIVE_IDENTIFIERS + [str(tmp_path / "outside")]


def _mock_knowledge_base_repository(monkeypatch):
    monkeypatch.setattr(
        kb_manager.knowledge_base_repository,
        "knowledge_base_get",
        lambda _: ResponseModel(code=status.HTTP_200_OK, message="Success", data={"id": "kb-1"}),
    )
    monkeypatch.setattr(
        kb_manager.knowledge_base_repository,
        "knowledge_base_delete",
        lambda _: ResponseModel(code=status.HTTP_200_OK, message="Success", data=None),
    )
    monkeypatch.setattr(
        kb_manager,
        "_delete_kb_indices",
        AsyncMock(return_value={"success_count": 0, "failed_count": 0, "errors": []}),
    )


@pytest.mark.parametrize("identifier", UNSAFE_IDENTIFIERS)
def test_validate_storage_identifier_rejects_path_like_identifiers(identifier):
    with pytest.raises(ValueError, match="only"):
        kb_manager._validate_storage_identifier(identifier, "space_id")


@pytest.mark.parametrize("identifier", SAFE_IDENTIFIERS)
def test_validate_storage_identifier_keeps_plain_identifiers(identifier):
    assert kb_manager._validate_storage_identifier(identifier, "space_id") == identifier


@pytest.mark.parametrize("identifier", UNSAFE_IDENTIFIERS)
def test_kb_request_models_reject_unsafe_space_id_and_kb_id(identifier):
    for model_class, kwargs in _request_kwargs(identifier):
        with pytest.raises(ValidationError):
            model_class(**kwargs)


@pytest.mark.parametrize("identifier", SAFE_IDENTIFIERS)
def test_kb_request_models_keep_safe_space_id_and_kb_id(identifier):
    for model_class, kwargs in _request_kwargs(identifier):
        assert model_class(**kwargs).space_id == identifier


def test_get_storage_path_stays_inside_knowledge_base_root(knowledge_base_root):
    storage_path = kb_manager._get_storage_path("space-1", "kb-1")

    assert storage_path == knowledge_base_root / "space-1" / "kb-1"
    assert storage_path.is_relative_to(knowledge_base_root)
    assert storage_path.is_dir()


def test_get_storage_path_rejects_unsafe_identifiers(knowledge_base_root, unsafe_fs_identifiers):
    for unsafe_value in unsafe_fs_identifiers:
        with pytest.raises(ValueError):
            kb_manager._get_storage_path(unsafe_value, "kb-1")
        with pytest.raises(ValueError):
            kb_manager._get_storage_path("space-1", unsafe_value)

    assert not knowledge_base_root.parent.parent.exists()


def test_get_storage_path_rejects_symlink_escaping_knowledge_base_root(tmp_path, knowledge_base_root):
    knowledge_base_root.mkdir(parents=True)
    outside = tmp_path / "outside"
    outside.mkdir()
    (knowledge_base_root / "space-1").symlink_to(outside, target_is_directory=True)

    with pytest.raises(ValueError, match="Invalid knowledge base storage path"):
        kb_manager._get_storage_path("space-1", "kb-1")

    assert list(outside.iterdir()) == []


def test_obs_local_path_stays_inside_knowledge_base_root(knowledge_base_root):
    file_path = kb_manager.OBSDocumentManager.local_path("space-1", "kb-1", "doc-1.txt")

    assert file_path == knowledge_base_root / "space-1" / "kb-1" / "doc-1.txt"
    assert file_path.is_relative_to(knowledge_base_root)
    assert file_path.parent.is_dir()


def test_obs_local_path_rejects_unsafe_segments(knowledge_base_root, tmp_path, unsafe_fs_identifiers):
    for unsafe_value in unsafe_fs_identifiers:
        with pytest.raises(ValueError):
            kb_manager.OBSDocumentManager.local_path(unsafe_value, "kb-1", "doc-1.txt")

    for unsafe_file_name in [
        "..",
        ".",
        "../doc-1.txt",
        r"..\doc-1.txt",
        "doc\x00.txt",
        str(tmp_path / "outside"),
        ".. ",
        "doc-1.",
        "doc-1 ",
    ]:
        with pytest.raises(ValueError):
            kb_manager.OBSDocumentManager.local_path("space-1", "kb-1", unsafe_file_name)

    assert not knowledge_base_root.exists()


def test_local_path_rejects_trailing_space_or_dot_document_id(knowledge_base_root):
    # 走公开的 local_path：无扩展名时文件名就是 doc_id，校验与上传路径一致
    for unsafe_doc_id in TRAILING_DOT_OR_SPACE_IDENTIFIERS:
        with pytest.raises(ValueError, match="Invalid document identifier"):
            kb_manager.OBSDocumentManager.local_path("space-1", "kb-1", unsafe_doc_id)


@pytest.mark.asyncio
@pytest.mark.parametrize("field", ["space_id", "kb_id"])
async def test_document_upload_rejects_unsafe_identifier_before_repository_access(monkeypatch, field):
    def unexpected_side_effect(*_, **__):
        raise AssertionError("unsafe identifiers must be rejected before this operation")

    monkeypatch.setattr(
        kb_manager.knowledge_base_repository, "knowledge_base_get", unexpected_side_effect
    )
    monkeypatch.setattr(kb_manager, "_get_storage_path", unexpected_side_effect)
    identifiers = {"space_id": "space-1", "kb_id": "kb-1", field: "../outside"}

    response = await kb_manager.document_upload(
        space_id=identifiers["space_id"],
        kb_id=identifiers["kb_id"],
        files=[],
        metadata=None,
    )

    assert response.code == status.HTTP_400_BAD_REQUEST


@pytest.mark.asyncio
async def test_knowledge_base_delete_removes_local_directory_inside_root(knowledge_base_root, monkeypatch):
    kb_dir = knowledge_base_root / "space-1" / "kb-1"
    kb_dir.mkdir(parents=True)
    (kb_dir / "doc-1.txt").write_text("content")
    _mock_knowledge_base_repository(monkeypatch)

    response = await kb_manager.knowledge_base_delete(
        KnowledgeBaseGet(space_id="space-1", kb_id="kb-1")
    )

    assert response.code == status.HTTP_200_OK
    assert not kb_dir.exists()
    assert knowledge_base_root.is_dir()


@pytest.mark.asyncio
async def test_knowledge_base_delete_rejects_unsafe_legacy_record(
    knowledge_base_root, monkeypatch
):
    outside_dir = knowledge_base_root.parent / "outside" / "kb-1"
    outside_dir.mkdir(parents=True)
    (outside_dir / "keep.txt").write_text("content")
    _mock_knowledge_base_repository(monkeypatch)
    # 校验加入前入库的历史记录：绕过 schema 校验构造请求
    request = KnowledgeBaseGet.model_construct(space_id="../outside", kb_id="kb-1")

    response = await kb_manager.knowledge_base_delete(request)

    assert response.code == status.HTTP_400_BAD_REQUEST
    assert (outside_dir / "keep.txt").read_text() == "content"


@pytest.fixture
def client():
    app = FastAPI()
    app.include_router(knowledge_base_router, prefix="/api/kb")
    return TestClient(app)


@pytest.mark.parametrize("field", ["space_id", "kb_id"])
def test_upload_route_rejects_unsafe_identifier_at_api_boundary(client, field):
    form = {"space_id": "space-1", "kb_id": "kb-1", field: "../../outside"}

    response = client.post(
        "/api/kb/upload",
        data=form,
        files=[("files", ("notes.txt", b"hello", "text/plain"))],
    )

    assert response.status_code == 422
    assert response.json()["detail"][0]["loc"][-1] == field


def test_upload_route_passes_safe_identifiers_to_manager(client, monkeypatch):
    captured = {}

    async def fake_document_upload(**kwargs):
        captured.update(kwargs)
        return ResponseModel(
            code=status.HTTP_200_OK,
            message="Upload completed",
            data={"success_count": 1, "failed_count": 0, "documents": []},
        )

    monkeypatch.setattr(kb_manager, "document_upload", fake_document_upload)

    response = client.post(
        "/api/kb/upload",
        data={"space_id": "space-1", "kb_id": "kb-1"},
        files=[("files", ("notes.txt", b"hello", "text/plain"))],
    )

    assert response.status_code == status.HTTP_200_OK
    assert (captured["space_id"], captured["kb_id"]) == ("space-1", "kb-1")


class _MemoryUpload:
    def __init__(self, filename, content):
        self.filename = filename
        self._content = content

    async def read(self):
        return self._content


@pytest.mark.asyncio
async def test_document_upload_skips_duplicate_doc_id_in_same_request(knowledge_base_root, monkeypatch):
    # metadata.doc_list 里同一个 doc_id 出现两次时，第二个文件不能覆盖并删掉第一个已入库的文件
    _mock_knowledge_base_repository(monkeypatch)
    monkeypatch.setattr(kb_manager, "kb_obs_misconfigured_message", lambda: None)
    monkeypatch.setattr(kb_manager, "knowledge_base_requires_obs", lambda: False)
    monkeypatch.setattr(
        kb_manager.knowledge_base_repository,
        "document_id_list",
        lambda **_: ResponseModel(code=status.HTTP_200_OK, message="Success", data=[]),
    )
    created = set()

    def fake_create(doc_data):
        if doc_data["doc_id"] in created:
            return ResponseModel(code=status.HTTP_400_BAD_REQUEST, message="doc exists")
        created.add(doc_data["doc_id"])
        return ResponseModel(code=status.HTTP_200_OK, message="Success", data=None)

    monkeypatch.setattr(kb_manager.knowledge_base_repository, "document_create", fake_create)

    response = await kb_manager.document_upload(
        space_id="space-1",
        kb_id="kb-1",
        files=[_MemoryUpload("first.pdf", b"first"), _MemoryUpload("second.pdf", b"second")],
        metadata={"doc_list": ["doc-a", "doc-a"]},
    )

    assert response.code == status.HTTP_200_OK
    stored = knowledge_base_root / "space-1" / "kb-1" / "doc-a.pdf"
    assert stored.read_bytes() == b"first"
    assert created == {"doc-a"}
