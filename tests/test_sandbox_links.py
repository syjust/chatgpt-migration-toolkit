import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import import_to_notion as importer

NOTE = "(fichier non inclus dans l'export ChatGPT : planche.png)"


def _plain(segments):
    return "".join(s["text"]["content"] for s in segments)


def _segment(segments, content):
    return next(s for s in segments if s["text"]["content"] == content)


class SandboxLinkTest(unittest.TestCase):
    def test_strikes_link_text_and_adds_visible_note(self):
        segments = importer.parse_inline("👉 [Télécharger la planche](sandbox:/mnt/data/planche.png) ok")

        self.assertEqual(_plain(segments), f"👉 Télécharger la planche {NOTE} ok")
        self.assertTrue(_segment(segments, "Télécharger la planche")["annotations"]["strikethrough"])
        self.assertEqual(_segment(segments, NOTE)["annotations"]["color"], "red")

    def test_handles_sandbox_link_inside_bold(self):
        segments = importer.parse_inline("**[Télécharger la planche](sandbox:/mnt/data/planche.png)**")

        self.assertEqual(_plain(segments), f"Télécharger la planche {NOTE}")
        link = _segment(segments, "Télécharger la planche")["annotations"]
        self.assertTrue(link["bold"])
        self.assertTrue(link["strikethrough"])

    def test_handles_bare_sandbox_path(self):
        segments = importer.parse_inline("voir sandbox:/mnt/data/planche.png")

        self.assertEqual(_plain(segments), f"voir {NOTE}")


if __name__ == "__main__":
    unittest.main()
