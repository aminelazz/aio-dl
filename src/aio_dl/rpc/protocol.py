"""JSON-RPC 2.0 protocol models and error definitions."""

from __future__ import annotations

from typing import Any, Optional, Union

from pydantic import BaseModel, Field

PARSE_ERROR = -32700
INVALID_REQUEST = -32600
METHOD_NOT_FOUND = -32601
INVALID_PARAMS = -32602
INTERNAL_ERROR = -32603
TASK_NOT_FOUND = -32001
UNAUTHORIZED = -32002


class JsonRpcErrorObject(BaseModel):
    """JSON-RPC 2.0 error object."""

    code: int
    message: str
    data: Optional[Any] = None


class JsonRpcRequest(BaseModel):
    """JSON-RPC 2.0 request object."""

    jsonrpc: str = "2.0"
    method: str
    params: Union[dict[str, Any], list[Any], None] = None
    id: Union[str, int, None] = None


class JsonRpcResponse(BaseModel):
    """JSON-RPC 2.0 response object."""

    jsonrpc: str = "2.0"
    id: Union[str, int, None] = None
    result: Any = None
    error: Optional[JsonRpcErrorObject] = None

    def to_payload(self) -> dict[str, Any]:
        """Serialize strictly following JSON-RPC 2.0 (omit result when error is set)."""
        if self.error is not None:
            return {
                "jsonrpc": self.jsonrpc,
                "id": self.id,
                "error": self.error.model_dump(exclude_none=True),
            }
        return {
            "jsonrpc": self.jsonrpc,
            "id": self.id,
            "result": self.result,
        }


class JsonRpcNotification(BaseModel):
    """JSON-RPC 2.0 server-to-client notification object (no id)."""

    jsonrpc: str = "2.0"
    method: str
    params: dict[str, Any] = Field(default_factory=dict)
