import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import import_to_notion as importer

TRUNCATED_ANSWER = """## Assistant _12:35_

Voici un exemple :

```vcs
BEGIN:VCARD
FN:John Doe

## User _12:35_

OJJA

## Assistant _12:36_

```vcs
END:VCARD
```
"""


class UnclosedCodeFenceTest(unittest.TestCase):
    def test_code_block_left_open_by_a_truncated_answer_ends_at_the_next_turn(self):
        blocks = importer.md_to_notion_blocks(TRUNCATED_ANSWER)

        titles = [b["callout"]["rich_text"][0]["text"]["content"] for b in blocks if b.get("type") == "callout"]
        self.assertEqual(titles, ["Assistant _12:35_", "User _12:35_", "Assistant _12:36_"])
        first_code = blocks[0]["callout"]["children"][-1]
        self.assertEqual(first_code["type"], "code")
        self.assertEqual(first_code["code"]["rich_text"][0]["text"]["content"], "BEGIN:VCARD\nFN:John Doe\n")


if __name__ == "__main__":
    unittest.main()
