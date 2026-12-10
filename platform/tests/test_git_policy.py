"""git_policy decisions for both forge dialects (offline, no gateway).

v1 (default): <owner>/<repo>, REST /api/v1 — the table that was live before; unchanged.
gitlab (SANDBOX_GIT_FORGE=gitlab): nested groups, REST /api/v4 — fetch and push of feature branches pass; opening a
merge request, editing its title/description and adding a note pass; merge/approve, tags, releases, file writes,
branch API, admin, and any percent escape other than %2F in the project segment are refused.
"""
from __future__ import annotations

import os
import pathlib
import sys
import unittest
from unittest import mock

PLAT = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(PLAT))
import git_policy  # noqa: E402

P = "/api/v4/projects/acme%2Fplatform%2Fagents%2Fdemo"


class V1Forge(unittest.TestCase):
    def setUp(self):
        self.env = mock.patch.dict(os.environ, {"SANDBOX_GIT_FORGE": ""})
        self.env.start()

    def tearDown(self):
        self.env.stop()

    def test_unchanged(self):
        r = git_policy.request_reason
        self.assertIsNone(r("GET", "/lab/repo.git/info/refs?service=git-upload-pack"))
        self.assertIsNone(r("POST", "/api/v1/repos/lab/repo/pulls", {"title": "x"}))
        self.assertEqual(r("POST", "/api/v1/repos/lab/repo/pulls/3/merge", {}), "merge_via_queue")
        self.assertEqual(r("GET", "/a/b/c/repo.git/info/refs?service=git-upload-pack"), "not_api")
        self.assertEqual(r("GET", "/api/v4/projects/1"), "not_api")
        self.assertEqual(r("GET", "/lab/r%2e.git/info/refs?service=git-upload-pack"), "path")
        # Gitea takes both forms itself: the path goes upstream as sent
        self.assertEqual(git_policy.upstream_path("/lab/repo/info/refs?service=git-upload-pack"),
                         "/lab/repo/info/refs?service=git-upload-pack")


class GitLab(unittest.TestCase):
    def setUp(self):
        self.env = mock.patch.dict(os.environ, {"SANDBOX_GIT_FORGE": "gitlab"})
        self.env.start()

    def tearDown(self):
        self.env.stop()

    def test_smart_http_nested_groups(self):
        r = git_policy.request_reason
        for path in ("/g/proj.git", "/acme/platform/agents/demo.git",
                     "/acme/platform/agents/demo"):
            self.assertIsNone(r("GET", path + "/info/refs?service=git-upload-pack"), path)
            self.assertIsNone(r("POST", path + "/git-upload-pack"), path)
            self.assertIsNone(r("POST", path + "/git-receive-pack"), path)
            self.assertEqual(r("PUT", path + "/git-receive-pack"), "git_method")
        self.assertEqual(r("GET", "/one/info/refs?service=git-upload-pack"), "not_api", "a single segment is no project")

    def test_rest_reads_and_allowed_writes(self):
        r = git_policy.request_reason
        self.assertIsNone(r("GET", P))
        self.assertIsNone(r("GET", "/api/v4/projects/42/merge_requests?state=opened"))
        self.assertIsNone(r("POST", f"{P}/merge_requests", {"source_branch": "f", "target_branch": "main", "title": "t"}))
        self.assertIsNone(r("POST", "/api/v4/projects/42/merge_requests", {"source_branch": "f", "target_branch": "main", "title": "t", "description": "d"}))
        self.assertIsNone(r("PUT", f"{P}/merge_requests/7", {"title": "t2"}))
        self.assertIsNone(r("POST", f"{P}/merge_requests/7/notes", {"body": "ok"}))
        self.assertIsNone(r("POST", f"{P}/issues/9/notes", {"body": "ok"}))

    def test_refused(self):
        r = git_policy.request_reason
        self.assertEqual(r("PUT", f"{P}/merge_requests/7/merge", {}), "merge_via_queue")
        self.assertEqual(r("POST", f"{P}/merge_requests/7/approve", {}), "merge_via_queue")
        self.assertEqual(r("PUT", f"{P}/merge_requests/7", {"state_event": "close"}), "payload")
        self.assertEqual(r("PUT", f"{P}/merge_requests/7", {"target_branch": "x"}), "payload")
        self.assertEqual(r("POST", f"{P}/merge_requests", {"source_branch": "f", "target_branch": "main", "title": "t", "merge_when_pipeline_succeeds": True}), "payload")
        self.assertEqual(r("POST", f"{P}/repository/tags", {"tag_name": "v1"}), "release_or_tag")
        self.assertEqual(r("POST", f"{P}/releases", {}), "release_or_tag")
        self.assertEqual(r("POST", f"{P}/repository/files/a.txt", {}), "write_not_allowed")
        self.assertEqual(r("POST", f"{P}/repository/branches", {}), "write_not_allowed")
        self.assertEqual(r("DELETE", f"{P}/repository/branches/main"), "write_not_allowed")
        self.assertEqual(r("PUT", P, {"visibility": "public"}), "write_not_allowed")
        self.assertEqual(r("POST", "/api/v4/users/1/impersonation_tokens", {}), "admin")
        self.assertEqual(r("GET", "/api/v4/admin/ci/variables"), "admin")
        self.assertEqual(r("GET", "/web/page"), "not_api")
        # escapes other than %2F in the project segment, traversal, doubled slashes
        self.assertEqual(r("GET", "/api/v4/projects/a%2e%2e%2Fb"), "path")
        self.assertEqual(r("GET", "/api/v4/projects/a%252Fb"), "path")
        self.assertEqual(r("GET", "/g/../h/p.git/info/refs?service=git-upload-pack"), "path")
        self.assertEqual(r("GET", "/g//p.git/info/refs?service=git-upload-pack"), "path")
        self.assertEqual(r("GET", "/g%2Fp.git/info/refs?service=git-upload-pack"), "path")

    def test_upstream_path_adds_dot_git(self):
        # GitLab 301s <project>/info/refs to an absolute <project>.git URL the sandbox cannot reach
        u = git_policy.upstream_path
        self.assertEqual(u("/g/proj/info/refs?service=git-upload-pack"), "/g/proj.git/info/refs?service=git-upload-pack")
        self.assertEqual(u("/acme/platform/agents/demo/git-upload-pack"), "/acme/platform/agents/demo.git/git-upload-pack")
        self.assertEqual(u("/g/proj/git-receive-pack"), "/g/proj.git/git-receive-pack")
        for same in ("/g/proj.git/info/refs?service=git-upload-pack", "/acme/a/b.git/git-receive-pack",
                     f"{P}/merge_requests", "/api/v4/projects/42", "/one/info/refs?service=git-upload-pack",
                     "/g/../h/p/info/refs?service=git-upload-pack", "/g%2Fp/info/refs?service=git-upload-pack"):
            self.assertEqual(u(same), same, same)

    def test_push_rules_are_shared(self):
        z, a = "0" * 40, "a" * 40
        self.assertEqual(git_policy.push_reason([(a, a, "refs/heads/main")]), "protected_branch")
        self.assertIsNone(git_policy.push_reason([(z, a, "refs/heads/feat/x")]))
        self.assertEqual(git_policy.push_reason([(z, a, "refs/tags/v1")]), "tag_or_other_ref")


if __name__ == "__main__":
    unittest.main()
