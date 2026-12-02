"""A hosted account is the only source of save ownership."""

import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import httpx

import accounts
import game
import main
import run_store
import store

ORIGIN = "https://story.example.test"
PASSWORD = "a test password"


class HostedAccountsTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        path = Path(self.temp.name) / "saves.db"
        env = patch.dict(os.environ, {"STORY_PUBLIC_ORIGIN": ORIGIN, "DATABASE_URL": "",
                                      "STORY_DATA_DIR": self.temp.name, "TEMPORAL_ENABLED": "0"})
        env.start()
        self.addCleanup(env.stop)
        path_patch = patch.object(store, "DB_PATH", str(path))
        path_patch.start()
        self.addCleanup(path_patch.stop)
        await run_store.close()
        self.addAsyncCleanup(run_store.close)
        game._CACHE.clear()
        self.addCleanup(game._CACHE.clear)
        store.init()
        await accounts.init()
        traffic = httpx.ASGITransport(app=main.app)
        self.alice = await self.enterAsyncContext(httpx.AsyncClient(transport=traffic, base_url=ORIGIN))
        self.bob = await self.enterAsyncContext(httpx.AsyncClient(transport=traffic, base_url=ORIGIN))

    async def register(self, client, username, invite):
        return await client.post("/api/auth/register", headers={"Origin": ORIGIN},
                                 json={"username": username, "password": PASSWORD, "invite": invite})

    async def test_invite_login_save_ownership_and_logout(self):
        self.assertEqual(401, (await self.alice.get("/api/saves", headers={"X-User-ID": "default"})).status_code)
        invite = await accounts.issue_invite()
        alice = await self.register(self.alice, "alice", invite)
        self.assertEqual(200, alice.status_code, alice.text)
        self.assertIn("Secure", alice.headers["set-cookie"])
        self.assertIn("HttpOnly", alice.headers["set-cookie"])
        self.assertEqual(400, (await self.register(self.bob, "bob", invite)).status_code)
        self.assertEqual(200, (await self.register(self.bob, "bob", await accounts.issue_invite())).status_code)

        new = await self.alice.post("/api/new", headers={"Origin": ORIGIN})
        self.assertEqual(200, new.status_code, new.text)
        sid = new.json()["session_id"]
        spoofed = {"X-User-ID": alice.json()["user"]["id"], "Origin": ORIGIN}
        self.assertEqual([], (await self.bob.get("/api/saves", headers=spoofed)).json()["saves"])
        self.assertEqual(404, (await self.bob.get("/api/load", params={"sid": sid}, headers=spoofed)).status_code)
        self.assertEqual(404, (await self.bob.post("/api/delete", headers=spoofed, json={"sid": sid})).status_code)
        self.assertEqual(403, (await self.alice.post("/api/delete", headers={"Origin": "https://other.test"},
                                                     json={"sid": sid})).status_code)
        save = await self.alice.get("/api/load", params={"sid": sid})
        self.assertEqual(200, save.status_code, save.text)
        self.assertNotIn("director_state", save.json())
        self.assertEqual(403, (await self.alice.get("/api/agent-traces", params={"sid": sid})).status_code)
        self.assertEqual(405, (await self.alice.get("/api/opening", params={"sid": sid})).status_code)

        session = self.alice.cookies.get(accounts.COOKIE)
        self.assertEqual(200, (await self.alice.post("/api/auth/logout", headers={"Origin": ORIGIN})).status_code)
        self.assertIsNone(await accounts.authenticated(session))
        self.assertEqual(401, (await self.alice.get("/api/saves")).status_code)
        again = await self.alice.post("/api/auth/login", headers={"Origin": ORIGIN},
                                      json={"username": "ALICE", "password": PASSWORD})
        self.assertEqual(200, again.status_code, again.text)
        self.assertEqual([sid], [save["id"] for save in (await self.alice.get("/api/saves")).json()["saves"]])

    async def test_claim_preserves_save_and_password_reset_revokes_sessions(self):
        admin = await self.register(self.alice, "admin", await accounts.issue_invite(is_admin=True))
        self.assertTrue(admin.json()["user"]["is_admin"])
        sid = store.create("旧存档", [])
        self.assertEqual([], (await self.alice.get("/api/saves")).json()["saves"])
        await accounts.claim_save(sid, "admin", "default")
        save = await self.alice.get("/api/load", params={"sid": sid})
        self.assertEqual(200, save.status_code, save.text)
        self.assertEqual(sid, save.json()["session_id"])
        await accounts.reset_password("admin", "a changed test password")
        self.assertEqual(401, (await self.alice.get("/api/saves")).status_code)
