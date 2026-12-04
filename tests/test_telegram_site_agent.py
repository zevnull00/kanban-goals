from __future__ import annotations

import contextlib
import io
import json
import sys
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from agent.telegram_site_agent import (
    AgentError,
    apply_patches,
    choose_models,
    extract_json,
    validate_plan,
)


def valid_plan(changes=None):
    return {
        "summary": 'Тестовый план с фигурными скобками { } и кавычкой: "ok"',
        "changes": changes or [],
        "clarification": None,
    }


class JsonParsingTests(unittest.TestCase):
    def test_plain_json(self):
        expected = valid_plan()
        self.assertEqual(extract_json(json.dumps(expected, ensure_ascii=False)), expected)

    def test_markdown_json_fence(self):
        expected = valid_plan()
        fence = chr(96) * 3
        source = fence + "json\n" + json.dumps(expected, ensure_ascii=False) + "\n" + fence
        self.assertEqual(extract_json(source), expected)

    def test_json_with_surrounding_prose(self):
        expected = valid_plan()
        source = (
            "План подготовлен. Пример в пояснении: {это не JSON}.\n"
            + json.dumps(expected, ensure_ascii=False)
            + "\nГотово."
        )
        self.assertEqual(extract_json(source), expected)

    def test_escaped_quotes_and_nested_braces_inside_strings(self):
        expected = valid_plan([
            {"file": "index.html", "find": "const text = '{}';", "replace": 'const text = \\'{"ok"}\\';'}
        ])
        source = "Результат:\n" + json.dumps(expected, ensure_ascii=False)
        self.assertEqual(extract_json(source), expected)

    def test_truncated_outer_plan_does_not_salvage_nested_patch(self):
        truncated = (
            '{"summary":"x","changes":['
            '{"file":"index.html","find":"before","replace":"after"}]'
        )
        with self.assertRaisesRegex(AgentError, "незакрытый JSON-контейнер|однозначно"):
            extract_json(truncated)

    def test_two_top_level_objects_are_rejected(self):
        source = json.dumps(valid_plan()) + "\n" + json.dumps(valid_plan())
        with self.assertRaisesRegex(AgentError, "однозначно"):
            extract_json(source)

    def test_root_array_is_rejected(self):
        source = "Ответ: " + json.dumps([valid_plan()])
        with self.assertRaisesRegex(AgentError, "должно быть объектом"):
            extract_json(source)

    def test_unbalanced_prose_container_is_not_used_as_a_plan(self):
        with self.assertRaises(AgentError):
            extract_json("Комментарий {без закрытия\n" + json.dumps(valid_plan()))


class PlanValidationTests(unittest.TestCase):
    def test_extra_operation_metadata_is_ignored(self):
        raw = valid_plan([{
            "file": "index.html",
            "find": "before",
            "replace": "after",
            "reason": "explanatory metadata",
            "risk": "low",
        }])
        summary, patches, clarification = validate_plan(raw)
        self.assertTrue(summary.startswith("Тестовый план"))
        self.assertIsNone(clarification)
        self.assertEqual(patches, [{"file": "index.html", "find": "before", "replace": "after"}])
        self.assertEqual(set(patches[0]), {"file", "find", "replace"})

    def test_required_plan_fields_are_enforced(self):
        with self.assertRaisesRegex(AgentError, "отсутствуют обязательные поля"):
            validate_plan({"summary": "x", "changes": []})

    def test_operation_requires_all_three_fields(self):
        with self.assertRaisesRegex(AgentError, "отсутствуют обязательные поля"):
            validate_plan(valid_plan([{"file": "index.html", "find": "x"}]))

    def test_only_allowlisted_files_are_accepted(self):
        with self.assertRaisesRegex(AgentError, "разрешённый список"):
            validate_plan(valid_plan([{
                "file": "telegram-webhook.php", "find": "x", "replace": "y"
            }]))

    def test_patch_types_are_checked(self):
        with self.assertRaisesRegex(AgentError, "должны быть строками"):
            validate_plan(valid_plan([{
                "file": "index.html", "find": 1, "replace": "y"
            }]))

    def test_clarification_must_be_string_or_null(self):
        plan = valid_plan()
        plan["clarification"] = {"ask": "something"}
        with self.assertRaisesRegex(AgentError, "строкой или null"):
            validate_plan(plan)


class AtomicPatchTests(unittest.TestCase):
    def setUp(self):
        self.original = {"index.html": "alpha beta", "api.php": "server-state"}

    def test_sequential_patches_apply_in_memory(self):
        result, changed = apply_patches(self.original, [
            {"file": "index.html", "find": "alpha", "replace": "middle"},
            {"file": "index.html", "find": "middle", "replace": "omega"},
        ])
        self.assertEqual(result["index.html"], "omega beta")
        self.assertEqual(changed, ["index.html"])
        self.assertEqual(self.original["index.html"], "alpha beta")

    def test_failure_in_later_patch_never_mutates_original_snapshot(self):
        with self.assertRaisesRegex(AgentError, "найдено 0 раз"):
            apply_patches(self.original, [
                {"file": "index.html", "find": "alpha", "replace": "changed"},
                {"file": "api.php", "find": "not-present", "replace": "bad"},
            ])
        self.assertEqual(self.original, {"index.html": "alpha beta", "api.php": "server-state"})

    def test_non_unique_find_is_rejected(self):
        with self.assertRaisesRegex(AgentError, "найден 2 раз"):
            apply_patches({"index.html": "x x", "api.php": ""}, [
                {"file": "index.html", "find": "x", "replace": "y"}
            ])

    def test_non_allowlisted_file_is_rejected_even_without_prior_validation(self):
        with self.assertRaisesRegex(AgentError, "разрешённый список"):
            apply_patches(self.original, [
                {"file": ".github/workflows/test.yml", "find": "x", "replace": "y"}
            ])

    def test_size_limit_is_enforced_before_returning(self):
        from agent import telegram_site_agent as agent
        with patch.object(agent, "MAX_FILE_BYTES", {"index.html": 3, "api.php": 100}):
            with self.assertRaisesRegex(AgentError, "превысил допустимый размер"):
                apply_patches(self.original, [
                    {"file": "index.html", "find": "alpha", "replace": "too-large"}
                ])


class ModelFallbackTests(unittest.TestCase):
    def test_unstable_codex_mini_is_not_first_or_selected(self):
        available = [
            "gpt-5.1-codex-mini",
            "qwen-3.8-flash-next",
            "claude-5-sonnet",
            "claude-5.5-sonnet",
            "gpt-5.3-codex",
            "gpt-oss-120b",
            "gpt-5.4-pro",
            "claude-4.5-haiku",
        ]
        with patch("agent.telegram_site_agent.api_request", return_value={
            "data": [{"id": name} for name in available]
        }):
            with contextlib.redirect_stdout(io.StringIO()):
                chosen = choose_models("sandbox-key")
        self.assertEqual(chosen[0], "claude-5-sonnet")
        self.assertNotIn("gpt-5.1-codex-mini", chosen)
        self.assertNotIn("qwen-3.8-flash-next", chosen)
        self.assertNotIn("gpt-oss-120b", chosen)
        self.assertNotIn("claude-4.5-haiku", chosen)
        self.assertIn("gpt-5.3-codex", chosen)
        self.assertTrue(all("claude" in name or "gpt-" in name for name in chosen))


if __name__ == "__main__":
    unittest.main(verbosity=2)
