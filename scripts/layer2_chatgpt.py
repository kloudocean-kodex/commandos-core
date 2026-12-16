"""Bounded streaming and provenance for a ChatGPT conversation-array member."""

from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
import hashlib
import json
import math


_WHITESPACE = b" \t\r\n"
_CLOSING = {ord("["): ord("]"), ord("{"): ord("}")}
_QUOTE = ord('"')
_ESCAPE = ord("\\")
_NUMBER_POINTER_LIMIT = 2 * 1024 * 1024
_GRAPH_NODE_LIMIT = 50_000
_GRAPH_NODE_KEY_CHARS = 256
_GRAPH_CHILD_REFERENCE_LIMIT = 100_000
_TEXT_TYPES = {
    "text", "multimodal_text", "code", "execution_output", "system_error",
    "tether_browsing_display", "tether_quote", "reasoning_recap",
}
_ASSET_TYPES = {
    "image_asset_pointer", "audio_asset_pointer", "video_asset_pointer",
    "file", "attachment", "asset_pointer",
}
_ASSET_FIELDS = {"asset_pointer", "file_id", "attachment_id"}


class FramingError(ValueError):
    """The member cannot be sealed. Earlier yields may still be provisional."""

    def __init__(self, code, offset):
        super().__init__(f"{code} at byte {offset}")
        self.code = code
        self.offset = offset


class _DuplicateKey(ValueError):
    pass


class _NonstandardNumber(ValueError):
    pass


class _ProjectionLimit(ValueError):
    pass


@dataclass(frozen=True)
class _ExactNumber:
    literal: str


class _Reader:
    def __init__(self, stream, chunk_bytes, max_member_bytes):
        self.stream = stream
        self.chunk_bytes = chunk_bytes
        self.max_member_bytes = max_member_bytes
        self.buffer = b""
        self.index = 0
        self.position = 0

    def peek(self):
        if self.index == len(self.buffer):
            remaining = self.max_member_bytes - self.position
            requested = min(self.chunk_bytes, remaining + 1)
            self.buffer = self.stream.read(requested)
            self.index = 0
            if not isinstance(self.buffer, bytes) or len(self.buffer) > requested:
                raise FramingError("BINARY_STREAM_REQUIRED", self.position)
        if not self.buffer:
            return None
        if self.position == self.max_member_bytes:
            raise FramingError("MEMBER_LIMIT", self.position)
        return self.buffer[self.index]

    def take(self):
        byte = self.peek()
        if byte is None:
            raise FramingError("UNEXPECTED_EOF", self.position)
        self.index += 1
        self.position += 1
        return byte

    def skip_whitespace(self):
        while (byte := self.peek()) is not None and byte in _WHITESPACE:
            self.take()


def _frame(reader, max_frame_bytes, max_depth):
    raw = bytearray()

    def append():
        if len(raw) == max_frame_bytes:
            raise FramingError("FRAME_LIMIT", reader.position)
        byte = reader.take()
        raw.append(byte)
        return byte

    first = append()
    if first not in _CLOSING and first != _QUOTE:
        while (byte := reader.peek()) is not None and byte not in _WHITESPACE + b",]":
            append()
        return bytes(raw)

    stack = [_CLOSING[first]] if first in _CLOSING else []
    quoted = first == _QUOTE
    escaped = False
    while stack or quoted:
        byte = append()
        if quoted:
            if escaped:
                escaped = False
            elif byte == _ESCAPE:
                escaped = True
            elif byte == _QUOTE:
                quoted = False
        elif byte == _QUOTE:
            quoted = True
        elif byte in _CLOSING:
            if len(stack) == max_depth:
                raise FramingError("DEPTH_LIMIT", reader.position - 1)
            stack.append(_CLOSING[byte])
        elif byte in _CLOSING.values():
            if stack[-1] != byte:
                raise FramingError("UNBALANCED_FRAME", reader.position - 1)
            stack.pop()
    return bytes(raw)


def _frames(stream, chunk_bytes, max_member_bytes, max_frame_bytes, max_records, max_depth):
    reader = _Reader(stream, chunk_bytes, max_member_bytes)
    reader.skip_whitespace()
    if reader.take() != ord("["):
        raise FramingError("TOP_LEVEL_NOT_ARRAY", reader.position - 1)
    reader.skip_whitespace()
    ordinal = 0
    while reader.peek() != ord("]"):
        if reader.peek() == ord(","):
            raise FramingError("MISSING_RECORD", reader.position)
        if ordinal == max_records:
            raise FramingError("RECORD_LIMIT", reader.position)
        start = reader.position
        raw = _frame(reader, max_frame_bytes, max_depth)
        ordinal += 1
        yield ordinal, start, reader.position, raw
        reader.skip_whitespace()
        separator = reader.peek()
        if separator == ord("]"):
            break
        if separator != ord(","):
            raise FramingError("MISSING_SEPARATOR", reader.position)
        reader.take()
        reader.skip_whitespace()
        if reader.peek() == ord("]"):
            raise FramingError("TRAILING_COMMA", reader.position)
    reader.take()
    reader.skip_whitespace()
    if reader.peek() is not None:
        raise FramingError("TRAILING_DATA", reader.position)


def _object_pairs(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise _DuplicateKey
        result[key] = value
    return result


def _int_projection(literal):
    # Keep unusual numeric literals losslessly JSON-able even with Python's digit cap.
    if len(literal.lstrip("-")) > 256:
        return _ExactNumber(literal)
    return int(literal)


def _float_projection(literal):
    value = float(literal)
    try:
        if math.isfinite(value) and Decimal(str(value)) == Decimal(literal):
            return value
    except InvalidOperation:
        pass
    return _ExactNumber(literal)


def _reject_constant(_literal):
    raise _NonstandardNumber


def _pointer(parent, key):
    return parent + "/" + str(key).replace("~", "~0").replace("/", "~1")


def _state(obj, key, expected_type, *, allow_empty=True):
    if key not in obj:
        return "absent"
    if obj[key] is None:
        return "null"
    if type(obj[key]) is not expected_type or (not allow_empty and not obj[key]):
        return "unsupported"
    return "value"


class _NumberPointers:
    def __init__(self):
        self.paths = []
        self.remaining = _NUMBER_POINTER_LIMIT

    def add(self, keys):
        estimate = sum(1 + 2 * len(str(key)) for key in keys)
        if estimate > self.remaining:
            raise _ProjectionLimit
        self.remaining -= estimate
        self.paths.append("".join(_pointer("", key) for key in keys))


def _json_projection(value, path, number_paths):
    if isinstance(value, _ExactNumber):
        number_paths.add(path)
        return {"$json_number": value.literal}
    if isinstance(value, dict):
        return {key: _json_projection(item, (*path, key), number_paths)
                for key, item in value.items()}
    if isinstance(value, list):
        return [_json_projection(item, (*path, index), number_paths)
                for index, item in enumerate(value)]
    return value


def _digest(message):
    number_paths = _NumberPointers()
    projection = _json_projection(message, (), number_paths)
    # A genuine JSON object resembling the number wrapper has a different identity.
    wire = json.dumps([projection, sorted(number_paths.paths)], ensure_ascii=True, sort_keys=True,
                      separators=(",", ":"), allow_nan=False).encode("ascii")
    return hashlib.sha256(wire).hexdigest()


def _text_value(value, pointer, text_parts, issue):
    if not isinstance(value, str):
        issue("TEXT_PART_UNSUPPORTED", pointer, severity="warning")
        return
    try:
        value.encode("utf-8")
    except UnicodeEncodeError:
        issue("TEXT_PART_NON_UNICODE", pointer, severity="warning")
        return
    text_parts.append(value)


def _content(message, pointer, attachments, issue):
    content_path = _pointer(pointer, "content")
    state = _state(message, "content", dict)
    if state != "value":
        return state, None, []
    content = message["content"]
    type_state = _state(content, "content_type", str, allow_empty=False)
    content_type = content["content_type"] if type_state == "value" else None
    text = []
    parts = content.get("parts")
    parts_path = _pointer(content_path, "parts")
    if isinstance(parts, list):
        for index, part in enumerate(parts):
            part_path = _pointer(parts_path, index)
            if isinstance(part, dict):
                part_type = part.get("content_type")
                asset = (isinstance(part_type, str) and part_type in _ASSET_TYPES
                         or any(field in part for field in _ASSET_FIELDS))
                if asset:
                    attachments.append({"pointer": part_path, "kind": "content_asset", "state": "unresolved"})
                if part_type == "text" and content_type in _TEXT_TYPES:
                    _text_value(part.get("text"), _pointer(part_path, "text"), text, issue)
            elif content_type in _TEXT_TYPES and part is not None:
                _text_value(part, part_path, text, issue)
    elif "parts" in content and parts is not None:
        issue("CONTENT_PARTS_UNSUPPORTED", parts_path, severity="warning")
    if "text" in content and content_type in _TEXT_TYPES:
        _text_value(content["text"], _pointer(content_path, "text"), text, issue)
    if content_type in _ASSET_TYPES or any(field in content for field in _ASSET_FIELDS):
        attachments.append({"pointer": content_path, "kind": "content_asset", "state": "unresolved"})
    supported_type = content_type in _TEXT_TYPES or content_type in _ASSET_TYPES
    return ("value" if supported_type else "unsupported"), content_type, text


def _metadata_attachments(message, pointer, attachments, issue):
    metadata = message.get("metadata")
    if not isinstance(metadata, dict) or "attachments" not in metadata:
        return
    path = _pointer(_pointer(pointer, "metadata"), "attachments")
    values = metadata["attachments"]
    if values is None:
        attachments.append({"pointer": path, "kind": "metadata_attachments", "state": "null"})
        return
    if not isinstance(values, list):
        issue("ATTACHMENTS_UNSUPPORTED", path, severity="warning")
        attachments.append({"pointer": path, "kind": "metadata_attachments", "state": "unsupported"})
        return
    for index, value in enumerate(values):
        state = "unresolved" if isinstance(value, dict) else "null" if value is None else "unsupported"
        attachments.append({"pointer": _pointer(path, index), "kind": "metadata_attachment", "state": state})


def _message(node, pointer, attachments, issue):
    path = _pointer(pointer, "message")
    state = _state(node, "message", dict)
    if state != "value":
        if state == "unsupported":
            issue("MESSAGE_UNSUPPORTED", path, severity="warning")
        return {"state": state, "pointer": path}, []

    message = node["message"]
    id_state = _state(message, "id", str, allow_empty=False)
    author = message.get("author")
    role_state = _state(author, "role", str, allow_empty=False) if isinstance(author, dict) else _state(message, "author", dict)
    content_state, content_type, text = _content(message, path, attachments, issue)
    _metadata_attachments(message, path, attachments, issue)
    timestamp_state = "absent"
    if "create_time" in message:
        timestamp = message["create_time"]
        if timestamp is None:
            timestamp_state = "null"
        elif type(timestamp) in (int, float) or isinstance(timestamp, _ExactNumber):
            timestamp_state = "value"
        else:
            timestamp_state = "unsupported"
    result = {
        "state": state,
        "pointer": path,
        "id_state": id_state,
        "native_id": message["id"] if id_state == "value" else None,
        "role_state": role_state,
        "role": author["role"] if role_state == "value" else None,
        "content_state": content_state,
        "content_type": content_type,
        "create_time_state": timestamp_state,
        "text_parts": len(text),
        "parsed_payload_sha256": _digest(message),
    }
    return result, text


def _reachable(graph, start):
    seen = set(start)
    pending = list(start)
    while pending:
        for target in graph[pending.pop()]:
            if target not in seen:
                seen.add(target)
                pending.append(target)
    return seen


def _cycle_pointer(graph):
    """Return the first depth-first back edge using an iterative traversal."""
    done = set()
    for start in graph:
        if start in done:
            continue
        active = {start}
        stack = [(start, iter(graph[start].items()))]
        while stack:
            key, outgoing = stack[-1]
            step = next(outgoing, None)
            if step is None:
                stack.pop()
                active.remove(key)
                done.add(key)
                continue
            target, path = step
            if target in active:
                return path
            if target not in done:
                active.add(target)
                stack.append((target, iter(graph[target].items())))
    return None


class _Graph:
    def __init__(self, mapping):
        self.mapping = mapping
        self.parents = {}
        self.children = {key: {} for key in mapping}
        self.directed = {key: {} for key in mapping}
        self.edges = []
        self.roots = []
        self.issues = []

    def issue(self, code, pointer, *, severity="error"):
        self.issues.append({"code": code, "pointer": pointer, "severity": severity})

    def reference(self, kind, key, value, path):
        valid = isinstance(value, str) and bool(value)
        resolved = valid and value in self.mapping
        if not valid:
            self.issue("REFERENCE_UNSUPPORTED", path)
        elif not resolved:
            self.issue("REFERENCE_MISSING", path)
        self.edges.append({
            "kind": kind, "source": key, "target": value if valid else None, "pointer": path,
            "resolution": "resolved" if resolved else "missing" if valid else "unsupported",
        })
        return resolved

    def read_references(self, key, node, path):
        parent_path = _pointer(path, "parent")
        children_path = _pointer(path, "children")
        parent_state = _state(node, "parent", str, allow_empty=False)
        children_state = _state(node, "children", list)
        if parent_state == "null":
            self.roots.append(key)
        elif parent_state == "absent":
            self.issue("PARENT_ABSENT", parent_path)
        elif self.reference("parent", key, node["parent"], parent_path):
            parent = node["parent"]
            self.parents[key] = (parent, parent_path)
            self.directed[parent].setdefault(key, parent_path)

        if children_state != "value":
            self.issue("CHILDREN_" + children_state.upper(), children_path)
            return parent_state, children_state

        for index, child in enumerate(node["children"]):
            child_path = _pointer(children_path, index)
            if not self.reference("child", key, child, child_path):
                continue
            if child in self.children[key]:
                self.issue("CHILD_REFERENCE_REPEATED", child_path)
            self.children[key].setdefault(child, child_path)
            self.directed[key].setdefault(child, child_path)
        return parent_state, children_state

    def validate(self, conversation):
        current_node_state = _state(conversation, "current_node", str, allow_empty=False)
        if current_node_state in {"value", "unsupported"}:
            self.reference("current", None, conversation["current_node"], "/current_node")
        elif self.mapping:
            self.issue("CURRENT_NODE_" + current_node_state.upper(), "/current_node", severity="warning")

        for child, (parent, path) in self.parents.items():
            if child not in self.children[parent]:
                self.issue("PARENT_CHILD_DISAGREEMENT", path)
        for parent, children in self.children.items():
            for child, path in children.items():
                if child not in self.parents or self.parents[child][0] != parent:
                    self.issue("CHILD_PARENT_DISAGREEMENT", path)

        if self.mapping and len(self.roots) != 1:
            self.issue("GRAPH_ROOT_COUNT", "/mapping")
        reached = _reachable(self.directed, self.roots)
        unreachable = [key for key in self.mapping if key not in reached]
        if unreachable:
            self.issue("GRAPH_UNREACHABLE", "/mapping")
        weak = {key: set(children) for key, children in self.directed.items()}
        for key, children in self.directed.items():
            for child in children:
                weak[child].add(key)
        seen = set()
        components = 0
        for key in weak:
            if key not in seen:
                components += 1
                seen.update(_reachable(weak, [key]))
        if components > 1:
            self.issue("GRAPH_DISCONNECTED", "/mapping")
        cycle = _cycle_pointer(self.directed)
        if cycle is not None:
            self.issue("GRAPH_CYCLE", cycle)
        return {
            "current_node_state": current_node_state,
            "current_node": conversation["current_node"] if current_node_state == "value" else None,
            "roots": self.roots,
            "leaves": [key for key, children in self.directed.items() if not children],
            "unreachable": unreachable,
            "component_count": components,
        }


def _project(conversation):
    mapping = conversation["mapping"]
    if len(mapping) > _GRAPH_NODE_LIMIT or any(len(key) > _GRAPH_NODE_KEY_CHARS for key in mapping):
        raise _ProjectionLimit
    child_count = 0
    for node in mapping.values():
        if isinstance(node, dict) and isinstance(node.get("children"), list):
            child_count += len(node["children"])
            if child_count > _GRAPH_CHILD_REFERENCE_LIMIT:
                raise _ProjectionLimit
    graph = _Graph(mapping)
    nodes, attachments, body = [], [], []
    node_ids, message_ids = {}, {}
    for ordinal, (key, node) in enumerate(mapping.items(), 1):
        path = _pointer("/mapping", key)
        row = {"key": key, "ordinal": ordinal, "pointer": path}
        nodes.append(row)
        if not isinstance(node, dict):
            row["state"] = "null" if node is None else "unsupported"
            graph.issue("NODE_" + row["state"].upper(), path)
            continue
        id_state = _state(node, "id", str, allow_empty=False)
        declared = node["id"] if id_state == "value" else None
        if declared is not None:
            if declared != key:
                graph.issue("NODE_ID_KEY_MISMATCH", _pointer(path, "id"))
            node_ids.setdefault(declared, []).append(path)
        elif id_state != "absent":
            graph.issue("NODE_ID_" + id_state.upper(), _pointer(path, "id"), severity="warning")
        parent_state, children_state = graph.read_references(key, node, path)
        message, text = _message(node, path, attachments, graph.issue)
        row.update({
            "state": "value", "id_state": id_state, "declared_id": declared,
            "parent_state": parent_state, "children_state": children_state, "message": message,
        })
        if message.get("native_id") is not None:
            message_ids.setdefault(message["native_id"], []).append({
                "pointer": message["pointer"],
                "parsed_payload_sha256": message["parsed_payload_sha256"],
            })
        body.extend(text)

    shape = graph.validate(conversation)
    for references in node_ids.values():
        if len(references) > 1:
            graph.issue("NODE_ID_REPEATED", references[1])
    repeated_messages = []
    for identifier, references in message_ids.items():
        if len(references) < 2:
            continue
        variants = len({reference["parsed_payload_sha256"] for reference in references})
        repeated_messages.append({
            "native_id": identifier, "variant_count": variants, "occurrences": references,
            "kind": "same_parsed_payload" if variants == 1 else "changed_parsed_payload",
        })
        graph.issue("MESSAGE_ID_REPEATED", references[1]["pointer"], severity="warning")

    number_paths = _NumberPointers()
    source = _json_projection(conversation, (), number_paths)
    return "\n".join(body), {
        "disposition": "graph_issues" if any(issue["severity"] == "error" for issue in graph.issues) else "parsed",
        "issues": graph.issues,
        "source": source,
        "exact_number_pointers": number_paths.paths,
        "graph": shape,
        "nodes": nodes,
        "edges": graph.edges,
        "attachments": attachments,
        "repeated_messages": repeated_messages,
        "counts": {
            "nodes": len(nodes),
            "messages": sum(row.get("message", {}).get("state") == "value" for row in nodes),
            "edges": len(graph.edges),
            "attachment_evidence": len(attachments),
        },
    }


def _decode(raw):
    failure = None
    try:
        value = json.loads(raw.decode("utf-8"), object_pairs_hook=_object_pairs,
                           parse_int=_int_projection, parse_float=_float_projection,
                           parse_constant=_reject_constant)
    except _DuplicateKey:
        failure = ("ambiguous", "DUPLICATE_JSON_KEY")
    except _NonstandardNumber:
        failure = ("malformed", "NONSTANDARD_JSON_NUMBER")
    except (json.JSONDecodeError, UnicodeDecodeError):
        failure = ("malformed", "INVALID_JSON_RECORD")
    if failure is not None:
        disposition, code = failure
        return "", {"disposition": disposition, "issues": [{"code": code, "pointer": "", "severity": "error"}]}

    if isinstance(value, dict) and isinstance(value.get("mapping"), dict):
        return _project(value)
    if value is None:
        return "", {"disposition": "null", "issues": [], "source": value}
    code = "MAPPING_UNSUPPORTED" if isinstance(value, dict) else "CONVERSATION_TYPE_UNSUPPORTED"
    number_paths = _NumberPointers()
    return "", {"disposition": "unsupported", "source": _json_projection(value, (), number_paths),
                "exact_number_pointers": number_paths.paths,
                "issues": [{"code": code, "pointer": "/mapping" if isinstance(value, dict) else "",
                            "severity": "warning"}]}


def iter_conversations(stream, *, chunk_bytes=64 * 1024, max_member_bytes=256 * 1024 * 1024,
                       max_frame_bytes=8 * 1024 * 1024, max_records=100_000, max_depth=64):
    """Yield each array value with member-relative byte provenance.

    Records are provisional until the generator terminates without FramingError.
    Check their dispositions before sealing the member. The original member, its
    CRC and its independent SHA-256 must be verified and pinned by the caller.
    """
    limits = (chunk_bytes, max_member_bytes, max_frame_bytes, max_records, max_depth)
    if any(type(limit) is not int or limit < 1 for limit in limits):
        raise ValueError("Positive integer streaming limits required")
    if chunk_bytes > 1024 * 1024:
        raise ValueError("Maximum stream read size is 1 MiB")
    if max_depth > 128:
        raise ValueError("Maximum JSON frame depth is 128")
    for ordinal, start, end, raw in _frames(stream, *limits):
        try:
            body, details = _decode(raw)
        except _ProjectionLimit as exc:
            raise FramingError("PROJECTION_LIMIT", start) from exc
        yield {
            "locator": f"chatgpt:{ordinal}",
            "start": start,
            "end": end,
            "sha256": hashlib.sha256(raw).hexdigest(),
            "body": body,
            "details": details,
            "raw": raw,
        }
