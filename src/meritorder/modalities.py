"""What a chat request carries besides text, so routing sends it only to models that read it (decision 87).

Images, PDFs, audio and video, in any of the client formats: Anthropic's ``image`` and ``document`` blocks, OpenAI's
``image_url``, ``file`` and ``input_audio`` parts, the Responses API's ``input_image`` and ``input_file``, anywhere in
the conversation (tool results included): the whole conversation goes to the model, so an image from ten turns back
still needs a model that reads images.
"""

from __future__ import annotations

from typing import Any

KINDS = ("image", "pdf", "audio", "video")
_BLOCKS = {"image": "image", "image_url": "image", "input_image": "image", "document": "pdf", "file": "pdf", "input_file": "pdf",
           "input_audio": "audio", "audio": "audio", "video": "video", "video_url": "video", "input_video": "video"}
MAX_NODES = 200_000  # a pathological body isn't walked forever


def needs(body: Any) -> set[str]:
    """The kinds of input beyond text this request carries."""
    found: set[str] = set()
    stack = [body.get("messages"), body.get("input"), body.get("system")] if isinstance(body, dict) else [body]
    seen = 0
    while stack and seen < MAX_NODES:
        node = stack.pop()
        seen += 1
        if isinstance(node, list):
            stack.extend(node)
        elif isinstance(node, dict):
            kind = _BLOCKS.get(str(node.get("type") or ""))
            if kind == "pdf" and node.get("type") == "document":
                source = node.get("source") or {}
                if source.get("type") in ("text", "content"):  # an Anthropic document of plain text reads as text
                    kind = None
            if kind:
                found.add(kind)
            for key in ("content", "messages", "input", "output"):
                if isinstance(node.get(key), (list, dict)):
                    stack.append(node[key])
    return found


def reads(model, need: set[str]) -> bool:
    """Whether a model reads all of these: unknown (no ``inputs`` known) counts as yes, as the provider decides."""
    return not need or not model.inputs or need <= set(model.inputs)
