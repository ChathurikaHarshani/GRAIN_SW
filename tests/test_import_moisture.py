"""Moisture conversion checks without database or Raven connections."""
import ast
import math
from pathlib import Path
from typing import Any, Optional
import unittest


tree = ast.parse(Path(__file__).resolve().parents[1].joinpath('import_grc.py').read_text(encoding='utf-8'))
functions = [node for node in tree.body if isinstance(node, ast.FunctionDef)
             and node.name in ('safe_decimal', 'safe_moisture')]
namespace = dict(Any=Any, Optional=Optional, math=math)
exec(compile(ast.Module(body=functions, type_ignores=[]), 'import_grc.py', 'exec'), namespace)
safe_moisture = namespace['safe_moisture']


class MoistureImportTests(unittest.TestCase):
    def test_percentage_comments_preserve_percentage_points(self):
        for value in ('16.4%', ' 16.4 % ', '16.4', 16.4):
            with self.subTest(value=value):
                self.assertEqual(safe_moisture(value), 16.4)

    def test_missing_invalid_and_nonfinite_values_are_missing(self):
        for value in (None, '', 'null', '0.0%', 0, -1, 'nan', 'inf',
                      'moisture 16.4%', '16.4%%'):
            with self.subTest(value=value):
                self.assertIsNone(safe_moisture(value))
