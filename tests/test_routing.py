import unittest

from routing import (
    parse_max_chat_ids,
    parse_tg_chat_map,
    telegram_create_target_for,
    telegram_target_for,
)


class RoutingTest(unittest.TestCase):
    def test_max_chat_ids_empty(self):
        chat_ids, warnings = parse_max_chat_ids("")

        self.assertEqual([], chat_ids)
        self.assertEqual([], warnings)

    def test_max_chat_ids_multiple_values(self):
        chat_ids, warnings = parse_max_chat_ids("-71032535556121,-72646267836456")

        self.assertEqual([-71032535556121, -72646267836456], chat_ids)
        self.assertEqual([], warnings)

    def test_max_chat_ids_support_comments_and_whitespace(self):
        chat_ids, warnings = parse_max_chat_ids(
            """
            # parents
            -71032535556121,
            # class
            -72646267836456
            """
        )

        self.assertEqual([-71032535556121, -72646267836456], chat_ids)
        self.assertEqual([], warnings)

    def test_max_chat_ids_invalid_entries_return_warnings(self):
        chat_ids, warnings = parse_max_chat_ids(
            "bad, -71032535556121, -71032535556121, "
        )

        self.assertEqual([-71032535556121], chat_ids)
        self.assertEqual(
            [
                {"position": 1, "reason": "invalid_max_chat_id"},
                {"position": 3, "reason": "duplicate_max_chat_id"},
                {"position": 4, "reason": "empty_entry"},
            ],
            warnings,
        )

    def test_empty_map(self):
        route_map, warnings = parse_tg_chat_map("")

        self.assertEqual({}, route_map)
        self.assertEqual([], warnings)

    def test_single_mapping(self):
        route_map, warnings = parse_tg_chat_map("-71032535556121:-1001111111111")

        self.assertEqual({-71032535556121: "-1001111111111"}, route_map)
        self.assertEqual([], warnings)

    def test_multiple_mappings(self):
        route_map, warnings = parse_tg_chat_map(
            "-71032535556121:-1001111111111,-72646267836456:-1002222222222"
        )

        self.assertEqual(
            {
                -71032535556121: "-1001111111111",
                -72646267836456: "-1002222222222",
            },
            route_map,
        )
        self.assertEqual([], warnings)

    def test_whitespace_is_trimmed(self):
        route_map, warnings = parse_tg_chat_map(" -71032535556121 : -1001111111111 ")

        self.assertEqual({-71032535556121: "-1001111111111"}, route_map)
        self.assertEqual([], warnings)

    def test_comments_are_ignored(self):
        route_map, warnings = parse_tg_chat_map(
            """
            # parents
            -71032535556121:-1001111111111, # class
            -72646267836456:-1002222222222
            """
        )

        self.assertEqual(
            {
                -71032535556121: "-1001111111111",
                -72646267836456: "-1002222222222",
            },
            route_map,
        )
        self.assertEqual([], warnings)

    def test_comment_only_map_is_empty(self):
        route_map, warnings = parse_tg_chat_map("# parents\n# class")

        self.assertEqual({}, route_map)
        self.assertEqual([], warnings)

    def test_invalid_entries_return_warnings_without_values(self):
        route_map, warnings = parse_tg_chat_map(
            "bad:-1001111111111, -71032535556121:, missing-separator, "
        )

        self.assertEqual({}, route_map)
        self.assertEqual(
            [
                {"position": 1, "reason": "invalid_max_chat_id"},
                {"position": 2, "reason": "missing_tg_chat_id"},
                {"position": 3, "reason": "missing_separator"},
                {"position": 4, "reason": "empty_entry"},
            ],
            warnings,
        )

    def test_mapped_target_wins(self):
        target, source = telegram_target_for(
            -71032535556121,
            {-71032535556121: "-1001111111111"},
            "-1009999999999",
        )

        self.assertEqual("-1001111111111", target)
        self.assertEqual("mapped", source)

    def test_fallback_behavior(self):
        target, source = telegram_target_for(-71032535556121, {}, "-1009999999999")

        self.assertEqual("-1009999999999", target)
        self.assertEqual("fallback_TG_CHAT_ID", source)

    def test_blank_fallback_is_missing(self):
        target, source = telegram_target_for(-71032535556121, {}, "   ")

        self.assertIsNone(target)
        self.assertEqual("missing_target", source)

    def test_missing_target_behavior(self):
        target, source = telegram_target_for(-71032535556121, {}, None)

        self.assertIsNone(target)
        self.assertEqual("missing_target", source)

    def test_create_target_map_overrides_private_dialog_default(self):
        target, source = telegram_create_target_for(
            10,
            "DIALOG",
            {10: "-100-mapped"},
            set(),
            "-100-fallback",
            "-100-private",
        )

        self.assertEqual("-100-mapped", target)
        self.assertEqual("mapped", source)

    def test_create_target_routes_untracked_dialog_to_private_target(self):
        target, source = telegram_create_target_for(
            10,
            "dialog",
            {},
            set(),
            "-100-fallback",
            "-100-private",
        )

        self.assertEqual("-100-private", target)
        self.assertEqual("private_dialog", source)

    def test_create_target_preserves_tracked_group_fallback(self):
        target, source = telegram_create_target_for(
            10,
            "CHAT",
            {},
            {10},
            "-100-fallback",
            "-100-private",
        )

        self.assertEqual("-100-fallback", target)
        self.assertEqual("fallback_TG_CHAT_ID", source)

    def test_create_target_keeps_unknown_explicitly_tracked_chat_compatible(self):
        target, source = telegram_create_target_for(
            10,
            "UNKNOWN",
            {},
            {10},
            "-100-fallback",
            "-100-private",
        )

        self.assertEqual("-100-fallback", target)
        self.assertEqual("fallback_TG_CHAT_ID", source)

    def test_create_target_ignores_untracked_group_and_unknown_chat(self):
        group_target, group_source = telegram_create_target_for(
            10, "CHANNEL", {}, set(), "-100-fallback", "-100-private"
        )
        unknown_target, unknown_source = telegram_create_target_for(
            11, "UNKNOWN", {}, set(), "-100-fallback", "-100-private"
        )

        self.assertIsNone(group_target)
        self.assertEqual("ignored_not_tracked", group_source)
        self.assertIsNone(unknown_target)
        self.assertEqual("ignored_unknown_chat_type", unknown_source)

    def test_blank_private_target_preserves_untracked_dialog_behavior(self):
        target, source = telegram_create_target_for(
            10, "DIALOG", {}, set(), "-100-fallback", "   "
        )

        self.assertIsNone(target)
        self.assertEqual("ignored_not_tracked", source)

    def test_private_only_configuration_does_not_need_group_fallback(self):
        target, source = telegram_create_target_for(
            10, "DIALOG", {}, set(), None, "-100-private"
        )

        self.assertEqual("-100-private", target)
        self.assertEqual("private_dialog", source)

    def test_tracked_chat_without_fallback_has_explicit_route_reason(self):
        target, source = telegram_create_target_for(
            10, "CHAT", {}, {10}, None, "-100-private"
        )

        self.assertIsNone(target)
        self.assertEqual("ignored_no_TG_TARGET", source)


if __name__ == "__main__":
    unittest.main()
