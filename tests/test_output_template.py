import unittest

from app.downloader import DEFAULT_NAME_TEMPLATE, build_output_template


class BuildOutputTemplateTest(unittest.TestCase):
    def test_empty_or_blank_uses_default_title(self):
        self.assertEqual(build_output_template(None), "%(title)s.%(ext)s")
        self.assertEqual(build_output_template(""), "%(title)s.%(ext)s")
        self.assertEqual(build_output_template("   "), "%(title)s.%(ext)s")
        self.assertEqual(DEFAULT_NAME_TEMPLATE, "%(title)s")

    def test_plain_name_gets_ext_placeholder(self):
        self.assertEqual(build_output_template("曲名"), "曲名.%(ext)s")

    def test_surrounding_spaces_are_removed(self):
        self.assertEqual(build_output_template("  曲名  "), "曲名.%(ext)s")

    def test_known_extension_is_removed(self):
        self.assertEqual(build_output_template("曲名.mp3"), "曲名.%(ext)s")
        self.assertEqual(build_output_template("曲名.MP4"), "曲名.%(ext)s")

    def test_ext_placeholder_is_not_doubled(self):
        self.assertEqual(build_output_template("曲名.%(ext)s"), "曲名.%(ext)s")
        self.assertEqual(build_output_template("曲名.%(ext)s "), "曲名.%(ext)s")

    def test_only_ext_placeholder_falls_back_to_title(self):
        self.assertEqual(build_output_template("%(ext)s"), "%(title)s.%(ext)s")

    def test_non_extension_word_is_kept(self):
        self.assertEqual(build_output_template("Ver.2"), "Ver.2.%(ext)s")
        self.assertEqual(build_output_template("Ver.2 Live"), "Ver.2 Live.%(ext)s")

    def test_forbidden_characters_become_underscore(self):
        self.assertEqual(
            build_output_template('a/b:c*d?e"f<g>h|i\\j'),
            "a_b_c_d_e_f_g_h_i_j.%(ext)s",
        )

    def test_title_placeholder_is_kept_as_template(self):
        self.assertEqual(build_output_template("%(title)s"), "%(title)s.%(ext)s")


if __name__ == "__main__":
    unittest.main()
