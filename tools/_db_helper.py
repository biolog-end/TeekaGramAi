"""Общий хелпер для тестов: изолирует БД в tempdir на время теста."""

import os
import tempfile

import db


class DbTempMixin:
    """setUp/tearDown подменяют пути БД на tempdir и пересоздают схему."""

    def setUp(self):
        self._db_dir = tempfile.TemporaryDirectory()
        db._reset_for_tests(
            os.path.join(self._db_dir.name, 'shared.db'),
            os.path.join(self._db_dir.name, 'private.db'),
        )
        db.ensure_schema()
        super().setUp() if hasattr(super(), 'setUp') else None

    def tearDown(self):
        try:
            super().tearDown() if hasattr(super(), 'tearDown') else None
        finally:
            db._reset_for_tests(
                os.path.join(self._db_dir.name, 'shared.db'),
                os.path.join(self._db_dir.name, 'private.db'),
            )
            self._db_dir.cleanup()
