import unittest

from nycti.permissions import can_manage_user_memories, can_view_user_memories

# (case name, requester, target, admin, expected)
PERMISSION_CASES: tuple[tuple[str, int, int, int | None, bool], ...] = (
    ("user_owns_memories", 123, 123, None, True),
    ("admin_targets_other_user", 999, 123, 999, True),
    ("non_admin_targets_other_user", 555, 123, 999, False),
)


class MemoryCommandPermissionTests(unittest.TestCase):
    def test_can_view_user_memories(self) -> None:
        for name, requester, target, admin, expected in PERMISSION_CASES:
            with self.subTest(name):
                self.assertIs(
                    expected,
                    can_view_user_memories(
                        requester_id=requester,
                        target_user_id=target,
                        admin_user_id=admin,
                    ),
                )

    def test_can_manage_user_memories(self) -> None:
        for name, requester, target, admin, expected in PERMISSION_CASES:
            with self.subTest(name):
                self.assertIs(
                    expected,
                    can_manage_user_memories(
                        requester_id=requester,
                        target_user_id=target,
                        admin_user_id=admin,
                    ),
                )


if __name__ == "__main__":
    unittest.main()
