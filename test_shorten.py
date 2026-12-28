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

import asfpy.sqlite
import migrate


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
