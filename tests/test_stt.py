import unittest

from callme.stt import guess_lang


class GuessLangTest(unittest.TestCase):
    def test_spanish(self):
        for text in ["Gracias.", "Hola, ¿cómo estás?", "pero no sé qué hacer", "Muchas gracias por la ayuda"]:
            with self.subTest(text=text):
                self.assertEqual(guess_lang(text), "es")

    def test_portuguese_is_never_spanish(self):
        for text in [
            "Vamos lá",
            "Está certo",
            "Nada",
            "Está bom",
            "Nada mais",
            "Mira",
            "porque sim",
            "Vou fazê-los amanhã",
            "Me dá uma ideia de lugar para jantar hoje à noite?",
            "Fui lá na Sé ontem comprar umas coisas",
            "A Sé",
        ]:
            with self.subTest(text=text):
                self.assertIn(guess_lang(text), ("pt", None))

    def test_portuguese_and_english(self):
        self.assertEqual(guess_lang("Me dá uma ideia de lugar para jantar hoje à noite?"), "pt")
        self.assertEqual(guess_lang("Oi, tudo bem? Pode me ligar agora?"), "pt")
        self.assertEqual(guess_lang("Can you call me when it is done?"), "en")

    def test_english_is_never_spanish(self):
        for text in ["Hay fever again", "a con artist", "soy milk please"]:
            with self.subTest(text=text):
                self.assertNotEqual(guess_lang(text), "es")

    def test_nothing_to_go_on(self):
        self.assertIsNone(guess_lang(""))
        self.assertIsNone(guess_lang("hmm"))


if __name__ == "__main__":
    unittest.main()
