import asyncio
import json
import logging
from collections.abc import AsyncIterator
from datetime import datetime
from pathlib import Path
from typing import Literal

import httpx
from fastapi import APIRouter, HTTPException, Query, status
from fastapi.responses import StreamingResponse
from langchain_core.documents import Document
from pydantic import BaseModel, Field
from sqlalchemy.exc import SQLAlchemyError

from backend.api.serialization import as_utc_datetime
from backend.config import (
    FILE_BACKUP_PATH,
    OLLAMA_BASE_URL,
    OLLAMA_NUM_CTX,
    OLLAMA_TIMEOUT_SECONDS,
)
from backend.db.models import ChatConversation, ChatMessage
from backend.services.agent import AgentResult, run_agent
from backend.services.chat_history import (
    delete_conversation,
    generate_conversation_title,
    get_conversation,
    get_conversation_history,
    get_conversation_messages,
    get_normal_conversation,
    get_project_conversation,
    list_conversations,
    save_normal_chat,
    save_project_chat,
)
from backend.services.file_ops import (
    FileOperationError,
    InvalidFilenameError,
    TargetFileAlreadyExistsError,
    TargetFileNotFoundError,
    apply_file_operation,
    content_hash,
    normalize_content,
)
from backend.services.indexer import index_project
from backend.services.project import get_project
from backend.services.rag import search

router = APIRouter(tags=["chat"])
title_generation_tasks: set[asyncio.Task[None]] = set()
logger = logging.getLogger(__name__)


class NormalChatRequest(BaseModel):
    conversation_id: str | None = None
    message: str = Field(min_length=1)
    model: str = Field(min_length=1)


class ProjectChatRequest(BaseModel):
    project_id: str = Field(min_length=1)
    conversation_id: str | None = None
    message: str = Field(min_length=1)
    model: str = Field(min_length=1)
    mode: Literal["confirm", "auto"] = "confirm"


class FileOperationResponse(BaseModel):
    action: Literal["create", "edit"]
    filename: str
    content: str


class ProjectChatResponse(BaseModel):
    message: str
    file_op: FileOperationResponse | None
    file_op_error: str | None = None
    # 編集の場合の変更前の内容とハッシュ。差分表示と上書き防止に使う。
    base_content: str | None = None
    base_hash: str | None = None
    previous_content: str | None = None
    applied_content_hash: str | None = None
    mode: Literal["confirm", "auto"]
    conversation_id: str


class OllamaMessage(BaseModel):
    content: str = ""


class OllamaChatChunk(BaseModel):
    message: OllamaMessage
    done: bool


class ChatConversationResponse(BaseModel):
    id: str
    project_id: str | None
    title: str
    created_at: datetime


class ChatMessageResponse(BaseModel):
    id: str
    conversation_id: str
    role: str
    content: str
    created_at: datetime


def to_sse_event(data: object) -> str:
    return f"data: {json.dumps(data, ensure_ascii=False)}\n\n"


async def get_ollama_error_message(response: httpx.Response) -> str:
    body = await response.aread()
    try:
        payload = json.loads(body)
    except ValueError:
        return "Ollamaで応答を生成できませんでした"
    if not isinstance(payload, dict) or not isinstance(payload.get("error"), str):
        return "Ollamaで応答を生成できませんでした"

    error_message = payload["error"].lower()
    if "not found" in error_message:
        return "指定したモデルが見つかりません。設定画面でモデルを確認してください"
    if "does not support chat" in error_message:
        return (
            "選択したモデルはチャットに対応していません。別のモデルを選択してください"
        )
    if "requires more system memory" in error_message:
        return "メモリが不足しています。より小さいモデルを選択してください"
    return "Ollamaで応答を生成できませんでした"


async def request_project_chat(
    project_folder: str,
    request_data: ProjectChatRequest,
    chat_history: list[dict[str, str]],
    documents: list[Document],
) -> AgentResult:
    try:
        return await run_agent(
            project_folder,
            request_data.model,
            request_data.message,
            chat_history,
            documents,
        )
    except httpx.HTTPStatusError as exc:
        detail = await get_ollama_error_message(exc.response)
        raise HTTPException(status_code=502, detail=detail) from exc
    except httpx.HTTPError as exc:
        raise HTTPException(status_code=503, detail="Ollamaに接続できません") from exc
    except (TypeError, ValueError) as exc:
        raise HTTPException(
            status_code=502,
            detail="Ollamaからの応答を処理できません",
        ) from exc


async def apply_auto_file_operation(
    project_id: str,
    project_folder: str,
    file_operation: FileOperationResponse | None,
    expected_hash: str | None,
) -> tuple[str | None, str | None]:
    """自走モードのファイル操作を適用し、(エラー, 変更前の内容)を返す。"""
    if file_operation is None:
        return None, None

    try:
        previous_content = await asyncio.to_thread(
            apply_file_operation,
            file_operation.action,
            project_folder,
            file_operation.filename,
            file_operation.content,
            FILE_BACKUP_PATH / project_id,
            expected_hash,
        )
    except InvalidFilenameError as exc:
        return str(exc), None
    except TargetFileNotFoundError as exc:
        return str(exc), None
    except TargetFileAlreadyExistsError as exc:
        return str(exc), None
    except FileOperationError as exc:
        return str(exc), None
    except (OSError, ValueError):
        logger.warning("自走モードのファイル書き込みに失敗しました", exc_info=True)
        return "ファイルの書き込みに失敗しました", None
    return None, previous_content


async def stream_ollama_response(
    client: httpx.AsyncClient,
    response: httpx.Response,
    request_data: NormalChatRequest,
) -> AsyncIterator[str]:
    assistant_content = ""
    completed = False
    try:
        async for line in response.aiter_lines():
            if not line:
                continue
            chunk = OllamaChatChunk.model_validate_json(line)
            if not chunk.message.content and not chunk.done:
                continue
            assistant_content += chunk.message.content
            if chunk.message.content:
                yield to_sse_event({"content": chunk.message.content, "done": False})
            if not chunk.done:
                continue
            completed = True
            break
    except (ValueError, httpx.HTTPError):
        yield to_sse_event({"error": "Ollamaからの応答を処理できません", "done": True})
    finally:
        await response.aclose()
        await client.aclose()

    if completed:
        try:
            conversation_id, is_new_conversation = await save_normal_chat(
                request_data.conversation_id,
                request_data.message,
                assistant_content,
            )
        except (SQLAlchemyError, ValueError):
            yield to_sse_event({"error": "会話の保存に失敗しました", "done": True})
            return

        if is_new_conversation:
            schedule_title_generation(
                conversation_id,
                request_data.message,
                assistant_content,
                request_data.model,
            )
        yield to_sse_event(
            {"content": "", "done": True, "conversation_id": conversation_id}
        )


def conversation_to_response(
    conversation: ChatConversation,
) -> ChatConversationResponse:
    return ChatConversationResponse(
        id=conversation.id,
        project_id=conversation.project_id,
        title=conversation.title,
        created_at=as_utc_datetime(conversation.created_at),
    )


def message_to_response(message: ChatMessage) -> ChatMessageResponse:
    return ChatMessageResponse(
        id=message.id,
        conversation_id=message.conversation_id,
        role=message.role,
        content=message.content,
        created_at=as_utc_datetime(message.created_at),
    )


def schedule_title_generation(
    conversation_id: str,
    user_content: str,
    assistant_content: str,
    model: str,
) -> None:
    task = asyncio.create_task(
        generate_conversation_title(
            conversation_id,
            user_content,
            assistant_content,
            model,
        )
    )
    title_generation_tasks.add(task)
    task.add_done_callback(title_generation_tasks.discard)


@router.get("/chat/conversations", response_model=list[ChatConversationResponse])
async def get_chat_conversations(
    project_id: str | None = Query(default=None),
) -> list[ChatConversationResponse]:
    conversations = await list_conversations(project_id)
    return [conversation_to_response(conversation) for conversation in conversations]


@router.get(
    "/chat/conversations/{conversation_id}/messages",
    response_model=list[ChatMessageResponse],
)
async def get_chat_messages(
    conversation_id: str,
    project_id: str | None = Query(default=None),
) -> list[ChatMessageResponse]:
    conversation = (
        await get_project_conversation(conversation_id, project_id)
        if project_id
        else await get_conversation(conversation_id)
    )
    if conversation is None:
        raise HTTPException(status_code=404, detail="会話が見つかりません")
    messages = await get_conversation_messages(conversation_id)
    return [message_to_response(message) for message in messages]


@router.delete(
    "/chat/conversations/{conversation_id}", status_code=status.HTTP_204_NO_CONTENT
)
async def delete_chat_conversation(conversation_id: str) -> None:
    if not await delete_conversation(conversation_id):
        raise HTTPException(status_code=404, detail="会話が見つかりません")


@router.post("/normal-chat")
async def post_normal_chat(request_data: NormalChatRequest) -> StreamingResponse:
    if request_data.conversation_id is None:
        chat_history: list[dict[str, str]] = []
    else:
        conversation = await get_normal_conversation(request_data.conversation_id)
        if conversation is None:
            raise HTTPException(status_code=404, detail="会話が見つかりません")
        chat_history = await get_conversation_history(request_data.conversation_id)

    client = httpx.AsyncClient(
        timeout=httpx.Timeout(
            connect=OLLAMA_TIMEOUT_SECONDS,
            read=None,
            write=OLLAMA_TIMEOUT_SECONDS,
            pool=OLLAMA_TIMEOUT_SECONDS,
        )
    )
    ollama_request = client.build_request(
        "POST",
        f"{OLLAMA_BASE_URL}/api/chat",
        json={
            "model": request_data.model,
            "messages": [
                *chat_history,
                {"role": "user", "content": request_data.message},
            ],
            "stream": True,
            "options": {"num_ctx": OLLAMA_NUM_CTX},
        },
    )

    try:
        response = await client.send(ollama_request, stream=True)
        response.raise_for_status()
    except httpx.HTTPStatusError as exc:
        detail = await get_ollama_error_message(exc.response)
        await exc.response.aclose()
        await client.aclose()
        raise HTTPException(status_code=502, detail=detail) from exc
    except httpx.HTTPError as exc:
        await client.aclose()
        raise HTTPException(status_code=503, detail="Ollamaに接続できません") from exc

    return StreamingResponse(
        stream_ollama_response(client, response, request_data),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "Connection": "keep-alive",
            "X-Accel-Buffering": "no",
        },
    )


@router.post("/project-chat", response_model=ProjectChatResponse)
async def post_project_chat(
    request_data: ProjectChatRequest,
) -> ProjectChatResponse:
    project = await get_project(request_data.project_id)
    if project is None:
        raise HTTPException(status_code=404, detail="プロジェクトが見つかりません")
    if request_data.conversation_id is None:
        chat_history: list[dict[str, str]] = []
    else:
        conversation = await get_project_conversation(
            request_data.conversation_id,
            request_data.project_id,
        )
        if conversation is None:
            raise HTTPException(status_code=404, detail="会話が見つかりません")
        chat_history = await get_conversation_history(request_data.conversation_id)

    try:
        await index_project(
            request_data.project_id,
            Path(project.folder_path),
            raise_on_error=True,
        )
    except ConnectionError as exc:
        raise HTTPException(status_code=503, detail="Ollamaに接続できません") from exc
    except Exception as exc:
        raise HTTPException(
            status_code=500,
            detail="プロジェクトのインデックス更新に失敗しました",
        ) from exc

    try:
        documents = await asyncio.to_thread(
            search,
            request_data.project_id,
            request_data.message,
        )
    except ConnectionError as exc:
        raise HTTPException(status_code=503, detail="Ollamaに接続できません") from exc
    except Exception as exc:
        raise HTTPException(
            status_code=500,
            detail="プロジェクトの検索に失敗しました",
        ) from exc

    result = await request_project_chat(
        project.folder_path,
        request_data,
        chat_history,
        documents,
    )
    change = result.change
    file_op = (
        FileOperationResponse(
            action=change.action,
            filename=change.filename,
            content=change.content,
        )
        if change
        else None
    )
    base_content = change.base_content if change else None
    base_hash = change.base_hash if change else None
    file_op_error = result.error
    previous_content = None
    applied_content_hash = None
    if request_data.mode == "auto" and file_op is not None:
        file_op_error, previous_content = await apply_auto_file_operation(
            project.id,
            project.folder_path,
            file_op,
            base_hash,
        )
    if previous_content is not None and file_op is not None:
        # 「元に戻す」時に、AIの書き込み後にファイルが変わっていないかを照合するために返す。
        applied_content_hash = content_hash(
            normalize_content(file_op.content).encode("utf-8")
        )

    try:
        conversation_id, is_new_conversation = await save_project_chat(
            request_data.conversation_id,
            request_data.project_id,
            request_data.message,
            result.message,
        )
    except (SQLAlchemyError, ValueError) as exc:
        raise HTTPException(status_code=500, detail="会話の保存に失敗しました") from exc

    if is_new_conversation:
        schedule_title_generation(
            conversation_id,
            request_data.message,
            result.message,
            request_data.model,
        )
    return ProjectChatResponse(
        message=result.message,
        file_op=file_op,
        file_op_error=file_op_error,
        base_content=base_content,
        base_hash=base_hash,
        previous_content=previous_content,
        applied_content_hash=applied_content_hash,
        mode=request_data.mode,
        conversation_id=conversation_id,
    )
