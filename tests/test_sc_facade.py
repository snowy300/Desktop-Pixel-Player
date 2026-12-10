"""Тесты выбора бэкенда в фасаде sc_client.

Проверяют, что Rust-ядро подхватывается автоматически, а переменная
окружения PIXEL_SC_BACKEND=python возвращает чистую Python-реализацию.
"""

import importlib
import os
import unittest

try:
    from PySide6.QtCore import QObject  # noqa: F401
except Exception:  # нет PySide6 — фасад не проверить
    raise unittest.SkipTest("PySide6 недоступен")


class BackendSelectionTest(unittest.TestCase):
    def tearDown(self):
        os.environ.pop("PIXEL_SC_BACKEND", None)
        import sc_client
        importlib.reload(sc_client)

    def test_auto_backend_matches_availability(self):
        import sc_client
        if sc_client._pixel_core is None:
            self.assertFalse(sc_client.USE_RUST)
            self.assertIsNone(sc_client.SoundCloud()._core)
        else:
            self.assertTrue(sc_client.USE_RUST)
            self.assertIsNotNone(sc_client.SoundCloud()._core)

    def test_forced_python_backend(self):
        os.environ["PIXEL_SC_BACKEND"] = "python"
        import sc_client
        importlib.reload(sc_client)
        self.assertFalse(sc_client.USE_RUST)
        self.assertIsNone(sc_client.SoundCloud()._core)


if __name__ == "__main__":
    unittest.main()
