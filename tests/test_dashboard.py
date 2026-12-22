"""Integration smoke test using disposable PostgreSQL; Telegram is mocked.

Run: pip install -r requirements.txt pgserver
     python tests/test_dashboard.py
"""
import asyncio
import re
import os
import sys
import tempfile
import socket
from contextlib import contextmanager
from pathlib import Path
from unittest.mock import AsyncMock, patch

import httpx
from fastapi.testclient import TestClient
import pgserver

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

@contextmanager
def test_database():
    with tempfile.TemporaryDirectory() as temp:
        pgdata = Path(temp) / "db"
        with socket.socket() as listener:
            listener.bind(("127.0.0.1", 0))
            port = listener.getsockname()[1]
        pgserver.initdb(["-A", "trust", "-U", "postgres"], pgdata=pgdata)
        pgserver.pg_ctl(["-l", str(Path(temp)/"postgres.log"), "-o",
                        f"-h 127.0.0.1 -p {port} -c unix_socket_directories=''",
                        "-w", "start"], pgdata=pgdata)
        try:
            yield temp, f"postgresql://postgres@127.0.0.1:{port}/postgres"
        finally:
            pgserver.pg_ctl(["-m", "fast", "-w", "stop"], pgdata=pgdata)


with test_database() as (temp, uri):
    # Explicit test-only config; never use actual credentials or database.
    for name in ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "http_proxy", "https_proxy", "all_proxy"):
        os.environ.pop(name, None)
    os.environ["BOT_TOKEN"] = "TEST_ONLY_NOT_A_REAL_TOKEN"
    os.environ["DATABASE_URL"] = uri
    os.environ["ADMIN_PASSWORD"] = "test-only-password"
    os.environ["UPLOAD_DIR"] = str(Path(temp) / "uploads")
    import app as tele

    with TestClient(tele.app) as client, patch.object(tele, "tg_send", new_callable=AsyncMock) as send:
        # Empty database still renders and returns zero, not an error.
        assert client.get("/api/dashboard-stats").status_code == 401
        assert client.get("/bot-replies", follow_redirects=False).status_code == 303
        assert client.post("/bot-replies/save", data={"kendala":"test", "link_gacor":"test", "csrf_token":"invalid"}, follow_redirects=False).status_code == 303
        assert client.post("/login", data={"password": "test-only-password"}).status_code == 200
        # Fresh-brand data and authentication isolation.
        assert client.cookies.get("spin68_admin_session")
        assert client.get("/health").json()["name"] == "Spin68 Teleblast"
        assert tele.app_setting("bonus_brand") == "SPIN68"
        assert "SPIN68" in tele.app_setting("bot_reply_welcome")
        assert "https://" not in tele.app_setting("bot_reply_link_gacor")
        assert client.get("/static/spin68-logo.png").status_code == 200
        assert "/static/spin68-logo.png" in client.get("/").text

        empty = client.get("/api/dashboard-stats").json()
        assert empty["members"] == 0 and empty["recent_broadcasts"] == []
        assert len(empty["chart"]["labels"]) == 30
        assert "Belum ada history broadcast." in client.get("/").text

        # Incoming messages automatically register unique chats.
        for uid in (111, 222, 333):
            msg = {"message":{"chat":{"id":uid,"type":"private"},
                              "from":{"id":uid,"first_name":f"Member {uid}","username":f"u{uid}"},
                              "text":"hello test"}}
            assert client.post("/telegram/webhook", json=msg).status_code == 200

        # Dedicated bot reply settings: retain defaults, save only authorized
        # valid values, and use changed replies immediately for existing buttons.
        settings = client.get("/bot-replies")
        assert settings.status_code == 200
        assert "Bot Reply Settings" in settings.text
        assert tele.BOT_REPLY_DEFAULTS["bot_reply_kendala"] in settings.text
        assert tele.BOT_REPLY_DEFAULTS["bot_reply_link_gacor"] in settings.text
        token = re.search(r'name="csrf_token" value="([a-f0-9]+)"', settings.text).group(1)

        def click_menu(menu):
            return client.post("/telegram/webhook", json={
                "message": {"chat": {"id": 111, "type": "private"},
                            "from": {"id": 111, "first_name": "Member 111", "username": "u111"},
                            "text": menu}})

        for menu, key in (("⚠️ KENDALA DEPO/WD", "bot_reply_kendala"),
                          ("🔥 Link Gacor", "bot_reply_link_gacor")):
            assert click_menu(menu).status_code == 200
            assert send.call_args.args == (111, tele.BOT_REPLY_DEFAULTS[key])

        form = {"kendala": "Halo kak. Admin segera membantu.",
                "link_gacor": "https://example.invalid/first\nhttps://example.invalid/second\n\nLink pengujian.",
                "csrf_token": token}
        assert client.post("/bot-replies/save", data={**form,"csrf_token":"bad"}, follow_redirects=False).status_code == 403
        assert client.post("/bot-replies/save", data={**form,"link_gacor":"   "}, follow_redirects=False).status_code == 422
        assert client.post("/bot-replies/save", data={**form,"link_gacor":"a"*4001}, follow_redirects=False).status_code == 422
        assert tele.app_setting("bot_reply_kendala") == tele.BOT_REPLY_DEFAULTS["bot_reply_kendala"]

        response = client.post("/bot-replies/save", data=form, follow_redirects=False)
        assert response.status_code == 303 and response.headers["location"] == "/bot-replies?saved=1"
        assert "Perubahan berhasil disimpan." in client.get(response.headers["location"]).text
        assert form["link_gacor"] in client.get("/bot-replies").text
        # Older generic editor must not accidentally erase these replies.
        assert client.post("/settings/save",data={"key":"bot_reply_kendala","value":""},follow_redirects=False).headers["location"] == "/bot-replies"
        # Simulate reinitialization at deploy; edited values must survive.
        tele.init_db()
        for menu, value in (("kendala deposit/withdraw", form["kendala"]),
                            ("🔥 Link Gacor", form["link_gacor"])):
            with tele.db() as c:
                c.execute("INSERT INTO pending_claims(chat_id,created_at) VALUES (?,?) ON CONFLICT(chat_id) DO NOTHING",(111,tele.now()))
            assert click_menu(menu).status_code == 200
            assert send.call_args.args == (111, value)
            assert send.call_args.kwargs["reply_markup"] == tele.main_bot_keyboard()
            with tele.db() as c:
                assert not c.execute("SELECT 1 FROM pending_claims WHERE chat_id=?",(111,)).fetchone()
                last = c.execute("SELECT text FROM messages WHERE chat_id=? AND direction='out' ORDER BY id DESC LIMIT 1",(111,)).fetchone()
                assert last["text"] == value
        print("PASS: Bot Reply Settings login, defaults, CSRF, validation, persistence, both Telegram menu replies, inbox log and keyboard.")

        # Complete settings: all built-in messages, labels and dynamic claim
        # fields must be editable while keeping the original claim logic.
        page = client.get("/bot-replies")
        for key in tele.BOT_SETTINGS_DEFAULTS:
            assert f'name="{key}"' in page.text, key
        assert click_menu("/start").status_code == 200
        assert send.call_args.args == (111, tele.BOT_REPLY_DEFAULTS["bot_reply_welcome"])
        full_form = {**tele.BOT_SETTINGS_DEFAULTS,
                     "bot_reply_welcome": "Selamat datang, pengujian.",
                     "bot_button_claim": "🎁 Klaim Hadiah Test",
                     "bot_button_kendala": "☎️ Bantuan Test",
                     "bot_button_link_gacor": "🌐 Link Test",
                     "bot_reply_claim_prompt": "Kirim ID pengujian.",
                     "bot_reply_claim_received": "ID {user_id} diterima.",
                     "bot_reply_kendala": form["kendala"],
                     "bot_reply_link_gacor": form["link_gacor"],
                     "bot_reply_scratch_details": "Member {username}; nominal Rp{nominal}; klaim {claim_id}; {note}",
                     "bot_reply_scratch_matched": "Data valid test.",
                     "bot_reply_scratch_unmatched": "Perlu diperiksa test.",
                     "bot_reply_scratch_invalid": "Link pengujian tidak valid.",
                     "csrf_token": token}
        for bad in (
            {"bot_reply_claim_received": "ID diterima."},
            {"bot_reply_scratch_details": "{username} {nominal} {claim_id}"},
            {"bot_button_kendala": "Claim Bonus"},
            {"bot_button_link_gacor": "🎁 Klaim Hadiah Test"},
            {"bot_button_claim": "/start"},
        ):
            assert client.post("/bot-replies/save", data={**full_form, **bad}, follow_redirects=False).status_code == 422
        assert client.post("/bot-replies/save", data=full_form, follow_redirects=False).status_code == 303
        tele.init_db()
        assert click_menu("/start").status_code == 200
        assert send.call_args.args == (111, full_form["bot_reply_welcome"])
        assert [r["text"] for r in send.call_args.kwargs["reply_markup"]["keyboard"][0]] == [
            full_form["bot_button_claim"], full_form["bot_button_kendala"], full_form["bot_button_link_gacor"]
        ]
        assert click_menu(full_form["bot_button_claim"]).status_code == 200
        assert send.call_args.args == (111, full_form["bot_reply_claim_prompt"])
        assert click_menu("test_member_77").status_code == 200
        assert send.call_args.args == (111, "ID test_member_77 diterima.")
        for button, reply in (("bot_button_kendala", "bot_reply_kendala"),
                              ("bot_button_link_gacor", "bot_reply_link_gacor")):
            assert click_menu(full_form[button]).status_code == 200
            assert send.call_args.args == (111, full_form[reply])
        # Original labels remain usable for users with the old keyboard.
        assert click_menu("🎁 Claim Bonus").status_code == 200
        assert send.call_args.args == (111, full_form["bot_reply_claim_prompt"])
        with tele.db() as c:
            claim_id = c.execute("""
                INSERT INTO bonus_claims(username,reward_amount,status,coupon_number,created_at)
                VALUES (?,?,?,?,?) RETURNING id
            """, ("test_member",5000,"pending",1,tele.now())).fetchone()["id"]
        assert click_menu(f"/start claim_test_member_5000_{claim_id}").status_code == 200
        assert send.call_args.args == (
            111, f"Member test_member; nominal Rp5.000; klaim {claim_id}; Data valid test.")
        assert click_menu(f"/start claim_test_member_6000_{claim_id}").status_code == 200
        assert send.call_args.args == (
            111, f"Member test_member; nominal Rp6.000; klaim {claim_id}; Perlu diperiksa test.")
        assert click_menu("/start claim_invalid").status_code == 200
        assert send.call_args.args == (111, full_form["bot_reply_scratch_invalid"])
        print("PASS: all nine replies, three renamed buttons, previous label aliases, placeholder validation and live matched/unmatched/invalid claim handling.")

        
        def membership(uid, status, chat_type="private"):
            data = {"my_chat_member": {"chat":{"id":uid,"type":chat_type},
                                      "new_chat_member":{"status":status}}}
            assert client.post("/telegram/webhook", json=data).status_code == 200

        membership(222, "kicked")
        membership(222, "kicked")  # repeat must not inflate counters/events
        membership(333, "kicked", "group")  # group changes aren't user blocks
        result = client.get("/api/dashboard-stats").json()
        assert (result["members"], result["active_members"], result["blocked_members"]) == (3,2,1)
        assert result["total_blocked_30d"] == 1
        assert "u222" in client.get("/members?status=blocked").text
        assert "u111" not in client.get("/members?status=blocked").text
        assert "u222" not in client.get("/members?status=active").text
        membership(222, "member")
        assert client.get("/api/dashboard-stats").json()["blocked_members"] == 0

        # Block on genuine Telegram 403, not unrelated permission problems.
        tele.record_telegram_block(httpx.Response(403,json={"description":"Forbidden: bot was blocked by the user"}), 333)
        tele.record_telegram_block(httpx.Response(403,json={"description":"Forbidden: bot is not a member of the group"}), 111)
        result = client.get("/api/dashboard-stats").json()
        assert (result["active_members"], result["blocked_members"], result["total_blocked_30d"]) == (2,1,2)
        # Another message also reactivates an existing blocked member.
        assert client.post("/telegram/webhook",json={"message":{"chat":{"id":333,"type":"private"},"from":{"id":333,"first_name":"Member 333"},"text":"hello again"}}).status_code == 200
        assert client.get("/api/dashboard-stats").json()["blocked_members"] == 0

        # A manual campaign with a simulated failed delivery appears in dashboard.
        async def simulated_send(chat_id, *a, **k):
            if chat_id == 222:
                raise RuntimeError("simulated failure")
        send.side_effect = simulated_send
        resp = client.post("/broadcast/send",data={"text":"Manual campaign <b>test</b>"},follow_redirects=False)
        assert resp.status_code == 303
        result = client.get("/api/dashboard-stats").json()
        assert (result["broadcasts"],result["total_sent"],result["total_failed"]) == (1,2,1)
        row = result["recent_broadcasts"][0]
        assert (row["target_count"],row["sent_count"],row["failed_count"]) == (3,2,1)

        # Scheduled path uses the same history table after completion.
        with tele.db() as c:
            c.execute("INSERT INTO scheduled_broadcasts(text,run_at,created_at) VALUES (?,?,?)",
                      ("Scheduled campaign test", "2000-01-01T00:00:00", tele.now()))
        asyncio.run(tele.run_due_broadcasts())
        result = client.get("/api/dashboard-stats").json()
        assert (result["broadcasts"],result["total_sent"],result["total_failed"]) == (2,4,2)
        assert result["recent_broadcasts"][0]["scheduled_for"]
        page = client.get("/")
        assert page.status_code == 200
        assert "Scheduled campaign test" in page.text and "History Broadcast" in page.text
        assert 'id="blocked-members">0' in page.text
        assert "Manual campaign &lt;b&gt;test&lt;/b&gt;" in page.text
        assert "Ringkasan Bonus &amp; Widget" in page.text
        assert "Scheduled campaign test" in client.get("/campaign-history").text
        # Simulate an unavailable DB/API without changing production connections.
        with patch.object(tele,"dashboard_payload",side_effect=RuntimeError("test failure")):
            assert client.get("/api/dashboard-stats").status_code == 503
        # Test init is non-destructive.
        tele.init_db()
        assert client.get("/api/dashboard-stats").json()["members"] == 3
        output = Path(temp)/"dashboard.html"
        output.write_text(page.text)
        import re, subprocess
        for i, script in enumerate(re.findall(r"<script>(.*?)</script>", page.text, re.S)):
            path = Path(temp)/f"script-{i}.js"
            path.write_text(script)
            subprocess.run(["node","--check",str(path)],check=True) if __import__("shutil").which("node") else None
        print("PASS: database, login, dashboard, member filters, block/unblock, broadcast history, scheduled history, API errors, non-destructive initialization, template and JS.")
