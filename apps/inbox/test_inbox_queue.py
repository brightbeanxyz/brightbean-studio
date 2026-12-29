import shutil
import subprocess
from pathlib import Path
from types import SimpleNamespace
from unittest import skipUnless
from uuid import UUID

from django.conf import settings
from django.template.loader import render_to_string
from django.test import SimpleTestCase


class InboxQueueTests(SimpleTestCase):
    def test_partial_marks_each_queue_even_when_empty(self):
        # The real empty-state template reverses the connect-accounts URL.
        # Give it a valid, synthetic workspace UUID without creating any data.
        workspace = SimpleNamespace(id=UUID("00000000-0000-0000-0000-000000000001"))
        for view in ("all", "mine", "unassigned", "archive"):
            for social_accounts in ([], [object()]):
                with self.subTest(view=view, connected=bool(social_accounts)):
                    html = render_to_string("inbox/partials/_message_list.html", {
                        "workspace": workspace, "current_view": view,
                        "inbox_messages": [], "social_accounts": social_accounts,
                    })
                    self.assertIn(f'data-current-inbox-view="{view}"', html)
                    self.assertIn("Your archive is empty" if view == "archive" else "Your inbox is empty", html)

    @skipUnless(shutil.which("node"), "Node.js is required for the controller test")
    def test_tab_controller_and_filter_contract(self):
        root = Path(settings.BASE_DIR)
        result = subprocess.run(["node", str(root / "apps/inbox/test_inbox_tabs.cjs"),
                                 str(root)], capture_output=True, text=True, timeout=15)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
