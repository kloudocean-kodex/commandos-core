from hashlib import sha256
from io import BytesIO, StringIO
import json
from pathlib import Path
import sys
import unittest
from unittest.mock import patch

project_root = Path(__file__).resolve().parents[1]
runtime_path = project_root / "runtime"
if runtime_path.is_dir():
    sys.path[:0] = [str(runtime_path), str(project_root / "tools")]
else:
    sys.path.insert(0, str(project_root / "scripts"))
from layer2_chatgpt import FramingError, iter_conversations


class _CappedReads(BytesIO):
    def read(self, size):
        if not 0 < size <= 3:
            raise AssertionError("Unexpected input read size")
        return super().read(size)


def _encode(conversation):
    return json.dumps(conversation, ensure_ascii=False, separators=(",", ":")).encode("utf-8")


def _node(key, parent, children, message=None, **extra):
    return {"id": key, "parent": parent, "children": children, "message": message, **extra}


def _text(message_id, parts, **extra):
    return {"id": message_id, "author": {"role": "assistant"},
            "content": {"content_type": "multimodal_text", "parts": parts}, **extra}


def _one(conversation):
    result, = list(iter_conversations(BytesIO(b"[" + _encode(conversation) + b"]")))
    return result


class ChatGPTStreamingTests(unittest.TestCase):
    def test_exact_offsets_branch_projection_unknowns_and_attachments(self):
        alternative_key = "right/branch~1"
        alternative_pointer = "/mapping/right~1branch~01"
        image = {"content_type": "image_asset_pointer",
                 "asset_pointer": "asset://synthetic-only", "future_token": [1, None]}
        conversation = {
            "title": "Synthetic",
            "id": "fixture-id",
            "current_node": "left",
            "mapping": {
                "root": _node("root", None, ["left", alternative_key], unused={"retain": True}),
                "left": _node("left", "root", [], _text(
                    "m1", ['café 🐈 "}\\[]', {"content_type": "text", "text": "structured"},
                           image, None], create_time=None, metadata={"attachments": [
                               {"id": "synthetic-file", "name": "fixture.txt"}, None]})),
                alternative_key: _node(alternative_key, "root", [], _text(
                    "m2", ["alternate"], future={"nested": True})),
            },
            "unknown_field": [{"preserved": True}],
        }
        raw = _encode(conversation)
        source = b" \n[\t" + raw + b"\r\n]\n"
        record, = list(iter_conversations(_CappedReads(source), chunk_bytes=3))
        self.assertEqual(record["locator"], "chatgpt:1")
        self.assertEqual((record["start"], record["end"]), (4, 4 + len(raw)))
        self.assertEqual(record["raw"], source[record["start"]:record["end"]])
        self.assertEqual(record["sha256"], sha256(raw).hexdigest())
        self.assertEqual(record["body"], 'café 🐈 "}\\[]\nstructured\nalternate')

        details = record["details"]
        self.assertEqual(details["disposition"], "parsed")
        self.assertEqual(details["source"], conversation)
        self.assertEqual(details["graph"]["current_node"], "left")
        self.assertEqual(details["graph"]["leaves"], ["left", alternative_key])
        self.assertEqual([node["ordinal"] for node in details["nodes"]], [1, 2, 3])
        self.assertEqual(details["nodes"][0]["message"]["state"], "null")
        self.assertEqual(details["nodes"][1]["message"]["create_time_state"], "null")
        self.assertEqual(details["nodes"][2]["message"]["create_time_state"], "absent")
        self.assertEqual(details["nodes"][2]["pointer"], alternative_pointer)
        self.assertEqual([edge["target"] for edge in details["edges"] if edge["kind"] == "child"],
                         ["left", alternative_key])
        self.assertEqual([item["state"] for item in details["attachments"]],
                         ["unresolved", "unresolved", "null"])
        self.assertEqual(details["counts"], {"nodes": 3, "messages": 2, "edges": 5,
                                             "attachment_evidence": 3})
        self.assertEqual(details["issues"], [])
        json.dumps(details, allow_nan=False)

    def test_repeated_and_changed_ids_retain_distinct_node_occurrences(self):
        parent = "root"
        names = ["first", "repeat", "edited", "original"]
        repeated = _text("repeat-id", ["first body"])
        mapping = {
            parent: _node(parent, None, names),
            "first": _node("first", parent, [], repeated),
            "repeat": _node("repeat", parent, [], repeated),
            "edited": _node("edited", parent, [], _text("changed-id", ["new body"])),
            "original": _node("original", parent, [], _text("changed-id", ["old body"])),
        }
        record = _one({"mapping": mapping, "current_node": "edited"})
        details = record["details"]
        self.assertEqual(details["disposition"], "parsed")
        self.assertEqual(record["body"], "first body\nfirst body\nnew body\nold body")
        self.assertEqual(len(details["nodes"]), 5)
        repeated, changed = details["repeated_messages"]
        self.assertEqual(repeated["kind"], "same_parsed_payload")
        self.assertEqual(repeated["variant_count"], 1)
        self.assertEqual([item["pointer"] for item in repeated["occurrences"]],
                         ["/mapping/first/message", "/mapping/repeat/message"])
        self.assertEqual(changed["kind"], "changed_parsed_payload")
        self.assertEqual(changed["variant_count"], 2)

    def test_graph_reports_missing_disagreement_cycles_and_disconnects(self):
        mapping = {
            "root": _node("root", None, ["child", "missing", "child"]),
            "child": _node("child", None, []),
            "one": _node("one", "two", ["two"]),
            "two": _node("two", "one", ["one"]),
            "isolated": _node("one", None, []),
        }
        record = _one({"mapping": mapping, "current_node": "unknown"})
        details = record["details"]
        self.assertEqual(details["disposition"], "graph_issues")
        codes = {issue["code"] for issue in details["issues"]}
        self.assertTrue({
            "REFERENCE_MISSING", "CHILD_PARENT_DISAGREEMENT", "CHILD_REFERENCE_REPEATED",
            "NODE_ID_KEY_MISMATCH", "NODE_ID_REPEATED", "GRAPH_ROOT_COUNT",
            "GRAPH_UNREACHABLE", "GRAPH_DISCONNECTED", "GRAPH_CYCLE",
        } <= codes)
        self.assertEqual(details["graph"]["component_count"], 3)
        self.assertEqual(details["graph"]["unreachable"], ["one", "two"])
        self.assertEqual(len(details["nodes"]), 5)
        self.assertEqual([edge["resolution"] for edge in details["edges"]
                          if edge["kind"] == "current"], ["missing"])

    def test_parent_only_and_unknown_node_values_are_reported(self):
        mapping = {
            "root": _node("root", None, []),
            "child": {"parent": "root", "children": None},
            "null-node": None,
            "unknown-node": [1, {}],
        }
        details = _one({"mapping": mapping})["details"]
        codes = {issue["code"] for issue in details["issues"]}
        self.assertTrue({"PARENT_CHILD_DISAGREEMENT", "CHILDREN_NULL", "CURRENT_NODE_ABSENT",
                         "NODE_NULL", "NODE_UNSUPPORTED"} <= codes)
        self.assertEqual(details["nodes"][1]["id_state"], "absent")
        self.assertEqual(details["nodes"][1]["message"]["state"], "absent")
        self.assertEqual(details["nodes"][2]["state"], "null")
        self.assertEqual(details["nodes"][3]["state"], "unsupported")

    def test_deep_graph_uses_iterative_traversal(self):
        size = 1100
        mapping = {}
        for index in range(size):
            key = str(index)
            parent = str(index - 1) if index else None
            children = [str(index + 1)] if index < size - 1 else []
            mapping[key] = _node(key, parent, children)
        details = _one({"mapping": mapping, "current_node": str(size - 1)})["details"]
        self.assertEqual(details["disposition"], "parsed")
        self.assertEqual(details["counts"]["nodes"], size)
        self.assertEqual(details["graph"]["leaves"], [str(size - 1)])
        self.assertEqual(details["graph"]["component_count"], 1)

    def test_typed_values_and_invalid_json_preserve_exact_ranges(self):
        raw_values = [
            b"null", b"true", b"[]", b'{"mapping":null}',
            b'{"mapping":{},"unknown":{"a":1,"a":2}}',
            b'{"mapping":{},"unknown":NaN}',
            b'{"mapping":{},"unknown":"\xff"}',
            b'{"mapping" {}}',
            b'{"mapping":{},"unknown":1e999}',
            b'{"mapping":{},"unknown":0.1234567890123456789}',
        ]
        source = b"[" + b", ".join(raw_values) + b"]"
        rows = list(iter_conversations(BytesIO(source), chunk_bytes=1))
        self.assertEqual([row["details"]["disposition"] for row in rows], [
            "null", "unsupported", "unsupported", "unsupported", "ambiguous", "malformed",
            "malformed", "malformed", "parsed", "parsed",
        ])
        self.assertEqual(rows[4]["details"]["issues"][0]["code"], "DUPLICATE_JSON_KEY")
        self.assertEqual(rows[8]["details"]["source"]["unknown"], {"$json_number": "1e999"})
        self.assertEqual(rows[9]["details"]["source"]["unknown"], {"$json_number": "0.1234567890123456789"})
        for row, raw in zip(rows, raw_values):
            self.assertEqual(row["raw"], raw)
            self.assertEqual(source[row["start"]:row["end"]], raw)
            self.assertEqual(row["sha256"], sha256(raw).hexdigest())
            json.dumps(row["details"], allow_nan=False)

    def test_number_wrapper_and_original_object_have_distinct_identities(self):
        raw = (b'[{"mapping":{"root":{"parent":null,"children":["a","b"],"message":null},'
               b'"a":{"parent":"root","children":[],"message":{"id":"m","create_time":1e999}},'
               b'"b":{"parent":"root","children":[],"message":{"id":"m",'
               b'"create_time":{"$json_number":"1e999"}}}},"current_node":"a"}]')
        result, = list(iter_conversations(BytesIO(raw)))
        details = result["details"]
        self.assertEqual(details["exact_number_pointers"], ["/mapping/a/message/create_time"])
        self.assertEqual(details["nodes"][1]["message"]["create_time_state"], "value")
        self.assertEqual(details["nodes"][2]["message"]["create_time_state"], "unsupported")
        self.assertEqual(details["repeated_messages"][0]["variant_count"], 2)

    def test_graph_path_and_reference_fanout_has_a_projection_budget(self):
        document = b'[{"mapping":{"parent":{"children":["a","b"]},"a":{},"b":{}}}]'
        for limit, value in (("_GRAPH_NODE_LIMIT", 2), ("_GRAPH_NODE_KEY_CHARS", 5),
                             ("_GRAPH_CHILD_REFERENCE_LIMIT", 1)):
            with self.subTest(limit=limit), patch(f"layer2_chatgpt.{limit}", value):
                with self.assertRaisesRegex(FramingError, "PROJECTION_LIMIT"):
                    list(iter_conversations(BytesIO(document)))

    def test_exact_number_pointer_fanout_has_a_projection_budget(self):
        raw = b'[{"mapping":{},"a-long-key":[1e999,1e999]}]'
        with patch("layer2_chatgpt._NUMBER_POINTER_LIMIT", 40):
            with self.assertRaisesRegex(FramingError, "PROJECTION_LIMIT"):
                list(iter_conversations(BytesIO(raw)))

    def test_unsupported_content_and_surrogate_remain_provenance(self):
        raw = (b'[{"mapping":{"one":{"parent":null,"children":["two"],"message":{"content":'
               b'{"content_type":"unknown_future","parts":["unclassified"]}}},'
               b'"two":{"parent":"one","children":[],"message":{"content":'
               b'{"content_type":"text","parts":["\\ud800","readable"]}}}},"current_node":"two"}]')
        result, = list(iter_conversations(BytesIO(raw)))
        self.assertEqual(result["details"]["nodes"][0]["message"]["content_state"], "unsupported")
        self.assertEqual(result["body"].encode("utf-8"), b"readable")
        detail = json.dumps(result["details"], ensure_ascii=True, allow_nan=False)
        self.assertIn(r"\ud800", detail)
        self.assertEqual(result["details"]["issues"][-1]["code"], "TEXT_PART_NON_UNICODE")

    def test_framing_error_occurs_after_provisional_row(self):
        stream = BytesIO(b'[{"mapping":{}},{"mapping":')
        rows = iter_conversations(stream, chunk_bytes=2)
        self.assertEqual(next(rows)["details"]["disposition"], "parsed")
        with self.assertRaisesRegex(FramingError, "UNEXPECTED_EOF"):
            next(rows)

    def test_malformed_container_shape_and_trailing_data(self):
        invalid_members = {
            b"{}": "TOP_LEVEL_NOT_ARRAY",
            b"[{},]": "TRAILING_COMMA",
            b"[{" + b'"a":]': "UNBALANCED_FRAME",
            b"[{}] null": "TRAILING_DATA",
            b"[{} {}]": "MISSING_SEPARATOR",
            b"[,{}]": "MISSING_RECORD",
        }
        for source, code in invalid_members.items():
            with self.subTest(code=code), self.assertRaisesRegex(FramingError, code):
                list(iter_conversations(BytesIO(source), chunk_bytes=2))
        with self.assertRaisesRegex(FramingError, "BINARY_STREAM_REQUIRED"):
            list(iter_conversations(StringIO("[]")))
        self.assertEqual(list(iter_conversations(BytesIO(b" [ \n] \n"))), [])

    def test_streaming_limits_fail_closed_and_allow_exact_caps(self):
        source = b'[{"mapping":{}},{"mapping":{}}]'
        cases = {
            "MEMBER_LIMIT": {"max_member_bytes": len(source) - 1},
            "FRAME_LIMIT": {"max_frame_bytes": len(b'{"mapping":{}}') - 1},
            "DEPTH_LIMIT": {"max_depth": 1},
            "RECORD_LIMIT": {"max_records": 1},
        }
        for code, limits in cases.items():
            with self.subTest(code=code), self.assertRaisesRegex(FramingError, code):
                list(iter_conversations(BytesIO(source), **limits))
        limits = {"max_member_bytes": len(source), "max_frame_bytes": len(b'{"mapping":{}}'),
                  "max_depth": 2, "max_records": 2}
        self.assertEqual(len(list(iter_conversations(BytesIO(source), **limits))), 2)
        for settings in ({"chunk_bytes": 0}, {"max_records": True}, {"max_depth": 129},
                         {"chunk_bytes": 1024**2 + 1}):
            with self.subTest(settings=settings), self.assertRaises(ValueError):
                list(iter_conversations(BytesIO(source), **settings))

    def test_replay_keeps_same_locators_and_duplicate_frames_are_distinct(self):
        source = b'[{"mapping":{}},{"mapping":{}}]'
        first = list(iter_conversations(BytesIO(source), chunk_bytes=1))
        replay = list(iter_conversations(BytesIO(source), chunk_bytes=32))
        self.assertEqual(first, replay)
        self.assertEqual([record["locator"] for record in first], ["chatgpt:1", "chatgpt:2"])
        self.assertEqual(first[0]["sha256"], first[1]["sha256"])
        self.assertNotEqual(first[0]["start"], first[1]["start"])


if __name__ == "__main__":
    unittest.main()
