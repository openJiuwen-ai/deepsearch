import pytest
from fastapi import status

from server.local_retrieval.core.manager import knowledge_base as kb_manager
from server.schemas.common import ResponseModel


def test_resolve_upload_file_path_keeps_valid_document_id_within_storage_root(tmp_path):
    storage_root = tmp_path / "knowledge_base" / "space-1" / "kb-1"
    storage_root.mkdir(parents=True)

    file_path = kb_manager._resolve_upload_file_path(
        storage_root, "document_123-abc", ".txt"
    )

    assert file_path == storage_root / "document_123-abc.txt"
    assert file_path.is_relative_to(storage_root)


@pytest.mark.parametrize(
    "document_id",
    [
        "../outside",
        "/tmp/outside",
        r"..\outside",
        r"C:\outside",
        r"\\server\share",
        ".",
        "..",
    ],
)
def test_resolve_upload_file_path_rejects_path_like_document_ids(tmp_path, document_id):
    storage_root = tmp_path / "knowledge_base" / "space-1" / "kb-1"
    storage_root.mkdir(parents=True)

    with pytest.raises(ValueError, match="Invalid document identifier"):
        kb_manager._resolve_upload_file_path(storage_root, document_id, ".txt")


@pytest.mark.asyncio
async def test_document_upload_rejects_traversal_before_storage_or_document_sync(monkeypatch):
    monkeypatch.setattr(
        kb_manager.knowledge_base_repository,
        "knowledge_base_get",
        lambda _: ResponseModel(code=status.HTTP_200_OK, message="Success", data={"id": "kb-1"}),
    )
    monkeypatch.setattr(kb_manager, "kb_obs_misconfigured_message", lambda: None)

    def unexpected_side_effect(**_):
        raise AssertionError("unsafe document ID must be rejected before this operation")

    monkeypatch.setattr(
        kb_manager.knowledge_base_repository,
        "document_id_list",
        unexpected_side_effect,
    )
    monkeypatch.setattr(kb_manager, "_get_storage_path", unexpected_side_effect)

    response = await kb_manager.document_upload(
        space_id="space-1",
        kb_id="kb-1",
        files=[],
        metadata={"doc_list": ["../../../../outside"]},
    )

    assert response.code == status.HTTP_400_BAD_REQUEST
    assert response.message == "Invalid document identifier"


@pytest.mark.parametrize(
    ("space_id", "kb_id"),
    [
        ("../../../../tmp/x", "kb-1"),
        ("/tmp/evil", "kb-1"),
        ("..", "kb-1"),
        ("space-1", ".."),
        ("space-1", "/tmp/evil"),
        ("space.1", "kb-1"),
        ("", "kb-1"),
        ("space-1", ""),
        ("a" * 65, "kb-1"),
    ],
)
def test_get_storage_path_rejects_path_like_identifiers(space_id, kb_id):
    """F-002：space_id/kb_id 必须通过白名单校验，拒绝穿越/绝对路径/非法字符。"""
    with pytest.raises(ValueError):
        kb_manager._get_storage_path(space_id, kb_id)


def test_get_storage_path_keeps_normal_ids_within_root(tmp_path, monkeypatch):
    """正常标识符解析后必须仍位于存储根之内，且不得在仓库内落盘。"""
    monkeypatch.setattr(kb_manager, "_kb_storage_root", lambda: tmp_path)
    path = kb_manager._get_storage_path("space-1", "kb-1")
    assert path == (tmp_path / "space-1" / "kb-1").resolve()
    assert path.is_relative_to(tmp_path.resolve())


def test_ensure_within_kb_storage_rejects_escape(tmp_path):
    """F-002：解析后不位于存储根之内的路径必须被拒绝（含符号链接逃逸）。"""
    with pytest.raises(ValueError):
        kb_manager._ensure_within_kb_storage(tmp_path)


def test_schema_storage_id_constraints_match_manager_whitelist():
    """请求模型的 space_id/kb_id 约束必须与存储侧白名单一致，避免契约分叉。"""
    from pydantic import ValidationError

    from server.schemas.knowledge_base import (
        DocumentDeleteRequest,
        DocumentListRequest,
        KnowledgeBaseCreate,
        KnowledgeBaseGet,
        KnowledgeBaseListRequest,
    )

    manager_pattern = kb_manager.STORAGE_ID_PATTERN
    invalid_ids = [
        "../outside",
        "/tmp/evil",
        "a" * 65,
        "space.1",
        "空间",
    ]

    for bad_id in invalid_ids:
        assert not manager_pattern.fullmatch(bad_id)
        with pytest.raises(ValidationError):
            KnowledgeBaseGet(space_id=bad_id, kb_id="kb-1")
        with pytest.raises(ValidationError):
            KnowledgeBaseGet(space_id="space-1", kb_id=bad_id)
        with pytest.raises(ValidationError):
            KnowledgeBaseListRequest(space_id=bad_id)
        with pytest.raises(ValidationError):
            DocumentListRequest(space_id="space-1", kb_id=bad_id)
        with pytest.raises(ValidationError):
            DocumentDeleteRequest(space_id=bad_id, kb_id="kb-1", document_ids=["doc-1"])
        with pytest.raises(ValidationError):
            KnowledgeBaseCreate(
                space_id=bad_id,
                name="kb-name",
                embed_model_config={
                    "model_name": "m", "base_url": "http://x", "max_batch_size": 1
                },
                llm_config={"model_name": "m", "base_url": "http://x"},
            )


def test_schema_storage_id_accepts_manager_whitelisted_ids():
    """通过存储侧白名单的标识符必须同样被请求模型接受（uuid4.hex 等）。"""
    from server.schemas.knowledge_base import KnowledgeBaseGet

    for good_id in ["space-1", "kb_1", "A".join(["a", "b"]), "0" * 64]:
        assert kb_manager.STORAGE_ID_PATTERN.fullmatch(good_id)
        model = KnowledgeBaseGet(space_id=good_id, kb_id=good_id)
        assert model.space_id == good_id
        assert model.kb_id == good_id
