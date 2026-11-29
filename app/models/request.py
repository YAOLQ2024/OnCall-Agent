"""请求数据模型

定义 API 请求的 Pydantic 模型
"""

from pydantic import BaseModel, Field

from app.models.chat_generation import ThinkingLevel
from app.models.memory import MemoryScope


class ChatRequest(BaseModel):
    """对话请求"""

    id: str = Field(..., description="会话 ID", alias="Id")
    question: str = Field(..., description="用户问题", alias="Question")
    memory_scope: MemoryScope | None = None

    class Config:
        populate_by_name = True
        json_schema_extra = {
            "example": {
                "Id": "session-123",
                "Question": "什么是向量数据库？"
            }
        }


class StreamingChatRequest(ChatRequest):
    model_id: str | None = Field(default=None, min_length=1, max_length=100)
    reasoning_effort: ThinkingLevel | None = None


class ClearRequest(BaseModel):
    """清空会话请求"""

    session_id: str = Field(..., description="会话 ID", alias="sessionId")

    class Config:
        populate_by_name = True
