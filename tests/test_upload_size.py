import os
import sys
import tempfile
import unittest

from PIL import Image

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import import_to_notion as importer


class FitImageToUploadLimitTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.png = os.path.join(self.tmp.name, "planche.png")
        Image.effect_noise((1200, 1200), 100).convert("RGBA").save(self.png)

    def tearDown(self):
        self.tmp.cleanup()

    def test_keeps_file_under_the_limit_untouched(self):
        limit = os.path.getsize(self.png) + 1

        self.assertEqual(importer.fit_image_to_upload_limit(self.png, self.tmp.name, limit), self.png)

    def test_reencodes_oversized_image_as_jpeg_under_the_limit(self):
        limit = os.path.getsize(self.png) // 3

        fitted = importer.fit_image_to_upload_limit(self.png, self.tmp.name, limit)

        self.assertTrue(fitted.endswith(".jpg"))
        self.assertLessEqual(os.path.getsize(fitted), limit)
        self.assertEqual(Image.open(fitted).format, "JPEG")


if __name__ == "__main__":
    unittest.main()
