import json
import os
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import import_to_notion as importer


def _node(nid, parent, role, parts, ts, content_type="text"):
    return {
        "id": nid,
        "parent": parent,
        "message": {
            "author": {"role": role},
            "create_time": ts,
            "content": {"content_type": content_type, "parts": parts},
        },
    }


def _image(pointer):
    return {"content_type": "image_asset_pointer", "asset_pointer": pointer}


def _conversation():
    mapping = {
        "root": {"id": "root", "parent": None, "message": None},
        "u1": _node("u1", "root", "user", ["draw a cover", _image("sediment://file_upload1")], 100, "multimodal_text"),
        "a1": _node("a1", "u1", "assistant", ['{"size":"1024x1024"}'], 101),
        "t1": _node("t1", "a1", "tool", [_image("sediment://file_gen1"), _image("sediment://file_gen2")], 102, "multimodal_text"),
        "u2": _node("u2", "t1", "user", ["same again"], 200),
        "a2": _node("a2", "u2", "assistant", ['{"size":"1024x1024"}'], 201),
        "t2": _node("t2", "a2", "tool", [_image("sediment://file_gen3")], 202, "multimodal_text"),
    }
    return {"id": "conv-1", "title": "Cover", "create_time": 100, "mapping": mapping}


class DataDirTestCase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.data_dir = self.tmp.name
        self._saved = (importer.DATA_DIR, importer.DALLE_DIR)
        importer.DATA_DIR = self.data_dir
        importer.DALLE_DIR = os.path.join(self.data_dir, "dalle-generations")

    def tearDown(self):
        importer.DATA_DIR, importer.DALLE_DIR = self._saved
        self.tmp.cleanup()

    def touch(self, *parts):
        path = os.path.join(self.data_dir, *parts)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        open(path, "wb").close()
        return path


class BuildFileLookupTest(DataDirTestCase):
    def test_maps_image_generator_outputs_stored_in_user_folder(self):
        path = self.touch("user-ABC123", "file_000000007d74-f7b43cc9-d720-494a-9755-e13db7fd8523.png")

        lookup = importer.build_file_lookup()

        self.assertEqual(lookup.get("sediment://file_000000007d74"), path)

    def test_maps_pdf_page_previews_by_their_full_pointer(self):
        path = self.touch("55036bdebd23287#file_00000000bcb0#p_14.jpg-p_14.jpg")

        lookup = importer.build_file_lookup()

        self.assertEqual(lookup.get("sediment://55036bdebd23287#file_00000000bcb0#p_14.jpg"), path)


class BuildMediaIndexTest(DataDirTestCase):
    def setUp(self):
        super().setUp()
        with open(os.path.join(self.data_dir, "conversations-000.json"), "w") as f:
            json.dump([_conversation()], f)

    def test_keeps_every_asset_of_a_message(self):
        media_index, _ = importer.build_media_and_conv_index()

        pointers = [ref["asset_pointer"] for ref in media_index["conv-1"]]
        self.assertEqual(pointers, [
            "sediment://file_upload1",
            "sediment://file_gen1",
            "sediment://file_gen2",
            "sediment://file_gen3",
        ])

    def test_anchors_each_asset_to_the_markdown_turn_it_belongs_to(self):
        media_index, _ = importer.build_media_and_conv_index()

        turns = {ref["asset_pointer"]: ref["turn"] for ref in media_index["conv-1"]}
        self.assertEqual(turns, {
            "sediment://file_upload1": 0,
            "sediment://file_gen1": 1,
            "sediment://file_gen2": 1,
            "sediment://file_gen3": 3,
        })

    def test_indexes_python_chart_images_from_tool_metadata(self):
        conversation = _conversation()
        chart = _node("t3", "a2", "tool", ["Traceback-free output"], 203, "execution_output")
        chart["message"]["metadata"] = {"aggregate_result": {"messages": [
            {"message_type": "image", "image_url": "file-service://file-chart1"},
        ]}}
        conversation["mapping"]["t3"] = chart
        with open(os.path.join(self.data_dir, "conversations-000.json"), "w") as f:
            json.dump([conversation], f)

        media_index, _ = importer.build_media_and_conv_index()

        chart_refs = [r for r in media_index["conv-1"] if r["asset_pointer"] == "file-service://file-chart1"]
        self.assertEqual(len(chart_refs), 1)
        self.assertEqual(chart_refs[0]["content_type"], "image_asset_pointer")
        self.assertEqual(chart_refs[0]["turn"], 3)

    def test_anchors_untimestamped_asset_to_its_nearest_visible_ancestor(self):
        conversation = _conversation()
        conversation["mapping"]["t1"]["message"]["create_time"] = None
        with open(os.path.join(self.data_dir, "conversations-000.json"), "w") as f:
            json.dump([conversation], f)

        media_index, _ = importer.build_media_and_conv_index()

        turns = {ref["asset_pointer"]: ref["turn"] for ref in media_index["conv-1"]}
        self.assertEqual(turns["sediment://file_gen1"], 1)


MARKDOWN = """# Cover

**Date:** 2026-03-11 14:33
**Model:** gpt-5-3

## User _14:33_

draw a cover

## Assistant _14:33_

{"size":"1024x1024"}

## User _14:35_

same again

## Assistant _14:35_

{"size":"1024x1024"}
"""


def _summarize(blocks):
    summary = []
    for b in blocks:
        if b.get("__media_placeholder__"):
            summary.append(("media", os.path.basename(b["file_path"])))
        elif b.get("type") == "callout":
            summary.append(("turn", b["callout"]["rich_text"][0]["text"]["content"]))
    return summary


class MarkdownImagePlacementTest(unittest.TestCase):
    def test_places_images_right_after_their_turn_without_markdown_reference(self):
        media = [
            ("/x/upload1.jpg", "image_asset_pointer", "", 0),
            ("/x/gen1.png", "image_asset_pointer", "", 1),
            ("/x/gen2.png", "image_asset_pointer", "", 1),
            ("/x/gen3.png", "image_asset_pointer", "", 3),
        ]

        blocks = importer.md_to_notion_blocks(MARKDOWN, media)

        self.assertEqual(_summarize(blocks), [
            ("turn", "User _14:33_"),
            ("media", "upload1.jpg"),
            ("turn", "Assistant _14:33_"),
            ("media", "gen1.png"),
            ("media", "gen2.png"),
            ("turn", "User _14:35_"),
            ("turn", "Assistant _14:35_"),
            ("media", "gen3.png"),
        ])

    def test_appends_images_with_unknown_turn_at_the_end(self):
        blocks = importer.md_to_notion_blocks(MARKDOWN, [("/x/orphan.png", "image_asset_pointer", "", None)])

        self.assertEqual(_summarize(blocks)[-1], ("media", "orphan.png"))


if __name__ == "__main__":
    unittest.main()
