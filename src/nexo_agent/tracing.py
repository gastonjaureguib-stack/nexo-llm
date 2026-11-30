import json
import re
from pathlib import Path
from typing import Any
from uuid import uuid4

from langchain_core.messages import AIMessage, HumanMessage, ToolMessage
from langgraph.errors import GraphRecursionError
from langgraph.graph.state import CompiledStateGraph

from .graph import session_config

SECRET = re.compile(
    r"(?i)(?:(?:sk-(?:proj-|ant-)?|pcsk_)[a-z0-9_-]{12,}|bearer\s+[a-z0-9._-]{8,})"
)
SECRET_FIELD = re.compile(r"(?i)api[-_]?key|password|secret|token|authorization|credential")


def tool_result(message: ToolMessage) -> Any:
    if not isinstance(message.content, str):
        return message.content
    try:
        return json.loads(message.content)
    except json.JSONDecodeError:
        return message.content


class ExecutionTrace:
    def __init__(self, thread_id: str, question: str, secrets: tuple[str, ...] = ()) -> None:
        self.secrets = tuple(sorted(filter(None, secrets), key=len, reverse=True))
        self.data = {"run_id": uuid4().hex, "thread_id": self.clean(thread_id), "events": []}
        self.add("pregunta", texto=question)

    def clean(self, value: Any) -> Any:
        if isinstance(value, str):
            for secret in self.secrets:
                value = value.replace(secret, "[REDACTADO]")
            return SECRET.sub("[REDACTADO]", value)[:8000]
        if isinstance(value, dict):
            return {
                self.clean(key): "[REDACTADO]" if SECRET_FIELD.search(str(key)) else self.clean(item)
                for key, item in value.items()
            }
        if isinstance(value, list):
            return [self.clean(item) for item in value]
        return value

    def add(self, event: str, **fields: Any) -> None:
        events = self.data["events"]
        events.append({"orden": len(events) + 1, "evento": event, **self.clean(fields)})

    def write(self, directory: Path) -> Path:
        directory.mkdir(parents=True, exist_ok=True)
        path = directory / f"{self.data['run_id']}.json"
        path.write_text(json.dumps(self.data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        return path


async def run_turn(
    graph: CompiledStateGraph, question: str, thread_id: str, trace: ExecutionTrace,
) -> str:
    answer = ""
    config = session_config(thread_id)
    try:
        async for update in graph.astream(
            {"messages": [HumanMessage(question)]}, config, stream_mode="updates",
        ):
            for node in ("model", "tools"):
                for message in update.get(node, {}).get("messages", []):
                    if isinstance(message, AIMessage):
                        for call in message.tool_calls:
                            trace.add("llamada", herramienta=call["name"], argumentos=call["args"], llamada_id=call["id"])
                        if not message.tool_calls:
                            answer = message.text
                    elif isinstance(message, ToolMessage):
                        trace.add("resultado", herramienta=message.name, llamada_id=message.tool_call_id,
                                  estado=message.status, resultado=tool_result(message))
    except GraphRecursionError:
        trace.add("limite_recursion")
        answer = "Alcancé el límite de pasos. Reformulá la consulta o indicá qué parte querés priorizar."
        snapshot = await graph.aget_state(config)
        messages = snapshot.values["messages"]
        pending: dict[str, str] = {}
        for message in messages:
            if isinstance(message, AIMessage):
                pending.update({call["id"]: call["name"] for call in message.tool_calls})
            elif isinstance(message, ToolMessage):
                pending.pop(message.tool_call_id, None)
        cancelled = [
            ToolMessage("Llamada cancelada por el límite de pasos.", tool_call_id=identifier,
                        name=name, status="error")
            for identifier, name in pending.items()
        ]
        for message in cancelled:
            trace.add("resultado", herramienta=message.name, llamada_id=message.tool_call_id,
                      estado=message.status, resultado=message.content)
        await graph.aupdate_state(config, {"messages": [*cancelled, AIMessage(answer)]}, as_node="model")
    except Exception as error:
        trace.add("error_ejecucion", tipo=type(error).__name__)
        raise
    trace.add("respuesta", texto=answer)
    return answer
