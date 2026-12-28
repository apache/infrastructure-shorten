# Licensed to the Apache Software Foundation (ASF) under one or more
# contributor license agreements.  See the NOTICE file distributed with
# this work for additional information regarding copyright ownership.
# The ASF licenses this file to You under the Apache License, Version 2.0
# (the "License"); you may not use this file except in compliance with
# the License.  You may obtain a copy of the License at
#
#     http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.

import unittest
from http.client import IncompleteRead
from io import BytesIO
from unittest.mock import patch

import asfpy.sqlite
import migrate

# shorten opens the configured database on import.
with patch("asfpy.sqlite.db"):
    import shorten


class ShortlinkTestCase(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.db = asfpy.sqlite.db(":memory:")
        self.addCleanup(self.db.connector.close)
        migrate.initialize(self.db)
        self.enterContext(patch.multiple(shorten, db=self.db, url_cache={}))
        self.enterContext(patch.dict(shorten.config, admins=["root"]))
        # Prevent tests from querying Whimsy.
        self.enterContext(patch("urllib.request.urlopen", side_effect=AssertionError("Unexpected Whimsy lookup")))
        self.client = shorten.app.test_client()

    async def submit_link_form(self, user, *, expected_status=200, **fields):
        headers = {"X-Authenticated-User": user} if user else {}
        form = {"uid": "link", "url": "https://example.org/original", **fields}
        uid = form["uid"]
        before = self.db.fetchone("shortlinks", id=uid)
        response = await self.client.post("/s/new", headers=headers, form=form)
        message = await response.get_data(as_text=True)
        self.assertEqual(response.status_code, expected_status, message)
        redirect = await self.client.get(f"/{uid}")
        self.assertEqual(redirect.status_code, 302 if before or expected_status == 200 else 404)
        if expected_status == 200:
            self.assertEqual(self.db.fetchone("shortlinks", id=uid)["owner"], user)
            self.assertEqual(redirect.headers["Location"], form["url"])
        else:
            self.assertEqual(self.db.fetchone("shortlinks", id=uid), before)
            self.assertEqual(redirect.headers.get("Location"), before["url"] if before else None)
        return message


class DefaultLinkTests(ShortlinkTestCase):
    async def test_create_link(self):
        # A signed-in user can create a short link.
        await self.submit_link_form("alice", expected_status=200)

    async def test_edit_requires_override_and_owner_or_admin(self):
        await self.submit_link_form("alice")

        # Anonymous overrides fail.
        message = await self.submit_link_form(None, override="yes", url="https://example.org/new", expected_status=403)
        self.assertIn("authenticate", message)

        # Even owners and admins must check Override.
        await self.submit_link_form("alice", url="https://example.org/new", expected_status=403)
        await self.submit_link_form("root", url="https://example.org/new", expected_status=403)

        # Override alone doesn't grant access.
        message = await self.submit_link_form("bob", override="yes", url="https://example.org/new", expected_status=403)
        self.assertIn("The owner (alice) or Infra", message)

        # Owners and admins can edit.
        await self.submit_link_form("alice", override="yes", url="https://example.org/new", expected_status=200)
        await self.submit_link_form("root", override="yes", url="https://example.org/updated", expected_status=200)


ROSTERS = b"""{"projects": {
    "httpd": {"members": ["alice", "bob"], "owners": ["erin"]},
    "tomcat": {"members": ["carol"]},
    "malformed": {"members": "bob"},
    "empty": {"members": []}
}}"""


@patch("urllib.request.urlopen", new=lambda url, timeout: BytesIO(ROSTERS))
class ShareWithProjectTests(ShortlinkTestCase):
    async def test_create_with_blank_project(self):
        # A new link has no project if the field is blank.
        await self.submit_link_form("alice", shared_with_project="", expected_status=200)
        self.assertIsNone(self.db.fetchone("shortlinks", id="link")["shared_with_project"])

    async def test_create_with_project(self):
        # " HTTPD " and "httpd" identify the same project.
        await self.submit_link_form("dave", shared_with_project=" HTTPD ", expected_status=200)
        self.assertEqual(self.db.fetchone("shortlinks", id="link")["shared_with_project"], "httpd")

    async def test_create_with_unknown_project(self):
        # An unknown project prevents link creation.
        message = await self.submit_link_form("alice", shared_with_project="unknown", expected_status=400)
        self.assertIn("not an ASF LDAP project", message)

    async def test_create_with_project_roster(self):
        # A malformed member list blocks sharing, but an empty list is valid.
        await self.submit_link_form("alice", shared_with_project="malformed", expected_status=503)
        await self.submit_link_form("alice", shared_with_project="empty", expected_status=200)
        self.assertEqual(self.db.fetchone("shortlinks", id="link")["shared_with_project"], "empty")

    async def test_edit_as_owner_can_change_or_keep_project(self):
        await self.submit_link_form("dave", shared_with_project="httpd")

        # Owners can switch projects without membership.
        await self.submit_link_form(
            "dave", override="yes", shared_with_project="tomcat", url="https://example.org/new", expected_status=200
        )
        self.assertEqual(self.db.fetchone("shortlinks", id="link")["shared_with_project"], "tomcat")

        # Omitting the project keeps the link shared with tomcat.
        await self.submit_link_form("dave", override="yes", url="https://example.org/updated", expected_status=200)
        self.assertEqual(self.db.fetchone("shortlinks", id="link")["shared_with_project"], "tomcat")

    async def test_edit_as_member_transfers_ownership_and_keeps_project(self):
        await self.submit_link_form("alice", shared_with_project="httpd")

        # Anonymous edits fail.
        await self.submit_link_form(None, override="yes", url="https://example.org/new", expected_status=403)

        # Erin can't edit because she's listed only in LDAP owners.
        await self.submit_link_form("erin", override="yes", url="https://example.org/new", expected_status=403)

        # Bob becomes the owner and httpd keeps edit access.
        await self.submit_link_form(
            "bob", override="yes", shared_with_project="", url="https://example.org/new", expected_status=200
        )
        self.assertEqual(self.db.fetchone("shortlinks", id="link")["shared_with_project"], "httpd")

    async def test_edit_checks_current_project_not_requested_project(self):
        await self.submit_link_form("alice")

        # Bob can't grant himself access.
        await self.submit_link_form(
            "bob", override="yes", shared_with_project="httpd", url="https://example.org/new", expected_status=403
        )

        # The owner can enable sharing.
        await self.submit_link_form(
            "alice", override="yes", shared_with_project="httpd", url="https://example.org/new", expected_status=200
        )

        # Carol can't switch the link to her own project, tomcat.
        message = await self.submit_link_form(
            "carol", override="yes", shared_with_project="tomcat", url="https://example.org/next", expected_status=403
        )
        self.assertIn("members of httpd", message)
        self.assertNotIn("tomcat", message)

        # Current members can switch projects.
        await self.submit_link_form(
            "bob", override="yes", shared_with_project="tomcat", url="https://example.org/next", expected_status=200
        )

        # Alice loses edit access and Carol gains it.
        await self.submit_link_form("alice", override="yes", url="https://example.org/latest", expected_status=403)
        await self.submit_link_form("carol", override="yes", url="https://example.org/latest", expected_status=200)

    async def test_edit_conflicts_with_concurrent_project_change(self):
        await self.submit_link_form("alice", shared_with_project="httpd")

        # The project changes while Bob's membership check is pending.
        async def switch_project():
            shorten.url_cache["link"] = {**shorten.url_cache["link"], "shared_with_project": "tomcat"}
            return {"httpd": ["bob"]}

        with patch.object(shorten, "fetch_project_rosters", switch_project):
            await self.submit_link_form("bob", override="yes", url="https://example.org/new", expected_status=409)
        self.assertEqual(shorten.url_cache["link"]["shared_with_project"], "tomcat")

    async def test_edit_with_unknown_project(self):
        await self.submit_link_form("alice", shared_with_project="httpd")

        # Unknown projects block updates.
        await self.submit_link_form(
            "alice", override="yes", shared_with_project="unknown", url="https://example.org/new", expected_status=400
        )

    async def test_edit_with_unusable_roster(self):
        await self.submit_link_form("alice", shared_with_project="httpd")

        # Invalid rosters block member edits.
        for body in (b"not JSON", b"{}", b"[]", b'{"projects":[]}', b'{"projects":{"httpd":{}}}'):
            with self.subTest(body=body), patch("urllib.request.urlopen", return_value=BytesIO(body)):
                await self.submit_link_form("bob", override="yes", url="https://example.org/new", expected_status=503)

    async def test_ldap_outage_only_blocks_project_lookups(self):
        await self.submit_link_form("alice", shared_with_project="tomcat")

        with patch("urllib.request.urlopen", side_effect=TimeoutError) as lookup:
            # Users can still create and edit links without a project.
            await self.submit_link_form("alice", uid="docs", expected_status=200)
            await self.submit_link_form(
                "alice", uid="docs", override="yes", url="https://example.org/new", expected_status=200
            )
            await self.submit_link_form(
                "bob", uid="docs", override="yes", url="https://example.org/updated", expected_status=403
            )

            # Edits without Override still fail with 403.
            for user in ("carol", "alice", "root"):
                message = await self.submit_link_form(user, url="https://example.org/new", expected_status=403)
                self.assertIn("override box", message)

            # Owners and admins can still edit during the outage.
            await self.submit_link_form("alice", override="yes", url="https://example.org/new", expected_status=200)
            await self.submit_link_form("root", override="yes", url="https://example.org/updated", expected_status=200)
            lookup.assert_not_called()

            # Users can't enable sharing while LDAP is down.
            message = await self.submit_link_form("alice", uid="new", shared_with_project="httpd", expected_status=503)
            self.assertIn("cannot be looked up", message)
            await self.submit_link_form(
                "alice",
                uid="docs",
                override="yes",
                shared_with_project="httpd",
                url="https://example.org/updated",
                expected_status=503,
            )

            # Carol can't edit if her membership can't be verified.
            lookup.side_effect = IncompleteRead(b"{")
            await self.submit_link_form("carol", override="yes", url="https://example.org/latest", expected_status=503)


class MigrationTests(unittest.TestCase):
    def test_repeated_upgrade_preserves_existing_link(self):
        legacy = asfpy.sqlite.db(":memory:")
        self.addCleanup(legacy.connector.close)
        legacy.runc("""CREATE TABLE shortlinks (
            id TEXT NOT NULL PRIMARY KEY COLLATE NOCASE, owner TEXT NOT NULL COLLATE NOCASE,
            url TEXT NOT NULL, created INTEGER NOT NULL DEFAULT 0
        )""")
        link = {"id": "docs", "owner": "alice", "url": "https://example.org/docs", "created": 123}
        legacy.insert("shortlinks", link)

        # Repeated upgrades preserve the link without enabling sharing.
        migrate.initialize(legacy)
        migrate.initialize(legacy)
        self.assertEqual(legacy.fetchone("shortlinks", id="docs"), {**link, "shared_with_project": None})
